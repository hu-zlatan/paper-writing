"""CertGrip 2.0 conformal control: risk-stratified Mondrian DtACI (replay-free) and feasibility-capped force law.

Implements:
  - Per-stratum replay-free online quantile/margin tracking via DtACI (Gibbs & Candes, 2024) with log-sum-exp
    numerical stability, unbiased online proxy target, Fixed-Share weight mixing to prevent drift lock-in,
    and optional causal hierarchical empirical-Bayes shrinkage toward a replay-free global DtACI bank.
  - Anti-windup when grip force is capped by the fragility ceiling f_crush_safe.
  - Two-finger static equilibrium grip force law: F_n = min(f_crush_safe, max(f_min, lam * Ft_eff / (2 * mu_hat))).
  - Conflict-aware asymmetric log-normal visual-tactile friction fusion (robust to visual surface contamination)
    and causally calibrated selective probing gate.
"""
from __future__ import annotations

import dataclasses
import math
from typing import Sequence

import numpy as np

from .objects import VisionPriorOutput


@dataclasses.dataclass
class DtACIConfig:
    """Configuration for risk-stratified replay-free Mondrian DtACI."""

    alpha: float = 0.10
    n_strata: int = 3
    etas: tuple[float, ...] = (0.05, 0.15, 0.35)
    gamma: float = 2.0
    sigma_weight: float = 0.05
    proxy_scale: float = 0.50
    lam_init: float = 1.80
    lam_min: float = 1.05
    lam_max: float = 4.00
    q_edges: tuple[float, ...] = (0.42, 0.65)
    hierarchical_c: float = 0.0


def fit_quantile_edges(mu_hats: Sequence[float] | np.ndarray, n_strata: int = 3) -> tuple[float, ...]:
    """Fit equal-frequency stratum cut points on a calibration array of mu_hat (no test leakage)."""
    arr = np.asarray(mu_hats, dtype=np.float64)
    if n_strata <= 1 or arr.size == 0:
        return ()
    qs = np.linspace(0.0, 1.0, n_strata + 1)[1:-1]
    edges = np.quantile(arr, qs)
    return tuple(float(x) for x in edges)


def fit_probe_tau_u(sigma_log_mus: Sequence[float] | np.ndarray, target_probe_rate: float = 0.50) -> float:
    """Fit causal uncertainty threshold tau_u on calibration sigma_log_mu so P(sigma > tau_u) ~= target_probe_rate."""
    rate = float(target_probe_rate)
    if rate <= 0.0:
        return float("inf")
    arr = np.asarray(sigma_log_mus, dtype=np.float64)
    if rate >= 1.0 or arr.size == 0:
        return 0.0
    return float(np.quantile(arr, 1.0 - rate))


def _pinball_loss(diff: float, tau: float) -> float:
    """Upper-quantile pinball loss at target coverage tau = 1 - alpha.

    diff = target - pred: under-prediction (diff > 0, slip) is penalized by tau = 1 - alpha;
    over-prediction (diff < 0, no slip) is penalized by (1 - tau) = alpha.
    """
    return tau * diff if diff >= 0.0 else (tau - 1.0) * diff


class MondrianDtACI:
    """Replay-free, friction-stratified online safety-margin tracker with O((K + 1) * |E|) memory."""

    def __init__(self, cfg: DtACIConfig | None = None):
        self.cfg = cfg if cfg is not None else DtACIConfig()
        if self.cfg.n_strata < 1:
            raise ValueError("n_strata must be >= 1")
        if self.cfg.n_strata > 1 and len(self.cfg.q_edges) != self.cfg.n_strata - 1:
            raise ValueError(
                f"Expected {self.cfg.n_strata - 1} q_edges for n_strata={self.cfg.n_strata}, "
                f"got {len(self.cfg.q_edges)}"
            )
        if len(self.cfg.etas) == 0:
            raise ValueError("etas must be non-empty")
        if float(self.cfg.hierarchical_c) < 0.0 or not math.isfinite(float(self.cfg.hierarchical_c)):
            raise ValueError(f"hierarchical_c must be finite and >= 0, got {self.cfg.hierarchical_c}")

        self.k_count = int(self.cfg.n_strata)
        self.e_count = len(self.cfg.etas)
        self.etas = np.asarray(self.cfg.etas, dtype=np.float64)
        self.hierarchical_c = float(self.cfg.hierarchical_c)

        # State arrays: strictly O((K + 1) * |E|), zero replay buffer.
        self.expert_lam = np.full((self.k_count, self.e_count), self.cfg.lam_init, dtype=np.float64)
        self.log_weights = np.zeros((self.k_count, self.e_count), dtype=np.float64)
        self.global_expert_lam = np.full(self.e_count, self.cfg.lam_init, dtype=np.float64)
        self.global_log_weights = np.zeros(self.e_count, dtype=np.float64)

        # Lightweight running counters for audit_summary (O(K) scalars).
        self.n_total = np.zeros(self.k_count, dtype=np.int64)
        self.n_uncapped = np.zeros(self.k_count, dtype=np.int64)
        self.n_slips_total = np.zeros(self.k_count, dtype=np.int64)
        self.n_slips_uncapped = np.zeros(self.k_count, dtype=np.int64)
        self.lam_sum = np.zeros(self.k_count, dtype=np.float64)
        self.lam_min_seen = np.full(self.k_count, self.cfg.lam_init, dtype=np.float64)
        self.lam_max_seen = np.full(self.k_count, self.cfg.lam_init, dtype=np.float64)

    def stratum_of(self, mu_hat: float) -> int:
        if self.k_count == 1:
            return 0
        for idx, edge in enumerate(self.cfg.q_edges):
            if mu_hat < edge:
                return idx
        return self.k_count - 1

    @staticmethod
    def _softmax_log_weights(lw: np.ndarray) -> np.ndarray:
        shifted = lw - float(np.max(lw))
        w = np.exp(shifted)
        return w / float(np.sum(w))

    def _probs(self, stratum: int) -> np.ndarray:
        return self._softmax_log_weights(self.log_weights[stratum])

    def _global_probs(self) -> np.ndarray:
        return self._softmax_log_weights(self.global_log_weights)

    def _shrinkage_weight(self, stratum: int) -> float:
        """Causal shrinkage weight beta_k = c / (n_k^unc + c) using only past uncapped counts."""
        if self.hierarchical_c <= 0.0 or self.k_count <= 1:
            return 0.0
        n_k = float(self.n_uncapped[stratum])
        return float(self.hierarchical_c / (n_k + self.hierarchical_c))

    def _effective_lambda(self, stratum: int) -> float:
        lam_k = float(np.dot(self._probs(stratum), self.expert_lam[stratum]))
        beta = self._shrinkage_weight(stratum)
        if beta > 0.0:
            lam_g = float(np.dot(self._global_probs(), self.global_expert_lam))
            lam = (1.0 - beta) * lam_k + beta * lam_g
        else:
            lam = lam_k
        return float(min(max(lam, self.cfg.lam_min), self.cfg.lam_max))

    def _step_expert_bank(
        self,
        expert_lam: np.ndarray,
        log_weights: np.ndarray,
        err: float,
    ) -> tuple[np.ndarray, np.ndarray]:
        probs = self._softmax_log_weights(log_weights)
        lam_curr = float(np.dot(probs, expert_lam))
        tau = 1.0 - self.cfg.alpha
        lam_proxy = lam_curr + self.cfg.proxy_scale * err
        losses = np.array(
            [_pinball_loss(lam_proxy - float(expert_lam[i]), tau) for i in range(self.e_count)],
            dtype=np.float64,
        )
        log_unnorm = np.log(np.maximum(probs, 1e-12)) - self.cfg.gamma * losses
        log_unnorm -= float(np.max(log_unnorm))
        p_exp = np.exp(log_unnorm)
        p_exp /= float(np.sum(p_exp))
        sw = self.cfg.sigma_weight
        p_new = (1.0 - sw) * p_exp + (sw / self.e_count)
        new_lw = np.log(np.maximum(p_new, 1e-12))
        new_lam = np.clip(expert_lam + self.etas * err, self.cfg.lam_min, self.cfg.lam_max)
        return new_lam, new_lw

    def get_lambda(self, mu_hat: float) -> tuple[float, int]:
        """Return aggregated safety margin lambda_k (with optional causal hierarchical shrinkage) and stratum k."""
        k = self.stratum_of(mu_hat)
        return self._effective_lambda(k), k

    def update(self, stratum: int, slip: bool, capped_by_crush: bool) -> dict:
        """Update stratum (and optional global) experts from binary slip feedback with fragility anti-windup."""
        k = int(stratum)
        if k < 0 or k >= self.k_count:
            raise ValueError(f"Invalid stratum {k} for n_strata={self.k_count}")

        lam_curr = self._effective_lambda(k)
        self.n_total[k] += 1
        self.lam_sum[k] += lam_curr
        if slip:
            self.n_slips_total[k] += 1

        # Anti-windup: if force hit the fragility ceiling AND still slipped, do not wind up lambda.
        # If capped_by_crush and slip is False, allow normal downward relaxation.
        if capped_by_crush and slip:
            return {
                "stratum": k,
                "lam_before": lam_curr,
                "lam_after": lam_curr,
                "anti_windup_skipped": True,
            }

        self.n_uncapped[k] += 1
        if slip:
            self.n_slips_uncapped[k] += 1

        err = (1.0 if slip else 0.0) - self.cfg.alpha
        new_lam, new_lw = self._step_expert_bank(self.expert_lam[k], self.log_weights[k], err)
        self.expert_lam[k] = new_lam
        self.log_weights[k] = new_lw

        if self.hierarchical_c > 0.0 and self.k_count > 1:
            g_lam, g_lw = self._step_expert_bank(self.global_expert_lam, self.global_log_weights, err)
            self.global_expert_lam = g_lam
            self.global_log_weights = g_lw

        lam_after = self._effective_lambda(k)
        self.lam_min_seen[k] = min(float(self.lam_min_seen[k]), lam_after)
        self.lam_max_seen[k] = max(float(self.lam_max_seen[k]), lam_after)
        return {
            "stratum": k,
            "lam_before": lam_curr,
            "lam_after": lam_after,
            "anti_windup_skipped": False,
        }

    def audit_summary(self) -> dict:
        """Return per-stratum counts, empirical slip rates, average margins, and hierarchical shrinkage state."""
        strata = {}
        eta_min = float(np.min(self.etas))
        for k in range(self.k_count):
            nt = int(self.n_total[k])
            nu = int(self.n_uncapped[k])
            span = float(self.lam_max_seen[k] - self.lam_min_seen[k])
            strata[str(k)] = {
                "n_total": nt,
                "n_uncapped": nu,
                "slip_rate_total": float(self.n_slips_total[k] / nt) if nt > 0 else 0.0,
                "slip_rate_uncapped": float(self.n_slips_uncapped[k] / nu) if nu > 0 else 0.0,
                "mean_lambda": float(self.lam_sum[k] / nt) if nt > 0 else float(self.cfg.lam_init),
                "current_lambda": self._effective_lambda(k),
                "shrinkage_beta": self._shrinkage_weight(k),
                "rate_bound_ref": float(span / (eta_min * max(1, nu))),
            }
        out: dict = {
            "alpha": self.cfg.alpha,
            "n_strata": self.k_count,
            "hierarchical_c": self.hierarchical_c,
            "strata": strata,
        }
        if self.hierarchical_c > 0.0 and self.k_count > 1:
            out["global_lambda"] = float(np.dot(self._global_probs(), self.global_expert_lam))
        return out


def compute_grip_force(
    ft_eff: float,
    mu_hat: float,
    lam: float,
    f_crush_safe: float | None,
    f_min: float = 1.0,
    f_max: float = 80.0,
) -> tuple[float, bool]:
    """Two-finger static equilibrium grip force with fragility cap.

    F_req = max(f_min, lam * ft_eff / (2 * mu_hat)); capped at min(f_max, f_crush_safe).
    Returns (F_cmd, capped_by_crush).
    """
    mu_safe = max(float(mu_hat), 0.10)
    ft_safe = max(float(ft_eff), 0.0)
    f_req = max(float(f_min), float(lam) * ft_safe / (2.0 * mu_safe))
    f_req = min(f_req, float(f_max))
    if f_crush_safe is not None and f_req >= float(f_crush_safe):
        return float(max(f_min, min(float(f_crush_safe), f_max))), True
    return float(f_req), False


def fuse_friction_log_normal(
    mu_vis: float,
    sigma_vis: float,
    mu_tac: float,
    sigma_real: float,
    conflict_z_thresh: float = 1.25,
) -> tuple[float, float]:
    """Conflict-aware asymmetric Bayesian fusion in log-friction space.

    When tactile probing reports significantly lower friction than vision (z_conflict > conflict_z_thresh,
    the physical signature of visual surface contamination such as oil/dust), the effective visual variance
    is smoothly inflated via a heavy-tailed factor (1 + (z / z_thresh)^4) so tactile evidence dominates.
    When vision and touch agree (z_conflict <= conflict_z_thresh), this reduces to exact Gaussian
    inverse-variance weighting.
    """
    log_vis = math.log(max(float(mu_vis), 0.10))
    log_tac = math.log(max(float(mu_tac), 0.10))
    v_vis = max(float(sigma_vis), 1e-3) ** 2
    v_tac = max(float(sigma_real), 1e-3) ** 2

    z_conflict = (log_vis - log_tac) / math.sqrt(v_vis + v_tac)
    if conflict_z_thresh > 0.0 and z_conflict > conflict_z_thresh:
        v_vis_eff = v_vis * (1.0 + (z_conflict / float(conflict_z_thresh)) ** 4)
    else:
        v_vis_eff = v_vis

    w_vis = 1.0 / v_vis_eff
    w_tac = 1.0 / v_tac
    log_mu = (w_vis * log_vis + w_tac * log_tac) / (w_vis + w_tac)
    sigma_fused = math.sqrt(1.0 / (w_vis + w_tac))
    return float(min(max(math.exp(log_mu), 0.12), 2.0)), float(sigma_fused)


def probe_gate_reason(
    prior: VisionPriorOutput,
    ft_static: float,
    lam: float,
    tau_u: float = 0.18,
    tau_f: float = 0.75,
) -> tuple[bool, str]:
    """Evaluate selective micro-slip probe gate and return (should_probe, trigger_reason)."""
    by_u = bool(prior.sigma_log_mu > tau_u)
    f_est_req = float(lam) * max(float(ft_static), 0.0) / (2.0 * max(prior.mu_vis, 0.10))
    margin_ratio = f_est_req / max(prior.f_crush_safe, 1.0)
    by_f = bool(margin_ratio > tau_f)
    if by_u and by_f:
        return True, "both"
    if by_u:
        return True, "tau_u"
    if by_f:
        return True, "tau_f"
    return False, "none"


def should_probe_gate(
    prior: VisionPriorOutput,
    ft_static: float,
    lam: float,
    tau_u: float = 0.18,
    tau_f: float = 0.75,
) -> bool:
    """Trigger micro-slip probe if visual friction uncertainty is high OR required force nears fragility ceiling."""
    return probe_gate_reason(prior=prior, ft_static=ft_static, lam=lam, tau_u=tau_u, tau_f=tau_f)[0]

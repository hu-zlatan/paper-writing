"""CertGrip 2.0 closed-loop grip controllers (6 strictly matched-input arms, zero privileged inputs).

Every controller receives ONLY:
  1. VisionPriorOutput (mu_vis, sigma_log_mu, f_crush_hat, f_crush_safe)
  2. Real-time noisy tangential force Ft_noisy(t) at 100 Hz
  3. Optional micro-slip probe result (mu_hat_tac, found) when probing is triggered

No controller ever sees true mass, true mu, contamination flag, or future disturbance events.
"""
from __future__ import annotations

import abc

from .conformal_v2 import (
    DtACIConfig,
    MondrianDtACI,
    compute_grip_force,
    fuse_friction_log_normal,
    probe_gate_reason,
)
from .objects import VisionPriorOutput

ALL_ARMS = (
    "CertGrip2",
    "CG2-NoProbe",
    "CG2-AlwaysProbe",
    "CG2-Marginal",
    "Khamis2021",
    "FixedConservative",
)


class BaseGripController(abc.ABC):
    """Abstract closed-loop grip controller interface."""

    def __init__(
        self,
        name: str,
        prior: VisionPriorOutput,
        peak_decay: float = 0.90,
        f_min: float = 1.0,
        f_max: float = 80.0,
    ):
        self.name = name
        self.prior = prior
        self.peak_decay = float(peak_decay)
        self.f_min = float(f_min)
        self.f_max = float(f_max)

        self.ft_eff = 0.0
        self.mu_hat = float(prior.mu_vis)
        self.sigma_mu = float(prior.sigma_log_mu)
        self.stratum = 0
        self.lam = 1.5
        self.probed = False
        self.probe_trigger_reason = "none"
        self.capped_any = False

    def preload_cap(self) -> float:
        """Maximum normal force allowed during adaptive preload."""
        return float(min(self.f_max, self.prior.f_crush_safe))

    @abc.abstractmethod
    def decide_probe(self, ft_static_noisy: float) -> bool:
        """Decide whether to execute a low-force micro-slip probe after adaptive preload."""

    @abc.abstractmethod
    def on_probe_complete(self, probe_res: dict | None, sigma_real: float) -> None:
        """Update friction estimate and select safety margin after (optional) probe."""

    @abc.abstractmethod
    def step_force(self, ft_noisy: float) -> tuple[float, bool]:
        """Compute target grip normal force [N] and crush-cap flag from 100 Hz noisy tangential force."""

    def on_episode_end(self, slip: bool, crush: bool) -> None:
        """Optional online calibration update after episode outcome is observed."""
        return None

    def _update_ft_eff(self, ft_noisy: float) -> float:
        ft = max(float(ft_noisy), 0.0)
        self.ft_eff = max(ft, self.peak_decay * self.ft_eff)
        return self.ft_eff


class CertGrip2Controller(BaseGripController):
    """Full CertGrip 2.0: visual prior + selective probing + Bayesian fusion + Mondrian DtACI + fragility cap."""

    def __init__(
        self,
        prior: VisionPriorOutput,
        tracker: MondrianDtACI,
        tau_u: float = 0.18,
        tau_f: float = 0.75,
        probe_mode: str = "selective",
        stratify_on: str = "mu_vis",
        name: str = "CertGrip2",
    ):
        super().__init__(name=name, prior=prior)
        if probe_mode not in ("selective", "never", "always"):
            raise ValueError(f"Unknown probe_mode: {probe_mode}")
        if stratify_on not in ("mu_vis", "mu_hat"):
            raise ValueError(f"Unknown stratify_on: {stratify_on}")
        self.tracker = tracker
        self.tau_u = float(tau_u)
        self.tau_f = float(tau_f)
        self.probe_mode = probe_mode
        self.stratify_on = stratify_on

    def decide_probe(self, ft_static_noisy: float) -> bool:
        self._update_ft_eff(ft_static_noisy)
        lam_vis, stratum_vis = self.tracker.get_lambda(self.prior.mu_vis)
        self.lam, self.stratum = lam_vis, stratum_vis
        if self.probe_mode == "never":
            self.probe_trigger_reason = "never"
            return False
        if self.probe_mode == "always":
            self.probe_trigger_reason = "always"
            return True
        do_probe, reason = probe_gate_reason(
            prior=self.prior,
            ft_static=ft_static_noisy,
            lam=lam_vis,
            tau_u=self.tau_u,
            tau_f=self.tau_f,
        )
        self.probe_trigger_reason = reason
        return do_probe

    def on_probe_complete(self, probe_res: dict | None, sigma_real: float) -> None:
        if probe_res is not None and probe_res.get("found", False):
            self.probed = True
            self.mu_hat, self.sigma_mu = fuse_friction_log_normal(
                mu_vis=self.prior.mu_vis,
                sigma_vis=self.prior.sigma_log_mu,
                mu_tac=float(probe_res["mu_hat_tac"]),
                sigma_real=sigma_real,
            )
        else:
            self.probed = probe_res is not None
            self.mu_hat = float(self.prior.mu_vis)
            self.sigma_mu = float(self.prior.sigma_log_mu)
        # Action-independent Mondrian stratification on pre-action visual prior when stratify_on == "mu_vis".
        strat_mu = self.prior.mu_vis if self.stratify_on == "mu_vis" else self.mu_hat
        self.lam, self.stratum = self.tracker.get_lambda(strat_mu)

    def step_force(self, ft_noisy: float) -> tuple[float, bool]:
        ft_eff = self._update_ft_eff(ft_noisy)
        f_cmd, capped = compute_grip_force(
            ft_eff=ft_eff,
            mu_hat=self.mu_hat,
            lam=self.lam,
            f_crush_safe=self.prior.f_crush_safe,
            f_min=self.f_min,
            f_max=self.f_max,
        )
        self.capped_any = self.capped_any or capped
        return f_cmd, capped

    def on_episode_end(self, slip: bool, crush: bool) -> None:
        self.tracker.update(stratum=self.stratum, slip=slip, capped_by_crush=self.capped_any)


class CG2NoProbeController(CertGrip2Controller):
    """Ablation 1: visual prior + Mondrian DtACI without probing."""

    def __init__(self, prior: VisionPriorOutput, tracker: MondrianDtACI, stratify_on: str = "mu_vis"):
        super().__init__(
            prior=prior,
            tracker=tracker,
            probe_mode="never",
            stratify_on=stratify_on,
            name="CG2-NoProbe",
        )


class CG2AlwaysProbeController(CertGrip2Controller):
    """Ablation 2: always probe + fusion + Mondrian DtACI."""

    def __init__(self, prior: VisionPriorOutput, tracker: MondrianDtACI, stratify_on: str = "mu_vis"):
        super().__init__(
            prior=prior,
            tracker=tracker,
            probe_mode="always",
            stratify_on=stratify_on,
            name="CG2-AlwaysProbe",
        )


class CG2MarginalController(CertGrip2Controller):
    """Ablation 3: selective probing + fusion + unstratified marginal DtACI (n_strata=1)."""

    def __init__(
        self,
        prior: VisionPriorOutput,
        tracker: MondrianDtACI,
        tau_u: float = 0.18,
        tau_f: float = 0.75,
        stratify_on: str = "mu_vis",
    ):
        if tracker.k_count != 1:
            raise ValueError("CG2MarginalController requires a MondrianDtACI tracker with n_strata=1")
        super().__init__(
            prior=prior,
            tracker=tracker,
            tau_u=tau_u,
            tau_f=tau_f,
            probe_mode="selective",
            stratify_on=stratify_on,
            name="CG2-Marginal",
        )


class Khamis2021Controller(BaseGripController):
    """Published baseline (khamis2021real): incipient-slip friction estimate + fixed 1.2x safety factor.

    Control law: F_N = max(F_min, 1.2 * F_T / (2 * mu_hat_tac)), no conformal calibration or fragility cap.
    Uses uniform f_min=1.0 N matched with all other arms for fair low-mass impulse comparison.
    """

    def __init__(self, prior: VisionPriorOutput, safety_factor: float = 1.2, f_min: float = 1.0):
        super().__init__(name="Khamis2021", prior=prior, f_min=f_min)
        self.lam = float(safety_factor)

    def preload_cap(self) -> float:
        # Published Khamis baseline does not incorporate a fragility ceiling.
        return self.f_max

    def decide_probe(self, ft_static_noisy: float) -> bool:
        self._update_ft_eff(ft_static_noisy)
        self.probe_trigger_reason = "always"
        return True

    def on_probe_complete(self, probe_res: dict | None, sigma_real: float) -> None:
        self.probed = True
        if probe_res is not None and probe_res.get("found", False):
            self.mu_hat = float(probe_res["mu_hat_tac"])
        else:
            # Conservative fallback when incipient slip is not detected before floor.
            self.mu_hat = 0.30

    def step_force(self, ft_noisy: float) -> tuple[float, bool]:
        ft_eff = self._update_ft_eff(ft_noisy)
        f_cmd, _ = compute_grip_force(
            ft_eff=ft_eff,
            mu_hat=self.mu_hat,
            lam=self.lam,
            f_crush_safe=None,
            f_min=self.f_min,
            f_max=self.f_max,
        )
        return f_cmd, False


class FixedConservativeController(BaseGripController):
    """Engineering baseline: fixed low-friction assumption (mu=0.30, lam=1.5), no probing or adaptation."""

    def __init__(self, prior: VisionPriorOutput, mu_cons: float = 0.30, lam_cons: float = 1.5):
        super().__init__(name="FixedConservative", prior=prior)
        self.mu_hat = float(mu_cons)
        self.lam = float(lam_cons)

    def preload_cap(self) -> float:
        return self.f_max

    def decide_probe(self, ft_static_noisy: float) -> bool:
        self._update_ft_eff(ft_static_noisy)
        self.probe_trigger_reason = "never"
        return False

    def on_probe_complete(self, probe_res: dict | None, sigma_real: float) -> None:
        self.probed = False

    def step_force(self, ft_noisy: float) -> tuple[float, bool]:
        ft_eff = self._update_ft_eff(ft_noisy)
        f_cmd, _ = compute_grip_force(
            ft_eff=ft_eff,
            mu_hat=self.mu_hat,
            lam=self.lam,
            f_crush_safe=None,
            f_min=self.f_min,
            f_max=self.f_max,
        )
        return f_cmd, False


def make_controller(
    arm: str,
    prior: VisionPriorOutput,
    tracker: MondrianDtACI | None = None,
    tau_u: float = 0.18,
    tau_f: float = 0.75,
    stratify_on: str = "mu_vis",
) -> BaseGripController:
    """Factory creating any of the 6 registered comparison arms."""
    if arm == "CertGrip2":
        if tracker is None:
            tracker = MondrianDtACI(DtACIConfig(n_strata=3))
        return CertGrip2Controller(
            prior=prior,
            tracker=tracker,
            tau_u=tau_u,
            tau_f=tau_f,
            stratify_on=stratify_on,
        )
    if arm == "CG2-NoProbe":
        if tracker is None:
            tracker = MondrianDtACI(DtACIConfig(n_strata=3))
        return CG2NoProbeController(prior=prior, tracker=tracker, stratify_on=stratify_on)
    if arm == "CG2-AlwaysProbe":
        if tracker is None:
            tracker = MondrianDtACI(DtACIConfig(n_strata=3))
        return CG2AlwaysProbeController(prior=prior, tracker=tracker, stratify_on=stratify_on)
    if arm == "CG2-Marginal":
        if tracker is None:
            tracker = MondrianDtACI(DtACIConfig(n_strata=1, q_edges=()))
        return CG2MarginalController(
            prior=prior,
            tracker=tracker,
            tau_u=tau_u,
            tau_f=tau_f,
            stratify_on=stratify_on,
        )
    if arm == "Khamis2021":
        return Khamis2021Controller(prior=prior)
    if arm == "FixedConservative":
        return FixedConservativeController(prior=prior)
    raise ValueError(f"Unknown arm: {arm}. Expected one of {ALL_ARMS}")

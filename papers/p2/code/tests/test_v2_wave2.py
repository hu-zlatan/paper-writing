"""CPU-only offline tests for CertGrip 2.0 Wave 2/3 modules, real-data parsers, and Colab notebooks.

All tests run without PyTorch, torchvision, h5py, huggingface_hub, or network access.
"""
from __future__ import annotations

import argparse
import json
import math
import pathlib
import pickle
import subprocess
import sys

import numpy as np

from certgrip.v2.conformal_v2 import DtACIConfig, MondrianDtACI, fit_probe_tau_u, probe_gate_reason
from certgrip.v2.controllers import make_controller
from certgrip.v2.objects import VisionPriorOutput
from certgrip.v2.real_data import (
    _extract_force_arrays_from_record,
    calibrate_sigma_real_sparsh,
    eval_zenha_online_replay_free,
    load_pickle_numpy2_compat,
)
from certgrip.v2.vision_prior import (
    DEPTH_FEAT_DIM,
    LOGVAR_MAX,
    TOTAL_FEAT_DIM,
    HeteroscedasticPriorEnsemble,
    MemberWeights,
    extract_depth_geom_features,
)
from run_v2_experiments import _resolve_sigma_real, _run_stream_job, _summarize_rows

CODE_DIR = pathlib.Path(__file__).resolve().parents[1]
REPO_ROOT = pathlib.Path(__file__).resolve().parents[4]
COLAB_DIR = CODE_DIR.parent / "colab"


def _make_random_member(seed: int, in_dim: int = TOTAL_FEAT_DIM) -> MemberWeights:
    rng = np.random.default_rng(seed)
    return MemberWeights(
        ln_w=np.ones(in_dim, dtype=np.float32),
        ln_b=np.zeros(in_dim, dtype=np.float32),
        w1=(rng.standard_normal((128, in_dim)) * 0.05).astype(np.float32),
        b1=np.zeros(128, dtype=np.float32),
        w2=(rng.standard_normal((64, 128)) * 0.05).astype(np.float32),
        b2=np.zeros(64, dtype=np.float32),
        w3=(rng.standard_normal((4, 64)) * 0.05).astype(np.float32),
        b3=np.array([-0.8, -2.5, 2.4, -2.5], dtype=np.float32),
    )


def test_depth_geom_features_shape_bounds_and_empty_mask() -> None:
    empty = np.ones((128, 128), dtype=np.float32) * 0.99
    f_empty = extract_depth_geom_features(empty)
    assert f_empty.shape == (DEPTH_FEAT_DIM,)
    assert np.all(f_empty == 0.0)

    depth = np.ones((128, 128), dtype=np.float32) * 0.99
    depth[30:90, 40:88] = 0.45 + 0.05 * np.linspace(0.0, 1.0, 60, dtype=np.float32)[:, None]
    f = extract_depth_geom_features(depth)
    assert f.shape == (DEPTH_FEAT_DIM,)
    assert np.all(np.isfinite(f))
    assert 0.15 < f[0] < 0.25  # fg_ratio = (60*48)/(128*128) = 0.1758
    assert 0.44 < f[1] < 0.51  # mean depth
    assert f[6] > 0.0          # iqr > 0


def test_vision_prior_numpy_inference_save_load_and_calibration(tmp_path: pathlib.Path) -> None:
    rng = np.random.default_rng(7)
    members = [_make_random_member(s) for s in range(5)]
    ens = HeteroscedasticPriorEnsemble(members=members, seeds=(0, 1, 2, 3, 4), val_nlls=[0.5] * 5)

    x_val = rng.standard_normal((40, TOTAL_FEAT_DIM)).astype(np.float32)
    mu_val = rng.uniform(0.25, 0.85, size=40).astype(np.float32)
    fc_val = rng.uniform(5.0, 40.0, size=40).astype(np.float32)
    cal = ens.calibrate_on_val(x_val, mu_val, fc_val)
    assert 0.5 <= cal["mu_scale"] <= 3.0
    assert 1.28 <= cal["z_crush"] <= 2.50

    p0 = ens.predict_prior(x_val[0])
    assert 0.10 <= p0.mu_vis <= 1.50
    assert 0.05 <= p0.sigma_log_mu <= 1.00
    assert 2.5 <= p0.f_crush_safe <= p0.f_crush_hat <= 65.0

    save_p = tmp_path / "ens.npz"
    ens.save(save_p)
    loaded = HeteroscedasticPriorEnsemble.load(save_p)
    p1 = loaded.predict_prior(x_val[0])
    assert abs(p0.mu_vis - p1.mu_vis) < 1e-6
    assert abs(p0.sigma_log_mu - p1.sigma_log_mu) < 1e-6
    assert abs(p0.f_crush_safe - p1.f_crush_safe) < 1e-6

    ps = loaded.predict_single_seed(2, x_val[0])
    assert 0.10 <= ps.mu_vis <= 1.50
    assert len(loaded.seed_mu_scales) == 5 and len(loaded.seed_z_crushes) == 5
    assert all(0.5 <= v <= 3.0 for v in loaded.seed_mu_scales)
    assert all(1.28 <= v <= 2.50 for v in loaded.seed_z_crushes)


def test_vision_prior_logvar_cap_and_val_diagnostics() -> None:
    assert LOGVAR_MAX == 0.0
    rng = np.random.default_rng(19)
    members = [_make_random_member(s) for s in range(3)]
    ens = HeteroscedasticPriorEnsemble(members=members, seeds=(0, 1, 2), val_nlls=[0.4] * 3)
    x_val = rng.standard_normal((30, TOTAL_FEAT_DIM)).astype(np.float32)
    mu_val = rng.uniform(0.30, 0.70, size=30).astype(np.float32)
    fc_val = rng.uniform(10.0, 35.0, size=30).astype(np.float32)
    ens.calibrate_on_val(x_val, mu_val, fc_val)
    diag = ens.val_diagnostics(x_val, mu_val, fc_val)
    for k in (
        "mu_vis_mae",
        "f_crush_hat_median",
        "f_crush_safe_median",
        "sigma_mu_median",
        "sigma_c_median",
        "crush_safe_coverage_val",
    ):
        assert k in diag and np.isfinite(diag[k])
    assert diag["f_crush_safe_median"] > 2.5
    assert 0.0 <= diag["crush_safe_coverage_val"] <= 1.0


def test_resolve_sigma_real_prefers_coef_friction(tmp_path: pathlib.Path) -> None:
    summary = tmp_path / "eval_real_data_summary.json"
    summary.write_text(
        json.dumps({"sparsh": {"sigma_real": 0.3565, "sigma_real_vs_coef_friction": 0.2212}}),
        encoding="utf-8",
    )
    ns = argparse.Namespace(sigma_real=None, out_dir=str(tmp_path))
    assert abs(_resolve_sigma_real(ns) - 0.2212) < 1e-6

    summary.write_text(json.dumps({"sparsh": {"sigma_real": 0.3565}}), encoding="utf-8")
    assert abs(_resolve_sigma_real(ns) - 0.3565) < 1e-6


def test_numpy2_compat_unpickler_remaps_numpy_core(tmp_path: pathlib.Path) -> None:
    arr = np.array([1.25, 2.5, 3.75], dtype=np.float64)
    raw = pickle.dumps({"arr": arr}, protocol=0)
    # Simulate legacy NumPy 1.x ASCII pickle referencing `numpy.core.numeric`
    legacy = raw.replace(b"numpy._core", b"numpy.core")
    p = tmp_path / "legacy_np1.pkl"
    p.write_bytes(legacy)

    loaded = load_pickle_numpy2_compat(p)
    assert np.allclose(loaded["arr"], arr)


def test_sparsh_sigma_real_calibration_on_synthetic_fixture(tmp_path: pathlib.Path) -> None:
    rng = np.random.default_rng(123)
    true_sigma = 0.22
    trajs = []
    for _ in range(60):
        fn = np.full(20, 2.0, dtype=np.float64)
        mu_ref = float(rng.uniform(0.30, 0.70))
        mu_onset = mu_ref * float(np.exp(rng.normal(0.0, true_sigma)))
        ft = np.full(20, 0.4 * mu_ref * 2.0, dtype=np.float64)
        slip = np.zeros(20, dtype=np.int64)
        slip[10:] = 1
        ft[10] = mu_onset * 2.0
        ft[11:] = mu_ref * 2.0 * np.exp(rng.normal(0.0, 0.02, size=9))
        trajs.append({"fn": fn, "ft": ft, "slip": slip})

    pkl_path = tmp_path / "dataset_slip_forces.pkl"
    with open(pkl_path, "wb") as fh:
        pickle.dump(trajs, fh)

    res = calibrate_sigma_real_sparsh([pkl_path], n_boot=400, seed=42)
    assert res["n_trajectories"] == 60
    assert 0.14 <= res["sigma_real"] <= 0.30
    assert res["ci95_low"] < res["sigma_real"] < res["ci95_high"]


def test_sparsh_nested_trajectories_dict_and_coef_friction(tmp_path: pathlib.Path) -> None:
    """Matches exact Meta Sparsh key order where `forces_slip` (T_s, 3) precedes `slip_label` (T,)."""
    rng = np.random.default_rng(321)
    true_sigma = 0.20
    nested: dict[int, dict[str, object]] = {}
    for tid in range(1, 51):
        mu_gt = float(rng.uniform(0.30, 0.65))
        mu_onset = mu_gt * float(np.exp(rng.normal(0.0, true_sigma)))
        forces = np.zeros((30, 3), dtype=np.float64)
        forces[:, 2] = 2.5
        forces[:15, 0] = 0.3 * mu_gt * 2.5
        forces[15, 0] = mu_onset * 2.5
        forces[16:, 0] = mu_gt * 2.5 * np.exp(rng.normal(0.0, 0.02, size=14))
        slip_label = np.zeros(30, dtype=np.float64)
        slip_label[15:] = 1.0
        nested[tid] = {
            "indexes": list(range(30)),
            "forces": forces,
            "forces_slip": np.ones((15, 3), dtype=np.float64) * 9.0,  # decoy before slip_label
            "delta_mag_shear": np.abs(forces[:, 0]),
            "delta_mag_normal": np.abs(forces[:, 2]),
            "slip_label": slip_label,
            "coef_friction": mu_gt,
        }
    payload = {"trajectories": nested, "in_contact": np.zeros(100, dtype=np.float64)}
    pkl_path = tmp_path / "dataset_slip_forces.pkl"
    with open(pkl_path, "wb") as fh:
        pickle.dump(payload, fh)

    res = calibrate_sigma_real_sparsh([pkl_path], n_boot=300, seed=7)
    assert res["n_trajectories"] == 50
    assert 0.12 <= res["sigma_real"] <= 0.30
    assert "sigma_real_vs_coef_friction" in res
    assert 0.12 <= res["sigma_real_vs_coef_friction"] <= 0.30


def test_zenha_online_replay_free_eval_and_convergence() -> None:
    rng = np.random.default_rng(99)
    trajs = []
    for _ in range(180):
        mu_true = float(rng.uniform(0.20, 0.80))
        mu_noisy = mu_true * float(np.exp(rng.normal(0.0, 0.18)))
        fn = np.full(20, 5.0, dtype=np.float64)
        ft = np.linspace(0.5, 4.5, 20, dtype=np.float64)
        ft[:4] = mu_noisy * fn[:4]
        slip = (ft / fn > mu_true).astype(np.int64)
        if not np.any(slip):
            slip[-1] = 1
            ft[-1] = mu_true * fn[-1] * 1.05
        trajs.append({"fn": fn, "ft": ft, "slip": slip})

    res = eval_zenha_online_replay_free(trajs, alpha=0.10, n_strata=3)
    assert res["n_eval"] > 100
    for arm in ("MondrianDtACI", "MarginalDtACI", "Khamis2021"):
        assert arm in res["arms"]
        assert 0.0 <= res["arms"][arm]["slip_rate_all"] <= 1.0
    assert res["arms"]["MondrianDtACI"]["slip_rate_all"] <= 0.22


def test_zenha_uskin_3d_tensor_extraction_and_scale_invariance() -> None:
    """Matches real Zenha IROS 2021 uSkin (18, 3, T) layout with static resting baseline and arbitrary scale."""
    rng = np.random.default_rng(77)
    trajs_1x = []
    trajs_500x = []
    for _ in range(60):
        t_len = 80
        mu_true = float(rng.uniform(0.25, 0.75))
        mu_noisy = mu_true * float(np.exp(rng.normal(0.0, 0.15)))
        offset = rng.uniform(500.0, 1500.0, size=(18, 3, 1))
        delta = np.zeros((18, 3, t_len), dtype=np.float64)
        delta[:, 2, 20:] = 10.0 / 18.0
        shear_ramp = np.linspace(1.0, 9.0, 60, dtype=np.float64)
        shear_ramp[:12] = mu_noisy * 10.0
        delta[:, 0, 20:] = shear_ramp[None, :] / 18.0
        slip = np.zeros(t_len, dtype=np.int64)
        slip[20:] = (shear_ramp / 10.0 > mu_true).astype(np.int64)
        if not np.any(slip):
            slip[-1] = 1
            delta[:, 0, -1] = (mu_true * 10.5) / 18.0

        rec_1x = _extract_force_arrays_from_record({
            "tactile_changes_label": np.zeros(t_len, dtype=np.int64),
            "tactile_data_raw": offset + delta,
            "tactile_slips_label": slip,
        })
        rec_500x = _extract_force_arrays_from_record({
            "tactile_changes_label": np.zeros(t_len, dtype=np.int64),
            "tactile_data_raw": 500.0 * (offset + delta),
            "tactile_slips_label": slip,
        })
        assert rec_1x is not None and rec_500x is not None
        assert "axis_rms_xyz" in rec_1x
        assert rec_1x["fn"][0] < 1e-6
        trajs_1x.append(rec_1x)
        trajs_500x.append(rec_500x)

    r1 = eval_zenha_online_replay_free(trajs_1x, alpha=0.10, n_strata=3)
    r500 = eval_zenha_online_replay_free(trajs_500x, alpha=0.10, n_strata=3)
    assert r1["n_eval"] == r500["n_eval"] > 30
    for arm in ("MondrianDtACI", "MarginalDtACI", "Khamis2021"):
        assert r1["arms"][arm]["slip_rate_all"] == r500["arms"][arm]["slip_rate_all"]
        assert abs(r1["arms"][arm]["mean_force_to_req_ratio"] - r500["arms"][arm]["mean_force_to_req_ratio"]) < 1e-4


def test_colab_notebooks_json_egl_and_auto_unassign_compliance() -> None:
    for nb_name in ("01_pilot_l4_5min.ipynb", "02_full_certgrip2_l4.ipynb", "03_wave3_1_certgrip2_l4.ipynb"):
        nb_path = COLAB_DIR / nb_name
        assert nb_path.exists(), f"Missing Colab notebook: {nb_path}"
        nb = json.loads(nb_path.read_text(encoding="utf-8"))
        assert nb.get("nbformat") == 4
        code_cells = [c for c in nb.get("cells", []) if c.get("cell_type") == "code"]
        assert len(code_cells) >= 3
        first_src = "".join(code_cells[0].get("source", []))
        assert "%env MUJOCO_GL=egl" in first_src
        all_src = "\n".join("".join(c.get("source", [])) for c in code_cells)
        assert "runtime.unassign()" in all_src
        assert "finally:" in all_src
        assert "AI_Bridge/Auto_Paper" in all_src
        assert "git-lfs" in all_src
        assert "lfs" in all_src
        assert "subprocess.Popen" in all_src


def test_wave2_numpy2_compat_checker_zero_errors() -> None:
    checker = REPO_ROOT / "pipeline" / "scripts" / "check_numpy2_compat.py"
    if not checker.exists():
        return
    proc = subprocess.run(
        [
            sys.executable,
            str(checker),
            str(CODE_DIR / "certgrip" / "v2"),
            str(CODE_DIR / "run_v2_experiments.py"),
            str(CODE_DIR / "tests" / "test_v2_wave2.py"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"NumPy 2.x compat failed:\n{proc.stdout}\n{proc.stderr}"


def test_make_tracker_handles_non_visual_arms_with_empty_q_edges() -> None:
    import run_v2_experiments as rve

    for arm in ("Khamis2021", "FixedConservative", "CG2-Marginal"):
        tr = rve._make_tracker(arm, ())
        assert tr.k_count == 1
    tr_strat = rve._make_tracker("CertGrip2", (0.35, 0.55))
    assert tr_strat.k_count == 3
    tr_fallback = rve._make_tracker("CertGrip2", ())
    assert tr_fallback.k_count == 3


def test_fit_probe_tau_u_causal_quantiles_and_bounds() -> None:
    sigmas = np.linspace(0.10, 0.50, 201)
    assert math.isinf(fit_probe_tau_u(sigmas, target_probe_rate=0.0))
    assert fit_probe_tau_u(sigmas, target_probe_rate=1.0) == 0.0
    assert fit_probe_tau_u([], target_probe_rate=0.50) == 0.0

    t25 = fit_probe_tau_u(sigmas, target_probe_rate=0.25)
    t50 = fit_probe_tau_u(sigmas, target_probe_rate=0.50)
    t75 = fit_probe_tau_u(sigmas, target_probe_rate=0.75)
    assert t75 < t50 < t25
    assert abs(t50 - 0.30) < 1e-6
    assert abs(float(np.mean(sigmas > t25)) - 0.25) <= 0.02


def test_controller_stratify_on_mu_vis_invariance_and_probe_reason() -> None:
    tracker = MondrianDtACI(DtACIConfig(n_strata=3, q_edges=(0.40, 0.65)))
    prior = VisionPriorOutput(mu_vis=0.75, sigma_log_mu=0.32, f_crush_hat=30.0, f_crush_safe=22.0)

    do_p, reason = probe_gate_reason(prior=prior, ft_static=3.0, lam=1.5, tau_u=0.25, tau_f=0.75)
    assert do_p is True and reason == "tau_u"

    ctl_vis = make_controller("CertGrip2", prior=prior, tracker=tracker, tau_u=0.25, stratify_on="mu_vis")
    assert ctl_vis.decide_probe(ft_static_noisy=3.0) is True
    assert ctl_vis.probe_trigger_reason == "tau_u"
    assert ctl_vis.stratum == 2
    # Contaminated tactile probe drops fused mu_hat well below q_edges[0]=0.40.
    ctl_vis.on_probe_complete({"found": True, "mu_hat_tac": 0.22}, sigma_real=0.20)
    assert ctl_vis.mu_hat < 0.30
    assert ctl_vis.stratum == 2  # Action-independent stratification stays on mu_vis stratum!

    ctl_hat = make_controller("CertGrip2", prior=prior, tracker=tracker, tau_u=0.25, stratify_on="mu_hat")
    ctl_hat.decide_probe(ft_static_noisy=3.0)
    ctl_hat.on_probe_complete({"found": True, "mu_hat_tac": 0.22}, sigma_real=0.20)
    assert ctl_hat.stratum == 0  # Legacy post-probe stratification shifts into S0.


def test_summarize_rows_uncapped_aci_active_and_phys_strata() -> None:
    base = {
        "physically_feasible": True,
        "crush": False,
        "probed": False,
        "mean_force_n": 6.0,
        "total_impulse_ns": 60.0,
        "probe_impulse_ns": 0.0,
        "wall_sec": 0.05,
        "probe_trigger_reason": "none",
    }
    rows = [
        # Uncapped no-slip (S0)
        {**base, "stratum": 0, "mu_true": 0.25, "slip": False, "capped_by_crush": False, "reason": "ok"},
        # Uncapped slip (S0)
        {**base, "stratum": 0, "mu_true": 0.28, "slip": True, "capped_by_crush": False, "reason": "translation"},
        # Capped no-slip (counts in aci_active, excluded from uncapped)
        {**base, "stratum": 1, "mu_true": 0.50, "slip": False, "capped_by_crush": True, "reason": "ok"},
        # Capped slip (anti-windup skipped: excluded from both uncapped and aci_active)
        {**base, "stratum": 2, "mu_true": 0.80, "slip": True, "capped_by_crush": True, "reason": "translation"},
    ]
    s = _summarize_rows(rows, n_strata=3, phys_q_edges=(0.35, 0.65))
    assert s["n"] == 4
    assert s["n_uncapped"] == 2
    assert s["n_aci_active"] == 3
    assert abs(s["slip_rate_all"] - 0.5) < 1e-6
    assert abs(s["slip_rate_uncapped"] - 0.5) < 1e-6
    assert abs(s["slip_rate_aci_active"] - round(1.0 / 3.0, 4)) < 1e-6
    assert s["phys_q_edges"] == [0.35, 0.65]
    assert set(s["phys_per_stratum"].keys()) == {"S0", "S1", "S2"}
    assert abs(s["phys_worst_stratum_slip_rate"] - 1.0) < 1e-6
    assert abs(s["phys_worst_stratum_slip_rate_uncapped"] - 0.5) < 1e-6


def test_wave3_1_stream_job_config_sig_and_marginal_tau_u_parity(tmp_path: pathlib.Path) -> None:
    import types

    class _FakeSimV2:
        def __init__(self, inst):
            self.inst = inst

        def run_episode(self, controller, t_hold: float = 2.0, sigma_real: float = 0.22) -> dict:
            do_probe = controller.decide_probe(ft_static_noisy=2.5)
            probe_res = {"found": True, "mu_hat_tac": float(self.inst.mu)} if do_probe else None
            controller.on_probe_complete(probe_res, sigma_real=sigma_real)
            f_cmd, capped = controller.step_force(ft_noisy=3.0)
            slip = bool(f_cmd < 1.5)
            controller.on_episode_end(slip=slip, crush=False)
            return {
                "arm": controller.name,
                "pool": self.inst.pool,
                "obj_id": self.inst.obj_id,
                "material": self.inst.material,
                "contaminated": self.inst.contaminated,
                "slip": slip,
                "crush": False,
                "reason": "translation" if slip else "ok",
                "probed": bool(controller.probed),
                "probe_trigger_reason": str(getattr(controller, "probe_trigger_reason", "none")),
                "mu_true": float(self.inst.mu),
                "f_crush_true": float(self.inst.f_crush),
                "mu_vis": float(controller.prior.mu_vis),
                "sigma_log_mu": float(controller.prior.sigma_log_mu),
                "mu_hat_used": float(controller.mu_hat),
                "stratum": int(controller.stratum),
                "lambda_used": float(controller.lam),
                "mean_force_n": float(f_cmd),
                "max_force_n": float(f_cmd),
                "total_impulse_ns": float(f_cmd * t_hold),
                "probe_impulse_ns": 1.0 if do_probe else 0.0,
                "capped_by_crush": bool(capped),
                "infeasible_flag": bool(capped),
                "physically_feasible": True,
                "wall_sec": 0.001,
            }

    fake_mod = types.ModuleType("certgrip.v2.sim_v2")
    fake_mod.SimV2 = _FakeSimV2
    prev_mod = sys.modules.get("certgrip.v2.sim_v2")
    sys.modules["certgrip.v2.sim_v2"] = fake_mod
    try:
        common = {
            "pool": "pilot_v2",
            "shift": None,
            "seed_idx": 0,
            "t_hold": 2.0,
            "n_events": 1,
            "sigma_real": 0.22,
            "cal_pool": "pilot_v2",
            "cal_ids": list(range(28, 40)),
            "phys_cal_ids": list(range(28, 40)),
            "warmup_ids": [],
            "eval_ids": list(range(6)),
            "prior_mode": "synthetic",
            "stratify_on": "mu_vis",
            "target_probe_rate": 0.50,
            "tau_u": None,
            "model_path": "",
            "feature_caches": {},
            "resume": True,
        }
        res_cg2 = _run_stream_job({**common, "job_key": "t|cg2", "arm": "CertGrip2", "out_jsonl": str(tmp_path / "cg2.jsonl")})
        res_mrg = _run_stream_job({**common, "job_key": "t|mrg", "arm": "CG2-Marginal", "out_jsonl": str(tmp_path / "mrg.jsonl")})
        res_khm = _run_stream_job({
            **common,
            "job_key": "t|khm",
            "arm": "Khamis2021",
            "cal_ids": [],
            "out_jsonl": str(tmp_path / "khm.jsonl"),
        })

        # Strict parity: CertGrip2 and CG2-Marginal get identical causally calibrated tau_u.
        assert res_cg2["tau_u"] is not None
        assert res_cg2["tau_u"] == res_mrg["tau_u"]
        assert "tracker_audit" in res_cg2 and "tracker_audit" in res_mrg
        assert "phys_worst_stratum_slip_rate" in res_khm["summary"]
        assert res_cg2["phys_q_edges"] == res_khm["phys_q_edges"]

        # Cache hit on identical config_sig; cache invalidation on changed target_probe_rate.
        res_cached = _run_stream_job({**common, "job_key": "t|cg2", "arm": "CertGrip2", "out_jsonl": str(tmp_path / "cg2.jsonl")})
        assert res_cached["skipped_cached"] is True

        res_recompute = _run_stream_job({
            **common,
            "job_key": "t|cg2",
            "arm": "CertGrip2",
            "target_probe_rate": 0.25,
            "out_jsonl": str(tmp_path / "cg2.jsonl"),
        })
        assert res_recompute["skipped_cached"] is False
        assert res_recompute["tau_u"] != res_cg2["tau_u"]
        assert res_cached["phys_q_edges"] == res_cg2["phys_q_edges"]

        # target_probe_rate=0.0 (tau_u=inf) must serialize strictly without NaN/Infinity tokens.
        res_zero = _run_stream_job({
            **common,
            "job_key": "t|cg2|r00",
            "arm": "CertGrip2",
            "target_probe_rate": 0.0,
            "out_jsonl": str(tmp_path / "cg2_r00.jsonl"),
        })
        assert res_zero["tau_u"] is None
        json.dumps(res_zero, allow_nan=False)
        res_zero_cached = _run_stream_job({
            **common,
            "job_key": "t|cg2|r00",
            "arm": "CertGrip2",
            "target_probe_rate": 0.0,
            "out_jsonl": str(tmp_path / "cg2_r00.jsonl"),
        })
        assert res_zero_cached["skipped_cached"] is True
        json.dumps(res_zero_cached, allow_nan=False)
    finally:
        if prev_mod is None:
            sys.modules.pop("certgrip.v2.sim_v2", None)
        else:
            sys.modules["certgrip.v2.sim_v2"] = prev_mod

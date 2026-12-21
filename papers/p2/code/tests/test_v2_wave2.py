"""CPU-only offline tests for CertGrip 2.0 Wave 2 modules, real-data parsers, and Colab notebooks.

All tests run without PyTorch, torchvision, h5py, huggingface_hub, or network access.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import pickle
import subprocess
import sys

import numpy as np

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
from run_v2_experiments import _resolve_sigma_real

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
        # Static resting magnetic offset per pin/axis
        offset = rng.uniform(500.0, 1500.0, size=(18, 3, 1))
        delta = np.zeros((18, 3, t_len), dtype=np.float64)
        # First 20 frames resting (delta=0), frames 20..79 loaded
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
        assert rec_1x["fn"][0] < 1e-6  # resting baseline removed
        trajs_1x.append(rec_1x)
        trajs_500x.append(rec_500x)

    r1 = eval_zenha_online_replay_free(trajs_1x, alpha=0.10, n_strata=3)
    r500 = eval_zenha_online_replay_free(trajs_500x, alpha=0.10, n_strata=3)
    assert r1["n_eval"] == r500["n_eval"] > 30
    for arm in ("MondrianDtACI", "MarginalDtACI", "Khamis2021"):
        assert r1["arms"][arm]["slip_rate_all"] == r500["arms"][arm]["slip_rate_all"]
        assert abs(r1["arms"][arm]["mean_force_to_req_ratio"] - r500["arms"][arm]["mean_force_to_req_ratio"]) < 1e-4


def test_colab_notebooks_json_egl_and_auto_unassign_compliance() -> None:
    for nb_name in ("01_pilot_l4_5min.ipynb", "02_full_certgrip2_l4.ipynb"):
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

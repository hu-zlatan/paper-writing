"""Offline CPU unit tests for CertGrip 2.0 Wave 3.2 (pluggable DINOv2 backbone, causal hierarchical DtACI shrinkage, and 40-job ablation runner).

Requires zero PyTorch / GPU / network access.
"""
from __future__ import annotations

import json
import math
import pathlib
import sys

import numpy as np
import pytest

CODE_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

import run_v2_experiments as runner
from certgrip.v2.conformal_v2 import DtACIConfig, MondrianDtACI
from certgrip.v2.vision_prior import (
    BACKBONE_RGB_DIMS,
    DEPTH_FEAT_DIM,
    SUPPORTED_BACKBONES,
    HeteroscedasticPriorEnsemble,
    MemberWeights,
    expected_feat_dim,
    extract_rgb_features,
)


def _make_dummy_member(in_dim: int, seed: int) -> MemberWeights:
    rng = np.random.default_rng(seed)
    return MemberWeights(
        ln_w=np.ones(in_dim, dtype=np.float32),
        ln_b=np.zeros(in_dim, dtype=np.float32),
        w1=rng.normal(0.0, 0.05, size=(128, in_dim)).astype(np.float32),
        b1=np.zeros(128, dtype=np.float32),
        w2=rng.normal(0.0, 0.05, size=(64, 128)).astype(np.float32),
        b2=np.zeros(64, dtype=np.float32),
        w3=rng.normal(0.0, 0.05, size=(4, 64)).astype(np.float32),
        b3=np.array([-0.7, -2.5, 2.5, -2.5], dtype=np.float32),
    )


def test_w32_backbone_registry_and_zero_torch_import() -> None:
    assert "resnet18" in SUPPORTED_BACKBONES
    assert "dinov2_vits14" in SUPPORTED_BACKBONES
    assert BACKBONE_RGB_DIMS["resnet18"] == 512
    assert BACKBONE_RGB_DIMS["dinov2_vits14"] == 384
    assert expected_feat_dim("resnet18") == 512 + DEPTH_FEAT_DIM == 524
    assert expected_feat_dim("dinov2_vits14") == 384 + DEPTH_FEAT_DIM == 396

    with pytest.raises(ValueError, match="Unsupported backbone"):
        expected_feat_dim("clip_vit_l14")
    with pytest.raises(ValueError, match="Unsupported backbone"):
        extract_rgb_features(np.zeros((1, 16, 16, 3), dtype=np.uint8), backbone="unknown_net")


def test_w32_dinov2_396d_ensemble_roundtrip_and_legacy_load(tmp_path: pathlib.Path) -> None:
    feat_dim = expected_feat_dim("dinov2_vits14")
    members = [_make_dummy_member(feat_dim, seed=10 + i) for i in range(3)]
    ens = HeteroscedasticPriorEnsemble(members=members, seeds=(0, 1, 2), backbone="dinov2_vits14")
    assert ens.feat_dim == 396
    assert ens.backbone == "dinov2_vits14"

    rng = np.random.default_rng(7)
    x_val = rng.normal(0.0, 1.0, size=(24, feat_dim)).astype(np.float32)
    mu_val = rng.uniform(0.20, 0.90, size=24).astype(np.float32)
    fc_val = rng.uniform(6.0, 30.0, size=24).astype(np.float32)

    cal = ens.calibrate_on_val(x_val, mu_val, fc_val)
    assert 0.5 <= cal["mu_scale"] <= 3.0
    assert 1.28 <= cal["z_crush"] <= 2.50

    diag = ens.val_diagnostics(x_val, mu_val, fc_val)
    assert diag["mu_vis_mae"] >= 0.0
    assert 0.0 <= diag["crush_safe_coverage_val"] <= 1.0

    p_ens = ens.predict_prior(x_val[0])
    p_s0 = ens.predict_single_seed(0, x_val[0])
    assert 0.10 <= p_ens.mu_vis <= 1.50
    assert 0.05 <= p_ens.sigma_log_mu <= 1.00
    assert 2.5 <= p_s0.f_crush_safe <= p_s0.f_crush_hat <= 65.0

    save_path = tmp_path / "vision_prior_5seed_dinov2_vits14.npz"
    ens.save(save_path)
    loaded = HeteroscedasticPriorEnsemble.load(save_path)
    assert loaded.backbone == "dinov2_vits14"
    assert loaded.feat_dim == 396
    p_loaded = loaded.predict_prior(x_val[0])
    assert math.isclose(p_loaded.mu_vis, p_ens.mu_vis, rel_tol=1e-6, abs_tol=1e-6)
    assert math.isclose(p_loaded.sigma_log_mu, p_ens.sigma_log_mu, rel_tol=1e-6, abs_tol=1e-6)

    # Legacy .npz without "backbone" key must default cleanly to "resnet18"
    raw = dict(np.load(save_path, allow_pickle=False))
    raw.pop("backbone", None)
    legacy_path = tmp_path / "legacy_prior.npz"
    np.savez_compressed(legacy_path, **raw)
    loaded_legacy = HeteroscedasticPriorEnsemble.load(legacy_path)
    assert loaded_legacy.backbone == "resnet18"
    assert loaded_legacy.feat_dim == 396


def test_w32_hierarchical_shrinkage_causality_parity_and_anti_windup() -> None:
    # 1) Invalid hierarchical_c rejected
    with pytest.raises(ValueError, match="hierarchical_c"):
        MondrianDtACI(DtACIConfig(hierarchical_c=-1.0))

    # 2) hierarchical_c=0.0 matches zero-shrinkage exact behavior
    t_base = MondrianDtACI(DtACIConfig(n_strata=3, q_edges=(0.40, 0.70), hierarchical_c=0.0))
    t_zero = MondrianDtACI(DtACIConfig(n_strata=3, q_edges=(0.40, 0.70), hierarchical_c=0.0))
    seq = [(0.30, True, False), (0.55, False, False), (0.85, False, False), (0.30, True, True), (0.30, False, False)]
    for mu, slip, capped in seq:
        l1, k1 = t_base.get_lambda(mu)
        l2, k2 = t_zero.get_lambda(mu)
        assert k1 == k2 and l1 == l2
        t_base.update(k1, slip=slip, capped_by_crush=capped)
        t_zero.update(k2, slip=slip, capped_by_crush=capped)

    # 3) Causal shrinkage: warm up stratum 0 with slips so global_lambda rises above lam_init;
    #    unseen stratum 2 (n_uncapped=0) must have beta_2 = 1.0 and inherit global_lambda!
    t_hier = MondrianDtACI(DtACIConfig(n_strata=3, q_edges=(0.40, 0.70), hierarchical_c=10.0))
    for _ in range(15):
        _, k0 = t_hier.get_lambda(0.25)
        t_hier.update(k0, slip=True, capped_by_crush=False)

    audit = t_hier.audit_summary()
    lam_g = audit["global_lambda"]
    assert lam_g > t_hier.cfg.lam_init
    lam_s2, k2 = t_hier.get_lambda(0.85)
    assert k2 == 2
    assert math.isclose(audit["strata"]["2"]["shrinkage_beta"], 1.0, rel_tol=1e-9)
    assert math.isclose(lam_s2, lam_g, rel_tol=1e-6, abs_tol=1e-6)

    # 4) Anti-windup must skip BOTH stratum and global expert updates when (capped=True, slip=True)
    g_lam_before = t_hier.global_expert_lam.copy()
    s2_lam_before = t_hier.expert_lam[2].copy()
    res_aw = t_hier.update(2, slip=True, capped_by_crush=True)
    assert res_aw["anti_windup_skipped"] is True
    assert np.array_equal(t_hier.global_expert_lam, g_lam_before)
    assert np.array_equal(t_hier.expert_lam[2], s2_lam_before)

    # 5) As stratum 2 accumulates many non-slip observations (n_2 >> c), beta_2 decays toward 0
    #    and stratum 2 relaxes well below global_lambda.
    for _ in range(80):
        t_hier.update(2, slip=False, capped_by_crush=False)
    audit_after = t_hier.audit_summary()
    assert audit_after["strata"]["2"]["shrinkage_beta"] == pytest.approx(10.0 / 90.0, rel=1e-6)
    assert audit_after["strata"]["2"]["current_lambda"] < audit_after["global_lambda"]


def test_w32_runner_cli_cache_names_and_mini_stream(tmp_path: pathlib.Path) -> None:
    assert runner._feature_cache_filename("id_v2", None, "resnet18") == "features_id_v2.npz"
    assert runner._feature_cache_filename("shift_v2", "S2_high_contam", "resnet18") == "features_shift_v2_S2_high_contam.npz"
    assert runner._feature_cache_filename("id_v2", None, "dinov2_vits14") == "features_id_v2_dinov2_vits14.npz"
    assert (
        runner._feature_cache_filename("shift_v2", "S2_high_contam", "dinov2_vits14")
        == "features_shift_v2_S2_high_contam_dinov2_vits14.npz"
    )
    assert runner._model_filename(False, "resnet18") == "vision_prior_5seed.npz"
    assert runner._model_filename(False, "dinov2_vits14") == "vision_prior_5seed_dinov2_vits14.npz"
    assert len(runner.W32_ABLATION_CONFIGS) == 4

    parsed = runner.build_parser().parse_args(
        ["--stage", "run_w32_ablation", "--backbone", "dinov2_vits14", "--hierarchical-c", "10.0"]
    )
    assert parsed.stage == "run_w32_ablation"
    assert parsed.backbone == "dinov2_vits14"
    assert parsed.hierarchical_c == 10.0

    # Mini end-to-end stream dry-run with synthetic prior verifying hierarchical_c config_sig & strict JSON
    base_job = {
        "job_key": "mini|CertGrip2|h0",
        "pool": "pilot_v2",
        "shift": None,
        "arm": "CertGrip2",
        "seed_idx": 0,
        "t_hold": 1.0,
        "n_events": 1,
        "sigma_real": 0.35647,
        "cal_pool": "pilot_v2",
        "cal_ids": [0, 1, 2, 3, 4, 5],
        "phys_cal_ids": [0, 1, 2, 3, 4, 5],
        "warmup_ids": [0, 1, 2],
        "eval_ids": [6, 7, 8],
        "prior_mode": "synthetic",
        "backbone": "resnet18",
        "hierarchical_c": 0.0,
        "stratify_on": "mu_vis",
        "target_probe_rate": 0.50,
        "tau_u": None,
        "model_path": "",
        "feature_caches": {},
        "out_jsonl": str(tmp_path / "mini_h0.jsonl"),
        "resume": True,
    }
    res0 = runner._run_stream_job(base_job)
    assert res0["skipped_cached"] is False
    assert res0["hierarchical_c"] == 0.0
    assert res0["tracker_audit"]["hierarchical_c"] == 0.0
    json.dumps(res0, allow_nan=False)

    hier_job = dict(base_job, job_key="mini|CertGrip2|h10", hierarchical_c=10.0, out_jsonl=str(tmp_path / "mini_h10.jsonl"))
    assert runner._build_config_sig(hier_job) != runner._build_config_sig(base_job)
    res10 = runner._run_stream_job(hier_job)
    assert res10["hierarchical_c"] == 10.0
    assert res10["tracker_audit"]["hierarchical_c"] == 10.0
    assert "global_lambda" in res10["tracker_audit"]
    json.dumps(res10, allow_nan=False)


def test_w32_colab_notebook_compliance() -> None:
    nb_path = CODE_DIR.parent / "colab" / "04_wave3_2_vision_l4.ipynb"
    assert nb_path.exists(), f"Missing Wave 3.2 notebook: {nb_path}"
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    assert nb["nbformat"] == 4
    full_src = "\n".join("".join(c.get("source", [])) for c in nb["cells"])
    assert "MUJOCO_GL=egl" in full_src
    assert "runtime.unassign()" in full_src
    assert "finally:" in full_src
    assert "dinov2_vits14" in full_src
    assert "run_w32_ablation" in full_src
    assert "wave3_outputs/w3_2" in full_src

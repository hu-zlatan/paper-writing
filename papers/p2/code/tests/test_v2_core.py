"""Wave 1.1 CPU smoke & unit tests for CertGrip 2.0 (< 60 s on CPU, zero PyTorch required)."""
from __future__ import annotations

import math
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from certgrip.v2.conformal_v2 import (
    DtACIConfig,
    MondrianDtACI,
    compute_grip_force,
    fit_quantile_edges,
    fuse_friction_log_normal,
    should_probe_gate,
)
from certgrip.v2.controllers import ALL_ARMS, make_controller
from certgrip.v2.objects import (
    VisionPriorOutput,
    sample_instance_v2,
    split_of_v2,
    synthetic_material_prior,
)
from certgrip.v2.sim_v2 import SimV2, build_xml_v2, wrapped_angle_diff


def test_objects_determinism_splits_and_contamination():
    inst_a = sample_instance_v2("id_v2", 17, t_hold=15.0, n_events=5)
    inst_b = sample_instance_v2("id_v2", 17, t_hold=15.0, n_events=5)
    assert inst_a == inst_b
    assert len(inst_a.events) == 5
    assert inst_a.f_crush > 0.0

    splits = {s: set() for s in ("train", "val", "cal", "test")}
    contam_count = 0
    for oid in range(1100):
        s = split_of_v2("id_v2", oid)
        splits[s].add(oid)
        if oid < 400:
            if sample_instance_v2("id_v2", oid).contaminated:
                contam_count += 1
    assert len(splits["train"]) == 400
    assert len(splits["val"]) == 100
    assert len(splits["cal"]) == 200
    assert len(splits["test"]) == 400
    assert 0.14 <= contam_count / 400.0 <= 0.26


def test_force_law_conflict_aware_fusion_and_fragility_cap():
    f_cmd, capped = compute_grip_force(ft_eff=10.0, mu_hat=0.5, lam=1.5, f_crush_safe=30.0)
    assert math.isclose(f_cmd, 15.0, rel_tol=1e-6)
    assert capped is False

    f_cmd2, capped2 = compute_grip_force(ft_eff=10.0, mu_hat=0.5, lam=1.5, f_crush_safe=12.0)
    assert math.isclose(f_cmd2, 12.0, rel_tol=1e-6)
    assert capped2 is True

    # Uncontaminated case (low z_conflict <= 1.25): exact inverse-variance fusion.
    mu_clean, sig_clean = fuse_friction_log_normal(mu_vis=0.55, sigma_vis=0.22, mu_tac=0.48, sigma_real=0.20)
    assert 0.48 < mu_clean < 0.55
    assert sig_clean < 0.20

    # Contaminated case (oid=0 regime: mu_vis=0.6627 vs mu_tac=0.254): tactile dominates.
    mu_contam, _ = fuse_friction_log_normal(mu_vis=0.6627, sigma_vis=0.2625, mu_tac=0.254, sigma_real=0.20)
    assert mu_contam < 0.28, f"Expected tactile dominance under contamination, got {mu_contam:.4f}"

    # Verify wrapped angle diff handles +-pi wraparound cleanly.
    assert math.isclose(abs(wrapped_angle_diff(math.pi - 0.01, -math.pi + 0.01)), 0.02, abs_tol=1e-6)

    # Verify uniform f_min=1.0 N across all 6 arms.
    dummy_prior = VisionPriorOutput(mu_vis=0.5, sigma_log_mu=0.15, f_crush_hat=20.0, f_crush_safe=15.0)
    for arm in ALL_ARMS:
        ctl = make_controller(arm=arm, prior=dummy_prior)
        assert math.isclose(ctl.f_min, 1.0, rel_tol=1e-9)


def test_selective_probe_gate_triggers_on_uncertainty_or_fragility():
    p_low_u = VisionPriorOutput(mu_vis=0.70, sigma_log_mu=0.10, f_crush_hat=40.0, f_crush_safe=32.0)
    assert should_probe_gate(p_low_u, ft_static=4.0, lam=1.5, tau_u=0.18, tau_f=0.75) is False

    p_high_u = VisionPriorOutput(mu_vis=0.70, sigma_log_mu=0.24, f_crush_hat=40.0, f_crush_safe=32.0)
    assert should_probe_gate(p_high_u, ft_static=4.0, lam=1.5, tau_u=0.18, tau_f=0.75) is True

    p_fragile = VisionPriorOutput(mu_vis=0.35, sigma_log_mu=0.10, f_crush_hat=10.0, f_crush_safe=6.0)
    assert should_probe_gate(p_fragile, ft_static=3.5, lam=1.5, tau_u=0.18, tau_f=0.75) is True


def test_mondrian_dtaci_convergence_and_anti_windup():
    rng = np.random.default_rng(12345)
    mu_cal = np.exp(rng.uniform(np.log(0.25), np.log(0.95), size=300))
    edges = fit_quantile_edges(mu_cal, n_strata=3)
    assert len(edges) == 2 and edges[0] < edges[1]

    cfg = DtACIConfig(alpha=0.10, n_strata=3, q_edges=edges)
    tracker = MondrianDtACI(cfg)

    # Anti-windup check: capped + slip must NOT increase lambda.
    lam0, k0 = tracker.get_lambda(0.30)
    res_aw = tracker.update(stratum=k0, slip=True, capped_by_crush=True)
    assert res_aw["anti_windup_skipped"] is True
    assert math.isclose(res_aw["lam_after"], lam0, rel_tol=1e-9)

    # Synthetic 600-step heteroscedastic stream with shift at step 300.
    for t in range(600):
        mu_hat = float(np.exp(rng.uniform(np.log(0.25), np.log(0.95))))
        lam, k = tracker.get_lambda(mu_hat)
        # Low-mu stratum requires higher true margin; shift raises required margin at t>=300.
        req = (2.1 if k == 0 else (1.5 if k == 1 else 1.25)) + (0.35 if t >= 300 else 0.0)
        slip = bool(lam + 0.12 * rng.standard_normal() < req)
        tracker.update(stratum=k, slip=slip, capped_by_crush=False)

    summary = tracker.audit_summary()
    assert summary["strata"]["0"]["n_total"] > 100
    assert 0.04 <= summary["strata"]["0"]["slip_rate_uncapped"] <= 0.16
    assert summary["strata"]["0"]["mean_lambda"] > summary["strata"]["2"]["mean_lambda"]


def test_sim_v2_adaptive_preload_no_crush_and_6_arms_smoke():
    # Find a light fragile M3_paper_foam object and a heavier M1_metal object in pilot_v2.
    fragile_inst = None
    heavy_inst = None
    for oid in range(40):
        cand = sample_instance_v2("pilot_v2", oid, t_hold=3.0, n_events=2)
        if fragile_inst is None and cand.material == "M3_paper_foam" and cand.mass < 0.25:
            fragile_inst = cand
        if heavy_inst is None and cand.material == "M1_metal" and cand.mass > 0.45:
            heavy_inst = cand
        if fragile_inst is not None and heavy_inst is not None:
            break
    assert fragile_inst is not None
    assert heavy_inst is not None

    sim = SimV2(fragile_inst)
    prior = synthetic_material_prior(fragile_inst)
    xml = build_xml_v2(fragile_inst)
    assert 'camera name="wrist_cam"' in xml
    assert 'plugin="mujoco.sensor.touch_grid"' in xml

    # Verify all 6 arms run cleanly through SimV2.run_episode without NaN or privileged args.
    required_keys = {
        "arm",
        "slip",
        "crush",
        "probed",
        "mu_hat_used",
        "stratum",
        "lambda_used",
        "mean_force_n",
        "max_force_n",
        "total_impulse_ns",
        "probe_impulse_ns",
        "capped_by_crush",
        "infeasible_flag",
        "physically_feasible",
        "wall_sec",
    }
    for arm in ALL_ARMS:
        ctl = make_controller(arm=arm, prior=prior)
        out = sim.run_episode(controller=ctl, t_hold=3.0, sigma_real=0.20)
        assert required_keys.issubset(out.keys())
        assert math.isfinite(out["total_impulse_ns"]) and out["total_impulse_ns"] > 0.0
        assert math.isfinite(out["max_force_n"])
        assert out["reason"] != "preload_contact_lost"
        if arm == "CertGrip2":
            assert out["reason"] != "settle_contact_lost"
            assert out["max_force_n"] <= fragile_inst.f_crush + 1.5

    # Verify tabletop-to-lift preload catches a heavy low-mu metal object without dropping pre-hold.
    heavy_sim = SimV2(heavy_inst)
    ctl_heavy = make_controller("CertGrip2", prior=synthetic_material_prior(heavy_inst))
    out_heavy = heavy_sim.run_episode(controller=ctl_heavy, t_hold=3.0, sigma_real=0.20)
    assert out_heavy["reason"] not in ("preload_contact_lost", "settle_contact_lost")
    assert math.isfinite(out_heavy["total_impulse_ns"])

    # Verify one full 15 s 5-pulse episode stays fast (< 1.5 s wall time on CPU).
    long_inst = sample_instance_v2("pilot_v2", 0, t_hold=15.0, n_events=5)
    long_sim = SimV2(long_inst)
    ctl_long = make_controller("CertGrip2", prior=synthetic_material_prior(long_inst))
    out_long = long_sim.run_episode(controller=ctl_long, t_hold=15.0, sigma_real=0.20)
    assert out_long["wall_sec"] < 1.5
    assert math.isfinite(out_long["mean_force_n"])


def test_numpy2_compat_checker_passes_on_v2():
    code_dir = Path(__file__).resolve().parents[1]
    repo_root = code_dir.parents[2]
    checker = repo_root / "pipeline" / "scripts" / "check_numpy2_compat.py"
    if not checker.exists():
        pytest.skip("check_numpy2_compat.py not found in expected repo layout")
    v2_dir = code_dir / "certgrip" / "v2"
    proc = subprocess.run(
        [sys.executable, str(checker), str(v2_dir), str(Path(__file__).resolve())],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"NumPy 2.x compat failed:\n{proc.stdout}\n{proc.stderr}"

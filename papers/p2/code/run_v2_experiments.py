"""Unified CLI runner for CertGrip 2.0 Wave 2/3 experiments (GPU feature cache, 5-seed vision prior, real data, full MuJoCo benchmarks).

Supports stage-by-stage execution, pluggable visual backbones (resnet18, dinov2_vits14),
causal hierarchical DtACI shrinkage, and config-fingerprinted JSONL checkpoint resumption
so Colab L4 sessions never waste CU.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
import datetime
import json
import math
import os
import pathlib
import time
from typing import Any, Sequence

import numpy as np

from certgrip.v2.conformal_v2 import DtACIConfig, MondrianDtACI, fit_probe_tau_u, fit_quantile_edges
from certgrip.v2.controllers import ALL_ARMS, make_controller
from certgrip.v2.objects import POOLS_V2, VisionPriorOutput, sample_instance_v2, synthetic_material_prior
from certgrip.v2.real_data import (
    calibrate_sigma_real_sparsh,
    download_sparsh_slip_forces,
    eval_zenha_online_replay_free,
    load_zenha_trajectories,
)
from certgrip.v2.vision_prior import (
    SUPPORTED_BACKBONES,
    HeteroscedasticPriorEnsemble,
    build_or_load_feature_cache,
)

VISUAL_ARMS = ("CertGrip2", "CG2-NoProbe", "CG2-AlwaysProbe", "CG2-Marginal")
STRATIFIED_VISUAL_ARMS = ("CertGrip2", "CG2-NoProbe", "CG2-AlwaysProbe")
SELECTIVE_PROBE_ARMS = ("CertGrip2", "CG2-Marginal")
BASELINE_ARMS = ("Khamis2021", "FixedConservative")
SHIFTS_LIST = ("S1_low_mu", "S2_high_contam", "S3_strong_dist")
PARETO_PROBE_RATES = (0.0, 0.25, 0.50, 0.75)
W32_ABLATION_CONFIGS: tuple[tuple[str, str, float], ...] = (
    ("r18_h0", "resnet18", 0.0),
    ("r18_h10", "resnet18", 10.0),
    ("dino_h0", "dinov2_vits14", 0.0),
    ("dino_h10", "dinov2_vits14", 10.0),
)


def _parse_seeds(raw: str) -> list[int]:
    return [int(x.strip()) for x in raw.split(",") if x.strip()]


def _feature_cache_filename(pool: str, shift: str | None = None, backbone: str = "resnet18") -> str:
    """Return cache filename; resnet18 preserves legacy Wave 2/3.1 names, other backbones append suffix."""
    suffix = "" if backbone == "resnet18" else f"_{backbone}"
    if shift:
        return f"features_{pool}_{shift}{suffix}.npz"
    return f"features_{pool}{suffix}.npz"


def _model_filename(pilot_only: bool = False, backbone: str = "resnet18") -> str:
    """Return prior ensemble filename; resnet18 preserves legacy Wave 2/3.1 names."""
    suffix = "" if backbone == "resnet18" else f"_{backbone}"
    stem = "vision_prior_pilot" if pilot_only else "vision_prior_5seed"
    return f"{stem}{suffix}.npz"


def _assign_stratum(val: float, q_edges: Sequence[float]) -> int:
    for idx, edge in enumerate(q_edges):
        if val < edge:
            return idx
    return len(q_edges)


def _stratum_stats(sub: Sequence[dict[str, Any]]) -> dict[str, Any]:
    n_sub = len(sub)
    sub_unc = [r for r in sub if not r["capped_by_crush"]]
    sub_act = [r for r in sub if not (r["capped_by_crush"] and r["slip"])]
    return {
        "n": n_sub,
        "slip_rate": round(sum(r["slip"] for r in sub) / n_sub, 4),
        "n_uncapped": len(sub_unc),
        "slip_rate_uncapped": round(sum(r["slip"] for r in sub_unc) / len(sub_unc), 4) if sub_unc else 0.0,
        "n_aci_active": len(sub_act),
        "slip_rate_aci_active": round(sum(r["slip"] for r in sub_act) / len(sub_act), 4) if sub_act else 0.0,
        "crush_rate": round(sum(r["crush"] for r in sub) / n_sub, 4),
    }


def _summarize_rows(
    rows: Sequence[dict[str, Any]],
    n_strata: int = 3,
    phys_q_edges: Sequence[float] = (),
) -> dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {"n": 0}
    feas = [r for r in rows if r["physically_feasible"]]
    uncapped = [r for r in rows if not r["capped_by_crush"]]
    aci_active = [r for r in rows if not (r["capped_by_crush"] and r["slip"])]
    reasons = Counter(r["reason"] for r in rows if r["slip"])
    probe_reasons = Counter(str(r.get("probe_trigger_reason", "none")) for r in rows)

    per_stratum: dict[str, dict[str, Any]] = {}
    for s in range(n_strata):
        sub = [r for r in rows if int(r["stratum"]) == s]
        if sub:
            per_stratum[f"S{s}"] = _stratum_stats(sub)

    slip_all = round(sum(r["slip"] for r in rows) / n, 4)
    slip_unc = round(sum(r["slip"] for r in uncapped) / len(uncapped), 4) if uncapped else 0.0
    slip_act = round(sum(r["slip"] for r in aci_active) / len(aci_active), 4) if aci_active else 0.0

    worst_slip = max((v["slip_rate"] for v in per_stratum.values()), default=slip_all)
    worst_slip_unc = max(
        (v["slip_rate_uncapped"] for v in per_stratum.values() if v["n_uncapped"] > 0),
        default=slip_unc,
    )
    worst_slip_act = max(
        (v["slip_rate_aci_active"] for v in per_stratum.values() if v["n_aci_active"] > 0),
        default=slip_act,
    )

    out: dict[str, Any] = {
        "n": n,
        "n_uncapped": len(uncapped),
        "n_aci_active": len(aci_active),
        "slip_rate_all": slip_all,
        "slip_rate_feasible": round(sum(r["slip"] for r in feas) / max(1, len(feas)), 4),
        "slip_rate_uncapped": slip_unc,
        "slip_rate_aci_active": slip_act,
        "worst_stratum_slip_rate": round(float(worst_slip), 4),
        "worst_stratum_slip_rate_uncapped": round(float(worst_slip_unc), 4),
        "worst_stratum_slip_rate_aci_active": round(float(worst_slip_act), 4),
        "per_stratum": per_stratum,
        "crush_rate": round(sum(r["crush"] for r in rows) / n, 4),
        "probe_rate": round(sum(r["probed"] for r in rows) / n, 4),
        "probe_trigger_reasons": dict(probe_reasons),
        "capped_rate": round(sum(r["capped_by_crush"] for r in rows) / n, 4),
        "mean_force_n": round(sum(r["mean_force_n"] for r in rows) / n, 3),
        "mean_total_impulse_ns": round(sum(r["total_impulse_ns"] for r in rows) / n, 3),
        "mean_probe_impulse_ns": round(sum(r["probe_impulse_ns"] for r in rows) / n, 3),
        "mean_wall_sec": round(sum(r["wall_sec"] for r in rows) / n, 4),
        "preload_contact_lost": sum(1 for r in rows if r["reason"] == "preload_contact_lost"),
        "settle_contact_lost": sum(1 for r in rows if r["reason"] == "settle_contact_lost"),
        "slip_reasons": dict(reasons),
    }

    if all("mu_true" in r for r in rows):
        edges_used = (
            tuple(float(x) for x in phys_q_edges)
            if phys_q_edges
            else fit_quantile_edges([float(r["mu_true"]) for r in rows], n_strata=3)
        )
        phys_per_stratum: dict[str, dict[str, Any]] = {}
        n_phys = len(edges_used) + 1
        for s in range(n_phys):
            sub = [r for r in rows if _assign_stratum(float(r["mu_true"]), edges_used) == s]
            if sub:
                phys_per_stratum[f"S{s}"] = _stratum_stats(sub)
        out["phys_q_edges"] = [round(float(x), 4) for x in edges_used]
        out["phys_per_stratum"] = phys_per_stratum
        out["phys_worst_stratum_slip_rate"] = round(
            float(max((v["slip_rate"] for v in phys_per_stratum.values()), default=slip_all)),
            4,
        )
        out["phys_worst_stratum_slip_rate_uncapped"] = round(
            float(
                max(
                    (v["slip_rate_uncapped"] for v in phys_per_stratum.values() if v["n_uncapped"] > 0),
                    default=slip_unc,
                )
            ),
            4,
        )
        out["phys_worst_stratum_slip_rate_aci_active"] = round(
            float(
                max(
                    (v["slip_rate_aci_active"] for v in phys_per_stratum.values() if v["n_aci_active"] > 0),
                    default=slip_act,
                )
            ),
            4,
        )

    return out


def _make_tracker(arm: str, q_edges: tuple[float, ...], hierarchical_c: float = 0.0) -> MondrianDtACI:
    """Build MondrianDtACI tracker matching arm stratification (safe for non-visual arms with empty q_edges)."""
    if arm == "CG2-Marginal" or arm not in VISUAL_ARMS:
        return MondrianDtACI(DtACIConfig(n_strata=1, q_edges=(), hierarchical_c=0.0))
    if q_edges:
        return MondrianDtACI(DtACIConfig(n_strata=3, q_edges=q_edges, hierarchical_c=float(hierarchical_c)))
    return MondrianDtACI(DtACIConfig(n_strata=3, hierarchical_c=float(hierarchical_c)))


def _build_config_sig(job: dict[str, Any]) -> str:
    return (
        f"w3.2|arm={job['arm']}|s={int(job['seed_idx'])}|th={float(job['t_hold']):.2f}"
        f"|ne={int(job['n_events'])}|sr={float(job['sigma_real']):.6f}|pm={job['prior_mode']}"
        f"|bb={job.get('backbone', 'resnet18')}|hc={float(job.get('hierarchical_c', 0.0)):.3f}"
        f"|st={job.get('stratify_on', 'mu_vis')}|tpr={float(job.get('target_probe_rate', 0.50)):.4f}"
        f"|tu={job.get('tau_u', None)}"
    )


def _run_stream_job(job: dict[str, Any]) -> dict[str, Any]:
    """Run one sequential (pool, shift, arm, seed, t_hold) stream in a worker process (zero PyTorch)."""
    from certgrip.v2.sim_v2 import SimV2

    pool: str = job["pool"]
    shift: str | None = job["shift"]
    arm: str = job["arm"]
    seed_idx: int = int(job["seed_idx"])
    t_hold: float = float(job["t_hold"])
    n_events: int = int(job["n_events"])
    sigma_real: float = float(job["sigma_real"])
    warmup_ids: list[int] = list(job["warmup_ids"])
    eval_ids: list[int] = list(job["eval_ids"])
    prior_mode: str = job["prior_mode"]
    backbone: str = str(job.get("backbone", "resnet18"))
    hierarchical_c: float = float(job.get("hierarchical_c", 0.0))
    stratify_on: str = str(job.get("stratify_on", "mu_vis"))
    target_probe_rate: float = float(job.get("target_probe_rate", 0.50))
    tau_u_override = job.get("tau_u", None)
    out_jsonl = pathlib.Path(job["out_jsonl"])
    config_sig = _build_config_sig(job)

    if job.get("resume", True) and out_jsonl.exists():
        existing = [json.loads(line) for line in out_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
        if existing and len(existing) == len(eval_ids) and existing[0].get("config_sig") == config_sig:
            cached_phys_edges = tuple(float(x) for x in existing[0].get("phys_q_edges", ()))
            return {
                "job_key": job["job_key"],
                "skipped_cached": True,
                "config_sig": config_sig,
                "backbone": backbone,
                "hierarchical_c": hierarchical_c,
                "tau_u": existing[0].get("tau_u"),
                "target_probe_rate": target_probe_rate,
                "stratify_on": stratify_on,
                "phys_q_edges": [round(float(x), 4) for x in cached_phys_edges],
                "summary": _summarize_rows(existing, phys_q_edges=cached_phys_edges),
            }

    ens = HeteroscedasticPriorEnsemble.load(job["model_path"]) if prior_mode == "vision" else None
    feat_map: dict[tuple[str, int], np.ndarray] = {}
    if prior_mode == "vision":
        for p_name, c_path in job["feature_caches"].items():
            data = np.load(pathlib.Path(c_path), allow_pickle=False)
            for oid, feat in zip(data["obj_ids"].tolist(), data["features"]):
                feat_map[(p_name, int(oid))] = feat

    def _get_prior(p_name: str, inst: Any) -> VisionPriorOutput:
        if prior_mode == "synthetic":
            return synthetic_material_prior(inst, seed_offset=seed_idx * 97)
        assert ens is not None
        return ens.predict_single_seed(seed_idx, feat_map[(p_name, int(inst.obj_id))])

    # 1) Audit-only physical-friction 3-stratum edges on calibration split (shared across ALL 6 arms, never passed to controllers).
    cal_pool = job.get("cal_pool", "id_v2")
    cal_ids = list(job.get("cal_ids", []))
    phys_cal_ids = list(job.get("phys_cal_ids", cal_ids))
    if phys_cal_ids:
        cal_true_mus = [
            sample_instance_v2(cal_pool, int(cid), t_hold=t_hold, n_events=n_events, shift=None).mu
            for cid in phys_cal_ids
        ]
        phys_q_edges = fit_quantile_edges(cal_true_mus, n_strata=3)
    else:
        phys_q_edges = ()

    # 2) Causal visual-prior calibration on cal_ids:
    #    - q_edges for stratified visual arms (CertGrip2, CG2-NoProbe, CG2-AlwaysProbe)
    #    - tau_u for all selective-probing arms (CertGrip2 AND CG2-Marginal) for strict parity
    cal_mus: list[float] = []
    cal_sigmas: list[float] = []
    if cal_ids and arm in VISUAL_ARMS:
        for cid in cal_ids:
            c_inst = sample_instance_v2(cal_pool, int(cid), t_hold=t_hold, n_events=n_events, shift=None)
            c_prior = _get_prior(cal_pool, c_inst)
            cal_mus.append(c_prior.mu_vis)
            cal_sigmas.append(c_prior.sigma_log_mu)

    if cal_mus and arm in STRATIFIED_VISUAL_ARMS:
        q_edges = fit_quantile_edges(cal_mus, n_strata=3)
    else:
        q_edges = ()

    if tau_u_override is not None:
        tau_u = float(tau_u_override)
    elif cal_sigmas and arm in SELECTIVE_PROBE_ARMS:
        tau_u = fit_probe_tau_u(cal_sigmas, target_probe_rate=target_probe_rate)
    else:
        tau_u = 0.18

    tau_u_json: float | None = None if not math.isfinite(tau_u) else round(float(tau_u), 6)
    phys_q_edges_json = [round(float(x), 6) for x in phys_q_edges]
    tracker = _make_tracker(arm, q_edges, hierarchical_c=hierarchical_c)

    # Optional sequential warmup on calibration split (id_v2 500..700)
    for wid in warmup_ids:
        w_inst = sample_instance_v2(cal_pool, int(wid), t_hold=t_hold, n_events=n_events, shift=None)
        w_prior = _get_prior(cal_pool, w_inst)
        w_ctl = make_controller(
            arm=arm,
            prior=w_prior,
            tracker=tracker,
            tau_u=tau_u,
            stratify_on=stratify_on,
        )
        SimV2(w_inst).run_episode(controller=w_ctl, t_hold=t_hold, sigma_real=sigma_real)

    eval_rows: list[dict[str, Any]] = []
    out_jsonl.parent.mkdir(parents=True, exist_ok=True)
    with open(out_jsonl, "w", encoding="utf-8") as fh:
        for oid in eval_ids:
            inst = sample_instance_v2(pool, int(oid), t_hold=t_hold, n_events=n_events, shift=shift)
            prior = _get_prior(pool, inst)
            ctl = make_controller(
                arm=arm,
                prior=prior,
                tracker=tracker,
                tau_u=tau_u,
                stratify_on=stratify_on,
            )
            row = SimV2(inst).run_episode(controller=ctl, t_hold=t_hold, sigma_real=sigma_real)
            row["seed_idx"] = seed_idx
            row["shift"] = shift or "none"
            row["t_hold"] = t_hold
            row["backbone"] = backbone
            row["hierarchical_c"] = hierarchical_c
            row["tau_u"] = tau_u_json
            row["target_probe_rate"] = target_probe_rate
            row["stratify_on"] = stratify_on
            row["phys_q_edges"] = phys_q_edges_json
            row["config_sig"] = config_sig
            for k in ("mean_force_n", "max_force_n", "total_impulse_ns", "probe_impulse_ns", "wall_sec"):
                if not math.isfinite(float(row[k])):
                    raise RuntimeError(f"Non-finite metric {k}={row[k]} on job={job['job_key']} oid={oid}")
            eval_rows.append(row)
            fh.write(json.dumps(row, allow_nan=False) + "\n")

    job_res: dict[str, Any] = {
        "job_key": job["job_key"],
        "skipped_cached": False,
        "config_sig": config_sig,
        "backbone": backbone,
        "hierarchical_c": hierarchical_c,
        "tau_u": tau_u_json,
        "target_probe_rate": target_probe_rate,
        "stratify_on": stratify_on,
        "q_edges": [round(float(x), 4) for x in q_edges],
        "phys_q_edges": [round(float(x), 4) for x in phys_q_edges],
        "summary": _summarize_rows(eval_rows, phys_q_edges=phys_q_edges),
    }
    if arm in VISUAL_ARMS:
        job_res["tracker_audit"] = tracker.audit_summary()
    return job_res


def _stage_render_cache(args: argparse.Namespace) -> dict[str, Any]:
    cdir = pathlib.Path(args.cache_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    backbone = str(args.backbone)
    report: dict[str, Any] = {"backbone": backbone}
    targets: list[tuple[str, str | None, list[int], str]] = []
    if args.pilot_only:
        targets.append(
            ("pilot_v2", None, list(range(POOLS_V2["pilot_v2"])), _feature_cache_filename("pilot_v2", None, backbone))
        )
    else:
        targets.append(
            ("id_v2", None, list(range(POOLS_V2["id_v2"])), _feature_cache_filename("id_v2", None, backbone))
        )
        for sh in SHIFTS_LIST:
            targets.append(
                (
                    "shift_v2",
                    sh,
                    list(range(POOLS_V2["shift_v2"])),
                    _feature_cache_filename("shift_v2", sh, backbone),
                )
            )

    for pool, sh, oids, fname in targets:
        t0 = time.perf_counter()
        payload = build_or_load_feature_cache(
            pool=pool,
            obj_ids=oids,
            cache_path=cdir / fname,
            shift=sh,
            device=args.device,
            t_hold=5.0 if args.pilot_only else 15.0,
            n_events=3 if args.pilot_only else 5,
            overwrite=args.overwrite,
            backbone=backbone,
        )
        dt = time.perf_counter() - t0
        report[fname] = {
            "backbone": backbone,
            "n_objects": int(len(payload["obj_ids"])),
            "feat_dim": int(payload["features"].shape[1]),
            "min_rgb_std": round(float(payload["rgb_stds"].min()), 3),
            "mean_rgb_std": round(float(payload["rgb_stds"].mean()), 3),
            "min_fg_ratio": round(float(payload["fg_ratios"].min()), 4),
            "mean_fg_ratio": round(float(payload["fg_ratios"].mean()), 4),
            "wall_sec": round(dt, 2),
        }
    return report


def _stage_train_vision(args: argparse.Namespace) -> dict[str, Any]:
    cdir = pathlib.Path(args.cache_dir)
    seeds = _parse_seeds(args.seeds)
    backbone = str(args.backbone)
    if args.pilot_only:
        data = np.load(cdir / _feature_cache_filename("pilot_v2", None, backbone), allow_pickle=False)
        x_tr, mu_tr, fc_tr = data["features"][:28], data["mu"][:28], data["f_crush"][:28]
        x_va, mu_va, fc_va = data["features"][28:], data["mu"][28:], data["f_crush"][28:]
        model_path = cdir / _model_filename(pilot_only=True, backbone=backbone)
    else:
        data = np.load(cdir / _feature_cache_filename("id_v2", None, backbone), allow_pickle=False)
        x_tr, mu_tr, fc_tr = data["features"][:400], data["mu"][:400], data["f_crush"][:400]
        x_va, mu_va, fc_va = data["features"][400:500], data["mu"][400:500], data["f_crush"][400:500]
        model_path = cdir / _model_filename(pilot_only=False, backbone=backbone)

    t0 = time.perf_counter()
    ens = HeteroscedasticPriorEnsemble.fit(
        x_train=x_tr,
        mu_train=mu_tr,
        f_crush_train=fc_tr,
        x_val=x_va,
        mu_val=mu_va,
        f_crush_val=fc_va,
        seeds=seeds,
        epochs=args.epochs,
        device=args.device,
        backbone=backbone,
    )
    ens.save(model_path)
    dt = time.perf_counter() - t0
    diag = ens.val_diagnostics(x_va, mu_va, fc_va)
    return {
        "backbone": backbone,
        "feat_dim": int(x_tr.shape[1]),
        "model_path": str(model_path),
        "seeds": list(ens.seeds),
        "val_nlls": [round(v, 4) for v in ens.val_nlls],
        "mu_scale": round(ens.mu_scale, 4),
        "z_crush": round(ens.z_crush, 4),
        "val_diagnostics": diag,
        "wall_sec": round(dt, 2),
    }


def _stage_eval_real_data(args: argparse.Namespace) -> dict[str, Any]:
    cdir = pathlib.Path(args.cache_dir) / "real_data"
    out: dict[str, Any] = {}
    if args.sparsh_pkls:
        pkl_paths = [pathlib.Path(p) for p in args.sparsh_pkls]
    else:
        dl = download_sparsh_slip_forces(cdir, sensors=("digit", "gelsight"))
        pkl_paths = [p for paths in dl.values() for p in paths]
    out["sparsh"] = calibrate_sigma_real_sparsh(pkl_paths, n_boot=1000, seed=42)

    if args.zenha_h5:
        h5_paths = [pathlib.Path(p) for p in args.zenha_h5]
        trajs, out["zenha_schema"] = load_zenha_trajectories(h5_paths)
        out["zenha_eval"] = eval_zenha_online_replay_free(trajs, alpha=0.10, n_strata=3)
    else:
        out["zenha_status"] = "skipped_no_h5_paths_provided"
    return out


def _execute_jobs(jobs: list[dict[str, Any]], workers: int) -> dict[str, Any]:
    results: dict[str, Any] = {}
    if workers <= 1 or len(jobs) <= 1:
        for j in jobs:
            r = _run_stream_job(j)
            results[r["job_key"]] = r
    else:
        with ProcessPoolExecutor(max_workers=workers) as ex:
            for r in ex.map(_run_stream_job, jobs):
                results[r["job_key"]] = r
    return results


def _resolve_sigma_real(args: argparse.Namespace) -> float:
    if args.sigma_real is not None:
        return float(args.sigma_real)
    real_json = pathlib.Path(args.out_dir) / "eval_real_data_summary.json"
    if real_json.exists():
        data = json.loads(real_json.read_text(encoding="utf-8"))
        sparsh = data.get("sparsh", {})
        if isinstance(sparsh, dict):
            gt_sig = sparsh.get("sigma_real_vs_coef_friction")
            if gt_sig is not None and math.isfinite(float(gt_sig)) and float(gt_sig) > 0.0:
                return float(gt_sig)
            raw_sig = sparsh.get("sigma_real")
            if raw_sig is not None and math.isfinite(float(raw_sig)) and float(raw_sig) > 0.0:
                return float(raw_sig)
    return 0.20


def _stage_run_sim(args: argparse.Namespace) -> dict[str, Any]:
    out_dir = pathlib.Path(args.out_dir)
    cdir = pathlib.Path(args.cache_dir)
    seeds = _parse_seeds(args.seeds)
    sigma_real = _resolve_sigma_real(args)
    target_probe_rate = float(args.target_probe_rate)
    tau_u_override = args.tau_u
    stratify_on = str(args.stratify_on)
    backbone = str(args.backbone)
    hierarchical_c = float(args.hierarchical_c)
    jobs: list[dict[str, Any]] = []

    if args.stage == "run_pilot":
        model_path = str(cdir / _model_filename(pilot_only=True, backbone=backbone))
        fcaches = {"pilot_v2": str(cdir / _feature_cache_filename("pilot_v2", None, backbone))}
        for arm in ALL_ARMS:
            jobs.append({
                "job_key": f"pilot_v2|{arm}|s0",
                "pool": "pilot_v2",
                "shift": None,
                "arm": arm,
                "seed_idx": 0,
                "t_hold": 5.0,
                "n_events": 3,
                "sigma_real": sigma_real,
                "cal_pool": "pilot_v2",
                "cal_ids": list(range(28, 40)) if arm in VISUAL_ARMS else [],
                "phys_cal_ids": list(range(28, 40)),
                "warmup_ids": [],
                "eval_ids": list(range(40)),
                "prior_mode": args.prior_mode,
                "backbone": backbone,
                "hierarchical_c": hierarchical_c,
                "stratify_on": stratify_on,
                "target_probe_rate": target_probe_rate,
                "tau_u": tau_u_override,
                "model_path": model_path,
                "feature_caches": fcaches,
                "out_jsonl": str(out_dir / "raw" / f"pilot_v2_{arm}_s0.jsonl"),
                "resume": args.resume,
            })
    elif args.stage == "run_id_v2":
        model_path = str(cdir / _model_filename(pilot_only=False, backbone=backbone))
        fcaches = {"id_v2": str(cdir / _feature_cache_filename("id_v2", None, backbone))}
        for arm in ALL_ARMS:
            arm_seeds = seeds if arm in VISUAL_ARMS else [0]
            for s in arm_seeds:
                jobs.append({
                    "job_key": f"id_v2|{arm}|s{s}",
                    "pool": "id_v2",
                    "shift": None,
                    "arm": arm,
                    "seed_idx": s,
                    "t_hold": 15.0,
                    "n_events": 5,
                    "sigma_real": sigma_real,
                    "cal_pool": "id_v2",
                    "cal_ids": list(range(500, 700)) if arm in VISUAL_ARMS else [],
                    "phys_cal_ids": list(range(500, 700)),
                    "warmup_ids": list(range(500, 700)) if arm in VISUAL_ARMS else [],
                    "eval_ids": list(range(700, 1100)),
                    "prior_mode": args.prior_mode,
                    "backbone": backbone,
                    "hierarchical_c": hierarchical_c,
                    "stratify_on": stratify_on,
                    "target_probe_rate": target_probe_rate,
                    "tau_u": tau_u_override,
                    "model_path": model_path,
                    "feature_caches": fcaches,
                    "out_jsonl": str(out_dir / "raw" / f"id_v2_{arm}_s{s}.jsonl"),
                    "resume": args.resume,
                })
    elif args.stage == "run_shift_v2":
        model_path = str(cdir / _model_filename(pilot_only=False, backbone=backbone))
        for sh in SHIFTS_LIST:
            fcaches = {
                "id_v2": str(cdir / _feature_cache_filename("id_v2", None, backbone)),
                "shift_v2": str(cdir / _feature_cache_filename("shift_v2", sh, backbone)),
            }
            for arm in ALL_ARMS:
                arm_seeds = seeds if arm in VISUAL_ARMS else [0]
                for s in arm_seeds:
                    jobs.append({
                        "job_key": f"shift_v2|{sh}|{arm}|s{s}",
                        "pool": "shift_v2",
                        "shift": sh,
                        "arm": arm,
                        "seed_idx": s,
                        "t_hold": 15.0,
                        "n_events": 5,
                        "sigma_real": sigma_real,
                        "cal_pool": "id_v2",
                        "cal_ids": list(range(500, 700)) if arm in VISUAL_ARMS else [],
                        "phys_cal_ids": list(range(500, 700)),
                        "warmup_ids": list(range(500, 700)) if arm in VISUAL_ARMS else [],
                        "eval_ids": list(range(600)),
                        "prior_mode": args.prior_mode,
                        "backbone": backbone,
                        "hierarchical_c": hierarchical_c,
                        "stratify_on": stratify_on,
                        "target_probe_rate": target_probe_rate,
                        "tau_u": tau_u_override,
                        "model_path": model_path,
                        "feature_caches": fcaches,
                        "out_jsonl": str(out_dir / "raw" / f"shift_v2_{sh}_{arm}_s{s}.jsonl"),
                        "resume": args.resume,
                    })
    elif args.stage == "run_probe_pareto":
        model_path = str(cdir / _model_filename(pilot_only=False, backbone=backbone))
        pareto_regimes = [
            (
                "id_v2",
                "id_v2",
                None,
                list(range(700, 1100)),
                {"id_v2": str(cdir / _feature_cache_filename("id_v2", None, backbone))},
            ),
            (
                "shift_S2",
                "shift_v2",
                "S2_high_contam",
                list(range(600)),
                {
                    "id_v2": str(cdir / _feature_cache_filename("id_v2", None, backbone)),
                    "shift_v2": str(cdir / _feature_cache_filename("shift_v2", "S2_high_contam", backbone)),
                },
            ),
        ]
        for reg_tag, pool_name, sh_name, ev_ids, fcaches in pareto_regimes:
            for rate in PARETO_PROBE_RATES:
                r_tag = f"r{int(round(rate * 100)):02d}"
                for s in seeds:
                    jobs.append({
                        "job_key": f"pareto|{reg_tag}|{r_tag}|s{s}",
                        "pool": pool_name,
                        "shift": sh_name,
                        "arm": "CertGrip2",
                        "seed_idx": s,
                        "t_hold": 15.0,
                        "n_events": 5,
                        "sigma_real": sigma_real,
                        "cal_pool": "id_v2",
                        "cal_ids": list(range(500, 700)),
                        "phys_cal_ids": list(range(500, 700)),
                        "warmup_ids": list(range(500, 700)),
                        "eval_ids": ev_ids,
                        "prior_mode": args.prior_mode,
                        "backbone": backbone,
                        "hierarchical_c": hierarchical_c,
                        "stratify_on": stratify_on,
                        "target_probe_rate": rate,
                        "tau_u": None,
                        "model_path": model_path,
                        "feature_caches": fcaches,
                        "out_jsonl": str(out_dir / "raw" / f"pareto_{reg_tag}_{r_tag}_s{s}.jsonl"),
                        "resume": args.resume,
                    })
    elif args.stage == "run_hold_ablation":
        model_path = str(cdir / _model_filename(pilot_only=False, backbone=backbone))
        fcaches = {"id_v2": str(cdir / _feature_cache_filename("id_v2", None, backbone))}
        hold_configs = [(1.0, 1), (5.0, 3), (15.0, 5), (30.0, 10)]
        for t_h, n_ev in hold_configs:
            for arm in ALL_ARMS:
                arm_seeds = seeds if arm in VISUAL_ARMS else [0]
                for s in arm_seeds:
                    jobs.append({
                        "job_key": f"hold_{int(t_h)}s|{arm}|s{s}",
                        "pool": "id_v2",
                        "shift": None,
                        "arm": arm,
                        "seed_idx": s,
                        "t_hold": t_h,
                        "n_events": n_ev,
                        "sigma_real": sigma_real,
                        "cal_pool": "id_v2",
                        "cal_ids": list(range(500, 700)) if arm in VISUAL_ARMS else [],
                        "phys_cal_ids": list(range(500, 700)),
                        "warmup_ids": list(range(500, 600)) if arm in VISUAL_ARMS else [],
                        "eval_ids": list(range(700, 900)),
                        "prior_mode": args.prior_mode,
                        "backbone": backbone,
                        "hierarchical_c": hierarchical_c,
                        "stratify_on": stratify_on,
                        "target_probe_rate": target_probe_rate,
                        "tau_u": tau_u_override,
                        "model_path": model_path,
                        "feature_caches": fcaches,
                        "out_jsonl": str(out_dir / "raw" / f"hold_{int(t_h)}s_{arm}_s{s}.jsonl"),
                        "resume": args.resume,
                    })
    elif args.stage == "run_w32_ablation":
        # 2x2 factorial ablation (backbone in {resnet18, dinov2_vits14} x hierarchical_c in {0.0, 10.0})
        # across id_v2 and shift_v2/S2_high_contam x 5 seeds = 40 MuJoCo jobs.
        w32_regimes = [
            ("id_v2", "id_v2", None, list(range(700, 1100))),
            ("shift_S2", "shift_v2", "S2_high_contam", list(range(600))),
        ]
        for reg_tag, pool_name, sh_name, ev_ids in w32_regimes:
            for cfg_tag, cfg_bb, cfg_hc in W32_ABLATION_CONFIGS:
                cfg_model = str(cdir / _model_filename(pilot_only=False, backbone=cfg_bb))
                if sh_name is None:
                    cfg_fcaches = {"id_v2": str(cdir / _feature_cache_filename("id_v2", None, cfg_bb))}
                else:
                    cfg_fcaches = {
                        "id_v2": str(cdir / _feature_cache_filename("id_v2", None, cfg_bb)),
                        "shift_v2": str(cdir / _feature_cache_filename("shift_v2", sh_name, cfg_bb)),
                    }
                for s in seeds:
                    jobs.append({
                        "job_key": f"w32|{reg_tag}|{cfg_tag}|s{s}",
                        "pool": pool_name,
                        "shift": sh_name,
                        "arm": "CertGrip2",
                        "seed_idx": s,
                        "t_hold": 15.0,
                        "n_events": 5,
                        "sigma_real": sigma_real,
                        "cal_pool": "id_v2",
                        "cal_ids": list(range(500, 700)),
                        "phys_cal_ids": list(range(500, 700)),
                        "warmup_ids": list(range(500, 700)),
                        "eval_ids": ev_ids,
                        "prior_mode": args.prior_mode,
                        "backbone": cfg_bb,
                        "hierarchical_c": cfg_hc,
                        "stratify_on": stratify_on,
                        "target_probe_rate": target_probe_rate,
                        "tau_u": tau_u_override,
                        "model_path": cfg_model,
                        "feature_caches": cfg_fcaches,
                        "out_jsonl": str(out_dir / "raw" / f"w32_{reg_tag}_{cfg_tag}_s{s}.jsonl"),
                        "resume": args.resume,
                    })

    t0 = time.perf_counter()
    res = _execute_jobs(jobs, workers=args.workers)
    return {
        "stage": args.stage,
        "sigma_real": sigma_real,
        "prior_mode": args.prior_mode,
        "backbone": backbone,
        "hierarchical_c": hierarchical_c,
        "stratify_on": stratify_on,
        "target_probe_rate": target_probe_rate,
        "tau_u_override": tau_u_override,
        "n_jobs": len(jobs),
        "wall_sec": round(time.perf_counter() - t0, 2),
        "jobs": res,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="CertGrip 2.0 Wave 2/3 Unified Experiment Runner")
    p.add_argument(
        "--stage",
        required=True,
        choices=[
            "render_cache",
            "train_vision",
            "eval_real_data",
            "run_pilot",
            "run_id_v2",
            "run_shift_v2",
            "run_probe_pareto",
            "run_hold_ablation",
            "run_w32_ablation",
        ],
    )
    p.add_argument("--out-dir", default="results/v5_wave3_2")
    p.add_argument("--cache-dir", default="results/v5_wave2/cache")
    p.add_argument("--device", default="cuda")
    p.add_argument("--seeds", default="0,1,2,3,4")
    p.add_argument("--epochs", type=int, default=80)
    p.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    p.add_argument("--sigma-real", type=float, default=None)
    p.add_argument("--prior-mode", choices=["vision", "synthetic"], default="vision")
    p.add_argument("--backbone", choices=list(SUPPORTED_BACKBONES), default="resnet18")
    p.add_argument("--hierarchical-c", type=float, default=0.0)
    p.add_argument("--target-probe-rate", type=float, default=0.50)
    p.add_argument("--tau-u", type=float, default=None)
    p.add_argument("--stratify-on", choices=["mu_vis", "mu_hat"], default="mu_vis")
    p.add_argument("--pilot-only", action="store_true")
    p.add_argument("--overwrite", action="store_true")
    p.add_argument("--no-resume", dest="resume", action="store_false", default=True)
    p.add_argument("--sparsh-pkls", nargs="*", default=[])
    p.add_argument("--zenha-h5", nargs="*", default=[])
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    out_dir = pathlib.Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.stage == "render_cache":
        payload = _stage_render_cache(args)
    elif args.stage == "train_vision":
        payload = _stage_train_vision(args)
    elif args.stage == "eval_real_data":
        payload = _stage_eval_real_data(args)
    else:
        payload = _stage_run_sim(args)

    payload["timestamp_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    summary_path = out_dir / f"{args.stage}_summary.json"
    summary_path.write_text(json.dumps(payload, indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps(payload, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Unified CLI runner for CertGrip 2.0 Wave 2 experiments (GPU feature cache, 5-seed vision prior, real data, full MuJoCo benchmarks).

Supports stage-by-stage execution and JSONL checkpoint resumption so Colab L4 sessions never waste CU.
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

from certgrip.v2.conformal_v2 import DtACIConfig, MondrianDtACI, fit_quantile_edges
from certgrip.v2.controllers import ALL_ARMS, make_controller
from certgrip.v2.objects import POOLS_V2, VisionPriorOutput, sample_instance_v2, synthetic_material_prior
from certgrip.v2.real_data import (
    calibrate_sigma_real_sparsh,
    download_sparsh_slip_forces,
    eval_zenha_online_replay_free,
    load_zenha_trajectories,
)
from certgrip.v2.vision_prior import HeteroscedasticPriorEnsemble, build_or_load_feature_cache

VISUAL_ARMS = ("CertGrip2", "CG2-NoProbe", "CG2-AlwaysProbe", "CG2-Marginal")
BASELINE_ARMS = ("Khamis2021", "FixedConservative")
SHIFTS_LIST = ("S1_low_mu", "S2_high_contam", "S3_strong_dist")


def _parse_seeds(raw: str) -> list[int]:
    return [int(x.strip()) for x in raw.split(",") if x.strip()]


def _summarize_rows(rows: Sequence[dict[str, Any]], n_strata: int = 3) -> dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {"n": 0}
    feas = [r for r in rows if r["physically_feasible"]]
    reasons = Counter(r["reason"] for r in rows if r["slip"])
    per_stratum: dict[str, dict[str, Any]] = {}
    for s in range(n_strata):
        sub = [r for r in rows if int(r["stratum"]) == s]
        if sub:
            per_stratum[f"S{s}"] = {
                "n": len(sub),
                "slip_rate": round(sum(r["slip"] for r in sub) / len(sub), 4),
                "crush_rate": round(sum(r["crush"] for r in sub) / len(sub), 4),
            }
    worst_slip = max((v["slip_rate"] for v in per_stratum.values()), default=round(sum(r["slip"] for r in rows) / n, 4))
    return {
        "n": n,
        "slip_rate_all": round(sum(r["slip"] for r in rows) / n, 4),
        "slip_rate_feasible": round(sum(r["slip"] for r in feas) / max(1, len(feas)), 4),
        "worst_stratum_slip_rate": round(float(worst_slip), 4),
        "per_stratum": per_stratum,
        "crush_rate": round(sum(r["crush"] for r in rows) / n, 4),
        "probe_rate": round(sum(r["probed"] for r in rows) / n, 4),
        "capped_rate": round(sum(r["capped_by_crush"] for r in rows) / n, 4),
        "mean_force_n": round(sum(r["mean_force_n"] for r in rows) / n, 3),
        "mean_total_impulse_ns": round(sum(r["total_impulse_ns"] for r in rows) / n, 3),
        "mean_probe_impulse_ns": round(sum(r["probe_impulse_ns"] for r in rows) / n, 3),
        "mean_wall_sec": round(sum(r["wall_sec"] for r in rows) / n, 4),
        "preload_contact_lost": sum(1 for r in rows if r["reason"] == "preload_contact_lost"),
        "settle_contact_lost": sum(1 for r in rows if r["reason"] == "settle_contact_lost"),
        "slip_reasons": dict(reasons),
    }


def _make_tracker(arm: str, q_edges: tuple[float, ...]) -> MondrianDtACI:
    """Build MondrianDtACI tracker matching arm stratification (safe for non-visual arms with empty q_edges)."""
    if arm == "CG2-Marginal" or arm not in VISUAL_ARMS:
        return MondrianDtACI(DtACIConfig(n_strata=1, q_edges=()))
    if q_edges:
        return MondrianDtACI(DtACIConfig(n_strata=3, q_edges=q_edges))
    return MondrianDtACI(DtACIConfig(n_strata=3))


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
    out_jsonl = pathlib.Path(job["out_jsonl"])

    if job.get("resume", True) and out_jsonl.exists():
        existing = [json.loads(line) for line in out_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
        if len(existing) == len(eval_ids):
            return {
                "job_key": job["job_key"],
                "skipped_cached": True,
                "summary": _summarize_rows(existing),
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

    # Fit Mondrian quantile edges causally on id_v2 cal split (500..700)
    cal_pool = job.get("cal_pool", "id_v2")
    cal_ids = list(job.get("cal_ids", []))
    if cal_ids and arm != "CG2-Marginal":
        cal_mus = []
        for cid in cal_ids:
            c_inst = sample_instance_v2(cal_pool, int(cid), t_hold=t_hold, n_events=n_events, shift=None)
            cal_mus.append(_get_prior(cal_pool, c_inst).mu_vis)
        q_edges = fit_quantile_edges(cal_mus, n_strata=3)
    else:
        q_edges = ()

    tracker = _make_tracker(arm, q_edges)

    # Optional sequential warmup on calibration split (id_v2 500..700)
    for wid in warmup_ids:
        w_inst = sample_instance_v2(cal_pool, int(wid), t_hold=t_hold, n_events=n_events, shift=None)
        w_prior = _get_prior(cal_pool, w_inst)
        w_ctl = make_controller(arm=arm, prior=w_prior, tracker=tracker)
        SimV2(w_inst).run_episode(controller=w_ctl, t_hold=t_hold, sigma_real=sigma_real)

    eval_rows: list[dict[str, Any]] = []
    out_jsonl.parent.mkdir(parents=True, exist_ok=True)
    with open(out_jsonl, "w", encoding="utf-8") as fh:
        for oid in eval_ids:
            inst = sample_instance_v2(pool, int(oid), t_hold=t_hold, n_events=n_events, shift=shift)
            prior = _get_prior(pool, inst)
            ctl = make_controller(arm=arm, prior=prior, tracker=tracker)
            row = SimV2(inst).run_episode(controller=ctl, t_hold=t_hold, sigma_real=sigma_real)
            row["seed_idx"] = seed_idx
            row["shift"] = shift or "none"
            row["t_hold"] = t_hold
            for k in ("mean_force_n", "max_force_n", "total_impulse_ns", "probe_impulse_ns", "wall_sec"):
                if not math.isfinite(float(row[k])):
                    raise RuntimeError(f"Non-finite metric {k}={row[k]} on job={job['job_key']} oid={oid}")
            eval_rows.append(row)
            fh.write(json.dumps(row) + "\n")

    return {
        "job_key": job["job_key"],
        "skipped_cached": False,
        "summary": _summarize_rows(eval_rows),
    }


def _stage_render_cache(args: argparse.Namespace) -> dict[str, Any]:
    cdir = pathlib.Path(args.cache_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {}
    targets: list[tuple[str, str | None, list[int], str]] = []
    if args.pilot_only:
        targets.append(("pilot_v2", None, list(range(POOLS_V2["pilot_v2"])), "features_pilot_v2.npz"))
    else:
        targets.append(("id_v2", None, list(range(POOLS_V2["id_v2"])), "features_id_v2.npz"))
        for sh in SHIFTS_LIST:
            targets.append(("shift_v2", sh, list(range(POOLS_V2["shift_v2"])), f"features_shift_v2_{sh}.npz"))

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
        )
        dt = time.perf_counter() - t0
        report[fname] = {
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
    if args.pilot_only:
        data = np.load(cdir / "features_pilot_v2.npz", allow_pickle=False)
        x_tr, mu_tr, fc_tr = data["features"][:28], data["mu"][:28], data["f_crush"][:28]
        x_va, mu_va, fc_va = data["features"][28:], data["mu"][28:], data["f_crush"][28:]
        model_path = cdir / "vision_prior_pilot.npz"
    else:
        data = np.load(cdir / "features_id_v2.npz", allow_pickle=False)
        x_tr, mu_tr, fc_tr = data["features"][:400], data["mu"][:400], data["f_crush"][:400]
        x_va, mu_va, fc_va = data["features"][400:500], data["mu"][400:500], data["f_crush"][400:500]
        model_path = cdir / "vision_prior_5seed.npz"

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
    )
    ens.save(model_path)
    dt = time.perf_counter() - t0
    diag = ens.val_diagnostics(x_va, mu_va, fc_va)
    return {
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
    jobs: list[dict[str, Any]] = []

    if args.stage == "run_pilot":
        model_path = str(cdir / "vision_prior_pilot.npz")
        fcaches = {"pilot_v2": str(cdir / "features_pilot_v2.npz")}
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
                "cal_ids": list(range(28, 40)),
                "warmup_ids": [],
                "eval_ids": list(range(40)),
                "prior_mode": args.prior_mode,
                "model_path": model_path,
                "feature_caches": fcaches,
                "out_jsonl": str(out_dir / "raw" / f"pilot_v2_{arm}_s0.jsonl"),
                "resume": args.resume,
            })
    elif args.stage == "run_id_v2":
        model_path = str(cdir / "vision_prior_5seed.npz")
        fcaches = {"id_v2": str(cdir / "features_id_v2.npz")}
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
                    "warmup_ids": list(range(500, 700)) if arm in VISUAL_ARMS else [],
                    "eval_ids": list(range(700, 1100)),
                    "prior_mode": args.prior_mode,
                    "model_path": model_path,
                    "feature_caches": fcaches,
                    "out_jsonl": str(out_dir / "raw" / f"id_v2_{arm}_s{s}.jsonl"),
                    "resume": args.resume,
                })
    elif args.stage == "run_shift_v2":
        model_path = str(cdir / "vision_prior_5seed.npz")
        for sh in SHIFTS_LIST:
            fcaches = {
                "id_v2": str(cdir / "features_id_v2.npz"),
                "shift_v2": str(cdir / f"features_shift_v2_{sh}.npz"),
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
                        "warmup_ids": list(range(500, 700)) if arm in VISUAL_ARMS else [],
                        "eval_ids": list(range(600)),
                        "prior_mode": args.prior_mode,
                        "model_path": model_path,
                        "feature_caches": fcaches,
                        "out_jsonl": str(out_dir / "raw" / f"shift_v2_{sh}_{arm}_s{s}.jsonl"),
                        "resume": args.resume,
                    })
    elif args.stage == "run_hold_ablation":
        model_path = str(cdir / "vision_prior_5seed.npz")
        fcaches = {"id_v2": str(cdir / "features_id_v2.npz")}
        hold_configs = [(1.0, 1), (5.0, 3), (15.0, 5), (30.0, 10)]
        for t_h, n_ev in hold_configs:
            for arm in ALL_ARMS:
                jobs.append({
                    "job_key": f"hold_{int(t_h)}s|{arm}|s0",
                    "pool": "id_v2",
                    "shift": None,
                    "arm": arm,
                    "seed_idx": 0,
                    "t_hold": t_h,
                    "n_events": n_ev,
                    "sigma_real": sigma_real,
                    "cal_pool": "id_v2",
                    "cal_ids": list(range(500, 700)) if arm in VISUAL_ARMS else [],
                    "warmup_ids": list(range(500, 600)) if arm in VISUAL_ARMS else [],
                    "eval_ids": list(range(700, 900)),
                    "prior_mode": args.prior_mode,
                    "model_path": model_path,
                    "feature_caches": fcaches,
                    "out_jsonl": str(out_dir / "raw" / f"hold_{int(t_h)}s_{arm}_s0.jsonl"),
                    "resume": args.resume,
                })

    t0 = time.perf_counter()
    res = _execute_jobs(jobs, workers=args.workers)
    return {
        "stage": args.stage,
        "sigma_real": sigma_real,
        "prior_mode": args.prior_mode,
        "n_jobs": len(jobs),
        "wall_sec": round(time.perf_counter() - t0, 2),
        "jobs": res,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="CertGrip 2.0 Wave 2 Unified Experiment Runner")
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
            "run_hold_ablation",
        ],
    )
    p.add_argument("--out-dir", default="results/v5_wave2")
    p.add_argument("--cache-dir", default="results/v5_wave2/cache")
    p.add_argument("--device", default="cuda")
    p.add_argument("--seeds", default="0,1,2,3,4")
    p.add_argument("--epochs", type=int, default=80)
    p.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    p.add_argument("--sigma-real", type=float, default=None)
    p.add_argument("--prior-mode", choices=["vision", "synthetic"], default="vision")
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
    summary_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

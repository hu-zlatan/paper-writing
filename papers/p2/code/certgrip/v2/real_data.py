"""CertGrip 2.0 real-world visuotactile dataset pipeline: Sparsh/TacBench & Zenha IROS 2021 UR5.

Design constraints:
- Zero top-level huggingface_hub or h5py imports so CPU-only CI runs cleanly offline.
- Custom NumPy 2.x compatible pickle unpickler remapping legacy `numpy.core.*` to `numpy._core.*`.
- Strict fail-loud schema verification: never silently fall back to synthetic data if real schema mismatches.
- Causal resting-baseline subtraction for 18-taxel uSkin (18, 3, T) tactile arrays and scale-invariant
  relative contact thresholding for replay-free online conformal evaluation.
"""
from __future__ import annotations

import math
import pathlib
import pickle
import re
from typing import Any, Sequence

import numpy as np

from .conformal_v2 import DtACIConfig, MondrianDtACI, fit_quantile_edges


class _Numpy2CompatUnpickler(pickle.Unpickler):
    """Unpickler that maps legacy NumPy 1.x `numpy.core.*` module paths to `numpy._core.*`."""

    def find_class(self, module: str, name: str) -> Any:
        if module == "numpy.core":
            module = "numpy._core"
        elif module.startswith("numpy.core."):
            module = "numpy._core." + module[len("numpy.core.") :]
        return super().find_class(module, name)


def load_pickle_numpy2_compat(path: pathlib.Path | str) -> Any:
    """Load a pickle file generated under NumPy 1.x or 2.x safely under NumPy 2.x."""
    with open(pathlib.Path(path), "rb") as fh:
        return _Numpy2CompatUnpickler(fh).load()


def download_sparsh_slip_forces(
    cache_dir: pathlib.Path | str,
    sensors: Sequence[str] = ("digit", "gelsight"),
) -> dict[str, list[pathlib.Path]]:
    """Download only lightweight force-slip .pkl files from Meta AI Sparsh Hugging Face datasets."""
    from huggingface_hub import HfApi, hf_hub_download

    repo_map = {
        "digit": "facebook/digit-force-estimation",
        "gelsight": "facebook/gelsight-force-estimation",
    }
    api = HfApi()
    cdir = pathlib.Path(cache_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    downloaded: dict[str, list[pathlib.Path]] = {}

    for sensor in sensors:
        if sensor not in repo_map:
            raise ValueError(f"Unsupported Sparsh sensor: {sensor!r}")
        repo_id = repo_map[sensor]
        files = api.list_repo_files(repo_id=repo_id, repo_type="dataset")
        pkl_files = [f for f in files if f.endswith(".pkl") and ("slip" in f.lower() or "force" in f.lower())]
        if not pkl_files:
            raise RuntimeError(f"No force/slip .pkl files found in {repo_id}. Files sample: {files[:20]}")
        sensor_paths: list[pathlib.Path] = []
        for fname in sorted(pkl_files):
            local_p = hf_hub_download(
                repo_id=repo_id,
                filename=fname,
                repo_type="dataset",
                local_dir=str(cdir / f"sparsh_{sensor}"),
            )
            sensor_paths.append(pathlib.Path(local_p))
        downloaded[sensor] = sensor_paths
    return downloaded


def _extract_force_arrays_from_record(rec: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize one trajectory dict into {'fn': (T,), 'ft': (T,), 'slip': (T,)} (+ optional metadata)."""
    keys_lower = {str(k).lower(): k for k in rec.keys()}

    def _find_key(patterns: Sequence[str], exclude_substrings: Sequence[str] = ()) -> str | None:
        for pat in patterns:
            for kl, orig in keys_lower.items():
                if any(ex in kl for ex in exclude_substrings):
                    continue
                if re.search(pat, kl):
                    return orig
        return None

    # Exclude 'force' keys so Sparsh's `forces_slip` (T_s, 3) is never mistaken for `slip_label` (T,)
    k_slip = _find_key(
        [r"slips?_label", r"^slip_?labels?$", r"^slip$", r"slip", r"label"],
        exclude_substrings=("force",),
    )
    if k_slip is None:
        return None
    slip_raw = np.asarray(rec[k_slip])
    if slip_raw.size == 0:
        return None
    if not (slip_raw.ndim == 1 or (slip_raw.ndim == 2 and min(slip_raw.shape) == 1)):
        return None
    slip = slip_raw.reshape(-1)

    extra: dict[str, Any] = {}
    k_mu_gt = _find_key([r"coef_friction", r"^mu_gt$", r"friction_coef"])
    if k_mu_gt is not None:
        mu_val = np.asarray(rec[k_mu_gt], dtype=np.float64)
        if mu_val.size == 1:
            mu_scalar = float(mu_val.reshape(-1)[0])
            if math.isfinite(mu_scalar) and mu_scalar > 1e-3:
                extra["mu_gt"] = mu_scalar

    # 1) 3D distributed tactile array: e.g. Zenha uSkin tactile_data_raw with shape (18, 3, T)
    k_tactile3d = _find_key([r"tactile_data", r"tactile_raw", r"uskin"])
    if k_tactile3d is not None:
        t_arr = np.asarray(rec[k_tactile3d], dtype=np.float64)
        if t_arr.ndim == 3:
            if t_arr.shape[1] == 3 and t_arr.shape[2] >= 5:
                raw = t_arr
            elif t_arr.shape[2] == 3 and t_arr.shape[0] >= 5:
                raw = np.transpose(t_arr, (1, 2, 0))
            elif t_arr.shape[0] == 3 and t_arr.shape[2] >= 5:
                raw = np.transpose(t_arr, (1, 0, 2))
            else:
                raw = None
            if raw is not None:
                n = min(raw.shape[2], len(slip))
                if n >= 5:
                    raw_n = raw[:, :, :n]
                    # Purely causal resting magnetic baseline from initial ~0.11 s prefix
                    n0 = min(20, max(1, n // 20))
                    baseline = np.median(raw_n[:, :, :n0], axis=2, keepdims=True)
                    delta = raw_n - baseline
                    net_x = np.sum(delta[:, 0, :], axis=0)
                    net_y = np.sum(delta[:, 1, :], axis=0)
                    net_z = np.sum(delta[:, 2, :], axis=0)
                    fn = np.abs(net_z)
                    ft = np.hypot(net_x, net_y)
                    axis_rms = np.array(
                        [
                            float(np.sqrt(np.mean(net_x ** 2))),
                            float(np.sqrt(np.mean(net_y ** 2))),
                            float(np.sqrt(np.mean(net_z ** 2))),
                        ],
                        dtype=np.float64,
                    )
                    out = {
                        "fn": fn,
                        "ft": ft,
                        "slip": (slip[:n] > 0.5).astype(np.int64),
                        "axis_rms_xyz": axis_rms,
                    }
                    out.update(extra)
                    return out

    # 2) 2D 3-axis force array: e.g. Sparsh ATI nano17 forces with shape (T, 3)
    k_force3 = _find_key([r"^forces?$", r"force_xyz", r"force_data", r"ft_sensor", r"ati", r"wrench"])
    if k_force3 is not None:
        f_arr = np.asarray(rec[k_force3], dtype=np.float64)
        if f_arr.ndim == 2 and f_arr.shape[1] >= 3:
            fn = np.abs(f_arr[:, 2])
            ft = np.hypot(f_arr[:, 0], f_arr[:, 1])
            n = min(len(fn), len(slip))
            out = {"fn": fn[:n], "ft": ft[:n], "slip": (slip[:n] > 0.5).astype(np.int64)}
            out.update(extra)
            return out

    # 3) Explicit scalar normal/shear force channels
    k_fn = _find_key([r"^fn$", r"delta_mag_normal", r"f_?z", r"normal"])
    k_ft = _find_key([r"^ft$", r"delta_mag_shear", r"shear", r"tangential"])
    k_fx = _find_key([r"^fx$", r"f_?x"])
    k_fy = _find_key([r"^fy$", r"f_?y"])

    if k_fn is None:
        return None
    fn = np.abs(np.asarray(rec[k_fn], dtype=np.float64).reshape(-1))
    if k_ft is not None:
        ft = np.abs(np.asarray(rec[k_ft], dtype=np.float64).reshape(-1))
    elif k_fx is not None and k_fy is not None:
        fx = np.asarray(rec[k_fx], dtype=np.float64).reshape(-1)
        fy = np.asarray(rec[k_fy], dtype=np.float64).reshape(-1)
        ft = np.hypot(fx, fy)
    else:
        return None

    n = min(len(fn), len(ft), len(slip))
    out = {"fn": fn[:n], "ft": ft[:n], "slip": (slip[:n] > 0.5).astype(np.int64)}
    out.update(extra)
    return out


def extract_sparsh_trajectories(obj: Any, max_depth: int = 3) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Extract standardized force-slip trajectories from a loaded Sparsh pickle object (supports nested dicts)."""
    trajs: list[dict[str, Any]] = []
    schema_info: dict[str, Any] = {"root_type": type(obj).__name__}

    if isinstance(obj, dict):
        schema_info["top_keys_sample"] = [str(k) for k in list(obj.keys())[:12]]
    elif isinstance(obj, (list, tuple)):
        schema_info["root_len"] = len(obj)
        if obj and isinstance(obj[0], dict):
            schema_info["item0_keys"] = [str(k) for k in list(obj[0].keys())[:12]]
    elif hasattr(obj, "to_dict") and hasattr(obj, "columns"):
        schema_info["columns"] = [str(c) for c in list(obj.columns)]

    def _walk(node: Any, depth: int) -> None:
        if depth > max_depth:
            return
        if isinstance(node, dict):
            direct = _extract_force_arrays_from_record(node)
            if direct is not None:
                trajs.append(direct)
                return
            for v in node.values():
                if isinstance(v, (dict, list, tuple)):
                    _walk(v, depth + 1)
        elif isinstance(node, (list, tuple)):
            for item in node:
                if isinstance(item, (dict, list, tuple)):
                    _walk(item, depth + 1)
        elif hasattr(node, "to_dict") and hasattr(node, "columns"):
            group_col = None
            for cand in ("traj_id", "trajectory_id", "episode_id", "trial", "object_id"):
                if cand in node.columns:
                    group_col = cand
                    break
            if group_col is not None:
                for _, gdf in node.groupby(group_col):
                    rec = _extract_force_arrays_from_record({c: gdf[c].to_numpy() for c in gdf.columns})
                    if rec is not None:
                        trajs.append(rec)
            else:
                rec = _extract_force_arrays_from_record({c: node[c].to_numpy() for c in node.columns})
                if rec is not None:
                    trajs.append(rec)

    _walk(obj, 0)
    schema_info["n_extracted"] = len(trajs)
    return trajs, schema_info


def calibrate_sigma_real_sparsh(
    pkl_paths: Sequence[pathlib.Path | str],
    n_boot: int = 1000,
    seed: int = 42,
    fn_min: float = 0.25,
) -> dict[str, Any]:
    """Empirically calibrate onset friction-ratio log-error sigma_real from Sparsh/TacBench pickles."""
    all_trajs: list[dict[str, Any]] = []
    schemas: dict[str, Any] = {}
    for p in pkl_paths:
        pp = pathlib.Path(p)
        obj = load_pickle_numpy2_compat(pp)
        trajs, sc = extract_sparsh_trajectories(obj)
        all_trajs.extend(trajs)
        schemas[pp.name] = sc

    log_residuals: list[float] = []
    log_residuals_vs_gt: list[float] = []
    mu_onsets: list[float] = []
    mu_refs: list[float] = []
    mu_gts: list[float] = []

    for tr in all_trajs:
        fn = tr["fn"]
        ft = tr["ft"]
        slip = tr["slip"]
        if len(fn) < 5:
            continue
        slip_idx = np.nonzero((slip == 1) & (fn >= fn_min) & (ft > 1e-4))[0]
        if slip_idx.size < 3:
            continue
        t_onset = int(slip_idx[0])
        mu_onset = float(ft[t_onset] / fn[t_onset])
        steady_idx = slip_idx[1:]
        mu_ref = float(np.median(ft[steady_idx] / fn[steady_idx]))
        if mu_onset <= 1e-3 or mu_ref <= 1e-3:
            continue
        log_residuals.append(math.log(mu_onset / mu_ref))
        mu_onsets.append(mu_onset)
        mu_refs.append(mu_ref)
        if "mu_gt" in tr and tr["mu_gt"] > 1e-3:
            log_residuals_vs_gt.append(math.log(mu_onset / float(tr["mu_gt"])))
            mu_gts.append(float(tr["mu_gt"]))

    if len(log_residuals) < 5:
        raise ValueError(
            f"Insufficient valid slip trajectories ({len(log_residuals)}) across {len(pkl_paths)} files. "
            f"Observed schemas: {schemas}"
        )

    res = np.asarray(log_residuals, dtype=np.float64)
    sigma_real = float(np.std(res, ddof=1))
    bias_log = float(np.mean(res))

    rng = np.random.default_rng(int(seed))
    boot = np.empty(int(n_boot), dtype=np.float64)
    for b in range(int(n_boot)):
        idx = rng.integers(0, len(res), size=len(res))
        boot[b] = float(np.std(res[idx], ddof=1))
    ci_lo, ci_hi = (float(v) for v in np.quantile(boot, [0.025, 0.975]))

    out: dict[str, Any] = {
        "n_trajectories": int(len(res)),
        "sigma_real": round(sigma_real, 5),
        "bias_log": round(bias_log, 5),
        "ci95_low": round(ci_lo, 5),
        "ci95_high": round(ci_hi, 5),
        "mu_onset_median": round(float(np.median(mu_onsets)), 4),
        "mu_ref_median": round(float(np.median(mu_refs)), 4),
        "schemas": schemas,
    }
    if len(log_residuals_vs_gt) >= 5:
        res_gt = np.asarray(log_residuals_vs_gt, dtype=np.float64)
        out["sigma_real_vs_coef_friction"] = round(float(np.std(res_gt, ddof=1)), 5)
        out["bias_log_vs_coef_friction"] = round(float(np.mean(res_gt)), 5)
        out["mu_gt_median"] = round(float(np.median(mu_gts)), 4)
    return out


def inspect_zenha_hdf5(h5_paths: Sequence[pathlib.Path | str]) -> dict[str, Any]:
    """Recursively inspect HDF5 dataset tree and verify normal/shear/slip field mappings."""
    import h5py

    report: dict[str, Any] = {"files": {}}
    for p in h5_paths:
        pp = pathlib.Path(p)
        datasets: dict[str, dict[str, Any]] = {}
        with h5py.File(pp, "r") as fh:
            def _visit(name: str, node: Any) -> None:
                if isinstance(node, h5py.Dataset):
                    datasets[name] = {"shape": list(node.shape), "dtype": str(node.dtype)}
            fh.visititems(_visit)
        report["files"][pp.name] = {"n_datasets": len(datasets), "datasets": datasets}
    return report


def load_zenha_trajectories(h5_paths: Sequence[pathlib.Path | str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Load real UR5 grasp force-slip trajectories from Zenha IROS 2021 HDF5 files (fail-loud on schema mismatch)."""
    import h5py

    schema = inspect_zenha_hdf5(h5_paths)
    trajs: list[dict[str, Any]] = []

    for p in h5_paths:
        pp = pathlib.Path(p)
        with h5py.File(pp, "r") as fh:
            groups_to_scan: list[tuple[str, Any]] = [("/", fh)]
            def _collect_groups(name: str, node: Any) -> None:
                if isinstance(node, h5py.Group):
                    groups_to_scan.append((name, node))
            fh.visititems(_collect_groups)

            for _, grp in groups_to_scan:
                child_ds = {k: grp[k][()] for k in grp.keys() if isinstance(grp[k], h5py.Dataset)}
                if not child_ds:
                    continue
                rec = _extract_force_arrays_from_record(child_ds)
                if rec is not None and len(rec["fn"]) >= 5:
                    trajs.append(rec)

    if not trajs:
        raise ValueError(
            "Failed to map normal/shear/slip datasets from Zenha HDF5 files. "
            f"Full inspected key tree: {schema}"
        )

    rms_list = [tr["axis_rms_xyz"] for tr in trajs if "axis_rms_xyz" in tr]
    if rms_list:
        mean_rms = np.mean(np.stack(rms_list, axis=0), axis=0)
        schema["axis_rms_xyz_mean"] = [round(float(v), 4) for v in mean_rms]
    schema["n_trajectories_loaded"] = len(trajs)
    return trajs, schema


def eval_zenha_online_replay_free(
    trajectories: Sequence[dict[str, Any]],
    alpha: float = 0.10,
    n_strata: int = 3,
    khamis_lam: float = 1.20,
    fn_min: float = 0.20,
) -> dict[str, Any]:
    """Evaluate replay-free MondrianDtACI vs MarginalDtACI vs Khamis2021 sequentially on real grasp streams."""
    episodes: list[dict[str, float]] = []
    for idx, tr in enumerate(trajectories):
        fn = np.asarray(tr["fn"], dtype=np.float64)
        ft = np.asarray(tr["ft"], dtype=np.float64)
        slip = np.asarray(tr["slip"], dtype=np.int64)
        if fn.size < 5:
            continue
        finite = np.isfinite(fn) & np.isfinite(ft)
        if int(np.sum(finite)) < 5:
            continue
        # Scale-invariant contact threshold: linear sensor calibration gain cancels in ft/fn and f_cmd/f_req
        fn_q95 = float(np.quantile(fn[finite], 0.95))
        fn_thresh = 0.15 * fn_q95 if fn_q95 > 1e-6 else float(fn_min)
        valid = finite & (fn >= fn_thresh)
        if int(np.sum(valid)) < 5:
            continue
        fn_v = fn[valid]
        ft_v = ft[valid]
        slip_v = slip[valid]

        # Early-contact friction proxy from initial 20% window (zero lookahead to peak load)
        n_init = max(2, len(fn_v) // 5)
        mu_hat = float(np.clip(np.median(ft_v[:n_init] / np.maximum(fn_v[:n_init], 1e-9)), 0.12, 1.50))
        ft_peak = float(np.max(ft_v))
        if np.any(slip_v == 1):
            s_idx = np.nonzero(slip_v == 1)[0]
            mu_true_eff = float(np.clip(np.median(ft_v[s_idx] / np.maximum(fn_v[s_idx], 1e-9)), 0.10, 1.50))
        else:
            mu_true_eff = float(np.clip(np.quantile(ft_v / np.maximum(fn_v, 1e-9), 0.90) * 1.10, 0.12, 1.50))

        # Required normal force to prevent slip under peak tangential load
        f_req = ft_peak / max(mu_true_eff, 0.08)
        episodes.append({
            "ep_id": float(idx),
            "mu_hat": mu_hat,
            "ft_peak": ft_peak,
            "f_req": f_req,
        })

    if len(episodes) < 10:
        raise ValueError(f"Need at least 10 valid real grasp episodes, got {len(episodes)}")

    # Fit quantile edges on first 20% warmup prefix only (causal, no future leakage)
    n_warm = max(6, len(episodes) // 5)
    edges = fit_quantile_edges([e["mu_hat"] for e in episodes[:n_warm]], n_strata=n_strata)
    eval_eps = episodes[n_warm:]

    arms = {
        "MondrianDtACI": MondrianDtACI(DtACIConfig(alpha=alpha, n_strata=n_strata, q_edges=edges)),
        "MarginalDtACI": MondrianDtACI(DtACIConfig(alpha=alpha, n_strata=1, q_edges=())),
        "Khamis2021": None,
    }

    results: dict[str, Any] = {"n_total": len(episodes), "n_warmup": n_warm, "n_eval": len(eval_eps), "arms": {}}
    for arm_name, tracker in arms.items():
        slips = []
        margins = []
        strata = []
        for ep in eval_eps:
            g = int(np.searchsorted(edges, ep["mu_hat"], side="right")) if edges else 0
            if tracker is None:
                lam = float(khamis_lam)
                stratum = g
            else:
                lam, stratum = tracker.get_lambda(ep["mu_hat"])
            f_cmd = lam * ep["ft_peak"] / max(ep["mu_hat"], 0.08)
            slipped = bool(f_cmd < ep["f_req"])
            if tracker is not None:
                tracker.update(stratum=stratum, slip=slipped, capped_by_crush=False)
            slips.append(int(slipped))
            margins.append(float(f_cmd / max(ep["f_req"], 1e-12)))
            strata.append(g)

        slips_arr = np.asarray(slips, dtype=np.float64)
        strata_arr = np.asarray(strata, dtype=np.int64)
        per_stratum = {}
        for s in range(n_strata):
            mask = strata_arr == s
            if np.any(mask):
                per_stratum[f"S{s}"] = round(float(slips_arr[mask].mean()), 4)
        worst_stratum = max(per_stratum.values()) if per_stratum else round(float(slips_arr.mean()), 4)
        results["arms"][arm_name] = {
            "slip_rate_all": round(float(slips_arr.mean()), 4),
            "worst_stratum_slip_rate": round(float(worst_stratum), 4),
            "per_stratum_slip_rate": per_stratum,
            "mean_force_to_req_ratio": round(float(np.mean(margins)), 4),
        }
    return results

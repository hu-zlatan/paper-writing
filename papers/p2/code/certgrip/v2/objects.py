"""CertGrip 2.0 object generator: material clusters, fragility thresholds, 20% contamination, and multi-pulse events.

All generation is strictly deterministic given (pool, obj_id, t_hold, n_events, shift).
No privileged ground-truth fields (mass, mu, events) are exposed to controllers at runtime.
"""
from __future__ import annotations

import dataclasses
import math

import numpy as np

FAMILIES_V2 = ("F1", "F2", "F3", "F4", "F5")
DISTS_V2 = ("D1", "D2", "D3", "D4")

MATERIALS = {
    "M1_metal": {
        "mu_range": (0.28, 0.45),
        "f_crush_range": (35.0, 60.0),
        "rgb_base": (0.72, 0.74, 0.78),
        "rgb_alt": (0.55, 0.58, 0.64),
        "tex_builtin": "gradient",
        "specular": 0.85,
        "shininess": 0.80,
        "reflectance": 0.25,
    },
    "M2_plastic": {
        "mu_range": (0.35, 0.60),
        "f_crush_range": (8.0, 22.0),
        "rgb_base": (0.22, 0.52, 0.78),
        "rgb_alt": (0.18, 0.42, 0.66),
        "tex_builtin": "flat",
        "specular": 0.45,
        "shininess": 0.45,
        "reflectance": 0.08,
    },
    "M3_paper_foam": {
        "mu_range": (0.45, 0.75),
        "f_crush_range": (4.5, 14.0),
        "rgb_base": (0.78, 0.64, 0.46),
        "rgb_alt": (0.68, 0.54, 0.36),
        "tex_builtin": "checker",
        "specular": 0.08,
        "shininess": 0.10,
        "reflectance": 0.0,
    },
    "M4_rubber": {
        "mu_range": (0.65, 1.00),
        "f_crush_range": (18.0, 45.0),
        "rgb_base": (0.24, 0.26, 0.28),
        "rgb_alt": (0.14, 0.16, 0.18),
        "tex_builtin": "checker",
        "specular": 0.12,
        "shininess": 0.15,
        "reflectance": 0.0,
    },
}
MATERIAL_NAMES = tuple(MATERIALS.keys())

P_CONTAM = 0.20
CONTAM_MU_RANGE = (0.22, 0.35)

POOLS_V2 = {"id_v2": 1100, "shift_v2": 600, "pilot_v2": 40}
SALT_V2 = {"id_v2": 6001, "shift_v2": 7002, "pilot_v2": 8003}
SHIFTS_V2 = {
    None: {},
    "S1_low_mu": {"mu_scale": 0.70},
    "S2_high_contam": {"p_contam": 0.45},
    "S3_strong_dist": {"amp_scale": 1.35},
}


@dataclasses.dataclass(frozen=True)
class DistEvent:
    """One disturbance pulse inside a long-hold episode."""

    t_start: float
    duration: float
    dist: str
    amp: float
    freq: float = 0.0


@dataclasses.dataclass(frozen=True)
class InstanceV2:
    """Complete physical specification of one CertGrip 2.0 object and its multi-pulse hold episode."""

    pool: str
    obj_id: int
    family: str
    material: str
    contaminated: bool
    size: tuple[float, ...]
    mass: float
    mu: float
    f_crush: float
    com: float
    grasp_dz: float
    rgba: tuple[float, float, float, float]
    texture_seed: int
    events: tuple[DistEvent, ...]


@dataclasses.dataclass(frozen=True)
class VisionPriorOutput:
    """Visual uncertainty prior consumed by controllers (zero privileged ground truth)."""

    mu_vis: float
    sigma_log_mu: float
    f_crush_hat: float
    f_crush_safe: float


def split_of_v2(pool: str, obj_id: int) -> str:
    """Disjoint object-level split boundaries for CertGrip 2.0 pools."""
    if pool == "id_v2":
        if obj_id < 400:
            return "train"
        if obj_id < 500:
            return "val"
        if obj_id < 700:
            return "cal"
        return "test"
    if pool == "shift_v2":
        return "stream"
    if pool == "pilot_v2":
        return "pilot"
    raise ValueError(f"Unknown pool: {pool}")


def half_width_v2(inst: InstanceV2) -> float:
    """Half-extent of the object along the gripper jaw (x) axis [m]."""
    return float(inst.size[0])


def _sample_size(rng: np.random.Generator, family: str) -> tuple[float, ...]:
    if family in ("F1", "F4"):
        return (
            float(rng.uniform(0.015, 0.035)),
            float(rng.uniform(0.015, 0.035)),
            float(rng.uniform(0.020, 0.050)),
        )
    if family == "F2":
        return (float(rng.uniform(0.015, 0.035)), float(rng.uniform(0.020, 0.050)))
    if family == "F3":
        return (float(rng.uniform(0.015, 0.030)), float(rng.uniform(0.010, 0.040)))
    if family == "F5":
        return (
            float(rng.uniform(0.003, 0.006)),
            float(rng.uniform(0.020, 0.040)),
            float(rng.uniform(0.020, 0.050)),
        )
    raise ValueError(f"Unknown family: {family}")


def _sample_events(
    rng: np.random.Generator,
    t_hold: float,
    n_events: int,
    amp_scale: float,
) -> tuple[DistEvent, ...]:
    if n_events <= 0 or t_hold <= 0.0:
        return ()
    duration = min(0.60, max(0.20, 0.4 * t_hold / max(1, n_events)))
    spacing = t_hold / n_events
    events = []
    for idx in range(n_events):
        t_start = max(0.25, (idx + 0.5) * spacing - 0.5 * duration)
        if t_start + duration > t_hold:
            t_start = max(0.0, t_hold - duration)
        dist = str(DISTS_V2[int(rng.integers(0, len(DISTS_V2)))])
        freq = 0.0
        if dist == "D1":
            amp = float(rng.uniform(1.0, 8.0)) * amp_scale
        elif dist == "D2":
            amp = float(rng.uniform(0.004, 0.016)) * amp_scale
            freq = float(rng.uniform(2.0, 4.5))
        elif dist == "D3":
            amp = float(rng.uniform(0.35, 1.40)) * amp_scale
        else:
            amp = float(rng.uniform(0.20, 0.85)) * amp_scale
        events.append(DistEvent(t_start=float(t_start), duration=float(duration), dist=dist, amp=amp, freq=freq))
    return tuple(events)


def sample_instance_v2(
    pool: str,
    obj_id: int,
    t_hold: float = 15.0,
    n_events: int = 5,
    shift: str | None = None,
) -> InstanceV2:
    """Generate one deterministic InstanceV2 from (pool, obj_id, t_hold, n_events, shift)."""
    if pool not in SALT_V2:
        raise ValueError(f"Unknown pool: {pool}")
    if shift not in SHIFTS_V2:
        raise ValueError(f"Unknown shift: {shift}")
    shift_cfg = SHIFTS_V2[shift]

    rng = np.random.default_rng([SALT_V2[pool], int(obj_id)])
    family = FAMILIES_V2[int(rng.integers(0, len(FAMILIES_V2)))]
    material = MATERIAL_NAMES[int(rng.integers(0, len(MATERIAL_NAMES)))]
    mat_spec = MATERIALS[material]

    size = _sample_size(rng, family)
    # Fragile materials (M2, M3) skew lighter so physical feasible grip force exists for most objects.
    mass_hi = 0.45 if material == "M3_paper_foam" else (0.75 if material == "M2_plastic" else 1.00)
    mass = float(math.exp(rng.uniform(math.log(0.05), math.log(mass_hi))))

    mu_lo, mu_hi = mat_spec["mu_range"]
    mu = float(math.exp(rng.uniform(math.log(mu_lo), math.log(mu_hi))))

    p_contam = float(shift_cfg.get("p_contam", P_CONTAM))
    contaminated = bool(rng.random() < p_contam)
    if contaminated:
        mu = float(math.exp(rng.uniform(math.log(CONTAM_MU_RANGE[0]), math.log(CONTAM_MU_RANGE[1]))))
    if "mu_scale" in shift_cfg:
        mu = max(0.15, mu * float(shift_cfg["mu_scale"]))

    fc_lo, fc_hi = mat_spec["f_crush_range"]
    f_crush = float(rng.uniform(fc_lo, fc_hi))

    zext = size[-1]
    com = float(rng.uniform(-1.0, 1.0) * (0.5 if family == "F4" else 0.35) * zext)
    grasp_dz = float(rng.uniform(-0.25, 0.25) * zext)

    # Visual appearance jitter (same visual cluster even when contaminated).
    base_rgb = np.array(mat_spec["rgb_base"], dtype=np.float64)
    jitter = rng.uniform(-0.08, 0.08, size=3)
    rgb = np.clip(base_rgb + jitter, 0.05, 0.95)
    rgba = (float(rgb[0]), float(rgb[1]), float(rgb[2]), 1.0)
    texture_seed = int(rng.integers(0, 2**31 - 1))

    ev_rng = np.random.default_rng([SALT_V2[pool], int(obj_id), 991, int(round(t_hold * 10)), int(n_events)])
    amp_scale = float(shift_cfg.get("amp_scale", 1.0))
    events = _sample_events(ev_rng, t_hold=t_hold, n_events=n_events, amp_scale=amp_scale)

    return InstanceV2(
        pool=pool,
        obj_id=int(obj_id),
        family=family,
        material=material,
        contaminated=contaminated,
        size=size,
        mass=mass,
        mu=mu,
        f_crush=f_crush,
        com=com,
        grasp_dz=grasp_dz,
        rgba=rgba,
        texture_seed=texture_seed,
        events=events,
    )


def synthetic_material_prior(inst: InstanceV2, seed_offset: int = 0) -> VisionPriorOutput:
    """CPU-only calibrated visual prior proxy for Wave 1 smoke tests.

    Uses ONLY the visible material cluster statistics (never inst.mu, inst.contaminated, or inst.mass),
    so contaminated objects genuinely exhibit visual-tactile mismatch.
    """
    mat = MATERIALS[inst.material]
    mu_lo, mu_hi = mat["mu_range"]
    fc_lo, fc_hi = mat["f_crush_range"]
    rng = np.random.default_rng([SALT_V2[inst.pool], inst.obj_id, 404 + int(seed_offset)])

    log_mu_center = 0.5 * (math.log(mu_lo) + math.log(mu_hi))
    log_mu_half = 0.5 * (math.log(mu_hi) - math.log(mu_lo))
    # Add small realistic visual prediction noise around the material cluster mean.
    mu_vis = float(math.exp(log_mu_center + 0.20 * log_mu_half * rng.standard_normal()))
    # Wider uncertainty on ambiguous mid-range plastic/paper clusters.
    base_sigma = 0.22 if inst.material in ("M2_plastic", "M3_paper_foam") else 0.14
    sigma_log_mu = float(max(0.08, base_sigma + 0.04 * rng.standard_normal()))

    f_crush_hat = float(0.5 * (fc_lo + fc_hi) + 0.10 * (fc_hi - fc_lo) * rng.standard_normal())
    f_crush_safe = float(max(2.5, fc_lo * 0.92))
    return VisionPriorOutput(
        mu_vis=mu_vis,
        sigma_log_mu=sigma_log_mu,
        f_crush_hat=max(3.0, f_crush_hat),
        f_crush_safe=f_crush_safe,
    )

"""CertGrip 2.0 MuJoCo 3D simulator: tabletop-to-lift anti-crush preload, selective micro-slip probe, 15s hold, and RGB-D rendering.

Strictly preserves zero privileged leakage to controllers and preload: controllers and adaptive preload observe ONLY
100 Hz noisy tactile forces and optional micro-slip probe output. Ground-truth pose and contact forces are used
exclusively to evaluate slip/crush and physical feasibility.
"""
from __future__ import annotations

import math
import os
import time
import zlib

import mujoco
import numpy as np

from .controllers import BaseGripController
from .objects import MATERIALS, InstanceV2, half_width_v2

G = 9.81
DT = 0.002
CTL_STEPS = 5               # 100 Hz control / tactile readout
PAD_HALF = (0.004, 0.02, 0.03)
GRID = 8
F_START = 1.0
F_ACTUATOR_MAX = 80.0
T_CLOSE = 0.04              # 40 ms tabletop soft pad seating (gravity = 0)
T_LIFT_RAMP = 0.15          # 150 ms smooth gravity load transfer (tabletop -> airborne)
T_LIFT_HOLD = 0.10          # 100 ms post-lift tactile stabilization
T_PROBE_MAX = 0.25
RAMP_STEPS = int(0.02 / DT)    # 20 ms actuator force ramp
SETTLE_STEPS = int(0.05 / DT)  # 50 ms post-probe arrest/settle window
CRUSH_SPIKE_MULT = 1.15        # Single-step penalty spike threshold; sustained >=5 steps (10 ms) uses 1.0x
CRUSH_CONSEC_STEPS = 5         # Sustained quasi-static crush debounce (5 x 2 ms = 10 ms) to filter rigid-contact chatter

TAXEL_NOISE_V2 = {"mult": 0.05, "add": 0.004, "gain": 0.08}
PROBE_DETECTOR = {
    "floor_frac": 0.15,
    "floor_min_n": 0.25,
    "w": 6,
    "k": 8,
    "consec": 2,
    "slope_frac": 0.5,
    "r_arm": 0.08,
    "n_min": 1e-3,
}


def instance_seed_v2(inst: InstanceV2, tag: str) -> int:
    """Deterministic per-instance seed independent of Python hash randomization."""
    payload = f"{tag}|{inst.pool}|{inst.obj_id}|{inst.family}|{inst.material}|{inst.texture_seed}"
    return zlib.crc32(payload.encode())


def wrapped_angle_diff(a: float, b: float) -> float:
    """Shortest signed angular difference in [-pi, pi]."""
    return float(math.atan2(math.sin(a - b), math.cos(a - b)))


def build_xml_v2(inst: InstanceV2) -> str:
    """Build MuJoCo XML with procedural material texture, wrist camera, and 8x8x3 touch_grid sensors."""
    hw = half_width_v2(inst)
    mat = MATERIALS[inst.material]
    r1, g1, b1, _ = inst.rgba
    r2, g2, b2 = mat["rgb_alt"]

    if inst.family in ("F1", "F5"):
        geom = (
            f'<geom name="obj" type="box" size="{inst.size[0]} {inst.size[1]} {inst.size[2]}"'
            f' material="obj_mat" mass="{inst.mass}" friction="{inst.mu} 0.005 0.0001"/>'
        )
    elif inst.family == "F2":
        geom = (
            f'<geom name="obj" type="cylinder" size="{inst.size[0]} {inst.size[1]}" euler="0 0 0"'
            f' material="obj_mat" mass="{inst.mass}" friction="{inst.mu} 0.005 0.0001"/>'
        )
    elif inst.family == "F3":
        geom = (
            f'<geom name="obj" type="capsule" size="{inst.size[0]} {inst.size[1]}"'
            f' material="obj_mat" mass="{inst.mass}" friction="{inst.mu} 0.005 0.0001"/>'
        )
    elif inst.family == "F4":
        geom = (
            f'<geom name="obj" type="box" size="{inst.size[0]} {inst.size[1]} {inst.size[2]}"'
            f' material="obj_mat" mass="{0.5 * inst.mass}" friction="{inst.mu} 0.005 0.0001"/>'
            f'<geom name="obj2" type="sphere" size="{0.6 * inst.size[0]}" pos="0 0 {inst.size[2] * 0.8}"'
            f' material="obj_mat" mass="{0.5 * inst.mass}" contype="0" conaffinity="0"/>'
        )
    else:
        raise ValueError(f"Unknown family: {inst.family}")

    inertia = inst.mass * (hw**2 + 0.03**2) / 5.0
    inertial = f'<inertial pos="0 0 {inst.com}" mass="{inst.mass}" diaginertia="{inertia} {inertia} {inertia}"/>'
    px, py, pz = PAD_HALF
    gap = hw + px + 0.0005

    return f"""
<mujoco model="certgrip_v2">
  <option timestep="{DT}" cone="elliptic" impratio="10" gravity="0 0 -{G}" integrator="implicitfast"/>
  <default><geom solref="0.004 1" solimp="0.95 0.99 0.001" condim="6"/></default>
  <extension><plugin plugin="mujoco.sensor.touch_grid"/></extension>
  <asset>
    <texture name="obj_tex" type="2d" builtin="{mat['tex_builtin']}" width="64" height="64"
             rgb1="{r1:.4f} {g1:.4f} {b1:.4f}" rgb2="{r2:.4f} {g2:.4f} {b2:.4f}"/>
    <material name="obj_mat" texture="obj_tex" texrepeat="2 2"
              specular="{mat['specular']}" shininess="{mat['shininess']}" reflectance="{mat['reflectance']}"/>
    <material name="pad_mat" rgba="0.18 0.18 0.20 1.0" specular="0.1" shininess="0.1"/>
  </asset>
  <worldbody>
    <light name="key_light" pos="0 -0.40 1.10" dir="0 0.35 -0.94" diffuse="0.85 0.85 0.85" specular="0.3 0.3 0.3"/>
    <light name="fill_light" pos="0.35 -0.25 0.70" dir="-0.5 0.35 -0.4" diffuse="0.35 0.35 0.35"/>
    <camera name="wrist_cam" pos="0 -0.22 0.56" xyaxes="1 0 0 0 0.35 0.94" fovy="45"/>
    <body name="hand" mocap="true" pos="0 0 0.5">
      <body name="padL" pos="{-gap} 0 {-inst.grasp_dz}">
        <joint name="jL" type="slide" axis="1 0 0" damping="20" range="-0.05 0.05"/>
        <geom name="gL" type="box" size="{px} {py} {pz}" mass="0.05" material="pad_mat" friction="{inst.mu} 0.005 0.0001"/>
        <site name="sL" pos="{-6 * px} 0 0" euler="0 -90 0" size="0.001"/>
      </body>
      <body name="padR" pos="{gap} 0 {-inst.grasp_dz}">
        <joint name="jR" type="slide" axis="1 0 0" damping="20" range="-0.05 0.05"/>
        <geom name="gR" type="box" size="{px} {py} {pz}" mass="0.05" material="pad_mat" friction="{inst.mu} 0.005 0.0001"/>
        <site name="sR" pos="{6 * px} 0 0" euler="0 90 0" size="0.001"/>
      </body>
    </body>
    <body name="object" pos="0 0 0.5">
      <freejoint name="free"/>
      {inertial}
      {geom}
    </body>
  </worldbody>
  <actuator>
    <motor name="aL" joint="jL" gear="1" ctrlrange="0 200"/>
    <motor name="aR" joint="jR" gear="-1" ctrlrange="0 200"/>
  </actuator>
  <sensor>
    <plugin name="tL" plugin="mujoco.sensor.touch_grid" objtype="site" objname="sL">
      <config key="size" value="{GRID} {GRID}"/><config key="fov" value="80 80"/>
      <config key="gamma" value="0"/><config key="nchannel" value="3"/>
    </plugin>
    <plugin name="tR" plugin="mujoco.sensor.touch_grid" objtype="site" objname="sR">
      <config key="size" value="{GRID} {GRID}"/><config key="fov" value="80 80"/>
      <config key="gamma" value="0"/><config key="nchannel" value="3"/>
    </plugin>
  </sensor>
</mujoco>"""


def tangential_disp(dp: np.ndarray) -> float:
    """Displacement projected onto the pad plane (y, z); jaw-normal x excluded."""
    return float(np.linalg.norm(np.asarray(dp, dtype=np.float64)[1:]))


def init_renderer(model: mujoco.MjModel, height: int = 128, width: int = 128) -> mujoco.Renderer:
    """Initialize MuJoCo offscreen renderer; preserves existing MUJOCO_GL (set before import in Colab)."""
    try:
        return mujoco.Renderer(model, height=height, width=width)
    except Exception as first_err:  # pragma: no cover - depends on host GL libraries
        last_err: Exception = first_err
        for backend in ("egl", "osmesa"):
            os.environ["MUJOCO_GL"] = backend
            try:
                return mujoco.Renderer(model, height=height, width=width)
            except Exception as exc:
                last_err = exc
        raise RuntimeError(f"Failed to initialize MuJoCo offscreen renderer: {last_err}")


class SimV2:
    """CertGrip 2.0 MuJoCo physics simulator for a single InstanceV2."""

    def __init__(self, inst: InstanceV2, delta_t: float = 0.002, rot_t_deg: float = 3.0):
        self.inst = inst
        self.delta_t = float(delta_t)
        self.rot_t = math.radians(float(rot_t_deg))
        self.m = mujoco.MjModel.from_xml_string(build_xml_v2(inst))
        self.d = mujoco.MjData(self.m)
        self.obj = self.m.body("object").id
        self.hand_mocap = self.m.body("hand").mocapid[0]
        self.gL = self.m.geom("gL").id
        self.gR = self.m.geom("gR").id
        self.obj_geoms = {self.m.geom("obj").id}

    def _set_force(self, f_cmd: float) -> None:
        f_clamped = float(min(max(f_cmd, 0.0), F_ACTUATOR_MAX))
        self.d.ctrl[0] = f_clamped
        self.d.ctrl[1] = f_clamped

    def _hand_pos(self) -> np.ndarray:
        return self.d.mocap_pos[self.hand_mocap].copy()

    def _rel_pose(self) -> tuple[np.ndarray, float]:
        p = self.d.xpos[self.obj] - self._hand_pos()
        rot = self.d.xmat[self.obj].reshape(3, 3)
        ang = math.atan2(rot[2, 1], rot[2, 2])
        return p, float(ang)

    def _pad_contact(self) -> bool:
        c_l = c_r = False
        for i in range(self.d.ncon):
            c = self.d.contact[i]
            pair = {c.geom1, c.geom2}
            if pair & self.obj_geoms:
                c_l |= self.gL in pair
                c_r |= self.gR in pair
        return c_l and c_r

    def _true_normal_per_pad(self) -> float:
        """Mean true normal contact force across the two pads [N] for physical crush evaluation."""
        a = self.d.sensordata.reshape(2, 3, GRID, GRID)
        n_l = float(np.clip(a[0, 0], 0.0, None).sum())
        n_r = float(np.clip(a[1, 0], 0.0, None).sum())
        return 0.5 * (n_l + n_r)

    def _update_crush_state(self, n_true: float, crush_consec: int, crushed: bool) -> tuple[int, bool]:
        """Debounce brief MuJoCo rigid-contact chatter: crush if >=5 consecutive steps (10 ms) > f_crush or spike > 1.15x."""
        if n_true > self.inst.f_crush:
            crush_consec += 1
            if crush_consec >= CRUSH_CONSEC_STEPS or n_true > CRUSH_SPIKE_MULT * self.inst.f_crush:
                crushed = True
        else:
            crush_consec = 0
        return crush_consec, crushed

    def _noisy_forces(self, rng: np.random.Generator, gain: np.ndarray) -> tuple[float, float]:
        """Read noisy total normal force N [N] and total tangential load Ft [N] from 8x8x3 touch_grid."""
        a = self.d.sensordata.reshape(2, 3, GRID, GRID).copy()
        nz = TAXEL_NOISE_V2
        a = (
            a * gain[None, :, None, None] * np.exp(nz["mult"] * rng.standard_normal(a.shape))
            + nz["add"] * rng.standard_normal(a.shape)
        )
        n_tot = float(np.clip(a[:, 0], 0.0, None).sum())
        t_tot = float(sum(math.hypot(float(a[p, 1].sum()), float(a[p, 2].sum())) for p in range(2)))
        return n_tot, t_tot

    def _apply_events(self, t: float) -> None:
        self.d.xfrc_applied[self.obj] = 0.0
        inst = self.inst
        for ev in inst.events:
            if ev.t_start <= t < ev.t_start + ev.duration:
                tau = t - ev.t_start
                if ev.dist == "D1":
                    half = 0.5 * ev.duration
                    acc = ev.amp if tau < half else -ev.amp
                    self.d.xfrc_applied[self.obj, 2] += -inst.mass * acc
                elif ev.dist == "D2":
                    w = 2.0 * math.pi * ev.freq
                    self.d.xfrc_applied[self.obj, 2] += -inst.mass * (-ev.amp * w * w * math.sin(w * tau))
                elif ev.dist == "D3":
                    ramp = min(1.0, tau / 0.10)
                    self.d.xfrc_applied[self.obj, 1] += ev.amp * inst.mass * G * ramp
                elif ev.dist == "D4":
                    ramp = min(1.0, tau / 0.10)
                    self.d.xfrc_applied[self.obj, 2] += -ev.amp * inst.mass * G * ramp

    def render_rgbd(self, height: int = 128, width: int = 128) -> tuple[np.ndarray, np.ndarray]:
        """Render pre-grasp RGB (uint8 HxWx3) and Depth (float32 HxW) from wrist_cam."""
        mujoco.mj_resetData(self.m, self.d)
        mujoco.mj_forward(self.m, self.d)
        renderer = init_renderer(self.m, height=height, width=width)
        try:
            renderer.update_scene(self.d, camera="wrist_cam")
            rgb = np.asarray(renderer.render(), dtype=np.uint8).copy()
            renderer.enable_depth_rendering()
            renderer.update_scene(self.d, camera="wrist_cam")
            depth = np.asarray(renderer.render(), dtype=np.float32).copy()
        finally:
            renderer.close()
        return rgb, depth

    def adaptive_preload(
        self,
        f_cap: float,
        rng: np.random.Generator,
        gain: np.ndarray,
    ) -> dict:
        """Tabletop-to-lift progressive anti-crush preload driven strictly by 100 Hz noisy tactile forces.

        Phase 1a (T_CLOSE = 40 ms, gravity = 0): soft finger seating onto tabletop-supported object at F_START.
        Phase 1b (T_LIFT_RAMP = 150 ms + T_LIFT_HOLD = 100 ms): smooth gravity load transfer while ramping
        grip force strictly from noisy tangential/normal tactile readings up to f_cap (zero privileged pose).
        """
        f_lim = float(min(max(f_cap, F_START), F_ACTUATOR_MAX))
        impulse = 0.0
        max_n = 0.0
        crushed = False
        crush_consec = 0
        f_curr = F_START
        ft_static = 0.0

        n_close = int(round(T_CLOSE / DT))
        n_lift = int(round(T_LIFT_RAMP / DT))
        n_hold = int(round(T_LIFT_HOLD / DT))
        n_total_lift = n_lift + n_hold

        try:
            # Phase 1a: tabletop-supported soft pad seating (gravity = 0).
            self.m.opt.gravity[2] = 0.0
            for k in range(n_close):
                f_now = F_START * min(1.0, (k + 1) / max(1, RAMP_STEPS))
                self._set_force(f_now)
                mujoco.mj_step(self.m, self.d)
                impulse += f_now * DT
                n_true = self._true_normal_per_pad()
                max_n = max(max_n, n_true)
                crush_consec, crushed = self._update_crush_state(n_true, crush_consec, crushed)

            # Phase 1b: smooth lift-off (gravity ramps 0 -> -G) with pure tactile closed-loop preload.
            f_curr = F_START
            ft_peak = 0.0
            for step in range(n_total_lift):
                g_frac = min(1.0, (step + 1) / max(1, n_lift))
                self.m.opt.gravity[2] = -G * g_frac

                if step % CTL_STEPS == 0:
                    n_noisy, ft_noisy = self._noisy_forces(rng, gain)
                    ft_peak = max(ft_noisy, 0.90 * ft_peak)
                    ft_static = ft_noisy
                    # Conservative lift-off tracking: keep per-pad force >= 2.2 * Ft_peak (mu_safe ~ 0.23)
                    # and respond if tactile tangential/normal ratio climbs above 0.22.
                    f_tactile_req = 2.2 * ft_peak
                    if n_noisy < 0.4 or (ft_noisy / max(n_noisy, 0.1)) > 0.22:
                        f_curr = min(f_lim, max(f_curr * 1.15 + 0.25, f_tactile_req))
                    else:
                        f_curr = min(f_lim, max(f_curr, f_tactile_req))

                self._set_force(f_curr)
                mujoco.mj_step(self.m, self.d)
                impulse += f_curr * DT
                n_true = self._true_normal_per_pad()
                max_n = max(max_n, n_true)
                crush_consec, crushed = self._update_crush_state(n_true, crush_consec, crushed)

            _, ft_static = self._noisy_forces(rng, gain)
        finally:
            self.m.opt.gravity[2] = -G

        p_end, a_end = self._rel_pose()
        return {
            "F_preload": float(f_curr),
            "Ft_static_noisy": float(ft_static),
            "crushed": bool(crushed),
            "max_normal_n": float(max_n),
            "impulse_ns": float(impulse),
            "pad_contact": bool(self._pad_contact()),
            "p_ref": p_end,
            "a_ref": float(a_end),
        }

    def micro_slip_probe(
        self,
        f_start: float,
        ft_static_noisy: float,
        sigma_real: float,
        rng: np.random.Generator,
        gain: np.ndarray,
    ) -> dict:
        """Touch-only log-slope incipient-slip ramp-down probe with causal group-delay compensation."""
        c = PROBE_DETECTOR
        f_floor = max(c["floor_min_n"], c["floor_frac"] * f_start)
        f_floor = min(f_floor, f_start * 0.95)
        n_steps = int(T_PROBE_MAX / DT)
        s_step = math.log(max(f_start / f_floor, 1.01)) / n_steps
        lag_steps = (c["w"] // 2) + (c["k"] // 2) + c["consec"] - 1  # 8 steps (16 ms) causal filter group delay

        p_ref, _ = self._rel_pose()
        raw: list[float] = []
        hist: list[float] = []
        f_hist: list[float] = []
        onset: float | None = None
        f_now = float(f_start)
        run = 0
        impulse = 0.0
        max_n = 0.0
        crushed = False
        crush_consec = 0

        for k in range(n_steps):
            f_now = f_start * math.exp(-math.log(max(f_start / f_floor, 1.01)) * (k + 1) / n_steps)
            f_hist.append(float(f_now))
            self._set_force(f_now)
            mujoco.mj_step(self.m, self.d)
            impulse += f_now * DT
            n_true = self._true_normal_per_pad()
            max_n = max(max_n, n_true)
            crush_consec, crushed = self._update_crush_state(n_true, crush_consec, crushed)

            n_noisy, t_noisy = self._noisy_forces(rng, gain)
            if n_noisy < c["n_min"]:
                # Contact lost before incipient slip detection: do NOT treat as valid onset.
                break
            raw.append(math.log(max(t_noisy, 1e-9) / max(n_noisy, 1e-9)))
            w_slice = raw[-c["w"] :]
            hist.append(sum(w_slice) / len(w_slice))
            flat = (
                len(raw) >= c["w"] + c["k"]
                and hist[-1] > math.log(c["r_arm"])
                and (hist[-1] - hist[-1 - c["k"]]) < c["slope_frac"] * c["k"] * s_step
            )
            run = run + 1 if flat else 0
            if run >= c["consec"]:
                # Causal group-delay compensation along our own commanded ramp-down schedule (zero privileged info).
                onset = f_hist[max(0, k - lag_steps)]
                break

        p_end, _ = self._rel_pose()
        found = onset is not None
        f_onset_raw = float(onset if onset is not None else f_floor)
        eps = float(np.random.default_rng(instance_seed_v2(self.inst, "onset_eps")).standard_normal())
        f_onset_noisy = float(max(0.10, f_onset_raw * math.exp(float(sigma_real) * eps)))
        mu_hat_tac = float(min(max(ft_static_noisy / (2.0 * f_onset_noisy), 0.12), 2.0))

        return {
            "found": bool(found),
            "F_onset_raw": f_onset_raw,
            "F_onset_noisy": f_onset_noisy,
            "F_end": float(f_now),
            "mu_hat_tac": mu_hat_tac,
            "probe_impulse_ns": float(impulse),
            "probe_slip_mm": float(1000.0 * tangential_disp(p_end - p_ref)),
            "crushed": bool(crushed),
            "max_normal_n": float(max_n),
        }

    def run_episode(
        self,
        controller: BaseGripController,
        t_hold: float = 15.0,
        sigma_real: float = 0.20,
    ) -> dict:
        """Run full CertGrip 2.0 closed-loop episode: adaptive preload -> selective probe -> settle -> hold."""
        t0 = time.perf_counter()
        mujoco.mj_resetData(self.m, self.d)
        mujoco.mj_forward(self.m, self.d)

        rng = np.random.default_rng(instance_seed_v2(self.inst, "taxel"))
        gain = np.exp(TAXEL_NOISE_V2["gain"] * rng.standard_normal(3))
        gain[2] = gain[1]

        # 1. Tabletop-to-lift adaptive anti-crush preload
        pre = self.adaptive_preload(f_cap=controller.preload_cap(), rng=rng, gain=gain)
        total_impulse = pre["impulse_ns"]
        max_n = pre["max_normal_n"]
        crushed = pre["crushed"]
        crush_consec = 0
        f_curr = pre["F_preload"]
        ft_static = pre["Ft_static_noisy"]
        preload_lost = not pre["pad_contact"]

        # 2. Selective micro-slip probe
        do_probe = controller.decide_probe(ft_static_noisy=ft_static)
        probe_impulse = 0.0
        probe_res = None
        if do_probe and not preload_lost:
            probe_res = self.micro_slip_probe(
                f_start=f_curr,
                ft_static_noisy=ft_static,
                sigma_real=sigma_real,
                rng=rng,
                gain=gain,
            )
            probe_impulse = probe_res["probe_impulse_ns"]
            total_impulse += probe_impulse
            max_n = max(max_n, probe_res["max_normal_n"])
            crushed = crushed or probe_res["crushed"]
            f_curr = probe_res["F_end"]

        controller.on_probe_complete(probe_res=probe_res, sigma_real=sigma_real)

        # 3. Smooth 20 ms ramp to initial hold target + 50 ms post-probe arrest/settle window
        f_target, capped = controller.step_force(ft_static)
        if not preload_lost:
            for k in range(RAMP_STEPS):
                f_step = f_curr + (f_target - f_curr) * (k + 1) / RAMP_STEPS
                self._set_force(f_step)
                mujoco.mj_step(self.m, self.d)
                total_impulse += f_step * DT
                n_true = self._true_normal_per_pad()
                max_n = max(max_n, n_true)
                crush_consec, crushed = self._update_crush_state(n_true, crush_consec, crushed)
            f_curr = f_target

            for _ in range(SETTLE_STEPS):
                self._set_force(f_curr)
                mujoco.mj_step(self.m, self.d)
                total_impulse += f_curr * DT
                n_true = self._true_normal_per_pad()
                max_n = max(max_n, n_true)
                crush_consec, crushed = self._update_crush_state(n_true, crush_consec, crushed)

        # 4. Long-hold multi-pulse closed-loop phase
        ref_p, ref_a = self._rel_pose()
        n_hold_steps = int(round(t_hold / DT))
        if preload_lost:
            slip, reason = True, "preload_contact_lost"
        elif not self._pad_contact():
            slip, reason = True, "settle_contact_lost"
        else:
            slip, reason = False, ""

        force_sum = 0.0
        steps_run = 0
        from_f = f_curr
        ramp_k: int | None = None

        if not slip:
            for k in range(n_hold_steps):
                t_now = (k + 1) * DT
                self._apply_events(t_now)

                if k % CTL_STEPS == 0:
                    _, ft_noisy = self._noisy_forces(rng, gain)
                    new_target, step_capped = controller.step_force(ft_noisy)
                    capped = capped or step_capped
                    if abs(new_target - f_target) > 1e-4:
                        from_f = f_curr
                        f_target = new_target
                        ramp_k = 0

                if ramp_k is not None:
                    ramp_k += 1
                    f_curr = from_f + (f_target - from_f) * min(1.0, ramp_k / RAMP_STEPS)
                    if ramp_k >= RAMP_STEPS:
                        ramp_k = None

                self._set_force(f_curr)
                mujoco.mj_step(self.m, self.d)
                steps_run += 1
                force_sum += f_curr
                total_impulse += f_curr * DT

                n_true = self._true_normal_per_pad()
                max_n = max(max_n, n_true)
                crush_consec, crushed = self._update_crush_state(n_true, crush_consec, crushed)

                if k % CTL_STEPS == CTL_STEPS - 1:
                    p, a = self._rel_pose()
                    if tangential_disp(p - ref_p) > self.delta_t:
                        slip, reason = True, "translation"
                        break
                    if abs(wrapped_angle_diff(a, ref_a)) > self.rot_t:
                        slip, reason = True, "rotation"
                        break
                    if not self._pad_contact():
                        slip, reason = True, "contact_lost"
                        break

        self.d.xfrc_applied[self.obj] = 0.0
        controller.on_episode_end(slip=slip, crush=crushed)

        physically_feasible = bool((self.inst.mass * G / (2.0 * self.inst.mu)) <= self.inst.f_crush)
        mean_force = force_sum / max(1, steps_run)
        return {
            "arm": controller.name,
            "pool": self.inst.pool,
            "obj_id": self.inst.obj_id,
            "material": self.inst.material,
            "contaminated": self.inst.contaminated,
            "slip": bool(slip),
            "crush": bool(crushed),
            "reason": reason,
            "probed": bool(controller.probed),
            "probe_trigger_reason": str(getattr(controller, "probe_trigger_reason", "none")),
            "mu_true": float(self.inst.mu),
            "f_crush_true": float(self.inst.f_crush),
            "mu_vis": float(controller.prior.mu_vis),
            "sigma_log_mu": float(controller.prior.sigma_log_mu),
            "mu_hat_used": float(controller.mu_hat),
            "stratum": int(controller.stratum),
            "lambda_used": float(controller.lam),
            "mean_force_n": float(mean_force),
            "max_force_n": float(max_n),
            "total_impulse_ns": float(total_impulse),
            "probe_impulse_ns": float(probe_impulse),
            "capped_by_crush": bool(capped),
            "infeasible_flag": bool(capped),
            "physically_feasible": physically_feasible,
            "wall_sec": float(time.perf_counter() - t0),
        }

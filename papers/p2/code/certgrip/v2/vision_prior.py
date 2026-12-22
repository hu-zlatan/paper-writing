"""CertGrip 2.0 visual uncertainty prior: pluggable frozen RGB backbone (ResNet-18 or DINOv2 ViT-S/14) + 12-d Depth geometry + 5-seed heteroscedastic MLP.

Design constraints:
- Zero top-level PyTorch/torchvision imports so CPU-only CI runs cleanly without GPU packages.
- After GPU training, ensemble weights are exported as pure NumPy arrays (.npz), enabling fast,
  fork-safe multi-process MuJoCo rollouts with zero CUDA context overhead in worker processes.
- Strict zero-privileged-input contract at inference: consumes only 128x128 wrist RGB-D.
"""
from __future__ import annotations

import dataclasses
import math
import pathlib
from typing import Sequence

import numpy as np

from .objects import MATERIAL_NAMES, VisionPriorOutput, sample_instance_v2

SUPPORTED_BACKBONES: tuple[str, ...] = ("resnet18", "dinov2_vits14")
BACKBONE_RGB_DIMS: dict[str, int] = {
    "resnet18": 512,
    "dinov2_vits14": 384,
}
RGB_FEAT_DIM = 512
DEPTH_FEAT_DIM = 12
TOTAL_FEAT_DIM = RGB_FEAT_DIM + DEPTH_FEAT_DIM
LOGVAR_MIN = -6.0
LOGVAR_MAX = 0.0
BETA_NLL = 0.5


def expected_feat_dim(backbone: str = "resnet18") -> int:
    """Return total RGB+Depth feature dimension for a supported visual backbone."""
    if backbone not in BACKBONE_RGB_DIMS:
        raise ValueError(f"Unsupported backbone '{backbone}'. Expected one of {SUPPORTED_BACKBONES}")
    return int(BACKBONE_RGB_DIMS[backbone] + DEPTH_FEAT_DIM)


def _gelu_tanh_np(x: np.ndarray) -> np.ndarray:
    """Exact NumPy parity with PyTorch nn.GELU(approximate='tanh')."""
    c = math.sqrt(2.0 / math.pi)
    return 0.5 * x * (1.0 + np.tanh(c * (x + 0.044715 * (x ** 3))))


def extract_depth_geom_features(depth: np.ndarray) -> np.ndarray:
    """Extract 12-d foreground geometry statistics from a wrist_cam depth image (float32 HxW)."""
    d = np.asarray(depth, dtype=np.float32)
    if d.ndim != 2 or d.size == 0:
        return np.zeros(DEPTH_FEAT_DIM, dtype=np.float32)

    valid = np.isfinite(d) & (d > 0.02) & (d < 0.80)
    fg_ratio = float(valid.mean())
    if not np.any(valid):
        return np.zeros(DEPTH_FEAT_DIM, dtype=np.float32)

    fg_vals = d[valid]
    d_mean = float(np.mean(fg_vals))
    d_std = float(np.std(fg_vals))
    q10, q50, q90 = (float(v) for v in np.quantile(fg_vals, [0.10, 0.50, 0.90]))
    iqr = float(q90 - q10)

    ys, xs = np.nonzero(valid)
    h, w = d.shape
    bbox_h = float((ys.max() - ys.min() + 1) / max(1, h))
    bbox_w = float((xs.max() - xs.min() + 1) / max(1, w))
    aspect = float(np.clip(bbox_w / max(bbox_h, 1e-4), 0.1, 10.0))

    gy, gx = np.gradient(np.where(valid, d, d_mean))
    gmag = np.hypot(gx, gy)[valid]
    grad_mean = float(np.mean(gmag)) if gmag.size else 0.0
    grad_q90 = float(np.quantile(gmag, 0.90)) if gmag.size else 0.0

    feat = np.array(
        [fg_ratio, d_mean, d_std, q10, q50, q90, iqr, bbox_h, bbox_w, aspect, grad_mean, grad_q90],
        dtype=np.float32,
    )
    return np.nan_to_num(feat, nan=0.0, posinf=0.0, neginf=0.0).astype(np.float32)


def _validate_rgb_batch(rgb_batch: np.ndarray) -> np.ndarray:
    arr = np.asarray(rgb_batch, dtype=np.uint8)
    if arr.ndim == 3:
        arr = arr[None, ...]
    if arr.ndim != 4 or arr.shape[-1] != 3:
        raise ValueError(f"Expected rgb_batch shape (N, H, W, 3), got {arr.shape}")
    return arr


def extract_rgb_resnet18_features(
    rgb_batch: np.ndarray,
    device: str = "cuda",
    batch_size: int = 64,
) -> np.ndarray:
    """Extract frozen ImageNet ResNet-18 512-d pooled features from uint8 RGB images (N, H, W, 3)."""
    import torch
    import torchvision.models as tv_models

    arr = _validate_rgb_batch(rgb_batch)
    dev = torch.device(device if (device == "cpu" or torch.cuda.is_available()) else "cpu")
    weights = tv_models.ResNet18_Weights.DEFAULT
    backbone = tv_models.resnet18(weights=weights)
    backbone.fc = torch.nn.Identity()
    backbone.eval().to(dev)

    mean = torch.tensor([0.485, 0.456, 0.406], dtype=torch.float32, device=dev).view(1, 3, 1, 1)
    std = torch.tensor([0.229, 0.224, 0.225], dtype=torch.float32, device=dev).view(1, 3, 1, 1)

    feats = []
    with torch.no_grad():
        for start in range(0, len(arr), batch_size):
            chunk = arr[start : start + batch_size]
            x = torch.from_numpy(chunk).permute(0, 3, 1, 2).to(dev, dtype=torch.float32) / 255.0
            if x.shape[-2:] != (224, 224):
                x = torch.nn.functional.interpolate(x, size=(224, 224), mode="bilinear", align_corners=False)
            x = (x - mean) / std
            out = backbone(x)
            feats.append(out.detach().cpu().numpy().astype(np.float32))
    return np.concatenate(feats, axis=0)


def extract_rgb_dinov2_vits14_features(
    rgb_batch: np.ndarray,
    device: str = "cuda",
    batch_size: int = 64,
) -> np.ndarray:
    """Extract frozen DINOv2 ViT-S/14 384-d CLS features from uint8 RGB images (N, H, W, 3)."""
    import torch

    arr = _validate_rgb_batch(rgb_batch)
    dev = torch.device(device if (device == "cpu" or torch.cuda.is_available()) else "cpu")
    backbone = torch.hub.load("facebookresearch/dinov2", "dinov2_vits14", trust_repo=True)
    backbone.eval().to(dev)

    mean = torch.tensor([0.485, 0.456, 0.406], dtype=torch.float32, device=dev).view(1, 3, 1, 1)
    std = torch.tensor([0.229, 0.224, 0.225], dtype=torch.float32, device=dev).view(1, 3, 1, 1)

    feats = []
    with torch.no_grad():
        for start in range(0, len(arr), batch_size):
            chunk = arr[start : start + batch_size]
            x = torch.from_numpy(chunk).permute(0, 3, 1, 2).to(dev, dtype=torch.float32) / 255.0
            if x.shape[-2:] != (224, 224):
                x = torch.nn.functional.interpolate(x, size=(224, 224), mode="bicubic", align_corners=False)
            x = (x - mean) / std
            out = backbone(x)
            feats.append(out.detach().cpu().numpy().astype(np.float32))
    return np.concatenate(feats, axis=0)


def extract_rgb_features(
    rgb_batch: np.ndarray,
    backbone: str = "resnet18",
    device: str = "cuda",
    batch_size: int = 64,
) -> np.ndarray:
    """Dispatch RGB feature extraction to the requested frozen visual backbone."""
    if backbone == "resnet18":
        return extract_rgb_resnet18_features(rgb_batch, device=device, batch_size=batch_size)
    if backbone == "dinov2_vits14":
        return extract_rgb_dinov2_vits14_features(rgb_batch, device=device, batch_size=batch_size)
    raise ValueError(f"Unsupported backbone '{backbone}'. Expected one of {SUPPORTED_BACKBONES}")


def build_or_load_feature_cache(
    pool: str,
    obj_ids: Sequence[int],
    cache_path: pathlib.Path | str,
    shift: str | None = None,
    device: str = "cuda",
    height: int = 128,
    width: int = 128,
    t_hold: float = 15.0,
    n_events: int = 5,
    overwrite: bool = False,
    backbone: str = "resnet18",
) -> dict[str, np.ndarray]:
    """Render wrist RGB-D via MuJoCo EGL, extract (RGB + 12-d depth) features, and cache to .npz."""
    from .sim_v2 import SimV2

    if backbone not in BACKBONE_RGB_DIMS:
        raise ValueError(f"Unsupported backbone '{backbone}'. Expected one of {SUPPORTED_BACKBONES}")

    cpath = pathlib.Path(cache_path)
    if cpath.exists() and not overwrite:
        data = np.load(cpath, allow_pickle=False)
        loaded = {k: data[k] for k in data.files}
        exp_dim = expected_feat_dim(backbone)
        got_dim = int(loaded["features"].shape[1])
        if got_dim != exp_dim:
            raise ValueError(
                f"Feature cache {cpath} has dim={got_dim}, expected {exp_dim} for backbone='{backbone}'. "
                "Use a backbone-specific cache path or pass overwrite=True."
            )
        return loaded

    cpath.parent.mkdir(parents=True, exist_ok=True)
    rgbs = []
    depth_feats = []
    mus, f_crushes, contams, mat_ids, rgb_stds, fg_ratios = [], [], [], [], [], []
    mat_to_idx = {m: i for i, m in enumerate(MATERIAL_NAMES)}

    for oid in obj_ids:
        inst = sample_instance_v2(pool, int(oid), t_hold=t_hold, n_events=n_events, shift=shift)
        sim = SimV2(inst)
        rgb, depth = sim.render_rgbd(height=height, width=width)
        r_std = float(np.std(rgb))
        if r_std <= 1.0:
            raise RuntimeError(
                f"Degenerate black/flat RGB frame for pool={pool} oid={oid} (std={r_std:.3f}). "
                "Ensure MUJOCO_GL=egl is set before importing mujoco."
            )
        dfeat = extract_depth_geom_features(depth)
        rgbs.append(rgb)
        depth_feats.append(dfeat)
        mus.append(float(inst.mu))
        f_crushes.append(float(inst.f_crush))
        contams.append(bool(inst.contaminated))
        mat_ids.append(int(mat_to_idx[inst.material]))
        rgb_stds.append(r_std)
        fg_ratios.append(float(dfeat[0]))

    rgb_arr = np.stack(rgbs, axis=0)
    rgb_feats = extract_rgb_features(rgb_arr, backbone=backbone, device=device)
    depth_arr = np.stack(depth_feats, axis=0)
    features = np.concatenate([rgb_feats, depth_arr], axis=1).astype(np.float32)

    payload = {
        "features": features,
        "obj_ids": np.asarray(obj_ids, dtype=np.int64),
        "mu": np.asarray(mus, dtype=np.float32),
        "f_crush": np.asarray(f_crushes, dtype=np.float32),
        "contaminated": np.asarray(contams, dtype=bool),
        "material_idx": np.asarray(mat_ids, dtype=np.int64),
        "rgb_stds": np.asarray(rgb_stds, dtype=np.float32),
        "fg_ratios": np.asarray(fg_ratios, dtype=np.float32),
        "backbone": np.asarray([backbone]),
    }
    np.savez_compressed(cpath, **payload)
    return payload


@dataclasses.dataclass
class MemberWeights:
    """Pure-NumPy parameter snapshot of one heteroscedastic MLP member (dimension-agnostic)."""

    ln_w: np.ndarray
    ln_b: np.ndarray
    w1: np.ndarray
    b1: np.ndarray
    w2: np.ndarray
    b2: np.ndarray
    w3: np.ndarray
    b3: np.ndarray

    def forward_np(self, x: np.ndarray) -> np.ndarray:
        """Forward pass on shape (..., D) -> (..., 4) matching PyTorch eval() exactly."""
        arr = np.asarray(x, dtype=np.float32)
        mean = arr.mean(axis=-1, keepdims=True)
        var = ((arr - mean) ** 2).mean(axis=-1, keepdims=True)
        h = (arr - mean) / np.sqrt(var + 1e-5) * self.ln_w + self.ln_b
        h = _gelu_tanh_np(h @ self.w1.T + self.b1)
        h = _gelu_tanh_np(h @ self.w2.T + self.b2)
        out = h @ self.w3.T + self.b3
        return out.astype(np.float32)


def _train_one_member_torch(
    x_train: np.ndarray,
    y_mu_train: np.ndarray,
    y_c_train: np.ndarray,
    x_val: np.ndarray,
    y_mu_val: np.ndarray,
    y_c_val: np.ndarray,
    seed: int,
    epochs: int = 80,
    batch_size: int = 32,
    lr: float = 1e-3,
    weight_decay: float = 1e-4,
    patience: int = 12,
    device: str = "cuda",
) -> tuple[MemberWeights, float]:
    """Train one heteroscedastic MLP member with Gaussian NLL and export pure-NumPy weights."""
    import torch
    import torch.nn as nn

    torch.manual_seed(int(seed))
    dev = torch.device(device if (device == "cpu" or torch.cuda.is_available()) else "cpu")

    class _Head(nn.Module):
        def __init__(self, in_dim: int) -> None:
            super().__init__()
            self.ln = nn.LayerNorm(in_dim, eps=1e-5)
            self.fc1 = nn.Linear(in_dim, 128)
            self.act1 = nn.GELU(approximate="tanh")
            self.drop = nn.Dropout(0.10)
            self.fc2 = nn.Linear(128, 64)
            self.act2 = nn.GELU(approximate="tanh")
            self.fc3 = nn.Linear(64, 4)

        def forward(self, inp: torch.Tensor) -> torch.Tensor:
            h = self.ln(inp)
            h = self.drop(self.act1(self.fc1(h)))
            h = self.act2(self.fc2(h))
            return self.fc3(h)

    model = _Head(x_train.shape[1]).to(dev)
    with torch.no_grad():
        mu_var = max(float(np.var(y_mu_train)), 1e-3)
        c_var = max(float(np.var(y_c_train)), 1e-3)
        model.fc3.bias[0] = float(np.mean(y_mu_train))
        model.fc3.bias[1] = float(np.clip(math.log(mu_var), LOGVAR_MIN, LOGVAR_MAX))
        model.fc3.bias[2] = float(np.mean(y_c_train))
        model.fc3.bias[3] = float(np.clip(math.log(c_var), LOGVAR_MIN, LOGVAR_MAX))

    opt = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=weight_decay)

    xt = torch.from_numpy(x_train.astype(np.float32)).to(dev)
    yt_mu = torch.from_numpy(y_mu_train.astype(np.float32)).to(dev)
    yt_c = torch.from_numpy(y_c_train.astype(np.float32)).to(dev)

    xv = torch.from_numpy(x_val.astype(np.float32)).to(dev)
    yv_mu = torch.from_numpy(y_mu_val.astype(np.float32)).to(dev)
    yv_c = torch.from_numpy(y_c_val.astype(np.float32)).to(dev)

    def _nll(out: torch.Tensor, t_mu: torch.Tensor, t_c: torch.Tensor, beta: float = 0.0) -> torch.Tensor:
        m_mu = out[:, 0]
        lv_mu = torch.clamp(out[:, 1], LOGVAR_MIN, LOGVAR_MAX)
        m_c = out[:, 2]
        lv_c = torch.clamp(out[:, 3], LOGVAR_MIN, LOGVAR_MAX)
        l_mu = 0.5 * (lv_mu + ((t_mu - m_mu) ** 2) * torch.exp(-lv_mu))
        l_c = 0.5 * (lv_c + ((t_c - m_c) ** 2) * torch.exp(-lv_c))
        if beta > 0.0:
            l_mu = l_mu * torch.exp(beta * lv_mu.detach())
            l_c = l_c * torch.exp(beta * lv_c.detach())
        return (l_mu + l_c).mean()

    best_val = float("inf")
    best_state = None
    bad_epochs = 0
    rng = np.random.default_rng(int(seed))

    for _ in range(epochs):
        model.train()
        perm = rng.permutation(len(x_train))
        for start in range(0, len(perm), batch_size):
            idx = perm[start : start + batch_size]
            opt.zero_grad(set_to_none=True)
            loss = _nll(model(xt[idx]), yt_mu[idx], yt_c[idx], beta=BETA_NLL)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 5.0)
            opt.step()

        model.eval()
        with torch.no_grad():
            val_loss = float(_nll(model(xv), yv_mu, yv_c).item())
        if val_loss < best_val - 1e-5:
            best_val = val_loss
            best_state = {k: v.detach().cpu().numpy().copy() for k, v in model.state_dict().items()}
            bad_epochs = 0
        else:
            bad_epochs += 1
            if bad_epochs >= patience:
                break

    assert best_state is not None
    weights = MemberWeights(
        ln_w=best_state["ln.weight"].astype(np.float32),
        ln_b=best_state["ln.bias"].astype(np.float32),
        w1=best_state["fc1.weight"].astype(np.float32),
        b1=best_state["fc1.bias"].astype(np.float32),
        w2=best_state["fc2.weight"].astype(np.float32),
        b2=best_state["fc2.bias"].astype(np.float32),
        w3=best_state["fc3.weight"].astype(np.float32),
        b3=best_state["fc3.bias"].astype(np.float32),
    )
    return weights, best_val


class HeteroscedasticPriorEnsemble:
    """5-seed heteroscedastic visual prior ensemble with val-set variance & fragility calibration."""

    def __init__(
        self,
        members: list[MemberWeights],
        seeds: Sequence[int],
        mu_scale: float = 1.0,
        z_crush: float = 1.645,
        val_nlls: Sequence[float] = (),
        seed_mu_scales: Sequence[float] | None = None,
        seed_z_crushes: Sequence[float] | None = None,
        backbone: str = "resnet18",
    ) -> None:
        if not members:
            raise ValueError("HeteroscedasticPriorEnsemble requires at least 1 member")
        self.members = list(members)
        self.seeds = tuple(int(s) for s in seeds)
        self.mu_scale = float(mu_scale)
        self.z_crush = float(z_crush)
        self.val_nlls = tuple(float(v) for v in val_nlls)
        self.backbone = str(backbone)
        self.feat_dim = int(self.members[0].ln_w.shape[0])
        self.seed_mu_scales = (
            tuple(float(v) for v in seed_mu_scales)
            if seed_mu_scales is not None
            else tuple(self.mu_scale for _ in self.members)
        )
        self.seed_z_crushes = (
            tuple(float(v) for v in seed_z_crushes)
            if seed_z_crushes is not None
            else tuple(self.z_crush for _ in self.members)
        )

    @classmethod
    def fit(
        cls,
        x_train: np.ndarray,
        mu_train: np.ndarray,
        f_crush_train: np.ndarray,
        x_val: np.ndarray,
        mu_val: np.ndarray,
        f_crush_val: np.ndarray,
        seeds: Sequence[int] = (0, 1, 2, 3, 4),
        epochs: int = 80,
        batch_size: int = 32,
        lr: float = 1e-3,
        device: str = "cuda",
        backbone: str = "resnet18",
    ) -> "HeteroscedasticPriorEnsemble":
        y_mu_tr = np.log(np.clip(mu_train, 0.05, 2.0)).astype(np.float32)
        y_c_tr = np.log(np.clip(f_crush_train, 1.0, 100.0)).astype(np.float32)
        y_mu_va = np.log(np.clip(mu_val, 0.05, 2.0)).astype(np.float32)
        y_c_va = np.log(np.clip(f_crush_val, 1.0, 100.0)).astype(np.float32)

        members: list[MemberWeights] = []
        val_nlls: list[float] = []
        for s in seeds:
            w, vn = _train_one_member_torch(
                x_train, y_mu_tr, y_c_tr, x_val, y_mu_va, y_c_va,
                seed=int(s), epochs=epochs, batch_size=batch_size, lr=lr, device=device,
            )
            members.append(w)
            val_nlls.append(vn)

        ens = cls(members=members, seeds=seeds, val_nlls=val_nlls, backbone=backbone)
        ens.calibrate_on_val(x_val, mu_val, f_crush_val)
        return ens

    def _raw_member_stats(self, x: np.ndarray, seed_idx: int | None = None) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        arr = np.asarray(x, dtype=np.float32)
        squeeze = arr.ndim == 1
        if squeeze:
            arr = arr[None, :]
        selected = [self.members[seed_idx]] if seed_idx is not None else self.members
        outs = np.stack([m.forward_np(arr) for m in selected], axis=0)
        m_mu = outs[:, :, 0]
        v_mu = np.exp(np.clip(outs[:, :, 1], LOGVAR_MIN, LOGVAR_MAX))
        m_c = outs[:, :, 2]
        v_c = np.exp(np.clip(outs[:, :, 3], LOGVAR_MIN, LOGVAR_MAX))

        mean_mu = m_mu.mean(axis=0)
        tot_var_mu = v_mu.mean(axis=0) + m_mu.var(axis=0)
        mean_c = m_c.mean(axis=0)
        tot_var_c = v_c.mean(axis=0) + m_c.var(axis=0)
        if squeeze:
            return mean_mu[0], np.sqrt(tot_var_mu[0]), mean_c[0], np.sqrt(tot_var_c[0])
        return mean_mu, np.sqrt(tot_var_mu), mean_c, np.sqrt(tot_var_c)

    def calibrate_on_val(self, x_val: np.ndarray, mu_val: np.ndarray, f_crush_val: np.ndarray) -> dict[str, float]:
        """Calibrate uncertainty temperature scale (mu_scale) and 90%-quantile crush safety factor (z_crush)."""
        y_mu = np.log(np.clip(mu_val, 0.05, 2.0))
        y_c = np.log(np.clip(f_crush_val, 1.0, 100.0))
        mean_mu, std_mu, mean_c, std_c = self._raw_member_stats(x_val)

        z2_mu = ((y_mu - mean_mu) / np.clip(std_mu, 1e-3, None)) ** 2
        self.mu_scale = float(np.clip(math.sqrt(float(np.mean(z2_mu))), 0.5, 3.0))

        over_z_c = (mean_c - y_c) / np.clip(std_c, 1e-3, None)
        q90 = float(np.quantile(over_z_c, 0.90))
        self.z_crush = float(np.clip(q90, 1.28, 2.50))

        s_mus, s_zs = [], []
        for idx in range(len(self.members)):
            sm_mu, ss_mu, sm_c, ss_c = self._raw_member_stats(x_val, seed_idx=idx)
            sz2 = ((y_mu - sm_mu) / np.clip(ss_mu, 1e-3, None)) ** 2
            s_mus.append(float(np.clip(math.sqrt(float(np.mean(sz2))), 0.5, 3.0)))
            sover = (sm_c - y_c) / np.clip(ss_c, 1e-3, None)
            s_zs.append(float(np.clip(float(np.quantile(sover, 0.90)), 1.28, 2.50)))
        self.seed_mu_scales = tuple(s_mus)
        self.seed_z_crushes = tuple(s_zs)
        return {"mu_scale": self.mu_scale, "z_crush": self.z_crush}

    def predict_prior(self, feat: np.ndarray, seed_idx: int | None = None) -> VisionPriorOutput:
        """Predict VisionPriorOutput from a D-dim RGB-D feature vector (zero privileged labels)."""
        arr_check = np.asarray(feat, dtype=np.float32)
        if arr_check.shape[-1] != self.feat_dim:
            raise ValueError(
                f"Expected feature dim={self.feat_dim} for backbone='{self.backbone}', got {arr_check.shape[-1]}"
            )
        mean_mu, std_mu, mean_c, std_c = self._raw_member_stats(arr_check, seed_idx=seed_idx)
        m_scale = self.seed_mu_scales[seed_idx] if seed_idx is not None else self.mu_scale
        z_c = self.seed_z_crushes[seed_idx] if seed_idx is not None else self.z_crush
        mu_vis = float(np.clip(math.exp(float(mean_mu)), 0.10, 1.50))
        sigma_log_mu = float(np.clip(m_scale * float(std_mu), 0.05, 1.00))
        f_crush_hat = float(np.clip(math.exp(float(mean_c)), 2.5, 65.0))
        f_crush_safe = float(np.clip(math.exp(float(mean_c) - z_c * float(std_c)), 2.5, f_crush_hat))
        return VisionPriorOutput(
            mu_vis=mu_vis,
            sigma_log_mu=sigma_log_mu,
            f_crush_hat=f_crush_hat,
            f_crush_safe=f_crush_safe,
        )

    def val_diagnostics(self, x_val: np.ndarray, mu_val: np.ndarray, f_crush_val: np.ndarray) -> dict[str, float]:
        """Compute pure-NumPy validation diagnostics for quick health check (zero PyTorch required)."""
        x_arr = np.asarray(x_val, dtype=np.float32)
        if x_arr.size == 0:
            return {}
        mu_arr = np.asarray(mu_val, dtype=np.float64)
        fc_arr = np.asarray(f_crush_val, dtype=np.float64)
        mean_mu, std_mu, mean_c, std_c = self._raw_member_stats(x_arr)
        mu_pred = np.clip(np.exp(mean_mu), 0.10, 1.50)
        fc_hat = np.clip(np.exp(mean_c), 2.5, 65.0)
        fc_safe = np.clip(np.exp(mean_c - self.z_crush * std_c), 2.5, fc_hat)
        return {
            "mu_vis_mae": round(float(np.mean(np.abs(mu_pred - mu_arr))), 4),
            "f_crush_hat_median": round(float(np.median(fc_hat)), 3),
            "f_crush_safe_median": round(float(np.median(fc_safe)), 3),
            "sigma_mu_median": round(float(np.median(self.mu_scale * std_mu)), 4),
            "sigma_c_median": round(float(np.median(std_c)), 4),
            "crush_safe_coverage_val": round(float(np.mean(fc_safe <= fc_arr)), 4),
        }

    def predict_single_seed(self, seed_idx: int, feat: np.ndarray) -> VisionPriorOutput:
        """Predict using one ensemble member (for 5-seed evaluation reporting mean +/- std)."""
        return self.predict_prior(feat, seed_idx=int(seed_idx))

    def save(self, path: pathlib.Path | str) -> None:
        out = pathlib.Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        arrays: dict[str, np.ndarray] = {
            "n_members": np.asarray([len(self.members)], dtype=np.int64),
            "seeds": np.asarray(self.seeds, dtype=np.int64),
            "mu_scale": np.asarray([self.mu_scale], dtype=np.float64),
            "z_crush": np.asarray([self.z_crush], dtype=np.float64),
            "seed_mu_scales": np.asarray(self.seed_mu_scales, dtype=np.float64),
            "seed_z_crushes": np.asarray(self.seed_z_crushes, dtype=np.float64),
            "val_nlls": np.asarray(self.val_nlls, dtype=np.float64),
            "backbone": np.asarray([self.backbone]),
        }
        for i, m in enumerate(self.members):
            for field in ("ln_w", "ln_b", "w1", "b1", "w2", "b2", "w3", "b3"):
                arrays[f"m{i}_{field}"] = getattr(m, field)
        np.savez_compressed(out, **arrays)

    @classmethod
    def load(cls, path: pathlib.Path | str) -> "HeteroscedasticPriorEnsemble":
        data = np.load(pathlib.Path(path), allow_pickle=False)
        n_m = int(data["n_members"][0])
        members = []
        for i in range(n_m):
            members.append(
                MemberWeights(
                    ln_w=data[f"m{i}_ln_w"],
                    ln_b=data[f"m{i}_ln_b"],
                    w1=data[f"m{i}_w1"],
                    b1=data[f"m{i}_b1"],
                    w2=data[f"m{i}_w2"],
                    b2=data[f"m{i}_b2"],
                    w3=data[f"m{i}_w3"],
                    b3=data[f"m{i}_b3"],
                )
            )
        backbone = str(data["backbone"][0]) if "backbone" in data.files else "resnet18"
        return cls(
            members=members,
            seeds=data["seeds"].tolist(),
            mu_scale=float(data["mu_scale"][0]),
            z_crush=float(data["z_crush"][0]),
            val_nlls=data["val_nlls"].tolist(),
            seed_mu_scales=data["seed_mu_scales"].tolist() if "seed_mu_scales" in data.files else None,
            seed_z_crushes=data["seed_z_crushes"].tolist() if "seed_z_crushes" in data.files else None,
            backbone=backbone,
        )

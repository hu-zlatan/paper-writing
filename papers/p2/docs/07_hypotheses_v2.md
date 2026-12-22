# Stage 8 — CertGrip 2.0 Hypotheses & Method Specification (PIVOT v4 -> v5)

> Frozen on 2026-12-15. Target venue: **CoRL 2027** (fallbacks: IEEE RA-L, TMLR).
> Supersedes the v1–v4 diagnostic framing ("When does a friction-onset probe pay off?") with an algorithmic, deployable, fragility-aware visuotactile grip-control framework.

## 1. Core Architectural Innovations
1. **Uncertainty-Aware Visual Friction Priors & Selective Visuotactile Probing**:
   - A 5-seed heteroscedastic visual ensemble trained on MuJoCo-rendered RGB-D observations outputs calibrated friction and fragility priors $(\hat{\mu}_{\text{vis}}, \sigma_{\text{vis}}, \hat{F}_{\text{crush}}^{\text{safe}})$.
   - A low-force micro-slip probe is triggered **selectively** only when visual uncertainty exceeds $\tau_u$ or the estimated grip force approaches the fragility ceiling ($\text{margin\_ratio} > \tau_f$). When probed, tactile friction $\hat{\mu}_{\text{tac}}$ is fused with $\hat{\mu}_{\text{vis}}$ via inverse-variance log-normal weighting anchored to real sensor noise $\sigma_{\text{real}}$.
2. **Risk-Stratified, Replay-Free Online Conformal Control (`MondrianDtACI`) under Fragility Feasibility Capping**:
   - Eliminates both offline MuJoCo replay (`bisect_fstar`) and privileged inputs (true mass $m$, disturbance class $d$, future acceleration $a_{\text{cmd}}$).
   - Drives real-time grip force strictly from 100 Hz noisy tangential force $\tilde{F}_t^{\text{eff}}(t)$:
     $$F_n(t) = \min\!\left(\hat{F}_{\text{crush}}^{\text{safe}},\; \max\!\left(F_{\min},\; \frac{\lambda_{k}^{(t)} \tilde{F}_t^{\text{eff}}(t)}{2 \hat{\mu}_{\text{fused}}}\right)\right)$$
   - Maintains $K=3$ friction strata with per-stratum DtACI expert aggregation ($O(K|\mathcal{E}|)$ memory, zero replay) and fragility anti-windup (skipping upward updates when `capped_by_crush and slip`).

## 2. Falsifiable Hypotheses (Pre-Registered)
- **H1 (Low-Friction Conditional Coverage)**: On `id_v2` test and `shift_v2` streams ($\alpha=0.10$), `CertGrip2` keeps lowest-$\hat{\mu}$ tercile slip rate $\le \alpha + 0.02$, significantly outperforming `CG2-Marginal` and `Khamis2021` (Holm-corrected paired bootstrap $p < 0.05$).
- **H2 (Fragility Preservation & Long-Hold Impulse Efficiency)**: Over 15 s repeated 5-pulse holds, `CertGrip2` achieves significantly lower crush rate than `FixedConservative` and `Khamis2021`, lower total force-time impulse than `CG2-AlwaysProbe`, and probe break-even time $< 3\text{ s}$.
- **H3 (Selective Probing Net Gain under Contamination)**: Under 20% visual contamination, `CertGrip2` triggers probing on $\le 45\%$ of grasps while reducing contaminated-subset slip and crush rates vs `CG2-NoProbe` and cutting probe impulse by $\ge 50\%$ vs `CG2-AlwaysProbe`.
- **H4 (Replay-Free Drift Adaptation & Overshoot Suppression)**: Under sudden distribution shifts (`S1_low_mu`, `S2_high_contam`, `S3_strong_dist`), `MondrianDtACI` reduces transient-window (first 150 post-shift steps) slip overshoot vs fixed-step OQT and converges to $\alpha \pm 0.02$ in steady state.
- **H5 (Real-Sensor Grounding & Trajectory Transfer)**: H1–H3 hold under Sparsh-calibrated $\sigma_{\text{real}}$; on Zenha et al. (IROS 2021) real UR5 grasp force streams, `MondrianDtACI` achieves lower worst-stratum coverage error than `MarginalDtACI` and `Khamis2021`.

## 3. Honest Scope & Non-Claims
- Physical closed-loop grasping is evaluated in 3D MuJoCo with procedural material textures and realistic sensor/actuator noise; real-world evidence consists of (a) Sparsh TacBench sensor noise calibration and (b) Zenha IROS 2021 offline real-trajectory online-calibration replay, NOT physical robot hardware deployment.

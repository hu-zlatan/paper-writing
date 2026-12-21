# Data · paper 2 (CertGrip 2.0)

## 1. Procedural 3D MuJoCo Objects & Multi-Pulse Episodes
- Generated deterministically by `papers/p2/code/certgrip/v2/objects.py` (`id_v2`, `shift_v2`, `pilot_v2` pools; 4 material appearance clusters with overlapping friction bands, fragility thresholds `f_crush`, and 20% visual-contamination rate).
- Legacy v1–v4 procedural pools remain unchanged in `papers/p2/code/certgrip/data.py`.

## 2. External Real-World Tactile & Force Datasets (CertGrip 2.0)

### A. Meta AI Sparsh / TacBench Force-Slip Datasets (for calibrating real sensor onset error `sigma_real`)
- **GelSight Mini**: https://huggingface.co/datasets/facebook/gelsight-force-estimation
- **DIGIT**: https://huggingface.co/datasets/facebook/digit-force-estimation
- **Reference Code**: https://github.com/facebookresearch/sparsh
- **License**: `CC-BY-NC-4.0` (academic research compliant).
- **Modalities & Fields**: Paired tactile RGB images and synchronized 3-axis normal/shear force ground truth (ATI Nano17, normal load up to 3 N, 2 mm shear sliding), stored per sliding trajectory in `dataset_slip_forces.pkl` with `{0: no_slip, 1: slip}` labels.
- **Role & Stated Limitation**: Used to empirically calibrate real-world visuotactile friction-ratio estimation noise `sigma_real` (replacing the ungrounded v4 assumption `sigma = 0.2`). Because TacBench slip labels are derived indirectly via the friction cone method under <= 3 N loads, this source is NOT claimed as a full physical grasp deployment benchmark.

### B. UR5 In-the-Wild Distributed Force Slip Dataset (for replay-free online calibration on real grasp trajectories)
- **Repository**: https://github.com/ARQ-CRISP/slip_detection_dataset_2021
- **Citation**: Zenha, R., Denoun, B., Coppola, C., & Jamone, L., "Tactile Slip Detection in the Wild Leveraging Distributed Sensing of both Normal and Shear Forces," IEEE/RSJ IROS 2021 (DOI: `10.1109/IROS51168.2021.9636602`).
- **License**: `BSD-3-Clause`.
- **Modalities & Fields**: HDF5 trajectories of autonomous UR5 + EZGripper pick-and-place grasps (3 poses x 10 trials = 30 grasps per object) with synchronized distributed normal and shear force readings.
- **Role & Stated Limitation**: Used for sequential offline trajectory replay to evaluate `MondrianDtACI` vs `MarginalDtACI` vs `Khamis2021` on real robotic force streams without historical replay buffers.

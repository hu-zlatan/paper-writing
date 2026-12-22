# Colab L4 Notebooks · CertGrip 2.0 (Wave 2)

## Execution Order (Hybrid CPU + Colab L4 Protocol)

1. **`01_pilot_l4_5min.ipynb`** (Budget ceiling: **<= 3 CU**, expected **3–5 min** on L4):
   - Verifies L4 GPU + headless `MUJOCO_GL=egl` rendering on `pilot_v2` (40 objects, non-black RGB & valid depth).
   - Trains a 1-seed ResNet-18 heteroscedastic prior smoke test.
   - Downloads lightweight Sparsh/TacBench `dataset_slip_forces.pkl` (~4–20 MB) to empirically calibrate `sigma_real` with 95% bootstrap CI, and inspects Zenha IROS 2021 UR5 HDF5 schema if mounted/cloned.
   - Syncs `wave2_pilot_report.json` to `MyDrive/AI_Bridge/Auto_Paper/wave2_outputs/pilot/` and **unconditionally calls `runtime.unassign()`** in a `finally:` block.
2. **`02_full_certgrip2_l4.ipynb`** (Budget ceiling: **<= 20 CU**, expected **45–75 min** on L4):
   - Run **only after** `01_pilot_l4_5min.ipynb` passes all pilot gates.
   - Extracts & caches 524-d RGB-D features for `id_v2` (1100) + `shift_v2` (3 x 600), trains the 5-seed `HeteroscedasticPriorEnsemble`, and runs `run_id_v2`, `run_shift_v2`, and `run_hold_ablation` with JSONL checkpoint resumption.
   - Syncs all outputs to `MyDrive/AI_Bridge/Auto_Paper/wave2_outputs/full/` and **unconditionally calls `runtime.unassign()`**.

## Hard Rules
- Never remove `%env MUJOCO_GL=egl` from Cell 1 (must execute before any `import mujoco`).
- Never remove `finally: runtime.unassign()` (prevents idle CU drain).
- Only read/write `MyDrive/AI_Bridge/Auto_Paper/` on Google Drive.

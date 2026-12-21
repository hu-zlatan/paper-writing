"""CertGrip 2.0 package (papers/p2/code/certgrip/v2/)."""
from __future__ import annotations

CERTGRIP_V2_VERSION = "2.0.0-alpha"

from .conformal_v2 import (
    DtACIConfig,
    MondrianDtACI,
    compute_grip_force,
    fit_quantile_edges,
    fuse_friction_log_normal,
    should_probe_gate,
)
from .controllers import (
    ALL_ARMS,
    BaseGripController,
    CG2AlwaysProbeController,
    CG2MarginalController,
    CG2NoProbeController,
    CertGrip2Controller,
    FixedConservativeController,
    Khamis2021Controller,
    make_controller,
)
from .objects import (
    CONTAM_MU_RANGE,
    DISTS_V2,
    FAMILIES_V2,
    MATERIALS,
    P_CONTAM,
    POOLS_V2,
    DistEvent,
    InstanceV2,
    VisionPriorOutput,
    half_width_v2,
    sample_instance_v2,
    split_of_v2,
    synthetic_material_prior,
)

__all__ = [
    "ALL_ARMS",
    "BaseGripController",
    "CERTGRIP_V2_VERSION",
    "CG2AlwaysProbeController",
    "CG2MarginalController",
    "CG2NoProbeController",
    "CONTAM_MU_RANGE",
    "CertGrip2Controller",
    "DISTS_V2",
    "DistEvent",
    "DtACIConfig",
    "FAMILIES_V2",
    "FixedConservativeController",
    "InstanceV2",
    "Khamis2021Controller",
    "MATERIALS",
    "MondrianDtACI",
    "P_CONTAM",
    "POOLS_V2",
    "VisionPriorOutput",
    "compute_grip_force",
    "fit_quantile_edges",
    "fuse_friction_log_normal",
    "half_width_v2",
    "make_controller",
    "sample_instance_v2",
    "should_probe_gate",
    "split_of_v2",
    "synthetic_material_prior",
]

"""Public facade for welford_scaler_ops: online robust scaling, batch invariance, and OOD checks."""

from grain_silo_feats.welford_scaler_ops.contracts import (
    BatchSiloInput,
    CalibrationSnapshot,
    ScaledSiloFeatureVector,
    WelfordColumnStats,
)
from grain_silo_feats.welford_scaler_ops.service import WelfordScalerService

__all__ = [
    "BatchSiloInput",
    "CalibrationSnapshot",
    "ScaledSiloFeatureVector",
    "WelfordColumnStats",
    "WelfordScalerService",
]

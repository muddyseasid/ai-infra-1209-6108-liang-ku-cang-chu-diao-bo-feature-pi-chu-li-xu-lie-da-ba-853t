"""Data contracts for Welford online scaling, batch-invariant assembly, and OOD detection."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from grain_silo_feats.schema_bridge_v1v2.contracts import BridgedSiloFeatures


@dataclass(frozen=True)
class WelfordColumnStats:
    """Numerically stable online mean and variance statistics for one feature column."""

    feature_name: str
    count: int
    mean: float
    m2: float
    variance: float
    std: float
    is_constant_column: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "feature_name": self.feature_name,
            "count": self.count,
            "mean": round(self.mean, 8),
            "variance": round(self.variance, 10),
            "std": round(self.std, 8),
            "is_constant_column": self.is_constant_column,
        }


@dataclass(frozen=True)
class CalibrationSnapshot:
    """Digest-bound calibration statistics across canonical silo feature columns."""

    schema_digest: str
    contract_version: str
    columns: dict[str, WelfordColumnStats]

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_digest": self.schema_digest,
            "contract_version": self.contract_version,
            "columns": {name: col.as_dict() for name, col in sorted(self.columns.items())},
        }


@dataclass(frozen=True)
class BatchSiloInput:
    """Single element in a mixed-length padded feature assembly batch."""

    bridged: BridgedSiloFeatures | None
    is_padding: bool = False
    auxiliary_temp_readings: tuple[float, ...] = ()
    auxiliary_mask: tuple[bool, ...] = ()


@dataclass(frozen=True)
class ScaledSiloFeatureVector:
    """Standardized feature vector with OOD energy diagnostics and clipped values."""

    silo_id: str
    depot_id: str
    contract_version: str
    schema_digest: str
    raw_z_scores: dict[str, float]
    clipped_z_scores: dict[str, float]
    constant_columns: tuple[str, ...]
    ood_energy: float
    ood_energy_limit: float
    ood_flagged: bool
    ood_reasons: tuple[str, ...]
    auxiliary_temp_mean: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "silo_id": self.silo_id,
            "depot_id": self.depot_id,
            "contract_version": self.contract_version,
            "schema_digest": self.schema_digest,
            "raw_z_scores": {k: round(v, 6) for k, v in self.raw_z_scores.items()},
            "clipped_z_scores": {k: round(v, 6) for k, v in self.clipped_z_scores.items()},
            "constant_columns": list(self.constant_columns),
            "ood_energy": round(self.ood_energy, 6),
            "ood_energy_limit": round(self.ood_energy_limit, 6),
            "ood_flagged": self.ood_flagged,
            "ood_reasons": list(self.ood_reasons),
            "auxiliary_temp_mean": (
                None if self.auxiliary_temp_mean is None else round(self.auxiliary_temp_mean, 6)
            ),
        }

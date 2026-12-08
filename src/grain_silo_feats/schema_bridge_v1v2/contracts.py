"""Data contracts for bidirectional v1/v2 grain silo feature schema adaptation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


CANONICAL_FEATURE_ORDER: tuple[str, ...] = (
    "grain_temp_c",
    "moisture_pct",
    "pest_per_kg",
    "stock_tons",
)


@dataclass(frozen=True)
class CanonicalSiloMetrics:
    """Version-neutral canonical grain silo metrics (C, %, head/kg, metric tons)."""

    silo_id: str
    depot_id: str
    grain_temp_c: float
    moisture_pct: float
    pest_per_kg: float
    stock_tons: float
    source_version: str = "v1"
    moisture_source: str = "sensor_only"

    def feature_vector(self) -> tuple[float, float, float, float]:
        return (
            self.grain_temp_c,
            self.moisture_pct,
            self.pest_per_kg,
            self.stock_tons,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "silo_id": self.silo_id,
            "depot_id": self.depot_id,
            "grain_temp_c": round(self.grain_temp_c, 6),
            "moisture_pct": round(self.moisture_pct, 6),
            "pest_per_kg": round(self.pest_per_kg, 6),
            "stock_tons": round(self.stock_tons, 6),
            "source_version": self.source_version,
            "moisture_source": self.moisture_source,
        }


@dataclass(frozen=True)
class CompiledBridgePlan:
    """Cached field-mapping, unit-scaling, and bucket-edge plan bound to schema_digest."""

    contract_version: str
    schema_digest: str
    field_names: dict[str, str]
    moisture_from_canonical_factor: float
    stock_from_canonical_factor: float
    temp_bucket_edges: tuple[float, ...]
    moisture_bucket_edges: tuple[float, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "schema_digest": self.schema_digest,
            "field_names": dict(self.field_names),
            "moisture_from_canonical_factor": self.moisture_from_canonical_factor,
            "stock_from_canonical_factor": self.stock_from_canonical_factor,
            "temp_bucket_edges": list(self.temp_bucket_edges),
            "moisture_bucket_edges": list(self.moisture_bucket_edges),
        }


@dataclass(frozen=True)
class BridgedSiloFeatures:
    """Feature record materialized under a specific target contract version and digest."""

    silo_id: str
    depot_id: str
    target_version: str
    schema_digest: str
    canonical: CanonicalSiloMetrics
    external_fields: dict[str, Any]
    temp_bucket: int
    moisture_bucket: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "silo_id": self.silo_id,
            "depot_id": self.depot_id,
            "target_version": self.target_version,
            "schema_digest": self.schema_digest,
            "canonical": self.canonical.as_dict(),
            "external_fields": dict(self.external_fields),
            "temp_bucket": self.temp_bucket,
            "moisture_bucket": self.moisture_bucket,
        }

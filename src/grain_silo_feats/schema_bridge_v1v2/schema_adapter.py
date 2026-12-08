"""Bidirectional v1/v2 field renaming, unit conversion, and bucket boundary mapping."""

from __future__ import annotations

import bisect
from typing import Any

from grain_silo_feats.contract_registry.contracts import FeatureContractDefinition
from grain_silo_feats.moisture_pit_guard.contracts import PitGuardedObservation
from grain_silo_feats.schema_bridge_v1v2.contracts import (
    BridgedSiloFeatures,
    CanonicalSiloMetrics,
    CompiledBridgePlan,
)


def compile_bridge_plan(definition: FeatureContractDefinition) -> CompiledBridgePlan:
    """Build a versioned projection plan from a FeatureContractDefinition."""
    moisture_to_canonical = float(definition.scales["moisture_to_canonical_pct"])
    stock_to_canonical = float(definition.scales["stock_to_canonical_tons"])
    if moisture_to_canonical <= 0.0 or stock_to_canonical <= 0.0:
        raise ValueError("Contract unit scale factors must be strictly positive")

    return CompiledBridgePlan(
        contract_version=definition.version,
        schema_digest=definition.schema_digest,
        field_names=dict(definition.field_names),
        moisture_from_canonical_factor=1.0 / moisture_to_canonical,
        stock_from_canonical_factor=1.0 / stock_to_canonical,
        temp_bucket_edges=tuple(definition.bucket_edges["grain_temp_c"]),
        moisture_bucket_edges=tuple(definition.bucket_edges["moisture_pct"]),
    )


def assign_bucket_index(value: float, edges: tuple[float, ...]) -> int:
    """Map continuous value into ordered bin index using half-open [edge_i, edge_{i+1}) cutoffs."""
    return bisect.bisect_right(edges, value)


def external_record_to_canonical(
    raw_record: dict[str, Any],
    source_definition: FeatureContractDefinition,
) -> CanonicalSiloMetrics:
    """Convert an external v1 or v2 feature dict into canonical internal units."""
    fields = source_definition.field_names
    scales = source_definition.scales
    silo_id = str(raw_record["silo_id"])
    depot_id = str(raw_record.get("depot_id") or "UNKNOWN-DEPOT")

    temp_key = fields["grain_temp_c"]
    moist_key = fields["moisture_value"]
    pest_key = fields["pest_density"]
    stock_key = fields["stock_mass"]

    grain_temp_c = float(raw_record[temp_key])
    moisture_pct = float(raw_record[moist_key]) * float(scales["moisture_to_canonical_pct"])
    pest_per_kg = float(raw_record[pest_key])
    stock_tons = float(raw_record[stock_key]) * float(scales["stock_to_canonical_tons"])

    return CanonicalSiloMetrics(
        silo_id=silo_id,
        depot_id=depot_id,
        grain_temp_c=grain_temp_c,
        moisture_pct=moisture_pct,
        pest_per_kg=pest_per_kg,
        stock_tons=stock_tons,
        source_version=source_definition.version,
        moisture_source=str(raw_record.get("moisture_source") or "external_payload"),
    )


def observation_to_canonical(observation: PitGuardedObservation) -> CanonicalSiloMetrics:
    """Convert a PIT-guarded silo observation into CanonicalSiloMetrics."""
    return CanonicalSiloMetrics(
        silo_id=observation.silo_id,
        depot_id=observation.depot_id,
        grain_temp_c=observation.grain_temp_c,
        moisture_pct=observation.moisture_pct,
        pest_per_kg=observation.pest_per_kg,
        stock_tons=observation.stock_tons,
        source_version="canonical_pit",
        moisture_source=observation.moisture_source,
    )


def project_canonical_to_contract(
    canonical: CanonicalSiloMetrics,
    plan: CompiledBridgePlan,
) -> BridgedSiloFeatures:
    """Project canonical silo metrics into the target contract's field names, units, and bins."""
    temp_bin = assign_bucket_index(canonical.grain_temp_c, plan.temp_bucket_edges)
    moisture_bin = assign_bucket_index(canonical.moisture_pct, plan.moisture_bucket_edges)

    scaled_moisture = canonical.moisture_pct * plan.moisture_from_canonical_factor
    scaled_stock = canonical.stock_tons * plan.stock_from_canonical_factor

    external_fields: dict[str, Any] = {
        "silo_id": canonical.silo_id,
        "depot_id": canonical.depot_id,
        plan.field_names["grain_temp_c"]: round(canonical.grain_temp_c, 6),
        plan.field_names["moisture_value"]: round(scaled_moisture, 6),
        plan.field_names["pest_density"]: round(canonical.pest_per_kg, 6),
        plan.field_names["stock_mass"]: round(scaled_stock, 6),
        plan.field_names["temp_bucket"]: temp_bin,
        plan.field_names["moisture_bucket"]: moisture_bin,
        "contract_version": plan.contract_version,
        "schema_digest": plan.schema_digest,
    }

    return BridgedSiloFeatures(
        silo_id=canonical.silo_id,
        depot_id=canonical.depot_id,
        target_version=plan.contract_version,
        schema_digest=plan.schema_digest,
        canonical=canonical,
        external_fields=external_fields,
        temp_bucket=temp_bin,
        moisture_bucket=moisture_bin,
    )

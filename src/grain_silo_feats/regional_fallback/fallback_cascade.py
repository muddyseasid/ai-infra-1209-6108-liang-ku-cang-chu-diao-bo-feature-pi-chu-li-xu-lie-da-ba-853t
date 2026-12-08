"""Tiered fallback cascade (depot mean -> climate baseline -> global prior) and safe metrics."""

from __future__ import annotations

import math
from typing import Any, Iterable, Mapping

from grain_silo_feats.contract_registry.contracts import FeatureContractDefinition
from grain_silo_feats.regional_fallback.contracts import (
    ClimateZoneBaseline,
    FallbackCoverageMetrics,
    FallbackResolutionReport,
    ResolvedSiloFeatureRow,
    SiloMetadata,
)
from grain_silo_feats.schema_bridge_v1v2.contracts import (
    BridgedSiloFeatures,
    CanonicalSiloMetrics,
)
from grain_silo_feats.welford_scaler_ops.contracts import ScaledSiloFeatureVector


def parse_silo_metadata(raw_silos: Iterable[dict[str, Any]]) -> list[SiloMetadata]:
    """Parse raw silo metadata records into typed SiloMetadata objects."""
    parsed: list[SiloMetadata] = []
    for item in raw_silos:
        if not isinstance(item, dict):
            continue
        silo_id = str(item.get("silo_id") or "").strip()
        if not silo_id:
            continue
        parsed.append(
            SiloMetadata(
                silo_id=silo_id,
                depot_id=str(item.get("depot_id") or "UNKNOWN-DEPOT").strip(),
                climate_zone=str(item.get("climate_zone") or "unknown_zone").strip(),
                grain_type=str(item.get("grain_type") or "wheat").strip(),
                capacity_tons=float(item.get("capacity_tons", 5000.0)),
                high_risk_label=1 if int(item.get("high_risk_label", 0)) > 0 else 0,
            )
        )
    return parsed


def parse_climate_baselines(raw_zones: Mapping[str, Any]) -> dict[str, ClimateZoneBaseline]:
    """Parse raw climate_zone baseline dictionary into typed ClimateZoneBaseline records."""
    baselines: dict[str, ClimateZoneBaseline] = {}
    for zone_name, values in raw_zones.items():
        if not isinstance(values, Mapping):
            continue
        try:
            temp = float(values["grain_temp_c"])
            moist = float(values["moisture_pct"])
            pest = float(values["pest_per_kg"])
            stock = float(values["stock_tons"])
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in (temp, moist, pest, stock)):
            continue
        baselines[str(zone_name)] = ClimateZoneBaseline(
            climate_zone=str(zone_name),
            grain_temp_c=temp,
            moisture_pct=moist,
            pest_per_kg=pest,
            stock_tons=stock,
        )
    return baselines


def compute_depot_healthy_means(
    bridged_by_silo: Mapping[str, BridgedSiloFeatures],
    scaled_by_silo: Mapping[str, ScaledSiloFeatureVector],
) -> dict[str, CanonicalSiloMetrics]:
    """Compute per-depot means strictly over online, non-OOD healthy silos."""
    buckets: dict[str, list[CanonicalSiloMetrics]] = {}
    for silo_id, bridged in sorted(bridged_by_silo.items()):
        scaled = scaled_by_silo.get(silo_id)
        if scaled is not None and scaled.ood_flagged:
            continue
        buckets.setdefault(bridged.depot_id, []).append(bridged.canonical)

    means: dict[str, CanonicalSiloMetrics] = {}
    for depot_id, items in sorted(buckets.items()):
        count = len(items)
        if count == 0:
            continue
        means[depot_id] = CanonicalSiloMetrics(
            silo_id=f"DEPOT-MEAN:{depot_id}",
            depot_id=depot_id,
            grain_temp_c=math.fsum(x.grain_temp_c for x in items) / count,
            moisture_pct=math.fsum(x.moisture_pct for x in items) / count,
            pest_per_kg=math.fsum(x.pest_per_kg for x in items) / count,
            stock_tons=math.fsum(x.stock_tons for x in items) / count,
            source_version="depot_mean",
            moisture_source="depot_mean_fallback",
        )
    return means


def safe_ratio(numerator: int, denominator: int) -> float:
    """Compute bounded ratio in [0.0, 1.0] without ZeroDivisionError on empty denominators."""
    if denominator <= 0:
        return 0.0
    return float(numerator) / float(denominator)


def resolve_tiered_fallback(
    silos: Iterable[SiloMetadata],
    bridged_by_silo: Mapping[str, BridgedSiloFeatures],
    scaled_by_silo: Mapping[str, ScaledSiloFeatureVector],
    climate_baselines: Mapping[str, ClimateZoneBaseline],
    definition: FeatureContractDefinition,
) -> FallbackResolutionReport:
    """Resolve missing or OOD-corrupted silos via depot -> climate -> global prior cascade."""
    depot_means = compute_depot_healthy_means(bridged_by_silo, scaled_by_silo)
    prior = definition.global_prior

    tier_counts: dict[str, int] = {
        "live_sensor": 0,
        "depot_mean": 0,
        "climate_baseline": 0,
        "global_prior": 0,
    }
    rows: list[ResolvedSiloFeatureRow] = []
    live_healthy_count = 0
    fallback_count = 0
    ood_count = 0
    positive_risk_count = 0
    positive_live_count = 0

    for meta in silos:
        if meta.high_risk_label > 0:
            positive_risk_count += 1

        bridged = bridged_by_silo.get(meta.silo_id)
        scaled = scaled_by_silo.get(meta.silo_id)
        is_ood = bool(scaled is not None and scaled.ood_flagged)
        ood_energy = scaled.ood_energy if scaled is not None else 0.0

        if is_ood:
            ood_count += 1

        if bridged is not None and not is_ood:
            tier_counts["live_sensor"] += 1
            live_healthy_count += 1
            if meta.high_risk_label > 0:
                positive_live_count += 1
            rows.append(
                ResolvedSiloFeatureRow(
                    silo_id=meta.silo_id,
                    depot_id=meta.depot_id,
                    climate_zone=meta.climate_zone,
                    fallback_tier="live_sensor",
                    fallback_applied=False,
                    fallback_reason="healthy_live_telemetry",
                    ood_flagged=False,
                    ood_energy=ood_energy,
                    canonical=bridged.canonical,
                    high_risk_label=meta.high_risk_label,
                )
            )
            continue

        fallback_count += 1
        cause = "sensor_ood_spike_replaced" if is_ood else "sensor_stream_offline_or_cold_start"

        if meta.depot_id in depot_means:
            dm = depot_means[meta.depot_id]
            tier = "depot_mean"
            resolved_canonical = CanonicalSiloMetrics(
                silo_id=meta.silo_id,
                depot_id=meta.depot_id,
                grain_temp_c=dm.grain_temp_c,
                moisture_pct=dm.moisture_pct,
                pest_per_kg=dm.pest_per_kg,
                stock_tons=min(dm.stock_tons, meta.capacity_tons),
                source_version=definition.version,
                moisture_source="depot_mean_fallback",
            )
        elif meta.climate_zone in climate_baselines:
            cb = climate_baselines[meta.climate_zone]
            tier = "climate_baseline"
            resolved_canonical = CanonicalSiloMetrics(
                silo_id=meta.silo_id,
                depot_id=meta.depot_id,
                grain_temp_c=cb.grain_temp_c,
                moisture_pct=cb.moisture_pct,
                pest_per_kg=cb.pest_per_kg,
                stock_tons=min(cb.stock_tons, meta.capacity_tons),
                source_version=definition.version,
                moisture_source="climate_baseline_fallback",
            )
        else:
            tier = "global_prior"
            resolved_canonical = CanonicalSiloMetrics(
                silo_id=meta.silo_id,
                depot_id=meta.depot_id,
                grain_temp_c=float(prior["grain_temp_c"]),
                moisture_pct=float(prior["moisture_pct"]),
                pest_per_kg=float(prior["pest_per_kg"]),
                stock_tons=min(float(prior["stock_tons"]), meta.capacity_tons),
                source_version=definition.version,
                moisture_source="global_prior_fallback",
            )

        tier_counts[tier] += 1
        rows.append(
            ResolvedSiloFeatureRow(
                silo_id=meta.silo_id,
                depot_id=meta.depot_id,
                climate_zone=meta.climate_zone,
                fallback_tier=tier,
                fallback_applied=True,
                fallback_reason=cause,
                ood_flagged=is_ood,
                ood_energy=ood_energy,
                canonical=resolved_canonical,
                high_risk_label=meta.high_risk_label,
            )
        )

    total_silos = len(rows)
    metrics = FallbackCoverageMetrics(
        total_silos=total_silos,
        live_healthy_count=live_healthy_count,
        fallback_count=fallback_count,
        ood_count=ood_count,
        positive_risk_count=positive_risk_count,
        live_coverage_rate=safe_ratio(live_healthy_count, total_silos),
        fallback_rate=safe_ratio(fallback_count, total_silos),
        positive_risk_live_coverage=safe_ratio(positive_live_count, positive_risk_count),
        empty_active_sensors=(live_healthy_count == 0),
        zero_positive_bucket=(positive_risk_count == 0),
        tier_counts=tier_counts,
    )

    return FallbackResolutionReport(
        contract_version=definition.version,
        schema_digest=definition.schema_digest,
        rows=tuple(rows),
        metrics=metrics,
    )

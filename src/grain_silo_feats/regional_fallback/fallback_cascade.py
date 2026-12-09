"""Tiered fallback cascade (depot mean -> climate baseline -> global prior) and safe metrics."""

from __future__ import annotations

import math
from typing import Any, Iterable, Mapping

from grain_silo_feats.contract_registry.contracts import FeatureContractDefinition
from grain_silo_feats.regional_fallback.contracts import (
    FULL_WINDOW_EVENT_THRESHOLD,
    STREAM_STATE_INTERMITTENT,
    STREAM_STATE_OFFLINE,
    STREAM_STATE_ONLINE,
    ClimateZoneBaseline,
    FallbackCoverageMetrics,
    FallbackResolutionReport,
    ResolvedSiloFeatureRow,
    SiloMetadata,
)
from grain_silo_feats.schema_bridge_v1v2.contracts import (
    CANONICAL_FEATURE_ORDER,
    BridgedSiloFeatures,
    CanonicalSiloMetrics,
)
from grain_silo_feats.welford_scaler_ops.contracts import ScaledSiloFeatureVector

#: Tier labels emitted when a sparse window is shrunk toward the silo's own zone baseline.
PARTIAL_SHRINKAGE_CLIMATE_TIER = "partial_shrinkage_climate"
PARTIAL_SHRINKAGE_GLOBAL_TIER = "partial_shrinkage_global"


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


def _event_count_for_silo(
    silo_id: str,
    has_bridged: bool,
    event_count_by_silo: Mapping[str, int] | None,
) -> int:
    """Resolve the trusted in-window reading count for one silo.

    When no explicit count map is supplied (legacy callers), any silo carrying a bridged
    observation is trusted as a full-online silo to preserve historical behavior.
    """
    if event_count_by_silo is None:
        return FULL_WINDOW_EVENT_THRESHOLD if has_bridged else 0
    return int(event_count_by_silo.get(silo_id, 0))


def _has_physical_bound_breach(scaled: ScaledSiloFeatureVector | None) -> bool:
    """Return True only for a hard physical-bound breach, not a statistical z-energy flag."""
    if scaled is None:
        return False
    return any(reason.startswith("physical_bound_breach:") for reason in scaled.ood_reasons)


def compute_depot_healthy_means(
    bridged_by_silo: Mapping[str, BridgedSiloFeatures],
    scaled_by_silo: Mapping[str, ScaledSiloFeatureVector],
    event_count_by_silo: Mapping[str, int] | None = None,
) -> dict[str, CanonicalSiloMetrics]:
    """Compute per-depot means strictly over full-online, non-OOD healthy silos.

    Sparse-window (intermittent) silos are degraded and excluded so a single elevated
    reading can neither poison the depot mean nor claim full-online coverage.
    """
    buckets: dict[str, list[CanonicalSiloMetrics]] = {}
    for silo_id, bridged in sorted(bridged_by_silo.items()):
        scaled = scaled_by_silo.get(silo_id)
        if scaled is not None and scaled.ood_flagged:
            continue
        if (
            event_count_by_silo is not None
            and _event_count_for_silo(silo_id, True, event_count_by_silo)
            < FULL_WINDOW_EVENT_THRESHOLD
        ):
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


def _baseline_vector_for(
    meta: SiloMetadata,
    climate_baselines: Mapping[str, ClimateZoneBaseline],
    prior: Mapping[str, float],
) -> tuple[dict[str, float], str]:
    """Resolve the silo's own zone baseline, falling back to the global safety prior."""
    zone = climate_baselines.get(meta.climate_zone)
    if zone is not None:
        return (
            {
                "grain_temp_c": zone.grain_temp_c,
                "moisture_pct": zone.moisture_pct,
                "pest_per_kg": zone.pest_per_kg,
                "stock_tons": min(zone.stock_tons, meta.capacity_tons),
            },
            "climate_baseline",
        )
    return (
        {
            "grain_temp_c": float(prior["grain_temp_c"]),
            "moisture_pct": float(prior["moisture_pct"]),
            "pest_per_kg": float(prior["pest_per_kg"]),
            "stock_tons": min(float(prior["stock_tons"]), meta.capacity_tons),
        },
        "global_prior",
    )


def _shrink_observation_to_baseline(
    meta: SiloMetadata,
    observed: CanonicalSiloMetrics,
    baseline_vector: Mapping[str, float],
    observation_weight: float,
    definition: FeatureContractDefinition,
    tier: str,
) -> CanonicalSiloMetrics:
    """Convex-shrink a sparse observation toward its baseline, keeping the result in-between."""
    baseline_weight = 1.0 - observation_weight
    blended: dict[str, float] = {}
    for feature_name in CANONICAL_FEATURE_ORDER:
        obs_value = getattr(observed, feature_name)
        base_value = float(baseline_vector[feature_name])
        blended[feature_name] = (
            observation_weight * obs_value + baseline_weight * base_value
        )
    return CanonicalSiloMetrics(
        silo_id=meta.silo_id,
        depot_id=meta.depot_id,
        grain_temp_c=blended["grain_temp_c"],
        moisture_pct=blended["moisture_pct"],
        pest_per_kg=blended["pest_per_kg"],
        stock_tons=min(blended["stock_tons"], meta.capacity_tons),
        source_version=definition.version,
        moisture_source=(
            "partial_shrinkage_climate_fallback"
            if tier == PARTIAL_SHRINKAGE_CLIMATE_TIER
            else "partial_shrinkage_global_fallback"
        ),
    )


def _full_outage_canonical(
    meta: SiloMetadata,
    depot_means: Mapping[str, CanonicalSiloMetrics],
    climate_baselines: Mapping[str, ClimateZoneBaseline],
    prior: Mapping[str, float],
    definition: FeatureContractDefinition,
) -> tuple[CanonicalSiloMetrics, str]:
    """Original depot_mean -> climate_baseline -> global_prior cascade for fully offline/OOD silos."""
    if meta.depot_id in depot_means:
        dm = depot_means[meta.depot_id]
        return (
            CanonicalSiloMetrics(
                silo_id=meta.silo_id,
                depot_id=meta.depot_id,
                grain_temp_c=dm.grain_temp_c,
                moisture_pct=dm.moisture_pct,
                pest_per_kg=dm.pest_per_kg,
                stock_tons=min(dm.stock_tons, meta.capacity_tons),
                source_version=definition.version,
                moisture_source="depot_mean_fallback",
            ),
            "depot_mean",
        )

    baseline_vector, baseline_kind = _baseline_vector_for(meta, climate_baselines, prior)
    if baseline_kind == "climate_baseline":
        return (
            CanonicalSiloMetrics(
                silo_id=meta.silo_id,
                depot_id=meta.depot_id,
                grain_temp_c=baseline_vector["grain_temp_c"],
                moisture_pct=baseline_vector["moisture_pct"],
                pest_per_kg=baseline_vector["pest_per_kg"],
                stock_tons=baseline_vector["stock_tons"],
                source_version=definition.version,
                moisture_source="climate_baseline_fallback",
            ),
            "climate_baseline",
        )
    return (
        CanonicalSiloMetrics(
            silo_id=meta.silo_id,
            depot_id=meta.depot_id,
            grain_temp_c=baseline_vector["grain_temp_c"],
            moisture_pct=baseline_vector["moisture_pct"],
            pest_per_kg=baseline_vector["pest_per_kg"],
            stock_tons=baseline_vector["stock_tons"],
            source_version=definition.version,
            moisture_source="global_prior_fallback",
        ),
        "global_prior",
    )


def resolve_tiered_fallback(
    silos: Iterable[SiloMetadata],
    bridged_by_silo: Mapping[str, BridgedSiloFeatures],
    scaled_by_silo: Mapping[str, ScaledSiloFeatureVector],
    climate_baselines: Mapping[str, ClimateZoneBaseline],
    definition: FeatureContractDefinition,
    event_count_by_silo: Mapping[str, int] | None = None,
) -> FallbackResolutionReport:
    """Resolve missing, sparse, or OOD-corrupted silos via the tiered outage / shrinkage policy.

    Stream trust boundary (per decision window, parse-accepted PIT-eligible readings):

    * ``event_count >= FULL_WINDOW_EVENT_THRESHOLD`` -> ``online`` live sensor path;
    * ``0 < event_count < FULL_WINDOW_EVENT_THRESHOLD`` -> ``intermittent`` cutoff marker,
      observation convex-shrunk toward the silo's own climate baseline / global prior;
    * ``event_count == 0`` -> ``offline`` cutoff marker, depot -> climate -> global cascade.
    """
    depot_means = compute_depot_healthy_means(
        bridged_by_silo=bridged_by_silo,
        scaled_by_silo=scaled_by_silo,
        event_count_by_silo=event_count_by_silo,
    )
    prior = definition.global_prior

    tier_counts: dict[str, int] = {
        "live_sensor": 0,
        "depot_mean": 0,
        "climate_baseline": 0,
        "global_prior": 0,
        PARTIAL_SHRINKAGE_CLIMATE_TIER: 0,
        PARTIAL_SHRINKAGE_GLOBAL_TIER: 0,
    }
    rows: list[ResolvedSiloFeatureRow] = []
    live_healthy_count = 0
    fallback_count = 0
    ood_count = 0
    positive_risk_count = 0
    positive_live_count = 0
    online_count = 0
    intermittent_count = 0
    offline_count = 0
    stream_cutoff_count = 0

    for meta in silos:
        if meta.high_risk_label > 0:
            positive_risk_count += 1

        bridged = bridged_by_silo.get(meta.silo_id)
        scaled = scaled_by_silo.get(meta.silo_id)
        is_ood = bool(scaled is not None and scaled.ood_flagged)
        # A physical-bound breach (e.g. 190C grain) is a hard corrupted reading and must always
        # be fully replaced; a mere statistical z-energy flag on a sparse window is still a
        # plausible observation and is handled by the shrinkage path instead of being discarded.
        hard_breach = _has_physical_bound_breach(scaled)
        ood_energy = scaled.ood_energy if scaled is not None else 0.0
        event_count = _event_count_for_silo(meta.silo_id, bridged is not None, event_count_by_silo)

        if is_ood:
            ood_count += 1

        is_sparse = 0 < event_count < FULL_WINDOW_EVENT_THRESHOLD

        # ---- Full-online healthy path -----------------------------------------------------
        if (
            bridged is not None
            and not is_ood
            and event_count >= FULL_WINDOW_EVENT_THRESHOLD
        ):
            tier_counts["live_sensor"] += 1
            live_healthy_count += 1
            online_count += 1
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
                    stream_state=STREAM_STATE_ONLINE,
                    stream_cutoff=False,
                    observed_event_count=event_count,
                    observation_weight=1.0,
                    baseline_weight=0.0,
                )
            )
            continue

        # ---- Sparse-window shrinkage path (own observation vs. own zone baseline) ---------
        # Applies to sparse in-range readings, including statistically high-but-plausible ones.
        if bridged is not None and not hard_breach and is_sparse:
            fallback_count += 1
            intermittent_count += 1
            stream_cutoff_count += 1
            observation_weight = event_count / FULL_WINDOW_EVENT_THRESHOLD
            baseline_vector, baseline_kind = _baseline_vector_for(
                meta, climate_baselines, prior
            )
            tier = (
                PARTIAL_SHRINKAGE_CLIMATE_TIER
                if baseline_kind == "climate_baseline"
                else PARTIAL_SHRINKAGE_GLOBAL_TIER
            )
            resolved_canonical = _shrink_observation_to_baseline(
                meta=meta,
                observed=bridged.canonical,
                baseline_vector=baseline_vector,
                observation_weight=observation_weight,
                definition=definition,
                tier=tier,
            )
            tier_counts[tier] += 1
            rows.append(
                ResolvedSiloFeatureRow(
                    silo_id=meta.silo_id,
                    depot_id=meta.depot_id,
                    climate_zone=meta.climate_zone,
                    fallback_tier=tier,
                    fallback_applied=True,
                    fallback_reason=(
                        "sparse_window_statistical_outlier_shrunk"
                        if is_ood
                        else "sparse_window_partial_observation_shrunk"
                    ),
                    # The z-energy flag is retained as a warning but no longer forces replacement.
                    ood_flagged=is_ood,
                    ood_energy=ood_energy,
                    canonical=resolved_canonical,
                    high_risk_label=meta.high_risk_label,
                    stream_state=STREAM_STATE_INTERMITTENT,
                    stream_cutoff=True,
                    observed_event_count=event_count,
                    observation_weight=observation_weight,
                    baseline_weight=1.0 - observation_weight,
                )
            )
            continue

        # ---- Full outage / hard-breach OOD replacement cascade ----------------------------
        fallback_count += 1
        if event_count <= 0:
            offline_count += 1
            stream_cutoff_count += 1
            stream_state = STREAM_STATE_OFFLINE
        elif event_count < FULL_WINDOW_EVENT_THRESHOLD:
            intermittent_count += 1
            stream_cutoff_count += 1
            stream_state = STREAM_STATE_INTERMITTENT
        else:
            stream_state = STREAM_STATE_ONLINE

        cause = (
            "sensor_physical_bound_breach_replaced"
            if hard_breach
            else "sensor_ood_spike_replaced"
            if is_ood
            else "sensor_stream_offline_or_cold_start"
        )
        resolved_canonical, tier = _full_outage_canonical(
            meta=meta,
            depot_means=depot_means,
            climate_baselines=climate_baselines,
            prior=prior,
            definition=definition,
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
                stream_state=stream_state,
                stream_cutoff=stream_state != STREAM_STATE_ONLINE,
                observed_event_count=event_count,
                observation_weight=0.0,
                baseline_weight=1.0,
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
        online_count=online_count,
        intermittent_count=intermittent_count,
        offline_count=offline_count,
        stream_cutoff_count=stream_cutoff_count,
    )

    return FallbackResolutionReport(
        contract_version=definition.version,
        schema_digest=definition.schema_digest,
        rows=tuple(rows),
        metrics=metrics,
    )

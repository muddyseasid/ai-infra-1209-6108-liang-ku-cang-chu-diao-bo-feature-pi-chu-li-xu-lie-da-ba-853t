"""Service facade for tiered regional fallback resolution and digest-bound baseline caching."""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from grain_silo_feats.contract_registry.contracts import (
    ActiveContractSnapshot,
    FeatureContractDefinition,
    InvalidationReceipt,
)
from grain_silo_feats.regional_fallback.contracts import (
    ClimateZoneBaseline,
    FallbackResolutionReport,
    SiloMetadata,
)
from grain_silo_feats.regional_fallback.fallback_cascade import (
    parse_climate_baselines,
    parse_silo_metadata,
    resolve_tiered_fallback,
)
from grain_silo_feats.schema_bridge_v1v2.contracts import BridgedSiloFeatures
from grain_silo_feats.welford_scaler_ops.contracts import ScaledSiloFeatureVector


class RegionalFallbackService:
    """Manages climate baselines and tiered outage fallback with schema_digest invalidation."""

    def __init__(self) -> None:
        self._active_digest: str = ""
        self._prior_cache: dict[str, dict[str, float]] = {}
        self._baseline_cache: dict[str, dict[str, ClimateZoneBaseline]] = {}
        self._invalidation_count: int = 0

    @property
    def subscriber_name(self) -> str:
        return "regional_fallback"

    @property
    def cached_digest(self) -> str:
        return self._active_digest

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    def on_contract_invalidated(self, snapshot: ActiveContractSnapshot) -> InvalidationReceipt:
        """Invalidate cached global prior and baseline adapters upon contract digest change."""
        prev_digest = self._active_digest
        cleared = len(self._prior_cache) + len(self._baseline_cache)
        self._prior_cache.clear()
        self._baseline_cache.clear()
        self._active_digest = snapshot.schema_digest
        self._prior_cache[snapshot.schema_digest] = dict(snapshot.definition.global_prior)
        self._invalidation_count += 1
        return InvalidationReceipt(
            module_name=self.subscriber_name,
            previous_digest=prev_digest,
            new_digest=snapshot.schema_digest,
            cleared_entries=cleared,
        )

    def _sync_digest(
        self,
        definition: FeatureContractDefinition,
        raw_baselines: Mapping[str, Any] | None = None,
    ) -> dict[str, ClimateZoneBaseline]:
        if definition.schema_digest != self._active_digest:
            self._prior_cache.clear()
            self._baseline_cache.clear()
            self._active_digest = definition.schema_digest
        if definition.schema_digest not in self._prior_cache:
            self._prior_cache[definition.schema_digest] = dict(definition.global_prior)
        if raw_baselines is not None:
            parsed = parse_climate_baselines(raw_baselines)
            self._baseline_cache[definition.schema_digest] = parsed
            return parsed
        return self._baseline_cache.get(definition.schema_digest, {})

    def resolve_batch(
        self,
        silos: Iterable[SiloMetadata | dict[str, Any]],
        bridged_records: Iterable[BridgedSiloFeatures],
        scaled_vectors: Iterable[ScaledSiloFeatureVector],
        definition: FeatureContractDefinition,
        raw_climate_baselines: Mapping[str, Any] | None = None,
        event_count_by_silo: Mapping[str, int] | None = None,
    ) -> FallbackResolutionReport:
        """Resolve all candidate silos using live -> sparse shrinkage -> depot -> climate -> prior cascade."""
        typed_silos: list[SiloMetadata] = []
        raw_buffer: list[dict[str, Any]] = []
        for item in silos:
            if isinstance(item, SiloMetadata):
                typed_silos.append(item)
            elif isinstance(item, dict):
                raw_buffer.append(item)
        if raw_buffer:
            typed_silos.extend(parse_silo_metadata(raw_buffer))

        baselines = self._sync_digest(definition, raw_climate_baselines)
        bridged_map = {rec.silo_id: rec for rec in bridged_records}
        scaled_map = {vec.silo_id: vec for vec in scaled_vectors}

        return resolve_tiered_fallback(
            silos=typed_silos,
            bridged_by_silo=bridged_map,
            scaled_by_silo=scaled_map,
            climate_baselines=baselines,
            definition=definition,
            event_count_by_silo=event_count_by_silo,
        )

    def cached_global_prior(self) -> dict[str, float]:
        """Return currently cached global prior vector for diagnostics."""
        return dict(self._prior_cache.get(self._active_digest, {}))

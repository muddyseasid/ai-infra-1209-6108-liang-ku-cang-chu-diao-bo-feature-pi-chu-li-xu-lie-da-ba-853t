"""Service facade for v1/v2 feature contract adaptation with digest-bound plan caching."""

from __future__ import annotations

from typing import Any, Iterable

from grain_silo_feats.contract_registry.contracts import (
    ActiveContractSnapshot,
    FeatureContractDefinition,
    InvalidationReceipt,
)
from grain_silo_feats.moisture_pit_guard.contracts import PitGuardedObservation
from grain_silo_feats.schema_bridge_v1v2.contracts import (
    BridgedSiloFeatures,
    CanonicalSiloMetrics,
    CompiledBridgePlan,
)
from grain_silo_feats.schema_bridge_v1v2.schema_adapter import (
    compile_bridge_plan,
    external_record_to_canonical,
    observation_to_canonical,
    project_canonical_to_contract,
)


class SchemaBridgeService:
    """Bridges grain silo features across v1 and v2 contracts with digest-checked cache."""

    def __init__(self) -> None:
        self._active_digest: str = ""
        self._plan_cache: dict[str, CompiledBridgePlan] = {}
        self._invalidation_count: int = 0

    @property
    def subscriber_name(self) -> str:
        return "schema_bridge_v1v2"

    @property
    def cached_digest(self) -> str:
        return self._active_digest

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    def on_contract_invalidated(self, snapshot: ActiveContractSnapshot) -> InvalidationReceipt:
        """Invalidate cached projection plans when contract_registry publishes a new digest."""
        prev_digest = self._active_digest
        cleared = len(self._plan_cache)
        self._plan_cache.clear()
        self._active_digest = snapshot.schema_digest
        self._plan_cache[snapshot.schema_digest] = compile_bridge_plan(snapshot.definition)
        self._invalidation_count += 1
        return InvalidationReceipt(
            module_name=self.subscriber_name,
            previous_digest=prev_digest,
            new_digest=snapshot.schema_digest,
            cleared_entries=cleared,
        )

    def _resolve_plan(self, definition: FeatureContractDefinition) -> CompiledBridgePlan:
        if definition.schema_digest != self._active_digest:
            self._plan_cache.clear()
            self._active_digest = definition.schema_digest
        cached = self._plan_cache.get(definition.schema_digest)
        if cached is None:
            cached = compile_bridge_plan(definition)
            self._plan_cache[definition.schema_digest] = cached
        return cached

    def bridge_observation(
        self,
        observation: PitGuardedObservation,
        target_definition: FeatureContractDefinition,
    ) -> BridgedSiloFeatures:
        """Project a single PIT-guarded observation to the target contract."""
        plan = self._resolve_plan(target_definition)
        canonical = observation_to_canonical(observation)
        return project_canonical_to_contract(canonical, plan)

    def bridge_observations(
        self,
        observations: Iterable[PitGuardedObservation],
        target_definition: FeatureContractDefinition,
    ) -> list[BridgedSiloFeatures]:
        """Project a sequence of PIT-guarded observations to the target contract."""
        plan = self._resolve_plan(target_definition)
        return [
            project_canonical_to_contract(observation_to_canonical(obs), plan)
            for obs in observations
        ]

    def bridge_canonical(
        self,
        canonical: CanonicalSiloMetrics,
        target_definition: FeatureContractDefinition,
    ) -> BridgedSiloFeatures:
        """Project an already canonical silo record into target_definition."""
        plan = self._resolve_plan(target_definition)
        return project_canonical_to_contract(canonical, plan)

    def convert_external_payload(
        self,
        raw_record: dict[str, Any],
        source_definition: FeatureContractDefinition,
        target_definition: FeatureContractDefinition,
    ) -> BridgedSiloFeatures:
        """Convert an external payload bidirectionally (v1->v2 or v2->v1) via canonical form."""
        canonical = external_record_to_canonical(raw_record, source_definition)
        plan = self._resolve_plan(target_definition)
        return project_canonical_to_contract(canonical, plan)

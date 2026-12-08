"""Service facade for feature contract upgrades, rollbacks, and digest propagation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from grain_silo_feats.contract_registry.contracts import (
    ActiveContractSnapshot,
    ContractTransitionResult,
    FeatureContractDefinition,
    InvalidationSubscriber,
)
from grain_silo_feats.contract_registry.registry_ctl import ContractRegistryController
from grain_silo_feats.core.silo_wal_store import ErrorCode, SiloStorageError, SiloWalStore


class ContractRegistryService:
    """Public service for querying and transitioning online feature contract versions."""

    def __init__(self, store: SiloWalStore, config_path: Path | str | None = None) -> None:
        self._controller = ContractRegistryController(store=store, config_path=config_path)

    def register_subscriber(self, subscriber: InvalidationSubscriber) -> None:
        """Register a downstream component to be invalidated on digest changes."""
        self._controller.register_subscriber(subscriber)

    def current_snapshot(self) -> ActiveContractSnapshot:
        """Return the current active contract snapshot from SQLite WAL."""
        return self._controller.read_active_snapshot()

    def get_definition(self, version: str) -> FeatureContractDefinition:
        """Retrieve the immutable contract definition for a version key."""
        return self._controller.get_definition(version)

    def supported_versions(self) -> list[str]:
        """List all registered contract versions in sorted order."""
        return sorted(self._controller.definitions.keys())

    def upgrade_contract(
        self,
        target_version: str,
        expected_revision: int,
        operator: str = "release-bot",
        reason: str = "scheduled_schema_upgrade",
    ) -> ContractTransitionResult:
        """Upgrade active contract version using optimistic lock verification."""
        if expected_revision < 1:
            raise SiloStorageError(
                ErrorCode.INVALID_PAYLOAD,
                f"expected_revision must be >= 1, got {expected_revision}",
            )
        return self._controller.execute_transition(
            action="upgrade",
            target_version=target_version,
            expected_revision=expected_revision,
            operator=operator,
            reason=reason,
        )

    def rollback_contract(
        self,
        target_version: str,
        expected_revision: int,
        operator: str = "oncall-sre",
        reason: str = "contract_rollback",
    ) -> ContractTransitionResult:
        """Roll back active contract version and invalidate downstream cached states."""
        if expected_revision < 1:
            raise SiloStorageError(
                ErrorCode.INVALID_PAYLOAD,
                f"expected_revision must be >= 1, got {expected_revision}",
            )
        return self._controller.execute_transition(
            action="rollback",
            target_version=target_version,
            expected_revision=expected_revision,
            operator=operator,
            reason=reason,
        )

    def list_history(self, limit: int = 20) -> list[dict[str, Any]]:
        """List recent version transitions persisted in SQLite WAL."""
        return self._controller.store.list_contract_history(limit=limit)

    def verify_digest_alignment(self, candidate_digest: str) -> dict[str, Any]:
        """Check whether a downstream component's schema_digest matches WAL state."""
        snapshot = self.current_snapshot()
        return {
            "aligned": candidate_digest == snapshot.schema_digest,
            "active_version": snapshot.active_version,
            "revision": snapshot.revision,
            "expected_digest": snapshot.schema_digest,
            "observed_digest": candidate_digest,
        }

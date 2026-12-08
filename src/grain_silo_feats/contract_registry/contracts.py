"""Data contracts for feature contract lifecycle, schema digests, and cache invalidation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class FeatureContractDefinition:
    """Immutable specification of a feature contract version (v1 or v2)."""

    version: str
    description: str
    field_names: dict[str, str]
    units: dict[str, str]
    scales: dict[str, float]
    bucket_edges: dict[str, tuple[float, ...]]
    ood_thresholds: dict[str, Any]
    global_prior: dict[str, float]
    schema_digest: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "description": self.description,
            "field_names": dict(self.field_names),
            "units": dict(self.units),
            "scales": dict(self.scales),
            "bucket_edges": {k: list(v) for k, v in self.bucket_edges.items()},
            "ood_thresholds": dict(self.ood_thresholds),
            "global_prior": dict(self.global_prior),
            "schema_digest": self.schema_digest,
        }


@dataclass(frozen=True)
class ActiveContractSnapshot:
    """Point-in-time active contract state synchronized with SQLite WAL."""

    active_version: str
    revision: int
    schema_digest: str
    updated_at_epoch: int
    updated_by: str
    reason: str
    definition: FeatureContractDefinition

    def as_dict(self) -> dict[str, Any]:
        return {
            "active_version": self.active_version,
            "revision": self.revision,
            "schema_digest": self.schema_digest,
            "updated_at_epoch": self.updated_at_epoch,
            "updated_by": self.updated_by,
            "reason": self.reason,
            "units": dict(self.definition.units),
            "field_names": dict(self.definition.field_names),
        }


@dataclass(frozen=True)
class InvalidationReceipt:
    """Acknowledgement returned by a downstream module after digest invalidation."""

    module_name: str
    previous_digest: str
    new_digest: str
    cleared_entries: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "module_name": self.module_name,
            "previous_digest": self.previous_digest,
            "new_digest": self.new_digest,
            "cleared_entries": self.cleared_entries,
        }


@dataclass(frozen=True)
class ContractTransitionResult:
    """Result of an optimistic-lock contract upgrade or rollback."""

    action: str
    previous_version: str
    new_version: str
    previous_revision: int
    new_revision: int
    previous_digest: str
    new_digest: str
    snapshot: ActiveContractSnapshot
    invalidation_receipts: tuple[InvalidationReceipt, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "previous_version": self.previous_version,
            "new_version": self.new_version,
            "previous_revision": self.previous_revision,
            "new_revision": self.new_revision,
            "previous_digest": self.previous_digest,
            "new_digest": self.new_digest,
            "invalidated_modules": [r.module_name for r in self.invalidation_receipts],
            "invalidation_receipts": [r.as_dict() for r in self.invalidation_receipts],
            "snapshot": self.snapshot.as_dict(),
        }


class InvalidationSubscriber(Protocol):
    """Protocol implemented by downstream modules subscribing to schema_digest changes."""

    @property
    def subscriber_name(self) -> str:
        ...

    def on_contract_invalidated(self, snapshot: ActiveContractSnapshot) -> InvalidationReceipt:
        ...

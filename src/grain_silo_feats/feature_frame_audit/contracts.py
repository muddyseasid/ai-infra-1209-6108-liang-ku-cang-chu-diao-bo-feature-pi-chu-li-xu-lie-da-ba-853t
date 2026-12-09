"""Data contracts for transfer recommendation feature frames and persisted audit ledgers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class MaterializedSiloFrameEntry:
    """One silo's complete transfer-recommendation feature vector and provenance metadata."""

    silo_id: str
    depot_id: str
    climate_zone: str
    contract_version: str
    schema_digest: str
    external_fields: dict[str, Any]
    clipped_z_scores: dict[str, float]
    fallback_tier: str
    fallback_applied: bool
    fallback_reason: str
    ood_flagged: bool
    ood_energy: float
    transfer_priority_score: float
    stream_state: str = "offline"
    stream_cutoff: bool = False
    observed_event_count: int = 0
    observation_weight: float = 1.0
    baseline_weight: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "silo_id": self.silo_id,
            "depot_id": self.depot_id,
            "climate_zone": self.climate_zone,
            "contract_version": self.contract_version,
            "schema_digest": self.schema_digest,
            "external_fields": dict(self.external_fields),
            "clipped_z_scores": {k: round(v, 6) for k, v in self.clipped_z_scores.items()},
            "fallback_tier": self.fallback_tier,
            "fallback_applied": self.fallback_applied,
            "fallback_reason": self.fallback_reason,
            "ood_flagged": self.ood_flagged,
            "ood_energy": round(self.ood_energy, 6),
            "transfer_priority_score": round(self.transfer_priority_score, 6),
            "stream_state": self.stream_state,
            "stream_cutoff": self.stream_cutoff,
            "observed_event_count": self.observed_event_count,
            "observation_weight": round(self.observation_weight, 6),
            "baseline_weight": round(self.baseline_weight, 6),
        }


@dataclass(frozen=True)
class TransferFeatureFrame:
    """Complete audited transfer recommendation feature frame bound to schema_digest."""

    frame_id: str
    decision_epoch: int
    window_sec: int
    contract_version: str
    contract_revision: int
    schema_digest: str
    entries: tuple[MaterializedSiloFrameEntry, ...]
    coverage_metrics: dict[str, Any]
    pit_summary: dict[str, Any]
    json_path: str
    degraded_storage: bool
    storage_notice: str
    created_at_epoch: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "frame_id": self.frame_id,
            "decision_epoch": self.decision_epoch,
            "window_sec": self.window_sec,
            "contract_version": self.contract_version,
            "contract_revision": self.contract_revision,
            "schema_digest": self.schema_digest,
            "silo_count": len(self.entries),
            "coverage_metrics": dict(self.coverage_metrics),
            "pit_summary": dict(self.pit_summary),
            "json_path": self.json_path,
            "degraded_storage": self.degraded_storage,
            "storage_notice": self.storage_notice,
            "created_at_epoch": self.created_at_epoch,
            "entries": [entry.as_dict() for entry in self.entries],
        }


@dataclass(frozen=True)
class AuditQuerySummary:
    """Compact summary row returned when querying persisted feature frame audits."""

    frame_id: str
    decision_epoch: int
    contract_version: str
    schema_digest: str
    silo_count: int
    fallback_count: int
    ood_count: int
    json_path: str
    created_at_epoch: int
    summary: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "frame_id": self.frame_id,
            "decision_epoch": self.decision_epoch,
            "contract_version": self.contract_version,
            "schema_digest": self.schema_digest,
            "silo_count": self.silo_count,
            "fallback_count": self.fallback_count,
            "ood_count": self.ood_count,
            "json_path": self.json_path,
            "created_at_epoch": self.created_at_epoch,
            "summary": dict(self.summary),
        }

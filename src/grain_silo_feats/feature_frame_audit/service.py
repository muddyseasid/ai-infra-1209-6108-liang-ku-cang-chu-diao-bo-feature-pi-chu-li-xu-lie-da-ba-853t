"""Service facade for digest-bound transfer feature frame auditing and atomic JSON snapshots."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from grain_silo_feats.contract_registry.contracts import ActiveContractSnapshot
from grain_silo_feats.core.silo_wal_store import SiloWalStore
from grain_silo_feats.feature_frame_audit.contracts import (
    AuditQuerySummary,
    TransferFeatureFrame,
)
from grain_silo_feats.feature_frame_audit.frame_ledger import (
    assemble_and_persist_frame,
    row_to_query_summary,
)
from grain_silo_feats.regional_fallback.contracts import FallbackResolutionReport
from grain_silo_feats.schema_bridge_v1v2.contracts import BridgedSiloFeatures
from grain_silo_feats.welford_scaler_ops.contracts import ScaledSiloFeatureVector


class FeatureFrameAuditService:
    """Manages audited transfer feature frame emission, digest-keyed cache, and WAL queries."""

    def __init__(self, store: SiloWalStore, audit_dir: Path | str) -> None:
        self.store = store
        self.audit_dir = Path(audit_dir)
        self._active_digest: str = ""
        self._frame_cache: dict[str, TransferFeatureFrame] = {}

    @property
    def cached_frame_count(self) -> int:
        return len(self._frame_cache)

    def _evict_if_digest_changed(self, schema_digest: str) -> None:
        if self._active_digest and self._active_digest != schema_digest:
            self._frame_cache.clear()
        self._active_digest = schema_digest

    def publish_frame(
        self,
        snapshot: ActiveContractSnapshot,
        decision_epoch: int,
        window_sec: int,
        fallback_report: FallbackResolutionReport,
        final_bridged_by_silo: Mapping[str, BridgedSiloFeatures],
        final_scaled_by_silo: Mapping[str, ScaledSiloFeatureVector],
        pit_summary: dict[str, Any],
    ) -> TransferFeatureFrame:
        """Assemble, atomically write JSON, persist WAL audit row, and cache under schema_digest."""
        self._evict_if_digest_changed(snapshot.schema_digest)
        frame = assemble_and_persist_frame(
            store=self.store,
            audit_dir=self.audit_dir,
            snapshot=snapshot,
            decision_epoch=decision_epoch,
            window_sec=window_sec,
            fallback_report=fallback_report,
            final_bridged_by_silo=final_bridged_by_silo,
            final_scaled_by_silo=final_scaled_by_silo,
            pit_summary=pit_summary,
        )
        self._frame_cache[frame.frame_id] = frame
        return frame

    def get_cached_frame(self, frame_id: str, expected_digest: str | None = None) -> TransferFeatureFrame | None:
        """Fetch a cached frame only if its schema_digest matches expected_digest (when given)."""
        frame = self._frame_cache.get(frame_id)
        if frame is None:
            return None
        if expected_digest is not None and frame.schema_digest != expected_digest:
            return None
        return frame

    def list_audits(self, limit: int = 20) -> list[AuditQuerySummary]:
        """List recent audited feature frames from SQLite WAL."""
        rows = self.store.list_frame_audits(limit=limit)
        return [row_to_query_summary(row) for row in rows]

    def load_persisted_frame_json(self, frame_id: str) -> dict[str, Any] | None:
        """Load the full atomically persisted JSON artifact for an audited frame_id."""
        row = self.store.get_frame_audit(frame_id)
        if row is None:
            return None
        path = Path(row.json_path)
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

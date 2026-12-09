"""Frame materialization, transfer priority scoring, and atomic WAL/JSON audit ledger."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import time
from typing import Any, Mapping, Sequence

from grain_silo_feats.contract_registry.contracts import ActiveContractSnapshot
from grain_silo_feats.core.silo_wal_store import (
    FrameAuditRow,
    SiloWalStore,
    atomic_write_json,
)
from grain_silo_feats.feature_frame_audit.contracts import (
    AuditQuerySummary,
    MaterializedSiloFrameEntry,
    TransferFeatureFrame,
)
from grain_silo_feats.regional_fallback.contracts import (
    FallbackResolutionReport,
    ResolvedSiloFeatureRow,
)
from grain_silo_feats.schema_bridge_v1v2.contracts import BridgedSiloFeatures
from grain_silo_feats.welford_scaler_ops.contracts import ScaledSiloFeatureVector


def compute_transfer_priority_score(
    row: ResolvedSiloFeatureRow,
    clipped_z: Mapping[str, float],
) -> float:
    """Compute bounded transfer urgency score in [0.0, 1.0] for grain silo dispatch ranking.

    Higher moisture, warmer grain temperature, and elevated pest density increase outbound
    transfer urgency; fallback or OOD rows apply a calibrated confidence dampening factor.
    Sparse-window (intermittent) rows inherit a dedicated dampening so a single elevated
    reading cannot push a stream-cutoff silo to the front of the dispatch ranking.
    """
    z_temp = float(clipped_z.get("grain_temp_c", 0.0))
    z_moist = float(clipped_z.get("moisture_pct", 0.0))
    z_pest = float(clipped_z.get("pest_per_kg", 0.0))
    z_stock = float(clipped_z.get("stock_tons", 0.0))

    linear_risk = 0.42 * z_moist + 0.33 * z_temp + 0.25 * z_pest + 0.05 * z_stock
    # Logistic squashing bounded to (0, 1) with overflow protection.
    clamped = max(-20.0, min(20.0, linear_risk))
    raw_prob = 1.0 / (1.0 + math.exp(-clamped))

    confidence_weight = 1.0
    if row.fallback_applied:
        if row.fallback_tier == "depot_mean":
            confidence_weight = 0.85
        elif row.fallback_tier in (
            "partial_shrinkage_climate",
            "partial_shrinkage_global",
        ):
            # Partial readings carry less trust than a full depot consensus, but the surviving
            # real-heating signal is not fully erased (weight stays above the pure-fallback 0.72).
            confidence_weight = 0.78
        else:
            confidence_weight = 0.72
    if row.ood_flagged:
        confidence_weight *= 0.80

    return max(0.0, min(1.0, raw_prob * confidence_weight))


def build_deterministic_frame_id(
    decision_epoch: int,
    contract_version: str,
    contract_revision: int,
    schema_digest: str,
    silo_ids: Sequence[str],
) -> str:
    """Construct a reproducible frame identifier bound to schema_digest and silo membership."""
    material = "|".join(
        [
            str(decision_epoch),
            contract_version,
            str(contract_revision),
            schema_digest[:16],
            ",".join(sorted(silo_ids)),
        ]
    )
    suffix = hashlib.sha256(material.encode("utf-8")).hexdigest()[:12]
    return f"frame-{contract_version}-r{contract_revision}-{decision_epoch}-{suffix}"


def assemble_and_persist_frame(
    store: SiloWalStore,
    audit_dir: Path,
    snapshot: ActiveContractSnapshot,
    decision_epoch: int,
    window_sec: int,
    fallback_report: FallbackResolutionReport,
    final_bridged_by_silo: Mapping[str, BridgedSiloFeatures],
    final_scaled_by_silo: Mapping[str, ScaledSiloFeatureVector],
    pit_summary: dict[str, Any],
) -> TransferFeatureFrame:
    """Materialize final transfer feature frame, write atomic JSON, and log to SQLite WAL."""
    entries: list[MaterializedSiloFrameEntry] = []

    for row in fallback_report.rows:
        bridged = final_bridged_by_silo[row.silo_id]
        scaled = final_scaled_by_silo[row.silo_id]
        priority = compute_transfer_priority_score(row, scaled.clipped_z_scores)
        entries.append(
            MaterializedSiloFrameEntry(
                silo_id=row.silo_id,
                depot_id=row.depot_id,
                climate_zone=row.climate_zone,
                contract_version=snapshot.active_version,
                schema_digest=snapshot.schema_digest,
                external_fields=dict(bridged.external_fields),
                clipped_z_scores=dict(scaled.clipped_z_scores),
                fallback_tier=row.fallback_tier,
                fallback_applied=row.fallback_applied,
                fallback_reason=row.fallback_reason,
                ood_flagged=row.ood_flagged,
                ood_energy=row.ood_energy,
                transfer_priority_score=priority,
                stream_state=row.stream_state,
                stream_cutoff=row.stream_cutoff,
                observed_event_count=row.observed_event_count,
                observation_weight=row.observation_weight,
                baseline_weight=row.baseline_weight,
            )
        )

    entries.sort(key=lambda item: (-item.transfer_priority_score, item.silo_id))
    frame_id = build_deterministic_frame_id(
        decision_epoch=decision_epoch,
        contract_version=snapshot.active_version,
        contract_revision=snapshot.revision,
        schema_digest=snapshot.schema_digest,
        silo_ids=[e.silo_id for e in entries],
    )
    created_epoch = int(time.time())
    target_json = audit_dir / f"{frame_id}.json"

    provisional_payload = {
        "frame_id": frame_id,
        "decision_epoch": decision_epoch,
        "window_sec": window_sec,
        "contract_version": snapshot.active_version,
        "contract_revision": snapshot.revision,
        "schema_digest": snapshot.schema_digest,
        "created_at_epoch": created_epoch,
        "coverage_metrics": fallback_report.metrics.as_dict(),
        "pit_summary": dict(pit_summary),
        "entries": [e.as_dict() for e in entries],
    }

    written_path, json_degraded, json_notice = atomic_write_json(target_json, provisional_payload)
    degraded_storage = bool(store.degraded_storage or json_degraded)
    notices = [n for n in (store.storage_notice, json_notice) if n]
    storage_notice = " | ".join(notices)

    summary_payload = {
        "contract_revision": snapshot.revision,
        "coverage_metrics": fallback_report.metrics.as_dict(),
        "pit_summary": dict(pit_summary),
        "degraded_storage": degraded_storage,
        "top_silo_id": entries[0].silo_id if entries else None,
    }

    audit_row = FrameAuditRow(
        frame_id=frame_id,
        decision_epoch=decision_epoch,
        contract_version=snapshot.active_version,
        schema_digest=snapshot.schema_digest,
        silo_count=len(entries),
        fallback_count=fallback_report.metrics.fallback_count,
        ood_count=fallback_report.metrics.ood_count,
        json_path=str(written_path),
        summary_json=json.dumps(summary_payload, ensure_ascii=False, sort_keys=True),
        created_at_epoch=created_epoch,
    )
    store.record_frame_audit(audit_row)

    return TransferFeatureFrame(
        frame_id=frame_id,
        decision_epoch=decision_epoch,
        window_sec=window_sec,
        contract_version=snapshot.active_version,
        contract_revision=snapshot.revision,
        schema_digest=snapshot.schema_digest,
        entries=tuple(entries),
        coverage_metrics=fallback_report.metrics.as_dict(),
        pit_summary=dict(pit_summary),
        json_path=str(written_path),
        degraded_storage=degraded_storage,
        storage_notice=storage_notice,
        created_at_epoch=created_epoch,
    )


def row_to_query_summary(row: FrameAuditRow) -> AuditQuerySummary:
    """Decode a persisted SQLite WAL FrameAuditRow into an AuditQuerySummary."""
    try:
        parsed_summary = json.loads(row.summary_json)
    except json.JSONDecodeError:
        parsed_summary = {}
    return AuditQuerySummary(
        frame_id=row.frame_id,
        decision_epoch=row.decision_epoch,
        contract_version=row.contract_version,
        schema_digest=row.schema_digest,
        silo_count=row.silo_count,
        fallback_count=row.fallback_count,
        ood_count=row.ood_count,
        json_path=row.json_path,
        created_at_epoch=row.created_at_epoch,
        summary=parsed_summary,
    )

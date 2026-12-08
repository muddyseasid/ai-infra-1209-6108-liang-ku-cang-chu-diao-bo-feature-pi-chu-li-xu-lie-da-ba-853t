"""Strict point-in-time barrier blocking future moisture assays and outbound inspection labels."""

from __future__ import annotations

import math
from typing import Any, Iterable

from grain_silo_feats.moisture_pit_guard.contracts import (
    LabInspectionRecord,
    PitGuardedObservation,
    PitGuardReport,
    PitLeakageAuditEntry,
)
from grain_silo_feats.silo_event_reader.contracts import SiloWindowBucket


def parse_lab_inspections(raw_records: Iterable[dict[str, Any]]) -> list[LabInspectionRecord]:
    """Parse raw dictionary payloads into typed LabInspectionRecord instances."""
    parsed: list[LabInspectionRecord] = []
    for idx, item in enumerate(raw_records):
        if not isinstance(item, dict):
            continue
        silo_id = str(item.get("silo_id") or "").strip()
        if not silo_id:
            continue
        inspection_id = str(item.get("inspection_id") or f"LAB-AUTO-{idx}").strip()
        try:
            sampled_at = int(item["sampled_at_epoch"])
            available_at = int(item.get("available_at_epoch", sampled_at))
            if "moisture_permille" in item and item["moisture_permille"] is not None:
                moisture = float(item["moisture_permille"]) * 0.1
            else:
                moisture = float(item["moisture_pct"])
        except (KeyError, TypeError, ValueError):
            continue
        if not math.isfinite(moisture):
            continue
        outbound_label = bool(item.get("outbound_label", False))
        quality_grade = str(item.get("quality_grade") or "unspecified").strip()
        parsed.append(
            LabInspectionRecord(
                inspection_id=inspection_id,
                silo_id=silo_id,
                sampled_at_epoch=sampled_at,
                available_at_epoch=available_at,
                moisture_pct=moisture,
                outbound_label=outbound_label,
                quality_grade=quality_grade,
            )
        )
    return parsed


def filter_pit_lab_records(
    inspections: Iterable[LabInspectionRecord],
    decision_epoch: int,
) -> tuple[dict[str, LabInspectionRecord], list[PitLeakageAuditEntry], int, int]:
    """Select at most one latest PIT-safe lab moisture assay per silo.

    Records marked as outbound_label or whose sampled_at_epoch / available_at_epoch exceeds
    decision_epoch are strictly excluded and recorded in the leakage audit trail.
    """
    latest_by_silo: dict[str, LabInspectionRecord] = {}
    blocked: list[PitLeakageAuditEntry] = []
    blocked_future = 0
    blocked_outbound = 0

    for record in inspections:
        if record.outbound_label:
            blocked_outbound += 1
            blocked.append(
                PitLeakageAuditEntry(
                    record_type="lab_inspection",
                    record_id=record.inspection_id,
                    silo_id=record.silo_id,
                    decision_epoch=decision_epoch,
                    observed_epoch=record.available_at_epoch,
                    reason="outbound_label_forbidden_in_features",
                )
            )
            continue

        if record.available_at_epoch > decision_epoch or record.sampled_at_epoch > decision_epoch:
            blocked_future += 1
            observed = max(record.available_at_epoch, record.sampled_at_epoch)
            blocked.append(
                PitLeakageAuditEntry(
                    record_type="lab_inspection",
                    record_id=record.inspection_id,
                    silo_id=record.silo_id,
                    decision_epoch=decision_epoch,
                    observed_epoch=observed,
                    reason="future_lab_availability_cutoff",
                )
            )
            continue

        prev = latest_by_silo.get(record.silo_id)
        if prev is None or (
            record.available_at_epoch,
            record.sampled_at_epoch,
            record.inspection_id,
        ) > (
            prev.available_at_epoch,
            prev.sampled_at_epoch,
            prev.inspection_id,
        ):
            latest_by_silo[record.silo_id] = record

    return latest_by_silo, blocked, blocked_future, blocked_outbound


def apply_pit_barrier(
    buckets: Iterable[SiloWindowBucket],
    inspections: Iterable[LabInspectionRecord],
    decision_epoch: int,
    lab_blend_weight: float = 0.65,
) -> PitGuardReport:
    """Enforce strict point-in-time cutoff on telemetry buckets and lab moisture records."""
    if not (0.0 <= lab_blend_weight <= 1.0):
        raise ValueError("lab_blend_weight must be within [0.0, 1.0]")

    pit_labs, blocked_entries, blocked_future_labs, blocked_outbound = filter_pit_lab_records(
        inspections=inspections,
        decision_epoch=decision_epoch,
    )

    best_bucket_by_silo: dict[str, SiloWindowBucket] = {}
    blocked_future_buckets = 0

    for bucket in buckets:
        if (
            bucket.win_end > decision_epoch
            or bucket.latest_event_epoch >= decision_epoch
            or bucket.latest_ingested_epoch > decision_epoch
        ):
            blocked_future_buckets += 1
            blocked_entries.append(
                PitLeakageAuditEntry(
                    record_type="telemetry_bucket",
                    record_id=f"{bucket.silo_id}:{bucket.win_start}-{bucket.win_end}",
                    silo_id=bucket.silo_id,
                    decision_epoch=decision_epoch,
                    observed_epoch=max(bucket.win_end, bucket.latest_ingested_epoch),
                    reason="future_telemetry_bucket_cutoff",
                )
            )
            continue

        existing = best_bucket_by_silo.get(bucket.silo_id)
        if existing is None or (bucket.win_end, bucket.latest_event_epoch) > (
            existing.win_end,
            existing.latest_event_epoch,
        ):
            best_bucket_by_silo[bucket.silo_id] = bucket

    observations: list[PitGuardedObservation] = []
    for silo_id in sorted(best_bucket_by_silo.keys()):
        bucket = best_bucket_by_silo[silo_id]
        lab = pit_labs.get(silo_id)
        if lab is not None:
            blended_moisture = (
                lab_blend_weight * lab.moisture_pct
                + (1.0 - lab_blend_weight) * bucket.moisture_pct_mean
            )
            moisture_source = "sensor_lab_pit_blend"
            lab_id = lab.inspection_id
            lab_avail = lab.available_at_epoch
        else:
            blended_moisture = bucket.moisture_pct_mean
            moisture_source = "sensor_only"
            lab_id = None
            lab_avail = None

        observations.append(
            PitGuardedObservation(
                silo_id=bucket.silo_id,
                depot_id=bucket.depot_id,
                decision_epoch=decision_epoch,
                grain_temp_c=bucket.grain_temp_c_mean,
                grain_temp_c_max=bucket.grain_temp_c_max,
                moisture_pct=blended_moisture,
                moisture_source=moisture_source,
                pest_per_kg=bucket.pest_per_kg_mean,
                stock_tons=bucket.stock_tons_latest,
                sensor_event_count=bucket.event_count,
                lab_inspection_id=lab_id,
                lab_available_at_epoch=lab_avail,
                telemetry_latest_epoch=bucket.latest_event_epoch,
            )
        )

    return PitGuardReport(
        decision_epoch=decision_epoch,
        observations=tuple(observations),
        blocked_entries=tuple(blocked_entries),
        eligible_lab_count=len(pit_labs),
        blocked_future_lab_count=blocked_future_labs,
        blocked_outbound_label_count=blocked_outbound,
        blocked_future_bucket_count=blocked_future_buckets,
    )

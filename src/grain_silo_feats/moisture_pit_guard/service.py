"""Service facade for enforcing point-in-time feature truncation on grain silo records."""

from __future__ import annotations

from typing import Any, Iterable

from grain_silo_feats.moisture_pit_guard.contracts import (
    LabInspectionRecord,
    PitGuardedObservation,
    PitGuardReport,
)
from grain_silo_feats.moisture_pit_guard.pit_barrier import (
    apply_pit_barrier,
    parse_lab_inspections,
)
from grain_silo_feats.silo_event_reader.contracts import SiloWindowBucket


class MoisturePitGuardService:
    """Enforces point-in-time cutoffs preventing future lab or outbound label leakage."""

    def __init__(self, lab_blend_weight: float = 0.65) -> None:
        if not (0.0 <= lab_blend_weight <= 1.0):
            raise ValueError("lab_blend_weight must be between 0.0 and 1.0")
        self.lab_blend_weight = lab_blend_weight

    def parse_raw_inspections(self, raw_records: Iterable[dict[str, Any]]) -> list[LabInspectionRecord]:
        """Parse raw JSON lab inspection dicts into typed records."""
        return parse_lab_inspections(raw_records)

    def guard_observations(
        self,
        buckets: Iterable[SiloWindowBucket],
        raw_inspections: Iterable[dict[str, Any] | LabInspectionRecord],
        decision_epoch: int,
    ) -> PitGuardReport:
        """Apply strict point-in-time truncation to telemetry buckets and lab inspections."""
        typed_inspections: list[LabInspectionRecord] = []
        raw_buffer: list[dict[str, Any]] = []
        for item in raw_inspections:
            if isinstance(item, LabInspectionRecord):
                typed_inspections.append(item)
            elif isinstance(item, dict):
                raw_buffer.append(item)
        if raw_buffer:
            typed_inspections.extend(parse_lab_inspections(raw_buffer))

        return apply_pit_barrier(
            buckets=buckets,
            inspections=typed_inspections,
            decision_epoch=decision_epoch,
            lab_blend_weight=self.lab_blend_weight,
        )

    def index_by_silo(self, report: PitGuardReport) -> dict[str, PitGuardedObservation]:
        """Index PIT-verified observations by silo_id for fast downstream lookup."""
        return {obs.silo_id: obs for obs in report.observations}

    def check_future_label_invariance(
        self,
        buckets: list[SiloWindowBucket],
        base_inspections: list[LabInspectionRecord],
        mutated_future_inspections: list[LabInspectionRecord],
        decision_epoch: int,
    ) -> dict[str, Any]:
        """Verify that mutating future inspections causes zero drift in historical features."""
        base_report = apply_pit_barrier(
            buckets=buckets,
            inspections=base_inspections,
            decision_epoch=decision_epoch,
            lab_blend_weight=self.lab_blend_weight,
        )
        mutated_report = apply_pit_barrier(
            buckets=buckets,
            inspections=mutated_future_inspections,
            decision_epoch=decision_epoch,
            lab_blend_weight=self.lab_blend_weight,
        )
        base_obs = [obs.as_dict() for obs in base_report.observations]
        mutated_obs = [obs.as_dict() for obs in mutated_report.observations]
        return {
            "invariant": base_obs == mutated_obs,
            "decision_epoch": decision_epoch,
            "observation_count": len(base_obs),
            "base_blocked_future_labs": base_report.blocked_future_lab_count,
            "mutated_blocked_future_labs": mutated_report.blocked_future_lab_count,
        }

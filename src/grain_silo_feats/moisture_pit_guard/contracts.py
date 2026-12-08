"""Data contracts for point-in-time truncation of grain moisture assays and outbound labels."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class LabInspectionRecord:
    """Laboratory moisture assay or outbound quality inspection record."""

    inspection_id: str
    silo_id: str
    sampled_at_epoch: int
    available_at_epoch: int
    moisture_pct: float
    outbound_label: bool = False
    quality_grade: str = "unspecified"

    def as_dict(self) -> dict[str, Any]:
        return {
            "inspection_id": self.inspection_id,
            "silo_id": self.silo_id,
            "sampled_at_epoch": self.sampled_at_epoch,
            "available_at_epoch": self.available_at_epoch,
            "moisture_pct": round(self.moisture_pct, 6),
            "outbound_label": self.outbound_label,
            "quality_grade": self.quality_grade,
        }


@dataclass(frozen=True)
class PitLeakageAuditEntry:
    """Records a telemetry bucket or lab inspection blocked by the point-in-time barrier."""

    record_type: str
    record_id: str
    silo_id: str
    decision_epoch: int
    observed_epoch: int
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "record_type": self.record_type,
            "record_id": self.record_id,
            "silo_id": self.silo_id,
            "decision_epoch": self.decision_epoch,
            "observed_epoch": self.observed_epoch,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class PitGuardedObservation:
    """Point-in-time verified silo observation ready for schema bridging."""

    silo_id: str
    depot_id: str
    decision_epoch: int
    grain_temp_c: float
    grain_temp_c_max: float
    moisture_pct: float
    moisture_source: str
    pest_per_kg: float
    stock_tons: float
    sensor_event_count: int
    lab_inspection_id: str | None = None
    lab_available_at_epoch: int | None = None
    telemetry_latest_epoch: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "silo_id": self.silo_id,
            "depot_id": self.depot_id,
            "decision_epoch": self.decision_epoch,
            "grain_temp_c": round(self.grain_temp_c, 6),
            "grain_temp_c_max": round(self.grain_temp_c_max, 6),
            "moisture_pct": round(self.moisture_pct, 6),
            "moisture_source": self.moisture_source,
            "pest_per_kg": round(self.pest_per_kg, 6),
            "stock_tons": round(self.stock_tons, 6),
            "sensor_event_count": self.sensor_event_count,
            "lab_inspection_id": self.lab_inspection_id,
            "lab_available_at_epoch": self.lab_available_at_epoch,
            "telemetry_latest_epoch": self.telemetry_latest_epoch,
        }


@dataclass(frozen=True)
class PitGuardReport:
    """Complete result of point-in-time filtering across telemetry buckets and lab inspections."""

    decision_epoch: int
    observations: tuple[PitGuardedObservation, ...]
    blocked_entries: tuple[PitLeakageAuditEntry, ...]
    eligible_lab_count: int
    blocked_future_lab_count: int
    blocked_outbound_label_count: int
    blocked_future_bucket_count: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "decision_epoch": self.decision_epoch,
            "observation_count": len(self.observations),
            "eligible_lab_count": self.eligible_lab_count,
            "blocked_future_lab_count": self.blocked_future_lab_count,
            "blocked_outbound_label_count": self.blocked_outbound_label_count,
            "blocked_future_bucket_count": self.blocked_future_bucket_count,
            "observations": [obs.as_dict() for obs in self.observations],
            "blocked_entries": [entry.as_dict() for entry in self.blocked_entries],
        }

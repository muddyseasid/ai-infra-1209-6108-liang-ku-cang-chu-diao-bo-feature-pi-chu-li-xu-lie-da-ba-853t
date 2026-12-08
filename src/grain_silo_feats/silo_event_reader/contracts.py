"""Data contracts for grain silo sensor telemetry parsing and half-open window aggregation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class HalfOpenWindowSpec:
    """Defines a half-open telemetry aggregation interval [win_start, win_end)."""

    win_start: int
    win_end: int

    def __post_init__(self) -> None:
        if self.win_end <= self.win_start:
            raise ValueError(f"Invalid half-open window: [{self.win_start}, {self.win_end})")

    @property
    def duration_sec(self) -> int:
        return self.win_end - self.win_start

    def contains(self, epoch: int) -> bool:
        """Strict half-open membership: win_start <= epoch < win_end."""
        return self.win_start <= epoch < self.win_end

    def as_dict(self) -> dict[str, int]:
        return {
            "win_start": self.win_start,
            "win_end": self.win_end,
            "duration_sec": self.duration_sec,
        }


@dataclass(frozen=True)
class SiloTelemetryEvent:
    """Canonical sensor telemetry observation emitted by a grain silo probe."""

    event_id: str
    silo_id: str
    depot_id: str
    event_epoch: int
    ingested_epoch: int
    grain_temp_c: float
    moisture_pct: float
    pest_per_kg: float
    stock_tons: float
    source_version: str = "v1"

    def as_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "silo_id": self.silo_id,
            "depot_id": self.depot_id,
            "event_epoch": self.event_epoch,
            "ingested_epoch": self.ingested_epoch,
            "grain_temp_c": self.grain_temp_c,
            "moisture_pct": self.moisture_pct,
            "pest_per_kg": self.pest_per_kg,
            "stock_tons": self.stock_tons,
            "source_version": self.source_version,
        }


@dataclass(frozen=True)
class RejectedTelemetryRecord:
    """Malformed or non-finite telemetry record captured during parsing."""

    raw_index: int
    event_id: str
    silo_id: str
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "raw_index": self.raw_index,
            "event_id": self.event_id,
            "silo_id": self.silo_id,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class SiloWindowBucket:
    """Aggregated sensor metrics for one silo within a single half-open window [win_start, win_end)."""

    silo_id: str
    depot_id: str
    win_start: int
    win_end: int
    event_count: int
    grain_temp_c_mean: float
    grain_temp_c_max: float
    moisture_pct_mean: float
    pest_per_kg_mean: float
    stock_tons_latest: float
    latest_event_epoch: int
    latest_ingested_epoch: int
    event_ids: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "silo_id": self.silo_id,
            "depot_id": self.depot_id,
            "win_start": self.win_start,
            "win_end": self.win_end,
            "event_count": self.event_count,
            "grain_temp_c_mean": round(self.grain_temp_c_mean, 6),
            "grain_temp_c_max": round(self.grain_temp_c_max, 6),
            "moisture_pct_mean": round(self.moisture_pct_mean, 6),
            "pest_per_kg_mean": round(self.pest_per_kg_mean, 6),
            "stock_tons_latest": round(self.stock_tons_latest, 6),
            "latest_event_epoch": self.latest_event_epoch,
            "latest_ingested_epoch": self.latest_ingested_epoch,
            "event_ids": list(self.event_ids),
        }


@dataclass(frozen=True)
class TelemetryParseResult:
    """Structured output of parsing and bucketing a batch of raw telemetry payloads."""

    accepted_events: tuple[SiloTelemetryEvent, ...]
    rejected_records: tuple[RejectedTelemetryRecord, ...]
    buckets: tuple[SiloWindowBucket, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        return {
            "accepted_count": len(self.accepted_events),
            "rejected_count": len(self.rejected_records),
            "bucket_count": len(self.buckets),
            "rejected_records": [r.as_dict() for r in self.rejected_records],
            "buckets": [b.as_dict() for b in self.buckets],
        }

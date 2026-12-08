"""Service facade for grain silo telemetry ingestion and half-open window bucketing."""

from __future__ import annotations

from typing import Any, Iterable

from grain_silo_feats.silo_event_reader.contracts import (
    HalfOpenWindowSpec,
    SiloTelemetryEvent,
    SiloWindowBucket,
    TelemetryParseResult,
)
from grain_silo_feats.silo_event_reader.telemetry_parser import (
    aggregate_events_into_windows,
    assign_half_open_window,
    parse_raw_telemetry,
)


class SiloEventReaderService:
    """Coordinates telemetry validation and half-open window aggregation."""

    def ingest_and_bucket(
        self,
        raw_events: Iterable[dict[str, Any]],
        anchor_epoch: int,
        window_sec: int,
        default_source_version: str = "v1",
        target_window: HalfOpenWindowSpec | None = None,
    ) -> TelemetryParseResult:
        """Parse raw telemetry dicts and aggregate into strict half-open windows."""
        accepted, rejected = parse_raw_telemetry(
            raw_events=raw_events,
            default_source_version=default_source_version,
        )
        buckets = aggregate_events_into_windows(
            events=accepted,
            anchor_epoch=anchor_epoch,
            window_sec=window_sec,
            target_window=target_window,
        )
        return TelemetryParseResult(
            accepted_events=tuple(accepted),
            rejected_records=tuple(rejected),
            buckets=tuple(buckets),
        )

    def bucket_for_decision_window(
        self,
        raw_events: Iterable[dict[str, Any]],
        decision_epoch: int,
        window_sec: int,
        default_source_version: str = "v1",
    ) -> TelemetryParseResult:
        """Aggregate telemetry strictly inside [decision_epoch - window_sec, decision_epoch)."""
        if window_sec <= 0:
            raise ValueError("window_sec must be positive")
        win = HalfOpenWindowSpec(win_start=decision_epoch - window_sec, win_end=decision_epoch)
        return self.ingest_and_bucket(
            raw_events=raw_events,
            anchor_epoch=win.win_start,
            window_sec=window_sec,
            default_source_version=default_source_version,
            target_window=win,
        )

    def partition_contiguous_windows(
        self,
        events: Iterable[SiloTelemetryEvent],
        start_epoch: int,
        window_sec: int,
        window_count: int,
    ) -> list[tuple[HalfOpenWindowSpec, list[SiloWindowBucket]]]:
        """Partition events across consecutive half-open windows with zero boundary overlap."""
        if window_count <= 0:
            raise ValueError("window_count must be positive")
        materialized = list(events)
        partitions: list[tuple[HalfOpenWindowSpec, list[SiloWindowBucket]]] = []
        for idx in range(window_count):
            win = HalfOpenWindowSpec(
                win_start=start_epoch + idx * window_sec,
                win_end=start_epoch + (idx + 1) * window_sec,
            )
            buckets = aggregate_events_into_windows(
                events=materialized,
                anchor_epoch=start_epoch,
                window_sec=window_sec,
                target_window=win,
            )
            partitions.append((win, buckets))
        return partitions

    def locate_window(self, event_epoch: int, anchor_epoch: int, window_sec: int) -> HalfOpenWindowSpec:
        """Return the unique half-open window owning event_epoch."""
        return assign_half_open_window(event_epoch, anchor_epoch, window_sec)

    def summarize_window_coverage(
        self,
        buckets: Iterable[SiloWindowBucket],
        expected_silo_ids: Iterable[str],
    ) -> dict[str, Any]:
        """Compute active vs missing silo lists for a bucketed window."""
        expected = sorted(set(expected_silo_ids))
        observed = {b.silo_id for b in buckets}
        missing = [sid for sid in expected if sid not in observed]
        active = [sid for sid in expected if sid in observed]
        total = len(expected)
        coverage_ratio = (len(active) / total) if total > 0 else 0.0
        return {
            "expected_count": total,
            "active_count": len(active),
            "missing_count": len(missing),
            "coverage_ratio": round(coverage_ratio, 6),
            "active_silos": active,
            "missing_silos": missing,
        }

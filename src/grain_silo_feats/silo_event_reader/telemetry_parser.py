"""Telemetry payload parser and strict half-open [win_start, win_end) bucketing engine."""

from __future__ import annotations

import math
from typing import Any, Iterable

from grain_silo_feats.silo_event_reader.contracts import (
    HalfOpenWindowSpec,
    RejectedTelemetryRecord,
    SiloTelemetryEvent,
    SiloWindowBucket,
)


def _extract_finite_float(raw: dict[str, Any], keys: tuple[str, ...], scale: float = 1.0) -> tuple[float | None, str]:
    for key in keys:
        if key in raw and raw[key] is not None:
            try:
                value = float(raw[key])
            except (TypeError, ValueError):
                return None, f"non_numeric_field:{key}"
            if not math.isfinite(value):
                return None, f"non_finite_field:{key}"
            return value * scale, ""
    return None, f"missing_field:{keys[0]}"


def _extract_epoch(raw: dict[str, Any], key: str, fallback: int | None = None) -> tuple[int | None, str]:
    if key not in raw or raw[key] is None:
        if fallback is not None:
            return fallback, ""
        return None, f"missing_epoch:{key}"
    try:
        value = int(raw[key])
    except (TypeError, ValueError):
        return None, f"invalid_epoch:{key}"
    if value < 0:
        return None, f"negative_epoch:{key}"
    return value, ""


def parse_raw_telemetry(
    raw_events: Iterable[dict[str, Any]],
    default_source_version: str = "v1",
) -> tuple[list[SiloTelemetryEvent], list[RejectedTelemetryRecord]]:
    """Parse heterogeneous v1/v2 raw sensor dicts into canonical SiloTelemetryEvent items."""
    accepted: list[SiloTelemetryEvent] = []
    rejected: list[RejectedTelemetryRecord] = []

    for idx, item in enumerate(raw_events):
        if not isinstance(item, dict):
            rejected.append(RejectedTelemetryRecord(idx, "", "", "record_not_dict"))
            continue

        event_id = str(item.get("event_id") or f"AUTO-EVT-{idx}").strip()
        silo_id = str(item.get("silo_id") or "").strip()
        depot_id = str(item.get("depot_id") or "").strip()
        if not silo_id:
            rejected.append(RejectedTelemetryRecord(idx, event_id, "", "missing_silo_id"))
            continue

        event_epoch, err = _extract_epoch(item, "event_epoch")
        if err or event_epoch is None:
            rejected.append(RejectedTelemetryRecord(idx, event_id, silo_id, err))
            continue

        ingested_epoch, ing_err = _extract_epoch(item, "ingested_epoch", fallback=event_epoch)
        if ing_err or ingested_epoch is None:
            rejected.append(RejectedTelemetryRecord(idx, event_id, silo_id, ing_err))
            continue
        if ingested_epoch < event_epoch:
            ingested_epoch = event_epoch

        source_version = str(item.get("source_version") or default_source_version).strip().lower()
        if "moisture_permille" in item or "stock_kg" in item or "core_temp_c" in item:
            source_version = "v2"

        temp_val, temp_err = _extract_finite_float(item, ("grain_temp_c", "core_temp_c", "temp_celsius"))
        if temp_err or temp_val is None:
            rejected.append(RejectedTelemetryRecord(idx, event_id, silo_id, temp_err))
            continue

        if "moisture_permille" in item and item["moisture_permille"] is not None:
            moist_val, moist_err = _extract_finite_float(item, ("moisture_permille",), scale=0.1)
        else:
            moist_val, moist_err = _extract_finite_float(item, ("moisture_pct",), scale=1.0)
        if moist_err or moist_val is None:
            rejected.append(RejectedTelemetryRecord(idx, event_id, silo_id, moist_err))
            continue

        pest_val, pest_err = _extract_finite_float(item, ("pest_per_kg", "pest_density_idx"))
        if pest_err or pest_val is None:
            rejected.append(RejectedTelemetryRecord(idx, event_id, silo_id, pest_err))
            continue

        if "stock_kg" in item and item["stock_kg"] is not None:
            stock_val, stock_err = _extract_finite_float(item, ("stock_kg",), scale=0.001)
        else:
            stock_val, stock_err = _extract_finite_float(item, ("stock_tons",), scale=1.0)
        if stock_err or stock_val is None:
            rejected.append(RejectedTelemetryRecord(idx, event_id, silo_id, stock_err))
            continue

        accepted.append(
            SiloTelemetryEvent(
                event_id=event_id,
                silo_id=silo_id,
                depot_id=depot_id or "UNKNOWN-DEPOT",
                event_epoch=event_epoch,
                ingested_epoch=ingested_epoch,
                grain_temp_c=temp_val,
                moisture_pct=moist_val,
                pest_per_kg=pest_val,
                stock_tons=stock_val,
                source_version=source_version,
            )
        )

    return accepted, rejected


def assign_half_open_window(event_epoch: int, anchor_epoch: int, window_sec: int) -> HalfOpenWindowSpec:
    """Assign an event timestamp to its unique half-open window [win_start, win_end).

    Events landing on an exact boundary (event_epoch == win_end of prior bucket) map
    exclusively to the next window starting at that boundary.
    """
    if window_sec <= 0:
        raise ValueError("window_sec must be positive")
    offset = event_epoch - anchor_epoch
    bucket_index = math.floor(offset / window_sec)
    win_start = anchor_epoch + bucket_index * window_sec
    return HalfOpenWindowSpec(win_start=win_start, win_end=win_start + window_sec)


def aggregate_events_into_windows(
    events: Iterable[SiloTelemetryEvent],
    anchor_epoch: int,
    window_sec: int,
    target_window: HalfOpenWindowSpec | None = None,
) -> list[SiloWindowBucket]:
    """Aggregate canonical telemetry events by (silo_id, [win_start, win_end))."""
    grouped: dict[tuple[str, int, int], list[SiloTelemetryEvent]] = {}
    seen_event_ids: set[str] = set()

    for event in events:
        if event.event_id in seen_event_ids:
            continue
        seen_event_ids.add(event.event_id)

        if target_window is not None:
            if not target_window.contains(event.event_epoch):
                continue
            win = target_window
        else:
            win = assign_half_open_window(event.event_epoch, anchor_epoch, window_sec)

        key = (event.silo_id, win.win_start, win.win_end)
        grouped.setdefault(key, []).append(event)

    buckets: list[SiloWindowBucket] = []
    for (silo_id, win_start, win_end), group in sorted(grouped.items()):
        ordered = sorted(group, key=lambda ev: (ev.event_epoch, ev.ingested_epoch, ev.event_id))
        count = len(ordered)
        temp_sum = sum(ev.grain_temp_c for ev in ordered)
        temp_max = max(ev.grain_temp_c for ev in ordered)
        moist_sum = sum(ev.moisture_pct for ev in ordered)
        pest_sum = sum(ev.pest_per_kg for ev in ordered)
        latest = ordered[-1]
        latest_ingested = max(ev.ingested_epoch for ev in ordered)
        buckets.append(
            SiloWindowBucket(
                silo_id=silo_id,
                depot_id=latest.depot_id,
                win_start=win_start,
                win_end=win_end,
                event_count=count,
                grain_temp_c_mean=temp_sum / count,
                grain_temp_c_max=temp_max,
                moisture_pct_mean=moist_sum / count,
                pest_per_kg_mean=pest_sum / count,
                stock_tons_latest=latest.stock_tons,
                latest_event_epoch=latest.event_epoch,
                latest_ingested_epoch=latest_ingested,
                event_ids=tuple(ev.event_id for ev in ordered),
            )
        )

    return buckets

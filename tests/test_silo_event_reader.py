"""Unit tests for silo_event_reader telemetry parsing and half-open window bucketing."""

from __future__ import annotations

import math
import unittest

from grain_silo_feats.silo_event_reader import (
    HalfOpenWindowSpec,
    SiloEventReaderService,
)


class TestSiloEventReader(unittest.TestCase):
    def setUp(self) -> None:
        self.service = SiloEventReaderService()

    def test_half_open_boundary_no_double_count(self) -> None:
        anchor = 1_700_000_000
        step = 3600
        boundary_ts = anchor + step
        raw_events = [
            {
                "event_id": "E-1",
                "silo_id": "SL-01",
                "depot_id": "DP-1",
                "event_epoch": anchor,
                "temp_celsius": 15.0,
                "moisture_pct": 13.0,
                "pest_per_kg": 0.2,
                "stock_tons": 4000.0,
            },
            {
                "event_id": "E-BOUNDARY",
                "silo_id": "SL-01",
                "depot_id": "DP-1",
                "event_epoch": boundary_ts,
                "temp_celsius": 28.0,
                "moisture_pct": 16.0,
                "pest_per_kg": 5.0,
                "stock_tons": 3950.0,
            },
            {
                "event_id": "E-3",
                "silo_id": "SL-01",
                "depot_id": "DP-1",
                "event_epoch": boundary_ts + 120,
                "temp_celsius": 26.0,
                "moisture_pct": 15.0,
                "pest_per_kg": 3.0,
                "stock_tons": 3940.0,
            },
        ]
        parsed = self.service.ingest_and_bucket(raw_events, anchor_epoch=anchor, window_sec=step)
        partitions = self.service.partition_contiguous_windows(
            parsed.accepted_events,
            start_epoch=anchor,
            window_sec=step,
            window_count=2,
        )
        win0_buckets = partitions[0][1]
        win1_buckets = partitions[1][1]

        self.assertEqual(len(win0_buckets), 1)
        self.assertEqual(win0_buckets[0].event_ids, ("E-1",))
        self.assertAlmostEqual(win0_buckets[0].grain_temp_c_mean, 15.0)

        self.assertEqual(len(win1_buckets), 1)
        self.assertEqual(win1_buckets[0].event_ids, ("E-BOUNDARY", "E-3"))
        self.assertAlmostEqual(win1_buckets[0].grain_temp_c_mean, 27.0)

        # Total counted events across adjacent windows equals exact input event count.
        total_counted = sum(b.event_count for _, blist in partitions for b in blist)
        self.assertEqual(total_counted, 3)

    def test_v2_payload_units_normalized_to_canonical(self) -> None:
        raw_events = [
            {
                "event_id": "E-V2",
                "silo_id": "SL-02",
                "depot_id": "DP-2",
                "event_epoch": 1_700_000_500,
                "core_temp_c": 19.5,
                "moisture_permille": 134.0,
                "pest_density_idx": 0.75,
                "stock_kg": 5_250_000.0,
            }
        ]
        res = self.service.ingest_and_bucket(raw_events, anchor_epoch=1_700_000_000, window_sec=3600)
        self.assertEqual(len(res.accepted_events), 1)
        ev = res.accepted_events[0]
        self.assertEqual(ev.source_version, "v2")
        self.assertAlmostEqual(ev.moisture_pct, 13.4)
        self.assertAlmostEqual(ev.stock_tons, 5250.0)

    def test_malformed_and_non_finite_records_rejected(self) -> None:
        raw_events = [
            {"event_id": "BAD-SILO", "event_epoch": 100, "temp_celsius": 10.0, "moisture_pct": 12.0, "pest_per_kg": 0.1, "stock_tons": 100.0},
            {"event_id": "BAD-NAN", "silo_id": "SL-01", "event_epoch": 100, "temp_celsius": math.nan, "moisture_pct": 12.0, "pest_per_kg": 0.1, "stock_tons": 100.0},
            {"event_id": "BAD-INF", "silo_id": "SL-01", "event_epoch": 100, "temp_celsius": 10.0, "moisture_pct": math.inf, "pest_per_kg": 0.1, "stock_tons": 100.0},
            {"event_id": "BAD-EPOCH", "silo_id": "SL-01", "event_epoch": -5, "temp_celsius": 10.0, "moisture_pct": 12.0, "pest_per_kg": 0.1, "stock_tons": 100.0},
        ]
        res = self.service.ingest_and_bucket(raw_events, anchor_epoch=0, window_sec=3600)
        self.assertEqual(len(res.accepted_events), 0)
        self.assertEqual(len(res.rejected_records), 4)

    def test_duplicate_event_ids_deduplicated_in_bucket(self) -> None:
        raw_events = [
            {"event_id": "DUP-1", "silo_id": "SL-03", "depot_id": "DP-1", "event_epoch": 1000, "temp_celsius": 18.0, "moisture_pct": 13.0, "pest_per_kg": 0.5, "stock_tons": 3000.0},
            {"event_id": "DUP-1", "silo_id": "SL-03", "depot_id": "DP-1", "event_epoch": 1000, "temp_celsius": 40.0, "moisture_pct": 25.0, "pest_per_kg": 9.0, "stock_tons": 1000.0},
        ]
        res = self.service.ingest_and_bucket(raw_events, anchor_epoch=0, window_sec=3600)
        self.assertEqual(len(res.buckets), 1)
        self.assertEqual(res.buckets[0].event_count, 1)
        self.assertAlmostEqual(res.buckets[0].grain_temp_c_mean, 18.0)

    def test_decision_window_excludes_exact_decision_epoch(self) -> None:
        decision_epoch = 7200
        raw_events = [
            {"event_id": "IN-WIN", "silo_id": "SL-04", "depot_id": "DP-1", "event_epoch": 7199, "temp_celsius": 20.0, "moisture_pct": 13.5, "pest_per_kg": 0.4, "stock_tons": 2200.0},
            {"event_id": "AT-END", "silo_id": "SL-04", "depot_id": "DP-1", "event_epoch": 7200, "temp_celsius": 35.0, "moisture_pct": 19.0, "pest_per_kg": 8.0, "stock_tons": 2000.0},
        ]
        res = self.service.bucket_for_decision_window(raw_events, decision_epoch=decision_epoch, window_sec=3600)
        self.assertEqual(len(res.buckets), 1)
        self.assertEqual(res.buckets[0].event_ids, ("IN-WIN",))

    def test_window_coverage_summary_and_invalid_spec(self) -> None:
        with self.assertRaises(ValueError):
            HalfOpenWindowSpec(win_start=500, win_end=500)
        raw_events = [
            {"event_id": "E-COV", "silo_id": "SL-A", "depot_id": "DP-1", "event_epoch": 100, "temp_celsius": 17.0, "moisture_pct": 12.8, "pest_per_kg": 0.1, "stock_tons": 3100.0},
        ]
        res = self.service.ingest_and_bucket(raw_events, anchor_epoch=0, window_sec=3600)
        summary = self.service.summarize_window_coverage(res.buckets, ["SL-A", "SL-B", "SL-C"])
        self.assertEqual(summary["active_silos"], ["SL-A"])
        self.assertEqual(summary["missing_silos"], ["SL-B", "SL-C"])
        self.assertAlmostEqual(summary["coverage_ratio"], 1.0 / 3.0, places=5)


if __name__ == "__main__":
    unittest.main()

"""Unit tests for moisture_pit_guard strict point-in-time truncation barrier."""

from __future__ import annotations

import unittest

from grain_silo_feats.moisture_pit_guard import (
    LabInspectionRecord,
    MoisturePitGuardService,
)
from grain_silo_feats.silo_event_reader import SiloWindowBucket


class TestMoisturePitGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.service = MoisturePitGuardService(lab_blend_weight=0.6)
        self.decision_epoch = 1_733_457_600
        self.valid_bucket = SiloWindowBucket(
            silo_id="SL-01",
            depot_id="DP-01",
            win_start=self.decision_epoch - 3600,
            win_end=self.decision_epoch,
            event_count=2,
            grain_temp_c_mean=18.0,
            grain_temp_c_max=18.5,
            moisture_pct_mean=13.0,
            pest_per_kg_mean=0.5,
            stock_tons_latest=5000.0,
            latest_event_epoch=self.decision_epoch - 60,
            latest_ingested_epoch=self.decision_epoch - 30,
            event_ids=("E1", "E2"),
        )

    def test_future_inspection_mutation_invariance(self) -> None:
        base_labs = [
            LabInspectionRecord("L-PAST", "SL-01", self.decision_epoch - 7200, self.decision_epoch - 1800, 14.0, False, "grade_1"),
            LabInspectionRecord("L-FUTURE-DELAYED", "SL-01", self.decision_epoch - 600, self.decision_epoch + 1200, 15.2, False, "grade_2"),
            LabInspectionRecord("L-OUTBOUND", "SL-01", self.decision_epoch - 300, self.decision_epoch + 3600, 17.5, True, "rejected"),
        ]
        mutated_labs = [
            LabInspectionRecord("L-PAST", "SL-01", self.decision_epoch - 7200, self.decision_epoch - 1800, 14.0, False, "grade_1"),
            LabInspectionRecord("L-FUTURE-DELAYED", "SL-01", self.decision_epoch - 600, self.decision_epoch + 1200, 29.9, False, "spoiled"),
            LabInspectionRecord("L-OUTBOUND", "SL-01", self.decision_epoch - 300, self.decision_epoch + 3600, 31.5, True, "catastrophic"),
        ]
        check = self.service.check_future_label_invariance(
            buckets=[self.valid_bucket],
            base_inspections=base_labs,
            mutated_future_inspections=mutated_labs,
            decision_epoch=self.decision_epoch,
        )
        self.assertTrue(check["invariant"])
        self.assertEqual(check["base_blocked_future_labs"], 1)
        self.assertEqual(check["mutated_blocked_future_labs"], 1)

    def test_outbound_label_always_blocked_even_if_earlier_epoch(self) -> None:
        inspections = [
            LabInspectionRecord("L-OUT-EARLY", "SL-01", self.decision_epoch - 4000, self.decision_epoch - 1000, 22.0, True, "outbound"),
        ]
        report = self.service.guard_observations([self.valid_bucket], inspections, self.decision_epoch)
        self.assertEqual(report.blocked_outbound_label_count, 1)
        self.assertEqual(report.eligible_lab_count, 0)
        self.assertEqual(report.observations[0].moisture_source, "sensor_only")
        self.assertAlmostEqual(report.observations[0].moisture_pct, 13.0)

    def test_delayed_lab_sampled_before_but_available_after_cutoff_blocked(self) -> None:
        inspections = [
            LabInspectionRecord("L-LATE", "SL-01", self.decision_epoch - 300, self.decision_epoch + 1, 19.0, False, "grade_3"),
        ]
        report = self.service.guard_observations([self.valid_bucket], inspections, self.decision_epoch)
        self.assertEqual(report.blocked_future_lab_count, 1)
        self.assertAlmostEqual(report.observations[0].moisture_pct, 13.0)

    def test_latest_eligible_pit_lab_blended_with_sensor(self) -> None:
        inspections = [
            LabInspectionRecord("L-OLD", "SL-01", self.decision_epoch - 9000, self.decision_epoch - 5000, 12.0, False, "grade_1"),
            LabInspectionRecord("L-EXACT", "SL-01", self.decision_epoch - 1000, self.decision_epoch, 15.0, False, "grade_2"),
        ]
        report = self.service.guard_observations([self.valid_bucket], inspections, self.decision_epoch)
        self.assertEqual(report.eligible_lab_count, 1)
        obs = report.observations[0]
        self.assertEqual(obs.lab_inspection_id, "L-EXACT")
        # 0.6 * 15.0 + 0.4 * 13.0 = 14.2
        self.assertAlmostEqual(obs.moisture_pct, 14.2, places=6)

    def test_future_telemetry_bucket_blocked(self) -> None:
        future_bucket = SiloWindowBucket(
            silo_id="SL-02",
            depot_id="DP-01",
            win_start=self.decision_epoch,
            win_end=self.decision_epoch + 3600,
            event_count=1,
            grain_temp_c_mean=25.0,
            grain_temp_c_max=25.0,
            moisture_pct_mean=15.5,
            pest_per_kg_mean=1.2,
            stock_tons_latest=4200.0,
            latest_event_epoch=self.decision_epoch + 10,
            latest_ingested_epoch=self.decision_epoch + 20,
            event_ids=("E-FUT",),
        )
        report = self.service.guard_observations([self.valid_bucket, future_bucket], [], self.decision_epoch)
        self.assertEqual(report.blocked_future_bucket_count, 1)
        self.assertEqual(len(report.observations), 1)
        self.assertEqual(report.observations[0].silo_id, "SL-01")

    def test_parse_raw_permille_inspections_and_index_lookup(self) -> None:
        raw_labs = [
            {
                "inspection_id": "L-V2",
                "silo_id": "SL-01",
                "sampled_at_epoch": self.decision_epoch - 1200,
                "available_at_epoch": self.decision_epoch - 600,
                "moisture_permille": 145.0,
                "outbound_label": False,
            }
        ]
        report = self.service.guard_observations([self.valid_bucket], raw_labs, self.decision_epoch)
        indexed = self.service.index_by_silo(report)
        self.assertIn("SL-01", indexed)
        # 0.6 * 14.5 + 0.4 * 13.0 = 13.9
        self.assertAlmostEqual(indexed["SL-01"].moisture_pct, 13.9, places=6)


if __name__ == "__main__":
    unittest.main()

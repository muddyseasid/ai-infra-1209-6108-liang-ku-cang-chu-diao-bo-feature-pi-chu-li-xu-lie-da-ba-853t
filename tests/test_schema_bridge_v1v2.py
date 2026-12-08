"""Unit tests for schema_bridge_v1v2 bidirectional v1/v2 feature adaptation."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from grain_silo_feats.contract_registry import ContractRegistryService
from grain_silo_feats.core import SiloWalStore
from grain_silo_feats.moisture_pit_guard import PitGuardedObservation
from grain_silo_feats.schema_bridge_v1v2 import (
    CanonicalSiloMetrics,
    SchemaBridgeService,
)


class TestSchemaBridgeV1V2(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = SiloWalStore(Path(self._tmp.name) / "bridge.sqlite3")
        self.registry = ContractRegistryService(self.store)
        self.bridge = SchemaBridgeService()
        self.v1_def = self.registry.get_definition("v1")
        self.v2_def = self.registry.get_definition("v2")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_v1_to_v2_field_rename_and_unit_conversion(self) -> None:
        v1_payload = {
            "silo_id": "SL-10",
            "depot_id": "DP-1",
            "temp_celsius": 21.5,
            "moisture_pct": 13.4,
            "pest_per_kg": 0.9,
            "stock_tons": 4.25,
        }
        bridged = self.bridge.convert_external_payload(v1_payload, self.v1_def, self.v2_def)
        ext = bridged.external_fields
        self.assertEqual(bridged.target_version, "v2")
        self.assertAlmostEqual(ext["core_temp_c"], 21.5)
        self.assertAlmostEqual(ext["moisture_permille"], 134.0)
        self.assertAlmostEqual(ext["pest_density_idx"], 0.9)
        self.assertAlmostEqual(ext["stock_kg"], 4250.0)
        self.assertEqual(ext["thermal_band_v2"], 2)
        self.assertEqual(ext["humidity_band_v2"], 2)

    def test_v2_to_v1_roundtrip_backward_compatibility(self) -> None:
        v2_payload = {
            "silo_id": "SL-11",
            "depot_id": "DP-2",
            "core_temp_c": 14.0,
            "moisture_permille": 122.0,
            "pest_density_idx": 0.3,
            "stock_kg": 6_150_000.0,
        }
        back_v1 = self.bridge.convert_external_payload(v2_payload, self.v2_def, self.v1_def)
        ext = back_v1.external_fields
        self.assertEqual(back_v1.target_version, "v1")
        self.assertAlmostEqual(ext["temp_celsius"], 14.0)
        self.assertAlmostEqual(ext["moisture_pct"], 12.2)
        self.assertAlmostEqual(ext["stock_tons"], 6150.0)
        self.assertEqual(ext["temp_grade_v1"], 0)
        self.assertEqual(ext["moisture_grade_v1"], 0)

    def test_bucket_boundary_edges_between_v1_and_v2(self) -> None:
        canonical = CanonicalSiloMetrics(
            silo_id="SL-EDGE",
            depot_id="DP-1",
            grain_temp_c=25.0,
            moisture_pct=14.5,
            pest_per_kg=1.0,
            stock_tons=3000.0,
        )
        v1_out = self.bridge.bridge_canonical(canonical, self.v1_def)
        v2_out = self.bridge.bridge_canonical(canonical, self.v2_def)
        self.assertEqual(v1_out.temp_bucket, 2)
        self.assertEqual(v1_out.moisture_bucket, 2)
        self.assertEqual(v2_out.temp_bucket, 3)
        self.assertEqual(v2_out.moisture_bucket, 3)

    def test_bridge_pit_observation_batch(self) -> None:
        obs = PitGuardedObservation(
            silo_id="SL-PIT",
            depot_id="DP-3",
            decision_epoch=1_733_457_600,
            grain_temp_c=19.0,
            grain_temp_c_max=19.4,
            moisture_pct=13.2,
            moisture_source="sensor_lab_pit_blend",
            pest_per_kg=0.4,
            stock_tons=5100.0,
            sensor_event_count=3,
        )
        bridged_list = self.bridge.bridge_observations([obs], self.v2_def)
        self.assertEqual(len(bridged_list), 1)
        self.assertEqual(bridged_list[0].schema_digest, self.v2_def.schema_digest)
        self.assertAlmostEqual(bridged_list[0].external_fields["moisture_permille"], 132.0)

    def test_digest_invalidation_clears_cached_plan(self) -> None:
        canonical = CanonicalSiloMetrics("SL-CACHE", "DP-1", 18.0, 13.0, 0.5, 4000.0)
        self.bridge.bridge_canonical(canonical, self.v1_def)
        self.assertEqual(self.bridge.cached_digest, self.v1_def.schema_digest)

        self.registry.register_subscriber(self.bridge)
        res = self.registry.upgrade_contract("v2", expected_revision=1)
        self.assertEqual(self.bridge.cached_digest, self.v2_def.schema_digest)
        self.assertEqual(self.bridge.invalidation_count, 1)
        self.assertEqual(res.invalidation_receipts[0].previous_digest, self.v1_def.schema_digest)

    def test_lazy_digest_switch_auto_invalidates_without_push(self) -> None:
        canonical = CanonicalSiloMetrics("SL-LAZY", "DP-1", 20.0, 14.0, 0.7, 3500.0)
        out1 = self.bridge.bridge_canonical(canonical, self.v1_def)
        out2 = self.bridge.bridge_canonical(canonical, self.v2_def)
        self.assertNotEqual(out1.schema_digest, out2.schema_digest)
        self.assertEqual(self.bridge.cached_digest, self.v2_def.schema_digest)


if __name__ == "__main__":
    unittest.main()

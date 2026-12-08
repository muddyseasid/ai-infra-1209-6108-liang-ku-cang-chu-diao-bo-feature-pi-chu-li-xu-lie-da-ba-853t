"""Unit tests for regional_fallback tiered outage cascade and division-safe metrics."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from grain_silo_feats.contract_registry import ContractRegistryService
from grain_silo_feats.core import SiloWalStore
from grain_silo_feats.regional_fallback import RegionalFallbackService, SiloMetadata
from grain_silo_feats.schema_bridge_v1v2 import CanonicalSiloMetrics, SchemaBridgeService
from grain_silo_feats.welford_scaler_ops import WelfordScalerService


class TestRegionalFallback(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = SiloWalStore(Path(self._tmp.name) / "fallback.sqlite3")
        self.registry = ContractRegistryService(self.store)
        self.bridge = SchemaBridgeService()
        self.scaler = WelfordScalerService()
        self.fallback = RegionalFallbackService()
        self.v1_def = self.registry.get_definition("v1")
        self.v2_def = self.registry.get_definition("v2")
        self.baselines = {
            "northeast_cold": {
                "grain_temp_c": 14.5,
                "moisture_pct": 13.4,
                "pest_per_kg": 0.4,
                "stock_tons": 5000.0,
            },
            "south_coastal_warm": {
                "grain_temp_c": 26.0,
                "moisture_pct": 14.8,
                "pest_per_kg": 2.1,
                "stock_tons": 3600.0,
            },
        }
        self.cal_series = {
            "grain_temp_c": [14.0, 17.0, 20.0, 23.0, 26.0],
            "moisture_pct": [12.5, 13.0, 13.5, 14.0, 14.5],
            "pest_per_kg": [0.2, 0.5, 0.9, 1.3, 1.8],
            "stock_tons": [3500.0, 4200.0, 4900.0, 5600.0, 6200.0],
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_tiered_cascade_depot_climate_global_prior(self) -> None:
        silos = [
            SiloMetadata("SL-LIVE", "DP-NE", "northeast_cold", "corn", 6000.0, 1),
            SiloMetadata("SL-DEPOT-FB", "DP-NE", "northeast_cold", "corn", 4000.0, 0),
            SiloMetadata("SL-CLIMATE-FB", "DP-SC", "south_coastal_warm", "rice", 5000.0, 1),
            SiloMetadata("SL-GLOBAL-FB", "DP-NEW", "unseen_zone", "wheat", 3000.0, 0),
        ]
        live_bridged = [
            self.bridge.bridge_canonical(
                CanonicalSiloMetrics("SL-LIVE", "DP-NE", 15.2, 13.1, 0.3, 5200.0),
                self.v1_def,
            )
        ]
        cal = self.scaler.fit_or_get_calibration(self.cal_series, self.v1_def, force_refit=True)
        live_scaled = [self.scaler.scale_single(live_bridged[0], cal, self.v1_def)]

        report = self.fallback.resolve_batch(
            silos=silos,
            bridged_records=live_bridged,
            scaled_vectors=live_scaled,
            definition=self.v1_def,
            raw_climate_baselines=self.baselines,
        )
        by_id = {r.silo_id: r for r in report.rows}
        self.assertEqual(by_id["SL-LIVE"].fallback_tier, "live_sensor")
        self.assertEqual(by_id["SL-DEPOT-FB"].fallback_tier, "depot_mean")
        self.assertAlmostEqual(by_id["SL-DEPOT-FB"].canonical.grain_temp_c, 15.2)
        self.assertAlmostEqual(by_id["SL-DEPOT-FB"].canonical.stock_tons, 4000.0)
        self.assertEqual(by_id["SL-CLIMATE-FB"].fallback_tier, "climate_baseline")
        self.assertAlmostEqual(by_id["SL-CLIMATE-FB"].canonical.grain_temp_c, 26.0)
        self.assertEqual(by_id["SL-GLOBAL-FB"].fallback_tier, "global_prior")
        self.assertAlmostEqual(by_id["SL-GLOBAL-FB"].canonical.grain_temp_c, 18.5)
        self.assertAlmostEqual(by_id["SL-GLOBAL-FB"].canonical.stock_tons, 3000.0)

    def test_empty_active_sensors_and_zero_positive_bucket_safe_metrics(self) -> None:
        silos = [
            SiloMetadata("SL-OFF-1", "DP-A", "northeast_cold", "corn", 5000.0, 0),
            SiloMetadata("SL-OFF-2", "DP-B", "unknown_zone", "wheat", 5000.0, 0),
        ]
        report = self.fallback.resolve_batch(
            silos=silos,
            bridged_records=[],
            scaled_vectors=[],
            definition=self.v1_def,
            raw_climate_baselines=self.baselines,
        )
        m = report.metrics
        self.assertTrue(m.empty_active_sensors)
        self.assertTrue(m.zero_positive_bucket)
        self.assertEqual(m.live_healthy_count, 0)
        self.assertEqual(m.positive_risk_count, 0)
        self.assertEqual(m.live_coverage_rate, 0.0)
        self.assertEqual(m.positive_risk_live_coverage, 0.0)
        self.assertEqual(m.fallback_rate, 1.0)

    def test_completely_empty_silo_batch_safe_metrics(self) -> None:
        report = self.fallback.resolve_batch(
            silos=[],
            bridged_records=[],
            scaled_vectors=[],
            definition=self.v1_def,
            raw_climate_baselines=self.baselines,
        )
        m = report.metrics
        self.assertEqual(m.total_silos, 0)
        self.assertEqual(m.live_coverage_rate, 0.0)
        self.assertEqual(m.fallback_rate, 0.0)
        self.assertEqual(m.positive_risk_live_coverage, 0.0)
        self.assertTrue(m.empty_active_sensors)
        self.assertTrue(m.zero_positive_bucket)

    def test_ood_corrupted_silo_excluded_from_depot_mean_and_replaced(self) -> None:
        silos = [
            SiloMetadata("SL-SPIKE", "DP-NE", "northeast_cold", "corn", 5000.0, 0),
            SiloMetadata("SL-NEIGHBOR", "DP-NE", "northeast_cold", "corn", 5000.0, 0),
        ]
        spike_bridged = self.bridge.bridge_canonical(
            CanonicalSiloMetrics("SL-SPIKE", "DP-NE", 190.0, 85.0, 9999.0, 5000.0),
            self.v1_def,
        )
        cal = self.scaler.fit_or_get_calibration(self.cal_series, self.v1_def, force_refit=True)
        spike_scaled = self.scaler.scale_single(spike_bridged, cal, self.v1_def)

        report = self.fallback.resolve_batch(
            silos=silos,
            bridged_records=[spike_bridged],
            scaled_vectors=[spike_scaled],
            definition=self.v1_def,
            raw_climate_baselines=self.baselines,
        )
        by_id = {r.silo_id: r for r in report.rows}
        # Because SL-SPIKE is OOD, depot_mean has no healthy peer, so both drop cleanly to climate_baseline.
        self.assertTrue(by_id["SL-SPIKE"].ood_flagged)
        self.assertEqual(by_id["SL-SPIKE"].fallback_tier, "climate_baseline")
        self.assertEqual(by_id["SL-NEIGHBOR"].fallback_tier, "climate_baseline")
        self.assertAlmostEqual(by_id["SL-NEIGHBOR"].canonical.grain_temp_c, 14.5)

    def test_global_prior_updates_when_contract_digest_invalidated(self) -> None:
        self.registry.register_subscriber(self.fallback)
        silos = [SiloMetadata("SL-COLD", "DP-Z", "unknown_zone", "wheat", 8000.0, 0)]
        r_v1 = self.fallback.resolve_batch(silos, [], [], self.v1_def, {})
        self.assertAlmostEqual(r_v1.rows[0].canonical.grain_temp_c, 18.5)
        self.assertAlmostEqual(r_v1.rows[0].canonical.stock_tons, 4200.0)

        self.registry.upgrade_contract("v2", expected_revision=1)
        self.assertEqual(self.fallback.cached_digest, self.v2_def.schema_digest)
        self.assertEqual(self.fallback.invalidation_count, 1)

        r_v2 = self.fallback.resolve_batch(silos, [], [], self.v2_def, {})
        self.assertAlmostEqual(r_v2.rows[0].canonical.grain_temp_c, 18.2)
        self.assertAlmostEqual(r_v2.rows[0].canonical.stock_tons, 4500.0)

    def test_positive_risk_live_coverage_computation(self) -> None:
        silos = [
            SiloMetadata("SL-POS-LIVE", "DP-1", "northeast_cold", "corn", 5000.0, 1),
            SiloMetadata("SL-POS-OFF", "DP-2", "south_coastal_warm", "rice", 5000.0, 1),
        ]
        live_b = self.bridge.bridge_canonical(
            CanonicalSiloMetrics("SL-POS-LIVE", "DP-1", 19.0, 13.5, 0.8, 4800.0),
            self.v1_def,
        )
        cal = self.scaler.fit_or_get_calibration(self.cal_series, self.v1_def, force_refit=True)
        live_s = self.scaler.scale_single(live_b, cal, self.v1_def)
        report = self.fallback.resolve_batch(silos, [live_b], [live_s], self.v1_def, self.baselines)
        self.assertFalse(report.metrics.zero_positive_bucket)
        self.assertAlmostEqual(report.metrics.positive_risk_live_coverage, 0.5)


if __name__ == "__main__":
    unittest.main()

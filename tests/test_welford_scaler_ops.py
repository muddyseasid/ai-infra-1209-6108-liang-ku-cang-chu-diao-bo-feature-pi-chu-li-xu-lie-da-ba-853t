"""Unit tests for welford_scaler_ops online variance, OOD flagging, and batch invariance."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from grain_silo_feats.contract_registry import ContractRegistryService
from grain_silo_feats.core import SiloWalStore
from grain_silo_feats.schema_bridge_v1v2 import CanonicalSiloMetrics, SchemaBridgeService
from grain_silo_feats.welford_scaler_ops import BatchSiloInput, WelfordScalerService


class TestWelfordScalerOps(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = SiloWalStore(Path(self._tmp.name) / "scaler.sqlite3")
        self.registry = ContractRegistryService(self.store)
        self.bridge = SchemaBridgeService()
        self.scaler = WelfordScalerService()
        self.v1_def = self.registry.get_definition("v1")
        self.v2_def = self.registry.get_definition("v2")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_welford_large_offset_no_catastrophic_cancellation(self) -> None:
        # Values near 1e5 + eps where naive E[x^2] - E[x]^2 loses precision.
        base = 100_000.0
        offsets = [1e-4, 2e-4, 3e-4, 4e-4, 5e-4]
        series = {
            "grain_temp_c": [15.0, 18.0, 21.0, 24.0, 27.0],
            "moisture_pct": [12.0, 13.0, 14.0, 15.0, 16.0],
            "pest_per_kg": [0.1, 0.3, 0.5, 0.7, 0.9],
            "stock_tons": [base + eps for eps in offsets],
        }
        cal = self.scaler.fit_or_get_calibration(series, self.v1_def, force_refit=True)
        stock_stats = cal.columns["stock_tons"]
        # Population variance of [1e-4..5e-4] is 2.0e-8.
        self.assertFalse(stock_stats.is_constant_column)
        self.assertAlmostEqual(stock_stats.mean, base + 3e-4, places=9)
        self.assertAlmostEqual(stock_stats.variance, 2.0e-8, places=12)

    def test_constant_column_zero_variance_safe_no_div_by_zero(self) -> None:
        series = {
            "grain_temp_c": [20.0, 20.0, 20.0, 20.0],
            "moisture_pct": [12.5, 13.5, 14.5, 15.5],
            "pest_per_kg": [0.0, 0.0, 0.0, 0.0],
            "stock_tons": [5000.0, 5000.0, 5000.0, 5000.0],
        }
        cal = self.scaler.fit_or_get_calibration(series, self.v1_def, force_refit=True)
        bridged = self.bridge.bridge_canonical(
            CanonicalSiloMetrics("SL-CONST", "DP-1", 20.0, 14.0, 0.0, 5000.0),
            self.v1_def,
        )
        vec = self.scaler.scale_single(bridged, cal, self.v1_def)
        self.assertIn("grain_temp_c", vec.constant_columns)
        self.assertIn("pest_per_kg", vec.constant_columns)
        self.assertIn("stock_tons", vec.constant_columns)
        self.assertEqual(vec.raw_z_scores["grain_temp_c"], 0.0)
        self.assertEqual(vec.raw_z_scores["pest_per_kg"], 0.0)
        self.assertFalse(vec.ood_flagged)

    def test_ood_sensor_spike_flagged_and_clipped(self) -> None:
        series = {
            "grain_temp_c": [15.0, 17.0, 19.0, 21.0, 23.0],
            "moisture_pct": [12.5, 13.0, 13.5, 14.0, 14.5],
            "pest_per_kg": [0.2, 0.4, 0.6, 0.8, 1.0],
            "stock_tons": [4000.0, 4500.0, 5000.0, 5500.0, 6000.0],
        }
        cal = self.scaler.fit_or_get_calibration(series, self.v1_def, force_refit=True)
        spike_bridged = self.bridge.bridge_canonical(
            CanonicalSiloMetrics("SL-SPIKE", "DP-1", 175.0, 72.0, 950.0, 5000.0),
            self.v1_def,
        )
        vec = self.scaler.scale_single(spike_bridged, cal, self.v1_def)
        self.assertTrue(vec.ood_flagged)
        self.assertGreater(vec.ood_energy, vec.ood_energy_limit)
        self.assertTrue(any("physical_bound_breach" in r for r in vec.ood_reasons))
        self.assertTrue(any("z_energy_exceeded" in r for r in vec.ood_reasons))
        for val in vec.clipped_z_scores.values():
            self.assertLessEqual(abs(val), 4.5)

    def test_single_vs_mixed_length_padded_batch_invariance(self) -> None:
        series = {
            "grain_temp_c": [14.0, 16.0, 18.0, 20.0, 22.0],
            "moisture_pct": [12.0, 12.8, 13.4, 14.0, 14.8],
            "pest_per_kg": [0.1, 0.3, 0.5, 0.8, 1.2],
            "stock_tons": [3500.0, 4200.0, 4800.0, 5400.0, 6100.0],
        }
        cal = self.scaler.fit_or_get_calibration(series, self.v1_def, force_refit=True)
        target = self.bridge.bridge_canonical(
            CanonicalSiloMetrics("SL-TARGET", "DP-1", 19.25, 13.65, 0.62, 4950.0),
            self.v1_def,
        )
        other = self.bridge.bridge_canonical(
            CanonicalSiloMetrics("SL-OTHER", "DP-2", 24.5, 15.1, 1.8, 6200.0),
            self.v1_def,
        )

        # Single evaluation with unpadded 2-element aux reading
        solo_vec = self.scaler.scale_single(
            target,
            cal,
            self.v1_def,
            auxiliary_temp_readings=(19.0, 19.5),
            auxiliary_mask=(True, True),
        )

        # Mixed-length padded batch with sentinel pad rows and padded aux readings
        padded_batch = [
            BatchSiloInput(bridged=None, is_padding=True, auxiliary_temp_readings=(999.0, 999.0, 999.0), auxiliary_mask=(False, False, False)),
            BatchSiloInput(bridged=other, is_padding=False, auxiliary_temp_readings=(24.0, 24.5, 25.0), auxiliary_mask=(True, True, True)),
            BatchSiloInput(
                bridged=target,
                is_padding=False,
                auxiliary_temp_readings=(19.0, 19.5, -9999.0, 8888.0),
                auxiliary_mask=(True, True, False, False),
            ),
            BatchSiloInput(bridged=None, is_padding=True),
        ]
        batch_vecs = self.scaler.scale_batch(padded_batch, cal, self.v1_def)
        matched = next(v for v in batch_vecs if v.silo_id == "SL-TARGET")

        self.assertEqual(solo_vec.raw_z_scores, matched.raw_z_scores)
        self.assertEqual(solo_vec.clipped_z_scores, matched.clipped_z_scores)
        self.assertEqual(solo_vec.ood_energy, matched.ood_energy)
        self.assertEqual(solo_vec.auxiliary_temp_mean, matched.auxiliary_temp_mean)

    def test_contract_digest_mismatch_rejected_after_invalidation(self) -> None:
        series = {
            "grain_temp_c": [15.0, 20.0, 25.0],
            "moisture_pct": [12.0, 13.0, 14.0],
            "pest_per_kg": [0.2, 0.5, 0.8],
            "stock_tons": [4000.0, 5000.0, 6000.0],
        }
        v1_cal = self.scaler.fit_or_get_calibration(series, self.v1_def, force_refit=True)
        bridged_v2 = self.bridge.bridge_canonical(
            CanonicalSiloMetrics("SL-MISMATCH", "DP-1", 20.0, 13.0, 0.5, 5000.0),
            self.v2_def,
        )
        with self.assertRaises(ValueError):
            self.scaler.scale_single(bridged_v2, v1_cal, self.v2_def)

    def test_subscriber_invalidation_clears_calibration_cache(self) -> None:
        series = {
            "grain_temp_c": [15.0, 20.0],
            "moisture_pct": [12.0, 14.0],
            "pest_per_kg": [0.2, 0.6],
            "stock_tons": [4000.0, 5000.0],
        }
        self.scaler.fit_or_get_calibration(series, self.v1_def)
        self.registry.register_subscriber(self.scaler)
        transition = self.registry.upgrade_contract("v2", expected_revision=1)
        self.assertEqual(self.scaler.cached_digest, self.v2_def.schema_digest)
        self.assertEqual(self.scaler.invalidation_count, 1)
        self.assertEqual(transition.invalidation_receipts[0].cleared_entries, 1)


if __name__ == "__main__":
    unittest.main()

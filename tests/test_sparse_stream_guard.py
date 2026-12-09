"""Unit tests for the sparse-window stream-cutoff trust boundary and shrinkage policy.

Ruling under test (per decision window, parse-accepted PIT-eligible readings):

* ``event_count >= FULL_WINDOW_EVENT_THRESHOLD`` -> ``online`` live sensor path;
* ``0 < event_count < FULL_WINDOW_EVENT_THRESHOLD`` -> ``intermittent`` cutoff marker,
  the silo's own observation is convex-shrunk toward its own climate baseline / global prior;
* ``event_count == 0`` -> ``offline`` cutoff marker, depot -> climate -> global prior cascade.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from grain_silo_feats.contract_registry import ContractRegistryService
from grain_silo_feats.core import SiloWalStore
from grain_silo_feats.regional_fallback import (
    FULL_WINDOW_EVENT_THRESHOLD,
    STREAM_STATE_INTERMITTENT,
    STREAM_STATE_OFFLINE,
    STREAM_STATE_ONLINE,
    RegionalFallbackService,
    SiloMetadata,
)
from grain_silo_feats.schema_bridge_v1v2 import CanonicalSiloMetrics, SchemaBridgeService
from grain_silo_feats.welford_scaler_ops import WelfordScalerService

BASELINES = {
    "northeast_cold": {
        "grain_temp_c": 14.0,
        "moisture_pct": 13.0,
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

CAL_SERIES = {
    "grain_temp_c": [14.0, 17.0, 20.0, 23.0, 26.0],
    "moisture_pct": [12.5, 13.0, 13.5, 14.0, 14.5],
    "pest_per_kg": [0.2, 0.5, 0.9, 1.3, 1.8],
    "stock_tons": [3500.0, 4200.0, 4900.0, 5600.0, 6200.0],
}


class TestSparseStreamGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = SiloWalStore(Path(self._tmp.name) / "sparse.sqlite3")
        self.registry = ContractRegistryService(self.store)
        self.bridge = SchemaBridgeService()
        self.scaler = WelfordScalerService()
        self.fallback = RegionalFallbackService()
        self.v1_def = self.registry.get_definition("v1")
        self.cal = self.scaler.fit_or_get_calibration(CAL_SERIES, self.v1_def, force_refit=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _bridged(self, silo_id: str, depot_id: str, temp: float, moist: float, pest: float, stock: float):
        canonical = CanonicalSiloMetrics(silo_id, depot_id, temp, moist, pest, stock)
        return self.bridge.bridge_canonical(canonical, self.v1_def)

    def _scaled(self, bridged):
        return self.scaler.scale_single(bridged, self.cal, self.v1_def)

    def test_full_threshold_is_three_readings(self) -> None:
        self.assertEqual(FULL_WINDOW_EVENT_THRESHOLD, 3)

    def test_single_high_reading_degraded_to_intermittent_and_shrunk_toward_baseline(self) -> None:
        # One elevated reading (34C) inside the window must NOT be trusted as full-online.
        silos = [SiloMetadata("SL-SPARSE", "DP-NE", "northeast_cold", "corn", 5000.0, 0)]
        bridged = [self._bridged("SL-SPARSE", "DP-NE", 34.0, 16.0, 3.0, 4800.0)]
        scaled = [self._scaled(bridged[0])]

        report = self.fallback.resolve_batch(
            silos=silos,
            bridged_records=bridged,
            scaled_vectors=scaled,
            definition=self.v1_def,
            raw_climate_baselines=BASELINES,
            event_count_by_silo={"SL-SPARSE": 1},
        )
        row = report.rows[0]
        self.assertEqual(row.stream_state, STREAM_STATE_INTERMITTENT)
        self.assertTrue(row.stream_cutoff)
        self.assertTrue(row.fallback_applied)
        self.assertEqual(row.fallback_tier, "partial_shrinkage_climate")
        self.assertEqual(row.observed_event_count, 1)
        self.assertAlmostEqual(row.observation_weight, 1.0 / 3.0)
        self.assertAlmostEqual(row.baseline_weight, 2.0 / 3.0)

        # w=1/3: temp = 1/3*34 + 2/3*14 = 20.6667 -> strictly between baseline and observation.
        self.assertAlmostEqual(row.canonical.grain_temp_c, (34.0 + 2.0 * 14.0) / 3.0, places=6)
        self.assertGreater(row.canonical.grain_temp_c, 14.0)
        self.assertLess(row.canonical.grain_temp_c, 34.0)
        # Real heating is preserved (above baseline), but the single high reading cannot dominate.
        self.assertLess(row.canonical.grain_temp_c, 34.0)

        m = report.metrics
        self.assertEqual(m.online_count, 0)
        self.assertEqual(m.intermittent_count, 1)
        self.assertEqual(m.offline_count, 0)
        self.assertEqual(m.stream_cutoff_count, 1)
        self.assertEqual(m.live_healthy_count, 0)
        self.assertEqual(m.fallback_count, 1)
        self.assertTrue(m.empty_active_sensors)
        self.assertEqual(m.tier_counts["partial_shrinkage_climate"], 1)
        self.assertEqual(m.tier_counts["live_sensor"], 0)

    def test_two_readings_keep_two_thirds_observation_weight(self) -> None:
        silos = [SiloMetadata("SL-SPARSE-2", "DP-NE", "northeast_cold", "corn", 5000.0, 0)]
        bridged = [self._bridged("SL-SPARSE-2", "DP-NE", 30.0, 15.0, 2.0, 4700.0)]
        scaled = [self._scaled(bridged[0])]

        report = self.fallback.resolve_batch(
            silos=silos,
            bridged_records=bridged,
            scaled_vectors=scaled,
            definition=self.v1_def,
            raw_climate_baselines=BASELINES,
            event_count_by_silo={"SL-SPARSE-2": 2},
        )
        row = report.rows[0]
        self.assertEqual(row.stream_state, STREAM_STATE_INTERMITTENT)
        self.assertTrue(row.stream_cutoff)
        self.assertAlmostEqual(row.observation_weight, 2.0 / 3.0)
        self.assertAlmostEqual(row.baseline_weight, 1.0 / 3.0)
        # temp = 2/3*30 + 1/3*14 = 24.6667
        self.assertAlmostEqual(row.canonical.grain_temp_c, (2.0 * 30.0 + 14.0) / 3.0, places=6)

    def test_three_readings_restore_full_online_path(self) -> None:
        silos = [SiloMetadata("SL-DENSE", "DP-NE", "northeast_cold", "corn", 5000.0, 0)]
        bridged = [self._bridged("SL-DENSE", "DP-NE", 20.0, 13.5, 0.9, 4900.0)]
        scaled = [self._scaled(bridged[0])]

        report = self.fallback.resolve_batch(
            silos=silos,
            bridged_records=bridged,
            scaled_vectors=scaled,
            definition=self.v1_def,
            raw_climate_baselines=BASELINES,
            event_count_by_silo={"SL-DENSE": FULL_WINDOW_EVENT_THRESHOLD},
        )
        row = report.rows[0]
        self.assertEqual(row.stream_state, STREAM_STATE_ONLINE)
        self.assertFalse(row.stream_cutoff)
        self.assertFalse(row.fallback_applied)
        self.assertEqual(row.fallback_tier, "live_sensor")
        self.assertAlmostEqual(row.observation_weight, 1.0)
        self.assertAlmostEqual(row.baseline_weight, 0.0)
        self.assertAlmostEqual(row.canonical.grain_temp_c, 20.0)
        self.assertEqual(report.metrics.online_count, 1)
        self.assertEqual(report.metrics.live_healthy_count, 1)
        self.assertEqual(report.metrics.stream_cutoff_count, 0)

    def test_zero_readings_remain_offline_full_cascade(self) -> None:
        silos = [
            SiloMetadata("SL-OFF-DEPOT", "DP-NE", "northeast_cold", "corn", 5000.0, 0),
            SiloMetadata("SL-OFF-ZONE", "DP-XX", "south_coastal_warm", "rice", 5000.0, 0),
            SiloMetadata("SL-OFF-GLOBAL", "DP-YY", "unknown_zone", "wheat", 5000.0, 0),
        ]
        # A healthy full-online peer supplies a depot mean for DP-NE.
        peer = self._bridged("SL-PEER", "DP-NE", 15.0, 13.2, 0.5, 4800.0)
        report = self.fallback.resolve_batch(
            silos=silos,
            bridged_records=[peer],
            scaled_vectors=[self._scaled(peer)],
            definition=self.v1_def,
            raw_climate_baselines=BASELINES,
            event_count_by_silo={"SL-PEER": FULL_WINDOW_EVENT_THRESHOLD},
        )
        by_id = {r.silo_id: r for r in report.rows}
        for sid in ("SL-OFF-DEPOT", "SL-OFF-ZONE", "SL-OFF-GLOBAL"):
            self.assertEqual(by_id[sid].stream_state, STREAM_STATE_OFFLINE)
            self.assertTrue(by_id[sid].stream_cutoff)
            self.assertTrue(by_id[sid].fallback_applied)
        self.assertEqual(by_id["SL-OFF-DEPOT"].fallback_tier, "depot_mean")
        self.assertEqual(by_id["SL-OFF-ZONE"].fallback_tier, "climate_baseline")
        self.assertEqual(by_id["SL-OFF-GLOBAL"].fallback_tier, "global_prior")
        self.assertEqual(report.metrics.offline_count, 3)

    def test_sparse_silo_excluded_from_depot_healthy_mean(self) -> None:
        # Sparse silo reads 40C; if it leaked into the depot mean it would poison the offline peer.
        sparse = self._bridged("SL-SPARSE", "DP-NE", 40.0, 17.0, 4.0, 4800.0)
        healthy = self._bridged("SL-HEALTHY", "DP-NE", 16.0, 13.2, 0.5, 4900.0)
        offline = SiloMetadata("SL-OFFLINE", "DP-NE", "northeast_cold", "corn", 5000.0, 0)
        silos = [
            SiloMetadata("SL-SPARSE", "DP-NE", "northeast_cold", "corn", 5000.0, 0),
            SiloMetadata("SL-HEALTHY", "DP-NE", "northeast_cold", "corn", 5000.0, 0),
            offline,
        ]
        report = self.fallback.resolve_batch(
            silos=silos,
            bridged_records=[sparse, healthy],
            scaled_vectors=[self._scaled(sparse), self._scaled(healthy)],
            definition=self.v1_def,
            raw_climate_baselines=BASELINES,
            event_count_by_silo={"SL-SPARSE": 1, "SL-HEALTHY": FULL_WINDOW_EVENT_THRESHOLD},
        )
        by_id = {r.silo_id: r for r in report.rows}
        # Offline peer's depot mean is built from SL-HEALTHY only (16C), never the 40C reading.
        self.assertEqual(by_id["SL-OFFLINE"].fallback_tier, "depot_mean")
        self.assertAlmostEqual(by_id["SL-OFFLINE"].canonical.grain_temp_c, 16.0)
        self.assertEqual(by_id["SL-SPARSE"].stream_state, STREAM_STATE_INTERMITTENT)
        self.assertEqual(by_id["SL-HEALTHY"].stream_state, STREAM_STATE_ONLINE)

    def test_sparse_shrinkage_is_reproducible_regardless_of_peer_outage(self) -> None:
        # Same sparse silo, same own observation / same zone baseline: peer state must not matter.
        sparse_a = self._bridged("SL-SOLO", "DP-NE", 33.0, 15.5, 2.5, 4700.0)
        silos_a = [SiloMetadata("SL-SOLO", "DP-NE", "northeast_cold", "corn", 5000.0, 0)]
        report_a = self.fallback.resolve_batch(
            silos=silos_a,
            bridged_records=[sparse_a],
            scaled_vectors=[self._scaled(sparse_a)],
            definition=self.v1_def,
            raw_climate_baselines=BASELINES,
            event_count_by_silo={"SL-SOLO": 1},
        )

        # Now a depot peer goes fully offline (no readings at all) in the same frame.
        sparse_b = self._bridged("SL-SOLO", "DP-NE", 33.0, 15.5, 2.5, 4700.0)
        silos_b = [
            SiloMetadata("SL-SOLO", "DP-NE", "northeast_cold", "corn", 5000.0, 0),
            SiloMetadata("SL-PEER-OFF", "DP-NE", "northeast_cold", "corn", 5000.0, 0),
        ]
        report_b = self.fallback.resolve_batch(
            silos=silos_b,
            bridged_records=[sparse_b],
            scaled_vectors=[self._scaled(sparse_b)],
            definition=self.v1_def,
            raw_climate_baselines=BASELINES,
            event_count_by_silo={"SL-SOLO": 1},
        )
        row_a = report_a.rows[0]
        row_b = next(r for r in report_b.rows if r.silo_id == "SL-SOLO")
        self.assertEqual(row_a.canonical, row_b.canonical)
        self.assertEqual(row_a.fallback_tier, row_b.fallback_tier)
        self.assertEqual(row_a.observation_weight, row_b.observation_weight)

    def test_sparse_shrinkage_recovers_when_peer_comes_back(self) -> None:
        # Peer recovers (full-online) in a later frame; the sparse silo's own value stays identical.
        sparse = self._bridged("SL-SOLO", "DP-NE", 33.0, 15.5, 2.5, 4700.0)
        peer = self._bridged("SL-PEER", "DP-NE", 17.0, 13.4, 0.6, 4800.0)
        silos = [
            SiloMetadata("SL-SOLO", "DP-NE", "northeast_cold", "corn", 5000.0, 0),
            SiloMetadata("SL-PEER", "DP-NE", "northeast_cold", "corn", 5000.0, 0),
        ]
        report = self.fallback.resolve_batch(
            silos=silos,
            bridged_records=[sparse, peer],
            scaled_vectors=[self._scaled(sparse), self._scaled(peer)],
            definition=self.v1_def,
            raw_climate_baselines=BASELINES,
            event_count_by_silo={
                "SL-SOLO": 1,
                "SL-PEER": FULL_WINDOW_EVENT_THRESHOLD,
            },
        )
        by_id = {r.silo_id: r for r in report.rows}
        # Sparse silo still shrinks toward its OWN zone baseline, not the depot peer mean.
        self.assertEqual(by_id["SL-SOLO"].fallback_tier, "partial_shrinkage_climate")
        self.assertAlmostEqual(
            by_id["SL-SOLO"].canonical.grain_temp_c,
            (33.0 + 2.0 * 14.0) / 3.0,
            places=6,
        )
        self.assertEqual(by_id["SL-PEER"].stream_state, STREAM_STATE_ONLINE)

    def test_sparse_silo_without_zone_baseline_shrinks_to_global_prior(self) -> None:
        prior_temp = float(self.v1_def.global_prior["grain_temp_c"])
        silos = [SiloMetadata("SL-UNZONED", "DP-NW", "unseen_zone", "wheat", 5000.0, 0)]
        bridged = [self._bridged("SL-UNZONED", "DP-NW", 30.0, 15.0, 2.0, 4700.0)]
        report = self.fallback.resolve_batch(
            silos=silos,
            bridged_records=bridged,
            scaled_vectors=[self._scaled(bridged[0])],
            definition=self.v1_def,
            raw_climate_baselines=BASELINES,
            event_count_by_silo={"SL-UNZONED": 2},
        )
        row = report.rows[0]
        self.assertEqual(row.fallback_tier, "partial_shrinkage_global")
        # w=2/3 toward observation, 1/3 toward global prior.
        self.assertAlmostEqual(
            row.canonical.grain_temp_c,
            (2.0 * 30.0 + prior_temp) / 3.0,
            places=6,
        )

    def test_ood_sparse_reading_takes_full_replacement_cascade(self) -> None:
        # An OOD-flagged sparse reading is never partially trusted: full outage replacement.
        silos = [SiloMetadata("SL-SPIKE", "DP-NE", "northeast_cold", "corn", 5000.0, 0)]
        spike = self._bridged("SL-SPIKE", "DP-NE", 190.0, 85.0, 9999.0, 5000.0)
        scaled = self._scaled(spike)
        self.assertTrue(scaled.ood_flagged)
        report = self.fallback.resolve_batch(
            silos=silos,
            bridged_records=[spike],
            scaled_vectors=[scaled],
            definition=self.v1_def,
            raw_climate_baselines=BASELINES,
            event_count_by_silo={"SL-SPIKE": 1},
        )
        row = report.rows[0]
        self.assertTrue(row.ood_flagged)
        self.assertTrue(row.stream_cutoff)
        self.assertEqual(row.fallback_tier, "climate_baseline")
        self.assertAlmostEqual(row.canonical.grain_temp_c, 14.0)
        self.assertEqual(row.observation_weight, 0.0)
        self.assertEqual(row.baseline_weight, 1.0)

    def test_legacy_callers_without_event_count_map_keep_full_online_behavior(self) -> None:
        # Backward compatibility: no event count map -> bridged non-OOD silo stays online.
        silos = [SiloMetadata("SL-LEGACY", "DP-NE", "northeast_cold", "corn", 5000.0, 0)]
        bridged = [self._bridged("SL-LEGACY", "DP-NE", 20.0, 13.5, 0.9, 4900.0)]
        report = self.fallback.resolve_batch(
            silos=silos,
            bridged_records=bridged,
            scaled_vectors=[self._scaled(bridged[0])],
            definition=self.v1_def,
            raw_climate_baselines=BASELINES,
        )
        row = report.rows[0]
        self.assertEqual(row.stream_state, STREAM_STATE_ONLINE)
        self.assertFalse(row.stream_cutoff)
        self.assertEqual(row.fallback_tier, "live_sensor")


if __name__ == "__main__":
    unittest.main()

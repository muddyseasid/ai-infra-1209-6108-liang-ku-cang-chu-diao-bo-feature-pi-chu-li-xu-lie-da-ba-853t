"""Unit tests for feature_frame_audit ledger persistence, atomic JSON output, and cache eviction."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from grain_silo_feats.contract_registry import ContractRegistryService
from grain_silo_feats.core import SiloWalStore
from grain_silo_feats.feature_frame_audit import FeatureFrameAuditService
from grain_silo_feats.regional_fallback import RegionalFallbackService, SiloMetadata
from grain_silo_feats.schema_bridge_v1v2 import CanonicalSiloMetrics, SchemaBridgeService
from grain_silo_feats.welford_scaler_ops import WelfordScalerService


class TestFeatureFrameAudit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.store = SiloWalStore(self.tmp_root / "audit.sqlite3")
        self.audit_dir = self.tmp_root / "audit_frames"
        self.registry = ContractRegistryService(self.store)
        self.bridge = SchemaBridgeService()
        self.scaler = WelfordScalerService()
        self.fallback = RegionalFallbackService()
        self.audit = FeatureFrameAuditService(self.store, self.audit_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _publish_sample_frame(self, decision_epoch: int = 1_733_457_600) -> tuple[str, Path]:
        snapshot = self.registry.current_snapshot()
        definition = snapshot.definition
        silos = [
            SiloMetadata("SL-A", "DP-1", "northeast_cold", "corn", 6000.0, 1),
            SiloMetadata("SL-B", "DP-1", "northeast_cold", "corn", 5000.0, 0),
        ]
        live_b = self.bridge.bridge_canonical(
            CanonicalSiloMetrics("SL-A", "DP-1", 23.0, 14.7, 1.8, 5100.0),
            definition,
        )
        cal = self.scaler.fit_or_get_calibration(
            {
                "grain_temp_c": [15.0, 18.0, 21.0, 24.0],
                "moisture_pct": [12.5, 13.2, 13.9, 14.6],
                "pest_per_kg": [0.2, 0.6, 1.1, 1.7],
                "stock_tons": [3800.0, 4400.0, 5000.0, 5600.0],
            },
            definition,
            force_refit=True,
        )
        live_s = self.scaler.scale_single(live_b, cal, definition)
        fb = self.fallback.resolve_batch(silos, [live_b], [live_s], definition, {})

        final_b = {r.silo_id: self.bridge.bridge_canonical(r.canonical, definition) for r in fb.rows}
        final_s = {r.silo_id: self.scaler.scale_single(final_b[r.silo_id], cal, definition) for r in fb.rows}
        frame = self.audit.publish_frame(
            snapshot=snapshot,
            decision_epoch=decision_epoch,
            window_sec=3600,
            fallback_report=fb,
            final_bridged_by_silo=final_b,
            final_scaled_by_silo=final_s,
            pit_summary={"blocked_future_lab_count": 1},
        )
        return frame.frame_id, Path(frame.json_path)

    def test_publish_writes_atomic_json_and_wal_audit_row(self) -> None:
        frame_id, json_path = self._publish_sample_frame()
        self.assertTrue(json_path.is_file())
        parsed = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["frame_id"], frame_id)
        self.assertEqual(parsed["contract_version"], "v1")
        self.assertEqual(len(parsed["entries"]), 2)

        rows = self.audit.list_audits(limit=5)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].frame_id, frame_id)
        self.assertEqual(rows[0].fallback_count, 1)

    def test_cached_frame_digest_guard_and_eviction_on_upgrade(self) -> None:
        frame_id_v1, _ = self._publish_sample_frame()
        v1_digest = self.registry.current_snapshot().schema_digest
        self.assertIsNotNone(self.audit.get_cached_frame(frame_id_v1, expected_digest=v1_digest))
        self.assertIsNone(self.audit.get_cached_frame(frame_id_v1, expected_digest="wrong-digest"))

        self.registry.upgrade_contract("v2", expected_revision=1)
        frame_id_v2, _ = self._publish_sample_frame()
        self.assertNotEqual(frame_id_v1, frame_id_v2)
        self.assertIsNone(self.audit.get_cached_frame(frame_id_v1))
        self.assertEqual(self.audit.cached_frame_count, 1)

    def test_load_persisted_frame_json_roundtrip(self) -> None:
        frame_id, _ = self._publish_sample_frame()
        loaded = self.audit.load_persisted_frame_json(frame_id)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded["frame_id"], frame_id)
        self.assertEqual(loaded["pit_summary"]["blocked_future_lab_count"], 1)

    def test_load_missing_frame_returns_none(self) -> None:
        self.assertIsNone(self.audit.load_persisted_frame_json("frame-nonexistent"))

    def test_unwritable_audit_dir_falls_back_to_tempdir_atomically(self) -> None:
        blocker = self.tmp_root / "blocked_audit_file"
        blocker.write_text("file blocking mkdir", encoding="utf-8")
        degraded_audit = FeatureFrameAuditService(self.store, blocker / "nested_frames")
        self.audit = degraded_audit
        frame_id, json_path = self._publish_sample_frame()
        self.assertTrue(json_path.is_file())
        self.assertNotEqual(json_path.parent, blocker / "nested_frames")
        loaded = degraded_audit.load_persisted_frame_json(frame_id)
        self.assertIsNotNone(loaded)

    def test_entries_sorted_by_transfer_priority_descending(self) -> None:
        frame_id, _ = self._publish_sample_frame()
        frame = self.audit.get_cached_frame(frame_id)
        self.assertIsNotNone(frame)
        assert frame is not None
        scores = [e.transfer_priority_score for e in frame.entries]
        self.assertEqual(scores, sorted(scores, reverse=True))
        for score in scores:
            self.assertGreaterEqual(score, 0.0)
            self.assertLessEqual(score, 1.0)


if __name__ == "__main__":
    unittest.main()

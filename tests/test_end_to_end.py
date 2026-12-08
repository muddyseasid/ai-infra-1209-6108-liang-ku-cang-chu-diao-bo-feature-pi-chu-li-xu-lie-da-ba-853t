"""End-to-end integration tests covering CLI, HTTP dispatch, propagation, and degraded fallback."""

from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from grain_silo_feats.cli import main as cli_main
from grain_silo_feats.server import PROJECT_ROOT, create_app

SAMPLE_TELEMETRY = PROJECT_ROOT / "sample_data" / "silo_telemetry.json"
SAMPLE_BASELINES = PROJECT_ROOT / "sample_data" / "regional_baselines.json"
SAMPLE_DIRTY = PROJECT_ROOT / "sample_data" / "dirty_sensor_frames.json"


class TestEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.db_path = self.tmp_root / "e2e.sqlite3"
        self.audit_dir = self.tmp_root / "audit_frames"
        self.telemetry = json.loads(SAMPLE_TELEMETRY.read_text(encoding="utf-8"))
        self.baselines = json.loads(SAMPLE_BASELINES.read_text(encoding="utf-8"))
        self.dirty = json.loads(SAMPLE_DIRTY.read_text(encoding="utf-8"))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_http_dispatch_health_routes_and_not_found(self) -> None:
        app = create_app(db_path=self.db_path, audit_dir=self.audit_dir)
        status_h, body_h = app.dispatch("GET", "/healthz")
        self.assertEqual(status_h, 200)
        self.assertEqual(body_h["status"], "ok")
        self.assertEqual(body_h["active_version"], "v1")
        self.assertEqual(body_h["journal_mode"], "wal")

        status_r, body_r = app.dispatch("GET", "/routes")
        self.assertEqual(status_r, 200)
        paths = {item["path"] for item in body_r["routes"]}
        self.assertIn("/api/features/frame", paths)
        self.assertIn("/api/contract/upgrade", paths)
        self.assertIn("/api/contract/rollback", paths)
        self.assertIn("/api/features/audit", paths)

        status_404, body_404 = app.dispatch("GET", "/api/unknown")
        self.assertEqual(status_404, 404)
        self.assertEqual(body_404["error_code"], "ROUTE_NOT_FOUND")

    def test_http_dispatch_cross_three_module_upgrade_and_rollback_propagation(self) -> None:
        app = create_app(db_path=self.db_path, audit_dir=self.audit_dir)
        req = {**self.telemetry, "regional_baselines": self.baselines}

        st1, frame_v1 = app.dispatch("POST", "/api/features/frame", req)
        self.assertEqual(st1, 200)
        self.assertEqual(frame_v1["contract_version"], "v1")
        self.assertEqual(frame_v1["pit_summary"]["blocked_outbound_label_count"], 2)
        v1_sample_ext = frame_v1["entries"][0]["external_fields"]
        self.assertIn("moisture_pct", v1_sample_ext)
        self.assertIn("stock_tons", v1_sample_ext)

        # Upgrade v1 -> v2 with expected_revision=1
        st_up, up_body = app.dispatch(
            "POST",
            "/api/contract/upgrade",
            {"target_version": "v2", "expected_revision": 1, "operator": "e2e"},
        )
        self.assertEqual(st_up, 200)
        self.assertEqual(up_body["new_version"], "v2")
        self.assertEqual(
            up_body["invalidated_modules"],
            ["schema_bridge_v1v2", "welford_scaler_ops", "regional_fallback"],
        )

        # Stale revision must yield 409 Conflict
        st_conflict, conflict_body = app.dispatch(
            "POST",
            "/api/contract/upgrade",
            {"target_version": "v2", "expected_revision": 1},
        )
        self.assertEqual(st_conflict, 409)
        self.assertEqual(conflict_body["error_code"], "OPTIMISTIC_LOCK_CONFLICT")

        # Frame under v2 uses permille/kg fields and updated schema_digest
        st2, frame_v2 = app.dispatch("POST", "/api/features/frame", req)
        self.assertEqual(st2, 200)
        self.assertEqual(frame_v2["contract_version"], "v2")
        self.assertNotEqual(frame_v1["schema_digest"], frame_v2["schema_digest"])
        v2_sample_ext = frame_v2["entries"][0]["external_fields"]
        self.assertIn("moisture_permille", v2_sample_ext)
        self.assertIn("stock_kg", v2_sample_ext)

        # Rollback v2 -> v1 and confirm all 3 subscribers re-align
        st_rb, rb_body = app.dispatch(
            "POST",
            "/api/contract/rollback",
            {"target_version": "v1", "expected_revision": 2, "operator": "e2e"},
        )
        self.assertEqual(st_rb, 200)
        self.assertEqual(rb_body["new_version"], "v1")
        self.assertEqual(len(rb_body["invalidated_modules"]), 3)

        st_aud, aud_body = app.dispatch("GET", "/api/features/audit?limit=5")
        self.assertEqual(st_aud, 200)
        self.assertEqual(aud_body["count"], 2)

    def test_end_to_end_future_label_mutation_does_not_alter_historical_frame(self) -> None:
        app = create_app(db_path=self.db_path, audit_dir=self.audit_dir)
        req_a = json.loads(json.dumps({**self.telemetry, "regional_baselines": self.baselines}))
        req_b = json.loads(json.dumps({**self.telemetry, "regional_baselines": self.baselines}))
        for lab in req_b["lab_inspections"]:
            if lab["available_at_epoch"] > req_b["decision_epoch"] or lab["outbound_label"]:
                lab["moisture_pct"] = 31.9
                lab["quality_grade"] = "mutated_future_spoiled"

        _, frame_a = app.dispatch("POST", "/api/features/frame", req_a)
        _, frame_b = app.dispatch("POST", "/api/features/frame", req_b)
        self.assertEqual(frame_a["entries"], frame_b["entries"])

    def test_readonly_blocker_file_triggers_degraded_tempdir_wal_fallback(self) -> None:
        blocker = self.tmp_root / "blocker_file"
        blocker.write_text("blocks directory creation", encoding="utf-8")
        blocked_db = blocker / "subdir" / "silo.sqlite3"
        blocked_audit = blocker / "subdir_audit"

        app = create_app(db_path=blocked_db, audit_dir=blocked_audit)
        status_h, health = app.dispatch("GET", "/healthz")
        self.assertEqual(status_h, 200)
        self.assertEqual(health["status"], "degraded")
        self.assertTrue(health["degraded_storage"])

        status_f, frame = app.dispatch(
            "POST",
            "/api/features/frame",
            {**self.dirty, "regional_baselines": self.baselines},
        )
        self.assertEqual(status_f, 200)
        self.assertTrue(frame["degraded_storage"])
        self.assertTrue(frame["coverage_metrics"]["empty_active_sensors"])
        self.assertTrue(frame["coverage_metrics"]["zero_positive_bucket"])
        self.assertEqual(frame["coverage_metrics"]["ood_count"], 1)

    def test_cli_demo_command_succeeds(self) -> None:
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            code = cli_main(["demo"])
        self.assertEqual(code, 0)
        output = json.loads(buf.getvalue())
        self.assertEqual(output["mode"], "demo")
        self.assertEqual(output["upgrade_propagation"]["new_version"], "v2")
        self.assertEqual(output["rollback_propagation"]["new_version"], "v1")
        self.assertEqual(output["audit_count"], 2)

    def test_cli_degraded_command_succeeds(self) -> None:
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            code = cli_main(["degraded"])
        self.assertEqual(code, 0)
        output = json.loads(buf.getvalue())
        self.assertEqual(output["mode"], "degraded")
        self.assertTrue(output["storage_health"]["degraded_storage"])
        self.assertTrue(output["coverage_metrics"]["empty_active_sensors"])

    def test_cli_build_upgrade_rollback_inspect_flow(self) -> None:
        common = ["--db-path", str(self.db_path), "--audit-dir", str(self.audit_dir)]
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            c1 = cli_main(common + ["build-frame", "--telemetry", str(SAMPLE_TELEMETRY), "--baselines", str(SAMPLE_BASELINES)])
        self.assertEqual(c1, 0)
        f1 = json.loads(buf.getvalue())
        self.assertEqual(f1["contract_version"], "v1")

        buf2 = io.StringIO()
        with patch("sys.stdout", buf2):
            c2 = cli_main(common + ["upgrade-contract", "--target-version", "v2", "--expected-revision", "1"])
        self.assertEqual(c2, 0)
        self.assertEqual(json.loads(buf2.getvalue())["new_version"], "v2")

        buf3 = io.StringIO()
        with patch("sys.stdout", buf3):
            c3 = cli_main(common + ["inspect-audit", "--limit", "5"])
        self.assertEqual(c3, 0)
        self.assertEqual(json.loads(buf3.getvalue())["count"], 1)


if __name__ == "__main__":
    unittest.main()

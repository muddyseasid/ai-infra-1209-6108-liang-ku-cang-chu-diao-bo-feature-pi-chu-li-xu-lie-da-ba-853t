"""Pure stdlib HTTP server and testable application dispatcher for grain_silo_feats."""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from grain_silo_feats.contract_registry import ContractRegistryService
from grain_silo_feats.core import (
    ErrorCode,
    OptimisticLockConflictError,
    SiloStorageError,
    SiloWalStore,
)
from grain_silo_feats.feature_frame_audit import FeatureFrameAuditService
from grain_silo_feats.moisture_pit_guard import MoisturePitGuardService
from grain_silo_feats.regional_fallback import RegionalFallbackService
from grain_silo_feats.schema_bridge_v1v2 import SchemaBridgeService
from grain_silo_feats.silo_event_reader import SiloEventReaderService
from grain_silo_feats.welford_scaler_ops import BatchSiloInput, WelfordScalerService

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "configs" / "silo_feature_contracts.json"

DEFAULT_CALIBRATION_SERIES: dict[str, list[float]] = {
    "grain_temp_c": [14.2, 16.5, 19.1, 21.4, 23.8, 25.0],
    "moisture_pct": [12.4, 12.9, 13.3, 13.8, 14.4, 14.9],
    "pest_per_kg": [0.2, 0.4, 0.7, 1.1, 1.6, 2.2],
    "stock_tons": [3800.0, 4200.0, 4900.0, 5200.0, 6100.0, 6500.0],
}

ROUTES_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Service health, active contract digest, and storage mode"},
    {"method": "GET", "path": "/routes", "summary": "Available HTTP route definitions"},
    {"method": "POST", "path": "/api/features/frame", "summary": "Assemble PIT-safe, fallback-resolved transfer feature frame"},
    {"method": "POST", "path": "/api/contract/upgrade", "summary": "Optimistic-lock contract upgrade with downstream cache invalidation"},
    {"method": "POST", "path": "/api/contract/rollback", "summary": "Optimistic-lock contract rollback with downstream cache invalidation"},
    {"method": "GET", "path": "/api/features/audit", "summary": "Query persisted feature frame audit ledger"},
]


class GrainSiloFeatureApp:
    """In-process application orchestrating all 7 domain modules and HTTP/CLI dispatch."""

    def __init__(
        self,
        db_path: Path | str,
        audit_dir: Path | str | None = None,
        config_path: Path | str | None = None,
    ) -> None:
        self.store = SiloWalStore(db_path=db_path)
        resolved_audit_dir = (
            Path(audit_dir)
            if audit_dir is not None
            else self.store.active_path.parent / "audit_frames"
        )
        resolved_config = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH

        self.registry = ContractRegistryService(store=self.store, config_path=resolved_config)
        self.reader = SiloEventReaderService()
        self.pit_guard = MoisturePitGuardService()
        self.bridge = SchemaBridgeService()
        self.scaler = WelfordScalerService()
        self.fallback = RegionalFallbackService()
        self.audit = FeatureFrameAuditService(store=self.store, audit_dir=resolved_audit_dir)

        # Subscribe 3 downstream modules to contract_registry schema_digest invalidation.
        self.registry.register_subscriber(self.bridge)
        self.registry.register_subscriber(self.scaler)
        self.registry.register_subscriber(self.fallback)

        # Synchronize initial contract digest across subscribers.
        initial_snapshot = self.registry.current_snapshot()
        self.bridge.on_contract_invalidated(initial_snapshot)
        self.scaler.on_contract_invalidated(initial_snapshot)
        self.fallback.on_contract_invalidated(initial_snapshot)

    def health_status(self) -> dict[str, Any]:
        """Build healthz response summarizing WAL state and active contract alignment."""
        snapshot = self.registry.current_snapshot()
        return {
            "status": "degraded" if self.store.degraded_storage else "ok",
            "active_version": snapshot.active_version,
            "revision": snapshot.revision,
            "schema_digest": snapshot.schema_digest,
            "journal_mode": self.store.journal_mode(),
            "degraded_storage": self.store.degraded_storage,
            "storage_notice": self.store.storage_notice,
            "db_path": str(self.store.active_path),
            "subscriber_digests": {
                self.bridge.subscriber_name: self.bridge.cached_digest,
                self.scaler.subscriber_name: self.scaler.cached_digest,
                self.fallback.subscriber_name: self.fallback.cached_digest,
            },
        }

    def build_transfer_frame(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Run the full 7-module pipeline to emit and audit a transfer feature frame."""
        if not isinstance(payload, dict):
            raise SiloStorageError(ErrorCode.INVALID_PAYLOAD, "Request payload must be a JSON object")

        if "decision_epoch" not in payload:
            raise SiloStorageError(ErrorCode.INVALID_PAYLOAD, "Missing required field: decision_epoch")
        try:
            decision_epoch = int(payload["decision_epoch"])
            window_sec = int(payload.get("window_sec", 3600))
        except (TypeError, ValueError) as exc:
            raise SiloStorageError(
                ErrorCode.INVALID_PAYLOAD,
                f"Invalid integer timestamp parameters: {exc}",
            ) from exc
        if window_sec <= 0:
            raise SiloStorageError(ErrorCode.INVALID_PAYLOAD, "window_sec must be > 0")

        silos = payload.get("silos") or []
        telemetry_events = payload.get("telemetry_events") or []
        lab_inspections = payload.get("lab_inspections") or []
        source_version = str(payload.get("source_version", "v1"))
        raw_baselines = payload.get("regional_baselines") or {}
        climate_zones = raw_baselines.get("climate_zones") if isinstance(raw_baselines, dict) else {}
        if not climate_zones and isinstance(payload.get("climate_zones"), dict):
            climate_zones = payload["climate_zones"]

        calibration_series = (
            payload.get("historical_calibration_series")
            or (raw_baselines.get("historical_calibration_series") if isinstance(raw_baselines, dict) else None)
            or DEFAULT_CALIBRATION_SERIES
        )

        snapshot = self.registry.current_snapshot()
        definition = snapshot.definition

        parse_result = self.reader.bucket_for_decision_window(
            raw_events=telemetry_events,
            decision_epoch=decision_epoch,
            window_sec=window_sec,
            default_source_version=source_version,
        )
        pit_report = self.pit_guard.guard_observations(
            buckets=parse_result.buckets,
            raw_inspections=lab_inspections,
            decision_epoch=decision_epoch,
        )
        # Trust boundary: count parse-accepted, PIT-eligible readings per silo in this window.
        event_count_by_silo = {
            obs.silo_id: obs.sensor_event_count for obs in pit_report.observations
        }
        live_bridged = self.bridge.bridge_observations(
            observations=pit_report.observations,
            target_definition=definition,
        )

        calibration = self.scaler.fit_or_get_calibration(
            series_by_feature=calibration_series,
            definition=definition,
        )
        batch_inputs = [BatchSiloInput(bridged=item, is_padding=False) for item in live_bridged]
        live_scaled = self.scaler.scale_batch(
            batch_items=batch_inputs,
            calibration=calibration,
            definition=definition,
        )

        fallback_report = self.fallback.resolve_batch(
            silos=silos,
            bridged_records=live_bridged,
            scaled_vectors=live_scaled,
            definition=definition,
            raw_climate_baselines=climate_zones or {},
            event_count_by_silo=event_count_by_silo,
        )

        final_bridged_by_silo = {}
        final_scaled_by_silo = {}
        for row in fallback_report.rows:
            bridged_final = self.bridge.bridge_canonical(row.canonical, definition)
            scaled_final = self.scaler.scale_single(bridged_final, calibration, definition)
            final_bridged_by_silo[row.silo_id] = bridged_final
            final_scaled_by_silo[row.silo_id] = scaled_final

        pit_summary = {
            "accepted_events": len(parse_result.accepted_events),
            "rejected_events": len(parse_result.rejected_records),
            "eligible_lab_count": pit_report.eligible_lab_count,
            "blocked_future_lab_count": pit_report.blocked_future_lab_count,
            "blocked_outbound_label_count": pit_report.blocked_outbound_label_count,
            "blocked_future_bucket_count": pit_report.blocked_future_bucket_count,
        }

        frame = self.audit.publish_frame(
            snapshot=snapshot,
            decision_epoch=decision_epoch,
            window_sec=window_sec,
            fallback_report=fallback_report,
            final_bridged_by_silo=final_bridged_by_silo,
            final_scaled_by_silo=final_scaled_by_silo,
            pit_summary=pit_summary,
        )
        return frame.as_dict()

    def upgrade_contract(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Upgrade active feature contract version with optimistic lock validation."""
        target_version = str(payload.get("target_version") or "").strip()
        if not target_version:
            raise SiloStorageError(ErrorCode.INVALID_PAYLOAD, "Missing required field: target_version")
        if "expected_revision" not in payload:
            raise SiloStorageError(ErrorCode.INVALID_PAYLOAD, "Missing required field: expected_revision")
        expected_revision = int(payload["expected_revision"])
        operator = str(payload.get("operator") or "api-client")
        reason = str(payload.get("reason") or "api_contract_upgrade")
        result = self.registry.upgrade_contract(
            target_version=target_version,
            expected_revision=expected_revision,
            operator=operator,
            reason=reason,
        )
        return result.as_dict()

    def rollback_contract(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Roll back active feature contract version and propagate digest invalidation."""
        target_version = str(payload.get("target_version") or "").strip()
        if not target_version:
            raise SiloStorageError(ErrorCode.INVALID_PAYLOAD, "Missing required field: target_version")
        if "expected_revision" not in payload:
            raise SiloStorageError(ErrorCode.INVALID_PAYLOAD, "Missing required field: expected_revision")
        expected_revision = int(payload["expected_revision"])
        operator = str(payload.get("operator") or "api-client")
        reason = str(payload.get("reason") or "api_contract_rollback")
        result = self.registry.rollback_contract(
            target_version=target_version,
            expected_revision=expected_revision,
            operator=operator,
            reason=reason,
        )
        return result.as_dict()

    def inspect_audit(self, limit: int = 20) -> dict[str, Any]:
        """Return recent feature frame audit summaries along with current contract snapshot."""
        snapshot = self.registry.current_snapshot()
        audits = [item.as_dict() for item in self.audit.list_audits(limit=limit)]
        return {
            "active_version": snapshot.active_version,
            "revision": snapshot.revision,
            "schema_digest": snapshot.schema_digest,
            "count": len(audits),
            "audits": audits,
        }

    def dispatch(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Pure in-process HTTP router returning (status_code, json_body)."""
        verb = method.upper().strip()
        parsed = urlparse(path)
        route = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        body = payload or {}

        try:
            if verb == "GET" and route == "/healthz":
                return int(HTTPStatus.OK), self.health_status()

            if verb == "GET" and route == "/routes":
                return int(HTTPStatus.OK), {"routes": ROUTES_CATALOG}

            if verb == "POST" and route == "/api/features/frame":
                return int(HTTPStatus.OK), self.build_transfer_frame(body)

            if verb == "POST" and route == "/api/contract/upgrade":
                return int(HTTPStatus.OK), self.upgrade_contract(body)

            if verb == "POST" and route == "/api/contract/rollback":
                return int(HTTPStatus.OK), self.rollback_contract(body)

            if verb == "GET" and route == "/api/features/audit":
                raw_limit = query.get("limit", ["20"])[0]
                try:
                    limit = int(raw_limit)
                except ValueError:
                    limit = 20
                return int(HTTPStatus.OK), self.inspect_audit(limit=limit)

            return int(HTTPStatus.NOT_FOUND), {
                "error_code": "ROUTE_NOT_FOUND",
                "message": f"Unsupported endpoint: {verb} {route}",
            }
        except OptimisticLockConflictError as exc:
            return int(HTTPStatus.CONFLICT), {
                "error_code": exc.code.value,
                "message": exc.message,
                "details": exc.details,
            }
        except SiloStorageError as exc:
            return int(HTTPStatus.BAD_REQUEST), {
                "error_code": exc.code.value,
                "message": exc.message,
                "details": exc.details,
            }
        except (TypeError, ValueError, KeyError) as exc:
            return int(HTTPStatus.BAD_REQUEST), {
                "error_code": ErrorCode.INVALID_PAYLOAD.value,
                "message": str(exc),
            }


def create_app(
    db_path: Path | str,
    audit_dir: Path | str | None = None,
    config_path: Path | str | None = None,
) -> GrainSiloFeatureApp:
    """Factory creating a configured GrainSiloFeatureApp instance."""
    return GrainSiloFeatureApp(db_path=db_path, audit_dir=audit_dir, config_path=config_path)


def _make_handler(app: GrainSiloFeatureApp) -> type[BaseHTTPRequestHandler]:
    class GrainSiloRequestHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, Any]:
            length_str = self.headers.get("Content-Length", "0")
            try:
                length = int(length_str)
            except ValueError:
                length = 0
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            status_code, body = app.dispatch("GET", self.path, None)
            self._send_json(status_code, body)

        def do_POST(self) -> None:
            try:
                payload = self._read_json_body()
            except json.JSONDecodeError as exc:
                self._send_json(
                    int(HTTPStatus.BAD_REQUEST),
                    {"error_code": ErrorCode.INVALID_PAYLOAD.value, "message": f"Invalid JSON: {exc}"},
                )
                return
            status_code, body = app.dispatch("POST", self.path, payload)
            self._send_json(status_code, body)

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    return GrainSiloRequestHandler


def run_server(
    host: str,
    port: int,
    db_path: str,
    audit_dir: str | None = None,
    config_path: str | None = None,
) -> None:
    """Start the ThreadingHTTPServer bound to host:port."""
    app = create_app(db_path=db_path, audit_dir=audit_dir, config_path=config_path)
    handler_cls = _make_handler(app)
    httpd = ThreadingHTTPServer((host, port), handler_cls)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Grain Silo Feature Service HTTP Server")
    parser.add_argument("--host", default=os.environ.get("GRAIN_SILO_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("GRAIN_SILO_PORT", "8000")))
    parser.add_argument(
        "--db-path",
        default=os.environ.get("GRAIN_SILO_DB_PATH", str(PROJECT_ROOT / "data" / "grain_silo_feats.sqlite3")),
    )
    parser.add_argument("--audit-dir", default=os.environ.get("GRAIN_SILO_AUDIT_DIR"))
    parser.add_argument("--config", default=os.environ.get("GRAIN_SILO_CONTRACT_CONFIG"))
    args = parser.parse_args(argv)
    run_server(
        host=args.host,
        port=args.port,
        db_path=args.db_path,
        audit_dir=args.audit_dir,
        config_path=args.config,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

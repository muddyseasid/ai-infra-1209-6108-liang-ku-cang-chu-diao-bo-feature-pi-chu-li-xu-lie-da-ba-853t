"""Command-line interface for grain_silo_feats operations and end-to-end demonstrations."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

from grain_silo_feats.core import OptimisticLockConflictError, SiloStorageError
from grain_silo_feats.server import PROJECT_ROOT, create_app

SAMPLE_TELEMETRY = PROJECT_ROOT / "sample_data" / "silo_telemetry.json"
SAMPLE_BASELINES = PROJECT_ROOT / "sample_data" / "regional_baselines.json"
SAMPLE_DIRTY = PROJECT_ROOT / "sample_data" / "dirty_sensor_frames.json"


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _print_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def run_demo(db_path: str | None = None, config_path: str | None = None) -> dict[str, Any]:
    """Execute full lifecycle demo: v1 frame -> v2 upgrade propagation -> v2 frame -> v1 rollback."""
    tmp_ctx = tempfile.TemporaryDirectory(prefix="grain_silo_demo_") if db_path is None else None
    try:
        resolved_db = Path(db_path) if db_path else Path(tmp_ctx.name) / "demo.sqlite3"
        audit_dir = resolved_db.parent / "audit_frames"
        app = create_app(db_path=resolved_db, audit_dir=audit_dir, config_path=config_path)

        telemetry_doc = _load_json(SAMPLE_TELEMETRY)
        baselines_doc = _load_json(SAMPLE_BASELINES)
        frame_req = {
            **telemetry_doc,
            "regional_baselines": baselines_doc,
        }

        initial_snap = app.registry.current_snapshot()
        orig_ver = initial_snap.active_version
        next_ver = "v2" if orig_ver == "v1" else "v1"

        frame_v1 = app.build_transfer_frame(frame_req)
        upgrade_res = app.upgrade_contract(
            {
                "target_version": next_ver,
                "expected_revision": initial_snap.revision,
                "operator": "cli-demo",
                "reason": "upgrade_to_v2_permille_kg",
            }
        )
        frame_v2 = app.build_transfer_frame(frame_req)
        rollback_res = app.rollback_contract(
            {
                "target_version": orig_ver,
                "expected_revision": upgrade_res["new_revision"],
                "operator": "cli-demo",
                "reason": "verify_v1_rollback_parity",
            }
        )
        audit_listing = app.inspect_audit(limit=10)

        return {
            "mode": "demo",
            "v1_frame_summary": {
                "frame_id": frame_v1["frame_id"],
                "contract_version": frame_v1["contract_version"],
                "schema_digest": frame_v1["schema_digest"],
                "silo_count": frame_v1["silo_count"],
                "coverage_metrics": frame_v1["coverage_metrics"],
                "pit_summary": frame_v1["pit_summary"],
            },
            "upgrade_propagation": {
                "new_version": upgrade_res["new_version"],
                "new_revision": upgrade_res["new_revision"],
                "invalidated_modules": upgrade_res["invalidated_modules"],
            },
            "v2_frame_summary": {
                "frame_id": frame_v2["frame_id"],
                "contract_version": frame_v2["contract_version"],
                "schema_digest": frame_v2["schema_digest"],
                "sample_entry_fields": frame_v2["entries"][0]["external_fields"] if frame_v2["entries"] else {},
            },
            "rollback_propagation": {
                "new_version": rollback_res["new_version"],
                "new_revision": rollback_res["new_revision"],
                "invalidated_modules": rollback_res["invalidated_modules"],
            },
            "audit_count": audit_listing["count"],
        }
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def run_degraded(config_path: str | None = None) -> dict[str, Any]:
    """Demonstrate sensor outage cascade, OOD rejection, empty-active metrics, and read-only DB fallback."""
    with tempfile.TemporaryDirectory(prefix="grain_silo_degraded_") as tmp_dir:
        blocker_file = Path(tmp_dir) / "readonly_blocker"
        blocker_file.write_text("blocks nested directory creation", encoding="utf-8")
        blocked_db_path = blocker_file / "nested" / "grain_silo.sqlite3"
        blocked_audit_dir = blocker_file / "nested_audit"

        app = create_app(
            db_path=blocked_db_path,
            audit_dir=blocked_audit_dir,
            config_path=config_path,
        )
        dirty_doc = _load_json(SAMPLE_DIRTY)
        baselines_doc = _load_json(SAMPLE_BASELINES)
        frame = app.build_transfer_frame({**dirty_doc, "regional_baselines": baselines_doc})
        health = app.health_status()

        return {
            "mode": "degraded",
            "storage_health": {
                "status": health["status"],
                "degraded_storage": health["degraded_storage"],
                "storage_notice": health["storage_notice"],
            },
            "frame_id": frame["frame_id"],
            "coverage_metrics": frame["coverage_metrics"],
            "silo_outcomes": [
                {
                    "silo_id": entry["silo_id"],
                    "fallback_tier": entry["fallback_tier"],
                    "fallback_reason": entry["fallback_reason"],
                    "ood_flagged": entry["ood_flagged"],
                    "ood_energy": entry["ood_energy"],
                }
                for entry in frame["entries"]
            ],
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="grain_silo_feats",
        description="Grain silo transfer recommendation feature contract & fallback CLI",
    )
    parser.add_argument(
        "--db-path",
        default=os.environ.get("GRAIN_SILO_DB_PATH"),
        help="Path to SQLite WAL state database",
    )
    parser.add_argument(
        "--audit-dir",
        default=os.environ.get("GRAIN_SILO_AUDIT_DIR"),
        help="Directory for atomic JSON audit frame outputs",
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("GRAIN_SILO_CONTRACT_CONFIG"),
        help="Path to silo_feature_contracts.json",
    )

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="Run normal v1->v2 upgrade and v2->v1 rollback demonstration")
    sub.add_parser("degraded", help="Run sensor outage, OOD spike, and read-only storage fallback demo")

    bf = sub.add_parser("build-frame", help="Build a transfer feature frame from telemetry JSON")
    bf.add_argument("--telemetry", required=True, help="Path to telemetry payload JSON")
    bf.add_argument("--baselines", default=str(SAMPLE_BASELINES), help="Path to regional baselines JSON")
    bf.add_argument("--decision-epoch", type=int, default=None, help="Override decision epoch")
    bf.add_argument("--window-sec", type=int, default=None, help="Override half-open window size")

    up = sub.add_parser("upgrade-contract", help="Upgrade active feature contract with optimistic lock")
    up.add_argument("--target-version", required=True, choices=["v1", "v2"])
    up.add_argument("--expected-revision", required=True, type=int)
    up.add_argument("--operator", default="cli-operator")
    up.add_argument("--reason", default="cli_contract_upgrade")

    rb = sub.add_parser("rollback-contract", help="Rollback active feature contract with optimistic lock")
    rb.add_argument("--target-version", required=True, choices=["v1", "v2"])
    rb.add_argument("--expected-revision", required=True, type=int)
    rb.add_argument("--operator", default="cli-operator")
    rb.add_argument("--reason", default="cli_contract_rollback")

    ia = sub.add_parser("inspect-audit", help="List persisted feature frame audit records")
    ia.add_argument("--limit", type=int, default=10)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    default_db = str(PROJECT_ROOT / "data" / "grain_silo_feats.sqlite3")

    try:
        if args.command == "demo":
            _print_json(run_demo(db_path=args.db_path, config_path=args.config))
            return 0

        if args.command == "degraded":
            _print_json(run_degraded(config_path=args.config))
            return 0

        app = create_app(
            db_path=args.db_path or default_db,
            audit_dir=args.audit_dir,
            config_path=args.config,
        )

        if args.command == "build-frame":
            telemetry_doc = _load_json(Path(args.telemetry))
            baselines_doc = _load_json(Path(args.baselines))
            req = {**telemetry_doc, "regional_baselines": baselines_doc}
            if args.decision_epoch is not None:
                req["decision_epoch"] = args.decision_epoch
            if args.window_sec is not None:
                req["window_sec"] = args.window_sec
            _print_json(app.build_transfer_frame(req))
            return 0

        if args.command == "upgrade-contract":
            res = app.upgrade_contract(
                {
                    "target_version": args.target_version,
                    "expected_revision": args.expected_revision,
                    "operator": args.operator,
                    "reason": args.reason,
                }
            )
            _print_json(res)
            return 0

        if args.command == "rollback-contract":
            res = app.rollback_contract(
                {
                    "target_version": args.target_version,
                    "expected_revision": args.expected_revision,
                    "operator": args.operator,
                    "reason": args.reason,
                }
            )
            _print_json(res)
            return 0

        if args.command == "inspect-audit":
            _print_json(app.inspect_audit(limit=args.limit))
            return 0

        return 2
    except OptimisticLockConflictError as exc:
        _print_json({"error_code": exc.code.value, "message": exc.message, "details": exc.details})
        return 1
    except SiloStorageError as exc:
        _print_json({"error_code": exc.code.value, "message": exc.message, "details": exc.details})
        return 1
    except OSError as exc:
        print(f"IO error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

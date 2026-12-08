"""SQLite WAL storage engine with optimistic locking, read-only fallback, and atomic JSON IO."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from typing import Any


class ErrorCode(str, Enum):
    """Structured error codes surfaced across CLI and HTTP APIs."""

    OPTIMISTIC_LOCK_CONFLICT = "OPTIMISTIC_LOCK_CONFLICT"
    INVALID_CONTRACT_VERSION = "INVALID_CONTRACT_VERSION"
    STORAGE_IO_ERROR = "STORAGE_IO_ERROR"
    INVALID_PAYLOAD = "INVALID_PAYLOAD"
    AUDIT_NOT_FOUND = "AUDIT_NOT_FOUND"


class SiloStorageError(RuntimeError):
    """Base storage error carrying a machine-readable error code."""

    def __init__(self, code: ErrorCode, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class OptimisticLockConflictError(SiloStorageError):
    """Raised when a contract transition supplies a stale expected revision."""

    def __init__(self, expected_revision: int, actual_revision: int, active_version: str) -> None:
        super().__init__(
            code=ErrorCode.OPTIMISTIC_LOCK_CONFLICT,
            message=(
                f"Contract update conflict: expected revision {expected_revision}, "
                f"actual revision is {actual_revision} (active={active_version})"
            ),
            details={
                "expected_revision": expected_revision,
                "actual_revision": actual_revision,
                "active_version": active_version,
            },
        )
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision
        self.active_version = active_version


@dataclass(frozen=True)
class ContractStateRow:
    """Persisted active contract metadata stored in SQLite WAL."""

    state_key: str
    active_version: str
    revision: int
    schema_digest: str
    updated_at_epoch: int
    updated_by: str
    reason: str


@dataclass(frozen=True)
class FrameAuditRow:
    """Persisted feature frame audit entry bound to a schema digest."""

    frame_id: str
    decision_epoch: int
    contract_version: str
    schema_digest: str
    silo_count: int
    fallback_count: int
    ood_count: int
    json_path: str
    summary_json: str
    created_at_epoch: int


def atomic_write_json(target_path: Path | str, payload: dict[str, Any]) -> tuple[Path, bool, str]:
    """Write JSON atomically via temp file + fsync + os.replace with tempdir fallback.

    Returns (written_path, degraded_to_temp, notice).
    """
    destination = Path(target_path)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    degraded = False
    notice = ""

    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        return _write_atomic_bytes(destination, serialized), False, ""
    except OSError as exc:
        degraded = True
        notice = f"Primary audit path '{destination}' unavailable ({exc}); wrote to tempdir fallback."
        fallback_dir = Path(tempfile.mkdtemp(prefix="grain_silo_audit_"))
        fallback_dest = fallback_dir / destination.name
        written = _write_atomic_bytes(fallback_dest, serialized)
        return written, degraded, notice


def _write_atomic_bytes(destination: Path, raw_bytes: bytes) -> Path:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{destination.stem}_", suffix=".tmp", dir=str(destination.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, destination)
        return destination
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def compute_canonical_digest(payload: dict[str, Any]) -> str:
    """Deterministic SHA-256 hex digest over sorted canonical JSON."""
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class SiloWalStore:
    """Thread-safe SQLite WAL persistence with optimistic lock and read-only path fallback."""

    def __init__(self, db_path: Path | str) -> None:
        self.requested_path = Path(db_path)
        self.active_path = self.requested_path
        self.degraded_storage = False
        self.storage_notice = ""
        self._lock = threading.RLock()
        self._fallback_dir: Path | None = None
        self._bootstrap_database()

    def _bootstrap_database(self) -> None:
        try:
            self._prepare_path(self.requested_path)
            self._init_schema(self.requested_path)
            self.active_path = self.requested_path
        except (OSError, sqlite3.Error) as exc:
            self.degraded_storage = True
            self.storage_notice = (
                f"Requested SQLite path '{self.requested_path}' is not writable ({exc}); "
                "using isolated tempdir WAL fallback."
            )
            self._fallback_dir = Path(tempfile.mkdtemp(prefix="grain_silo_wal_"))
            fallback_path = self._fallback_dir / (self.requested_path.name or "grain_silo_feats.sqlite3")
            self._prepare_path(fallback_path)
            self._init_schema(fallback_path)
            self.active_path = fallback_path

    def _prepare_path(self, path: Path) -> None:
        parent = path.parent
        if parent.exists() and not parent.is_dir():
            raise OSError(f"Parent path '{parent}' is blocked by a non-directory entry")
        parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.is_dir():
            raise OSError(f"Target path '{path}' is a directory")
        # Probe writability proactively before opening SQLite so read-only dirs degrade deterministically.
        probe_fd, probe_name = tempfile.mkstemp(prefix=".wal_probe_", dir=str(parent))
        os.close(probe_fd)
        os.unlink(probe_name)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.active_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self, path: Path) -> None:
        conn = sqlite3.connect(str(path), timeout=5.0, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS contract_state (
                    state_key TEXT PRIMARY KEY,
                    active_version TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    schema_digest TEXT NOT NULL,
                    updated_at_epoch INTEGER NOT NULL,
                    updated_by TEXT NOT NULL,
                    reason TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS contract_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    from_version TEXT NOT NULL,
                    to_version TEXT NOT NULL,
                    from_revision INTEGER NOT NULL,
                    to_revision INTEGER NOT NULL,
                    schema_digest TEXT NOT NULL,
                    action TEXT NOT NULL,
                    operator TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    created_at_epoch INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS feature_frame_audit (
                    frame_id TEXT PRIMARY KEY,
                    decision_epoch INTEGER NOT NULL,
                    contract_version TEXT NOT NULL,
                    schema_digest TEXT NOT NULL,
                    silo_count INTEGER NOT NULL,
                    fallback_count INTEGER NOT NULL,
                    ood_count INTEGER NOT NULL,
                    json_path TEXT NOT NULL,
                    summary_json TEXT NOT NULL,
                    created_at_epoch INTEGER NOT NULL
                )
                """
            )
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def ensure_initial_contract(
        self,
        version: str,
        schema_digest: str,
        operator: str = "bootstrap",
        reason: str = "initial_contract_seed",
    ) -> ContractStateRow:
        """Seed the active contract row idempotently if missing."""
        now_epoch = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                row = conn.execute(
                    "SELECT * FROM contract_state WHERE state_key = 'active'"
                ).fetchone()
                if row is None:
                    conn.execute(
                        """
                        INSERT INTO contract_state (
                            state_key, active_version, revision, schema_digest,
                            updated_at_epoch, updated_by, reason
                        ) VALUES ('active', ?, 1, ?, ?, ?, ?)
                        """,
                        (version, schema_digest, now_epoch, operator, reason),
                    )
                    conn.execute(
                        """
                        INSERT INTO contract_history (
                            from_version, to_version, from_revision, to_revision,
                            schema_digest, action, operator, reason, created_at_epoch
                        ) VALUES (?, ?, 0, 1, ?, 'seed', ?, ?, ?)
                        """,
                        (version, version, schema_digest, operator, reason, now_epoch),
                    )
                    row = conn.execute(
                        "SELECT * FROM contract_state WHERE state_key = 'active'"
                    ).fetchone()
                conn.execute("COMMIT;")
                return self._row_to_contract(row)
            except Exception:
                conn.execute("ROLLBACK;")
                raise
            finally:
                conn.close()

    def get_active_contract(self) -> ContractStateRow | None:
        """Read current active contract row from WAL database."""
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM contract_state WHERE state_key = 'active'"
                ).fetchone()
                return self._row_to_contract(row) if row is not None else None
            finally:
                conn.close()

    def compare_and_swap_contract(
        self,
        expected_revision: int,
        target_version: str,
        new_schema_digest: str,
        action: str,
        operator: str,
        reason: str,
    ) -> tuple[ContractStateRow, ContractStateRow]:
        """Atomically transition contract state under BEGIN IMMEDIATE optimistic locking.

        Returns (previous_state, new_state). Raises OptimisticLockConflictError on stale revision.
        """
        now_epoch = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                current_row = conn.execute(
                    "SELECT * FROM contract_state WHERE state_key = 'active'"
                ).fetchone()
                if current_row is None:
                    raise SiloStorageError(
                        ErrorCode.STORAGE_IO_ERROR,
                        "Active contract state is uninitialized",
                    )
                previous = self._row_to_contract(current_row)
                if previous.revision != expected_revision:
                    conn.execute("ROLLBACK;")
                    raise OptimisticLockConflictError(
                        expected_revision=expected_revision,
                        actual_revision=previous.revision,
                        active_version=previous.active_version,
                    )

                next_revision = previous.revision + 1
                cursor = conn.execute(
                    """
                    UPDATE contract_state
                    SET active_version = ?,
                        revision = ?,
                        schema_digest = ?,
                        updated_at_epoch = ?,
                        updated_by = ?,
                        reason = ?
                    WHERE state_key = 'active' AND revision = ?
                    """,
                    (
                        target_version,
                        next_revision,
                        new_schema_digest,
                        now_epoch,
                        operator,
                        reason,
                        expected_revision,
                    ),
                )
                if cursor.rowcount != 1:
                    conn.execute("ROLLBACK;")
                    raise OptimisticLockConflictError(
                        expected_revision=expected_revision,
                        actual_revision=previous.revision,
                        active_version=previous.active_version,
                    )

                conn.execute(
                    """
                    INSERT INTO contract_history (
                        from_version, to_version, from_revision, to_revision,
                        schema_digest, action, operator, reason, created_at_epoch
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        previous.active_version,
                        target_version,
                        previous.revision,
                        next_revision,
                        new_schema_digest,
                        action,
                        operator,
                        reason,
                        now_epoch,
                    ),
                )
                updated_row = conn.execute(
                    "SELECT * FROM contract_state WHERE state_key = 'active'"
                ).fetchone()
                conn.execute("COMMIT;")
                return previous, self._row_to_contract(updated_row)
            except OptimisticLockConflictError:
                raise
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def list_contract_history(self, limit: int = 20) -> list[dict[str, Any]]:
        """List recent contract version transitions in descending order."""
        safe_limit = max(1, min(limit, 200))
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT id, from_version, to_version, from_revision, to_revision,
                           schema_digest, action, operator, reason, created_at_epoch
                    FROM contract_history
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (safe_limit,),
                ).fetchall()
                return [dict(row) for row in rows]
            finally:
                conn.close()

    def record_frame_audit(self, entry: FrameAuditRow) -> None:
        """Persist a feature frame audit entry inside an immediate WAL transaction."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    """
                    INSERT OR REPLACE INTO feature_frame_audit (
                        frame_id, decision_epoch, contract_version, schema_digest,
                        silo_count, fallback_count, ood_count, json_path,
                        summary_json, created_at_epoch
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry.frame_id,
                        entry.decision_epoch,
                        entry.contract_version,
                        entry.schema_digest,
                        entry.silo_count,
                        entry.fallback_count,
                        entry.ood_count,
                        entry.json_path,
                        entry.summary_json,
                        entry.created_at_epoch,
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
            finally:
                conn.close()

    def list_frame_audits(self, limit: int = 20) -> list[FrameAuditRow]:
        """Return recent persisted frame audit rows ordered newest first."""
        safe_limit = max(1, min(limit, 200))
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT frame_id, decision_epoch, contract_version, schema_digest,
                           silo_count, fallback_count, ood_count, json_path,
                           summary_json, created_at_epoch
                    FROM feature_frame_audit
                    ORDER BY created_at_epoch DESC, rowid DESC
                    LIMIT ?
                    """,
                    (safe_limit,),
                ).fetchall()
                return [self._row_to_audit(r) for r in rows]
            finally:
                conn.close()

    def get_frame_audit(self, frame_id: str) -> FrameAuditRow | None:
        """Look up a single audit entry by frame_id."""
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT frame_id, decision_epoch, contract_version, schema_digest,
                           silo_count, fallback_count, ood_count, json_path,
                           summary_json, created_at_epoch
                    FROM feature_frame_audit
                    WHERE frame_id = ?
                    """,
                    (frame_id,),
                ).fetchone()
                return self._row_to_audit(row) if row is not None else None
            finally:
                conn.close()

    def journal_mode(self) -> str:
        """Inspect active SQLite journal mode."""
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("PRAGMA journal_mode;").fetchone()
                return str(row[0]).lower() if row else "unknown"
            finally:
                conn.close()

    @staticmethod
    def _row_to_contract(row: sqlite3.Row) -> ContractStateRow:
        return ContractStateRow(
            state_key=str(row["state_key"]),
            active_version=str(row["active_version"]),
            revision=int(row["revision"]),
            schema_digest=str(row["schema_digest"]),
            updated_at_epoch=int(row["updated_at_epoch"]),
            updated_by=str(row["updated_by"]),
            reason=str(row["reason"]),
        )

    @staticmethod
    def _row_to_audit(row: sqlite3.Row) -> FrameAuditRow:
        return FrameAuditRow(
            frame_id=str(row["frame_id"]),
            decision_epoch=int(row["decision_epoch"]),
            contract_version=str(row["contract_version"]),
            schema_digest=str(row["schema_digest"]),
            silo_count=int(row["silo_count"]),
            fallback_count=int(row["fallback_count"]),
            ood_count=int(row["ood_count"]),
            json_path=str(row["json_path"]),
            summary_json=str(row["summary_json"]),
            created_at_epoch=int(row["created_at_epoch"]),
        )

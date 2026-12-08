"""Unit tests for contract_registry WAL optimistic locking and digest propagation."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from grain_silo_feats.contract_registry import ContractRegistryService
from grain_silo_feats.core import (
    ErrorCode,
    OptimisticLockConflictError,
    SiloStorageError,
    SiloWalStore,
)
from grain_silo_feats.regional_fallback import RegionalFallbackService
from grain_silo_feats.schema_bridge_v1v2 import SchemaBridgeService
from grain_silo_feats.welford_scaler_ops import WelfordScalerService


class TestContractRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "registry.sqlite3"
        self.store = SiloWalStore(self.db_path)
        self.registry = ContractRegistryService(self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_initial_seed_uses_wal_mode_and_v1_digest(self) -> None:
        snap = self.registry.current_snapshot()
        self.assertEqual(snap.active_version, "v1")
        self.assertEqual(snap.revision, 1)
        self.assertEqual(len(snap.schema_digest), 64)
        self.assertEqual(self.store.journal_mode(), "wal")

    def test_optimistic_lock_rejects_stale_revision_commit(self) -> None:
        first = self.registry.upgrade_contract("v2", expected_revision=1, operator="ops-a")
        self.assertEqual(first.new_revision, 2)
        self.assertEqual(first.new_version, "v2")

        # Stale concurrent writer still supplying expected_revision=1 must fail deterministically.
        with self.assertRaises(OptimisticLockConflictError) as ctx:
            self.registry.upgrade_contract("v2", expected_revision=1, operator="ops-b")
        self.assertEqual(ctx.exception.code, ErrorCode.OPTIMISTIC_LOCK_CONFLICT)
        self.assertEqual(ctx.exception.actual_revision, 2)
        self.assertEqual(self.registry.current_snapshot().revision, 2)

    def test_upgrade_and_rollback_propagate_digest_invalidation_to_three_modules(self) -> None:
        bridge = SchemaBridgeService()
        scaler = WelfordScalerService()
        fallback = RegionalFallbackService()

        self.registry.register_subscriber(bridge)
        self.registry.register_subscriber(scaler)
        self.registry.register_subscriber(fallback)

        v1_digest = self.registry.get_definition("v1").schema_digest
        v2_digest = self.registry.get_definition("v2").schema_digest
        self.assertNotEqual(v1_digest, v2_digest)

        up = self.registry.upgrade_contract("v2", expected_revision=1, reason="rollout_v2")
        self.assertEqual(
            [r.module_name for r in up.invalidation_receipts],
            ["schema_bridge_v1v2", "welford_scaler_ops", "regional_fallback"],
        )
        self.assertEqual(bridge.cached_digest, v2_digest)
        self.assertEqual(scaler.cached_digest, v2_digest)
        self.assertEqual(fallback.cached_digest, v2_digest)

        rb = self.registry.rollback_contract("v1", expected_revision=2, reason="revert_v1")
        self.assertEqual(rb.new_version, "v1")
        self.assertEqual(rb.new_revision, 3)
        self.assertEqual(bridge.cached_digest, v1_digest)
        self.assertEqual(scaler.cached_digest, v1_digest)
        self.assertEqual(fallback.cached_digest, v1_digest)
        self.assertEqual(bridge.invalidation_count, 2)
        self.assertEqual(scaler.invalidation_count, 2)
        self.assertEqual(fallback.invalidation_count, 2)

    def test_invalid_version_rejected_without_advancing_revision(self) -> None:
        with self.assertRaises(SiloStorageError) as ctx:
            self.registry.upgrade_contract("v99", expected_revision=1)
        self.assertEqual(ctx.exception.code, ErrorCode.INVALID_CONTRACT_VERSION)
        self.assertEqual(self.registry.current_snapshot().revision, 1)

    def test_history_and_digest_alignment_verification(self) -> None:
        self.registry.upgrade_contract("v2", expected_revision=1, operator="rel-1")
        self.registry.rollback_contract("v1", expected_revision=2, operator="rel-2")
        history = self.registry.list_history(limit=10)
        self.assertEqual(len(history), 3)
        self.assertEqual(history[0]["action"], "rollback")
        self.assertEqual(history[1]["action"], "upgrade")

        snap = self.registry.current_snapshot()
        aligned = self.registry.verify_digest_alignment(snap.schema_digest)
        misaligned = self.registry.verify_digest_alignment("stale-digest")
        self.assertTrue(aligned["aligned"])
        self.assertFalse(misaligned["aligned"])

    def test_persistence_across_new_service_instance(self) -> None:
        self.registry.upgrade_contract("v2", expected_revision=1, operator="persist-test")
        reopened_store = SiloWalStore(self.db_path)
        reopened_registry = ContractRegistryService(reopened_store)
        snap = reopened_registry.current_snapshot()
        self.assertEqual(snap.active_version, "v2")
        self.assertEqual(snap.revision, 2)


if __name__ == "__main__":
    unittest.main()

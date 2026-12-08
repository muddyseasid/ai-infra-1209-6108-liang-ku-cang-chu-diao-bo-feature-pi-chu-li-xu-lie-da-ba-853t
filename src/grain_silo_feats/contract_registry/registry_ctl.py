"""Contract catalog loader, canonical digest computation, and WAL optimistic-lock controller."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from grain_silo_feats.contract_registry.contracts import (
    ActiveContractSnapshot,
    ContractTransitionResult,
    FeatureContractDefinition,
    InvalidationReceipt,
    InvalidationSubscriber,
)
from grain_silo_feats.core.silo_wal_store import (
    ContractStateRow,
    ErrorCode,
    SiloStorageError,
    SiloWalStore,
    compute_canonical_digest,
)

DEFAULT_CONTRACT_CATALOG: dict[str, Any] = {
    "default_version": "v1",
    "supported_versions": ["v1", "v2"],
    "contracts": {
        "v1": {
            "version": "v1",
            "description": "粮库调拨推荐第一代特征契约（百分数含水率、公吨储量、3档温度分箱）",
            "field_names": {
                "grain_temp_c": "temp_celsius",
                "moisture_value": "moisture_pct",
                "pest_density": "pest_per_kg",
                "stock_mass": "stock_tons",
                "temp_bucket": "temp_grade_v1",
                "moisture_bucket": "moisture_grade_v1",
            },
            "units": {"moisture": "percent", "stock_mass": "ton"},
            "scales": {"moisture_to_canonical_pct": 1.0, "stock_to_canonical_tons": 1.0},
            "bucket_edges": {"grain_temp_c": [15.0, 25.0], "moisture_pct": [12.5, 14.5]},
            "ood_thresholds": {
                "z_energy_limit": 12.0,
                "abs_z_clip": 4.5,
                "physical_bounds": {
                    "grain_temp_c": [-25.0, 65.0],
                    "moisture_pct": [5.0, 32.0],
                    "pest_per_kg": [0.0, 200.0],
                    "stock_tons": [0.0, 50000.0],
                },
            },
            "global_prior": {
                "grain_temp_c": 18.5,
                "moisture_pct": 13.2,
                "pest_per_kg": 0.8,
                "stock_tons": 4200.0,
            },
        },
        "v2": {
            "version": "v2",
            "description": "粮库调拨推荐第二代特征契约（千分比含水率、公斤储量、5档精细温湿分箱）",
            "field_names": {
                "grain_temp_c": "core_temp_c",
                "moisture_value": "moisture_permille",
                "pest_density": "pest_density_idx",
                "stock_mass": "stock_kg",
                "temp_bucket": "thermal_band_v2",
                "moisture_bucket": "humidity_band_v2",
            },
            "units": {"moisture": "permille", "stock_mass": "kilogram"},
            "scales": {"moisture_to_canonical_pct": 0.1, "stock_to_canonical_tons": 0.001},
            "bucket_edges": {
                "grain_temp_c": [10.0, 18.0, 24.0, 30.0],
                "moisture_pct": [11.5, 13.0, 14.0, 15.5],
            },
            "ood_thresholds": {
                "z_energy_limit": 10.5,
                "abs_z_clip": 4.0,
                "physical_bounds": {
                    "grain_temp_c": [-25.0, 65.0],
                    "moisture_pct": [5.0, 32.0],
                    "pest_per_kg": [0.0, 200.0],
                    "stock_tons": [0.0, 50000.0],
                },
            },
            "global_prior": {
                "grain_temp_c": 18.2,
                "moisture_pct": 13.0,
                "pest_per_kg": 0.6,
                "stock_tons": 4500.0,
            },
        },
    },
}


def load_contract_definitions(config_path: Path | str | None = None) -> tuple[str, dict[str, FeatureContractDefinition]]:
    """Load contract catalog JSON and compute canonical schema_digest per version."""
    raw_catalog = DEFAULT_CONTRACT_CATALOG
    if config_path is not None:
        candidate = Path(config_path)
        if candidate.is_file():
            raw_catalog = json.loads(candidate.read_text(encoding="utf-8"))

    default_version = str(raw_catalog.get("default_version", "v1"))
    contracts_map = raw_catalog.get("contracts") or {}
    definitions: dict[str, FeatureContractDefinition] = {}

    for version_key, spec in sorted(contracts_map.items()):
        digest_payload = {
            "version": spec["version"],
            "field_names": spec["field_names"],
            "units": spec["units"],
            "scales": spec["scales"],
            "bucket_edges": spec["bucket_edges"],
            "ood_thresholds": spec["ood_thresholds"],
            "global_prior": spec["global_prior"],
        }
        schema_digest = compute_canonical_digest(digest_payload)
        definitions[version_key] = FeatureContractDefinition(
            version=str(spec["version"]),
            description=str(spec.get("description", "")),
            field_names={str(k): str(v) for k, v in spec["field_names"].items()},
            units={str(k): str(v) for k, v in spec["units"].items()},
            scales={str(k): float(v) for k, v in spec["scales"].items()},
            bucket_edges={str(k): tuple(float(x) for x in vals) for k, vals in spec["bucket_edges"].items()},
            ood_thresholds=dict(spec["ood_thresholds"]),
            global_prior={str(k): float(v) for k, v in spec["global_prior"].items()},
            schema_digest=schema_digest,
        )

    if default_version not in definitions:
        raise SiloStorageError(
            ErrorCode.INVALID_CONTRACT_VERSION,
            f"Default contract version '{default_version}' not found in catalog",
        )
    return default_version, definitions


class ContractRegistryController:
    """Manages WAL-persisted contract revisions and synchronous invalidation propagation."""

    def __init__(self, store: SiloWalStore, config_path: Path | str | None = None) -> None:
        self.store = store
        self.default_version, self.definitions = load_contract_definitions(config_path)
        self._subscribers: list[InvalidationSubscriber] = []
        default_def = self.definitions[self.default_version]
        self.store.ensure_initial_contract(
            version=default_def.version,
            schema_digest=default_def.schema_digest,
        )

    def register_subscriber(self, subscriber: InvalidationSubscriber) -> None:
        """Attach a downstream module to receive schema_digest invalidation signals."""
        existing_names = {s.subscriber_name for s in self._subscribers}
        if subscriber.subscriber_name not in existing_names:
            self._subscribers.append(subscriber)

    def get_definition(self, version: str) -> FeatureContractDefinition:
        if version not in self.definitions:
            raise SiloStorageError(
                ErrorCode.INVALID_CONTRACT_VERSION,
                f"Unsupported contract version '{version}'; supported={sorted(self.definitions)}",
                details={"requested_version": version, "supported": sorted(self.definitions)},
            )
        return self.definitions[version]

    def build_snapshot(self, row: ContractStateRow) -> ActiveContractSnapshot:
        definition = self.get_definition(row.active_version)
        return ActiveContractSnapshot(
            active_version=row.active_version,
            revision=row.revision,
            schema_digest=row.schema_digest,
            updated_at_epoch=row.updated_at_epoch,
            updated_by=row.updated_by,
            reason=row.reason,
            definition=definition,
        )

    def read_active_snapshot(self) -> ActiveContractSnapshot:
        row = self.store.get_active_contract()
        if row is None:
            default_def = self.definitions[self.default_version]
            row = self.store.ensure_initial_contract(default_def.version, default_def.schema_digest)
        return self.build_snapshot(row)

    def execute_transition(
        self,
        action: str,
        target_version: str,
        expected_revision: int,
        operator: str = "system",
        reason: str = "",
    ) -> ContractTransitionResult:
        """Atomically switch contract version with optimistic locking and invalidate subscribers."""
        target_def = self.get_definition(target_version)
        previous_row, updated_row = self.store.compare_and_swap_contract(
            expected_revision=expected_revision,
            target_version=target_def.version,
            new_schema_digest=target_def.schema_digest,
            action=action,
            operator=operator,
            reason=reason or f"{action}_to_{target_def.version}",
        )
        new_snapshot = self.build_snapshot(updated_row)

        receipts: list[InvalidationReceipt] = []
        for subscriber in self._subscribers:
            receipt = subscriber.on_contract_invalidated(new_snapshot)
            receipts.append(receipt)

        return ContractTransitionResult(
            action=action,
            previous_version=previous_row.active_version,
            new_version=updated_row.active_version,
            previous_revision=previous_row.revision,
            new_revision=updated_row.revision,
            previous_digest=previous_row.schema_digest,
            new_digest=updated_row.schema_digest,
            snapshot=new_snapshot,
            invalidation_receipts=tuple(receipts),
        )

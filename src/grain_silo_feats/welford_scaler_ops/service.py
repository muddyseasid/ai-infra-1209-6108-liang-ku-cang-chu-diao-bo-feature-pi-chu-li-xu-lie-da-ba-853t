"""Service facade for Welford robust scaling, OOD flagging, and digest-bound calibration."""

from __future__ import annotations

from typing import Sequence

from grain_silo_feats.contract_registry.contracts import (
    ActiveContractSnapshot,
    FeatureContractDefinition,
    InvalidationReceipt,
)
from grain_silo_feats.schema_bridge_v1v2.contracts import (
    CANONICAL_FEATURE_ORDER,
    BridgedSiloFeatures,
)
from grain_silo_feats.welford_scaler_ops.contracts import (
    BatchSiloInput,
    CalibrationSnapshot,
    ScaledSiloFeatureVector,
)
from grain_silo_feats.welford_scaler_ops.robust_scaler import (
    assemble_batch_invariant_vectors,
    fit_welford_calibration,
    standardize_single_silo,
)


class WelfordScalerService:
    """Manages Welford calibration cache and batch-invariant standardization per schema_digest."""

    def __init__(self) -> None:
        self._active_digest: str = ""
        self._calibration_cache: dict[str, CalibrationSnapshot] = {}
        self._invalidation_count: int = 0

    @property
    def subscriber_name(self) -> str:
        return "welford_scaler_ops"

    @property
    def cached_digest(self) -> str:
        return self._active_digest

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    def on_contract_invalidated(self, snapshot: ActiveContractSnapshot) -> InvalidationReceipt:
        """Clear cached Welford calibration snapshots when contract_registry changes digest."""
        prev_digest = self._active_digest
        cleared = len(self._calibration_cache)
        self._calibration_cache.clear()
        self._active_digest = snapshot.schema_digest
        self._invalidation_count += 1
        return InvalidationReceipt(
            module_name=self.subscriber_name,
            previous_digest=prev_digest,
            new_digest=snapshot.schema_digest,
            cleared_entries=cleared,
        )

    def fit_or_get_calibration(
        self,
        series_by_feature: dict[str, Sequence[float]],
        definition: FeatureContractDefinition,
        force_refit: bool = False,
    ) -> CalibrationSnapshot:
        """Fit Welford statistics bound to definition.schema_digest, invalidating stale digests."""
        if definition.schema_digest != self._active_digest:
            self._calibration_cache.clear()
            self._active_digest = definition.schema_digest

        cached = self._calibration_cache.get(definition.schema_digest)
        if cached is not None and not force_refit:
            return cached

        fitted = fit_welford_calibration(series_by_feature, definition)
        self._calibration_cache[definition.schema_digest] = fitted
        return fitted

    def fit_from_bridged_records(
        self,
        records: Sequence[BridgedSiloFeatures],
        definition: FeatureContractDefinition,
    ) -> CalibrationSnapshot:
        """Fit Welford statistics directly from a batch of BridgedSiloFeatures."""
        series: dict[str, list[float]] = {name: [] for name in CANONICAL_FEATURE_ORDER}
        for rec in records:
            series["grain_temp_c"].append(rec.canonical.grain_temp_c)
            series["moisture_pct"].append(rec.canonical.moisture_pct)
            series["pest_per_kg"].append(rec.canonical.pest_per_kg)
            series["stock_tons"].append(rec.canonical.stock_tons)
        return self.fit_or_get_calibration(series, definition, force_refit=True)

    def scale_single(
        self,
        bridged: BridgedSiloFeatures,
        calibration: CalibrationSnapshot,
        definition: FeatureContractDefinition,
        auxiliary_temp_readings: Sequence[float] = (),
        auxiliary_mask: Sequence[bool] = (),
    ) -> ScaledSiloFeatureVector:
        """Standardize one silo feature record with OOD energy diagnostics."""
        if calibration.schema_digest != definition.schema_digest:
            raise ValueError(
                f"Calibration digest mismatch: {calibration.schema_digest} != {definition.schema_digest}"
            )
        return standardize_single_silo(
            bridged=bridged,
            calibration=calibration,
            definition=definition,
            auxiliary_temp_readings=auxiliary_temp_readings,
            auxiliary_mask=auxiliary_mask,
        )

    def scale_batch(
        self,
        batch_items: Sequence[BatchSiloInput],
        calibration: CalibrationSnapshot,
        definition: FeatureContractDefinition,
    ) -> list[ScaledSiloFeatureVector]:
        """Standardize a batch of potentially padded silo inputs with exact batch invariance."""
        if calibration.schema_digest != definition.schema_digest:
            raise ValueError(
                f"Calibration digest mismatch: {calibration.schema_digest} != {definition.schema_digest}"
            )
        return assemble_batch_invariant_vectors(batch_items, calibration, definition)

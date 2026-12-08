"""Welford online variance estimator, OOD energy detector, and batch-invariant assembler."""

from __future__ import annotations

import math
from typing import Iterable, Sequence

from grain_silo_feats.contract_registry.contracts import FeatureContractDefinition
from grain_silo_feats.schema_bridge_v1v2.contracts import (
    CANONICAL_FEATURE_ORDER,
    BridgedSiloFeatures,
)
from grain_silo_feats.welford_scaler_ops.contracts import (
    BatchSiloInput,
    CalibrationSnapshot,
    ScaledSiloFeatureVector,
    WelfordColumnStats,
)

ZERO_VARIANCE_EPS = 1e-12


class WelfordAccumulator:
    """Single-pass Welford accumulator resilient to catastrophic cancellation on 1e5+eps data."""

    def __init__(self, feature_name: str) -> None:
        self.feature_name = feature_name
        self.count = 0
        self.mean = 0.0
        self.m2 = 0.0

    def update(self, value: float) -> None:
        if not math.isfinite(value):
            return
        self.count += 1
        delta = value - self.mean
        self.mean += delta / self.count
        delta2 = value - self.mean
        self.m2 += delta * delta2

    def update_many(self, values: Iterable[float]) -> None:
        for val in values:
            self.update(val)

    def freeze(self, ddof: int = 0) -> WelfordColumnStats:
        if self.count == 0:
            return WelfordColumnStats(
                feature_name=self.feature_name,
                count=0,
                mean=0.0,
                m2=0.0,
                variance=0.0,
                std=0.0,
                is_constant_column=True,
            )
        denom = self.count - ddof
        if denom <= 0:
            variance = 0.0
        else:
            variance = max(0.0, self.m2 / denom)
        is_const = variance <= ZERO_VARIANCE_EPS
        std = 0.0 if is_const else math.sqrt(variance)
        return WelfordColumnStats(
            feature_name=self.feature_name,
            count=self.count,
            mean=self.mean,
            m2=self.m2,
            variance=0.0 if is_const else variance,
            std=std,
            is_constant_column=is_const,
        )


def fit_welford_calibration(
    series_by_feature: dict[str, Sequence[float]],
    definition: FeatureContractDefinition,
    ddof: int = 0,
) -> CalibrationSnapshot:
    """Compute Welford column stats bound to the active contract digest."""
    columns: dict[str, WelfordColumnStats] = {}
    for feature_name in CANONICAL_FEATURE_ORDER:
        acc = WelfordAccumulator(feature_name)
        values = series_by_feature.get(feature_name) or ()
        acc.update_many(values)
        columns[feature_name] = acc.freeze(ddof=ddof)
    return CalibrationSnapshot(
        schema_digest=definition.schema_digest,
        contract_version=definition.version,
        columns=columns,
    )


def compute_masked_mean(values: Sequence[float], mask: Sequence[bool]) -> float | None:
    """Compute a deterministic masked average ignoring padded elements."""
    if not values:
        return None
    effective_mask = mask if len(mask) == len(values) else tuple(True for _ in values)
    acc = WelfordAccumulator("aux_temp")
    for val, keep in zip(values, effective_mask):
        if keep and math.isfinite(val):
            acc.update(val)
    if acc.count == 0:
        return None
    return acc.mean


def standardize_single_silo(
    bridged: BridgedSiloFeatures,
    calibration: CalibrationSnapshot,
    definition: FeatureContractDefinition,
    auxiliary_temp_readings: Sequence[float] = (),
    auxiliary_mask: Sequence[bool] = (),
) -> ScaledSiloFeatureVector:
    """Standardize a single silo feature record with OOD energy and physical-bound checks."""
    canonical_values = {
        "grain_temp_c": bridged.canonical.grain_temp_c,
        "moisture_pct": bridged.canonical.moisture_pct,
        "pest_per_kg": bridged.canonical.pest_per_kg,
        "stock_tons": bridged.canonical.stock_tons,
    }

    thresholds = definition.ood_thresholds
    z_energy_limit = float(thresholds.get("z_energy_limit", 12.0))
    abs_z_clip = float(thresholds.get("abs_z_clip", 4.5))
    physical_bounds = thresholds.get("physical_bounds") or {}

    raw_z: dict[str, float] = {}
    clipped_z: dict[str, float] = {}
    constant_cols: list[str] = []
    ood_reasons: list[str] = []
    energy_terms: list[float] = []

    for feature_name in CANONICAL_FEATURE_ORDER:
        val = canonical_values[feature_name]
        stats = calibration.columns.get(feature_name)
        if stats is None or stats.is_constant_column or stats.std <= ZERO_VARIANCE_EPS:
            z_val = 0.0
            constant_cols.append(feature_name)
        else:
            z_val = (val - stats.mean) / stats.std

        bounds = physical_bounds.get(feature_name)
        if bounds is not None and len(bounds) == 2:
            low_b, high_b = float(bounds[0]), float(bounds[1])
            if val < low_b or val > high_b:
                ood_reasons.append(f"physical_bound_breach:{feature_name}={val:.4g}")

        raw_z[feature_name] = z_val
        clipped_z[feature_name] = max(-abs_z_clip, min(abs_z_clip, z_val))
        energy_terms.append(z_val * z_val)

    # Fixed summation order across CANONICAL_FEATURE_ORDER guarantees deterministic energy.
    ood_energy = math.fsum(energy_terms)
    if ood_energy > z_energy_limit:
        ood_reasons.append(f"z_energy_exceeded:{ood_energy:.4f}>{z_energy_limit:.4f}")

    aux_mean = compute_masked_mean(auxiliary_temp_readings, auxiliary_mask)

    return ScaledSiloFeatureVector(
        silo_id=bridged.silo_id,
        depot_id=bridged.depot_id,
        contract_version=definition.version,
        schema_digest=definition.schema_digest,
        raw_z_scores=raw_z,
        clipped_z_scores=clipped_z,
        constant_columns=tuple(constant_cols),
        ood_energy=ood_energy,
        ood_energy_limit=z_energy_limit,
        ood_flagged=bool(ood_reasons),
        ood_reasons=tuple(ood_reasons),
        auxiliary_temp_mean=aux_mean,
    )


def assemble_batch_invariant_vectors(
    batch_items: Sequence[BatchSiloInput],
    calibration: CalibrationSnapshot,
    definition: FeatureContractDefinition,
) -> list[ScaledSiloFeatureVector]:
    """Assemble standardized vectors over a mixed-length padded batch with strict batch invariance.

    Padding rows are skipped and each active row is reduced strictly independently in fixed
    feature order so single-item and padded-batch execution produce identical floats.
    """
    results: list[ScaledSiloFeatureVector] = []
    for item in batch_items:
        if item.is_padding or item.bridged is None:
            continue
        vec = standardize_single_silo(
            bridged=item.bridged,
            calibration=calibration,
            definition=definition,
            auxiliary_temp_readings=item.auxiliary_temp_readings,
            auxiliary_mask=item.auxiliary_mask,
        )
        results.append(vec)
    return results

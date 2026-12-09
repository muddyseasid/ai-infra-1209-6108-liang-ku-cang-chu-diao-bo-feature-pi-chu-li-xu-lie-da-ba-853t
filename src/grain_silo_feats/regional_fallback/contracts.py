"""Data contracts for tiered sensor-outage fallback and safe coverage evaluation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from grain_silo_feats.schema_bridge_v1v2.contracts import CanonicalSiloMetrics

#: Trust boundary for sparse-window telemetry: a full-online silo must contribute at least
#: this many valid (parse-accepted, PIT-eligible) readings inside the decision window.
FULL_WINDOW_EVENT_THRESHOLD = 3

#: Canonical stream-state labels emitted per silo per decision window.
STREAM_STATE_ONLINE = "online"
STREAM_STATE_INTERMITTENT = "intermittent"
STREAM_STATE_OFFLINE = "offline"


@dataclass(frozen=True)
class SiloMetadata:
    """Static registry metadata for a candidate grain silo in transfer recommendation."""

    silo_id: str
    depot_id: str
    climate_zone: str
    grain_type: str = "wheat"
    capacity_tons: float = 5000.0
    high_risk_label: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "silo_id": self.silo_id,
            "depot_id": self.depot_id,
            "climate_zone": self.climate_zone,
            "grain_type": self.grain_type,
            "capacity_tons": round(self.capacity_tons, 4),
            "high_risk_label": self.high_risk_label,
        }


@dataclass(frozen=True)
class ClimateZoneBaseline:
    """Historical canonical feature baseline for a grain storage climate zone."""

    climate_zone: str
    grain_temp_c: float
    moisture_pct: float
    pest_per_kg: float
    stock_tons: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "climate_zone": self.climate_zone,
            "grain_temp_c": round(self.grain_temp_c, 6),
            "moisture_pct": round(self.moisture_pct, 6),
            "pest_per_kg": round(self.pest_per_kg, 6),
            "stock_tons": round(self.stock_tons, 6),
        }


@dataclass(frozen=True)
class ResolvedSiloFeatureRow:
    """Final canonical feature values and provenance tier for one candidate silo."""

    silo_id: str
    depot_id: str
    climate_zone: str
    fallback_tier: str
    fallback_applied: bool
    fallback_reason: str
    ood_flagged: bool
    ood_energy: float
    canonical: CanonicalSiloMetrics
    high_risk_label: int
    stream_state: str = STREAM_STATE_OFFLINE
    stream_cutoff: bool = False
    observed_event_count: int = 0
    observation_weight: float = 1.0
    baseline_weight: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "silo_id": self.silo_id,
            "depot_id": self.depot_id,
            "climate_zone": self.climate_zone,
            "fallback_tier": self.fallback_tier,
            "fallback_applied": self.fallback_applied,
            "fallback_reason": self.fallback_reason,
            "ood_flagged": self.ood_flagged,
            "ood_energy": round(self.ood_energy, 6),
            "canonical": self.canonical.as_dict(),
            "high_risk_label": self.high_risk_label,
            "stream_state": self.stream_state,
            "stream_cutoff": self.stream_cutoff,
            "observed_event_count": self.observed_event_count,
            "observation_weight": round(self.observation_weight, 6),
            "baseline_weight": round(self.baseline_weight, 6),
        }


@dataclass(frozen=True)
class FallbackCoverageMetrics:
    """Division-safe coverage and risk-bucket metrics under outage or zero-positive batches."""

    total_silos: int
    live_healthy_count: int
    fallback_count: int
    ood_count: int
    positive_risk_count: int
    live_coverage_rate: float
    fallback_rate: float
    positive_risk_live_coverage: float
    empty_active_sensors: bool
    zero_positive_bucket: bool
    tier_counts: dict[str, int]
    online_count: int = 0
    intermittent_count: int = 0
    offline_count: int = 0
    stream_cutoff_count: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "total_silos": self.total_silos,
            "live_healthy_count": self.live_healthy_count,
            "fallback_count": self.fallback_count,
            "ood_count": self.ood_count,
            "positive_risk_count": self.positive_risk_count,
            "live_coverage_rate": round(self.live_coverage_rate, 6),
            "fallback_rate": round(self.fallback_rate, 6),
            "positive_risk_live_coverage": round(self.positive_risk_live_coverage, 6),
            "empty_active_sensors": self.empty_active_sensors,
            "zero_positive_bucket": self.zero_positive_bucket,
            "tier_counts": dict(self.tier_counts),
            "online_count": self.online_count,
            "intermittent_count": self.intermittent_count,
            "offline_count": self.offline_count,
            "stream_cutoff_count": self.stream_cutoff_count,
        }


@dataclass(frozen=True)
class FallbackResolutionReport:
    """Output of tiered fallback resolution bound to the active contract digest."""

    contract_version: str
    schema_digest: str
    rows: tuple[ResolvedSiloFeatureRow, ...]
    metrics: FallbackCoverageMetrics

    def as_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "schema_digest": self.schema_digest,
            "metrics": self.metrics.as_dict(),
            "rows": [row.as_dict() for row in self.rows],
        }

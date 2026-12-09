"""Public facade for regional_fallback: tiered outage fallback cascade and safe coverage metrics."""

from grain_silo_feats.regional_fallback.contracts import (
    FULL_WINDOW_EVENT_THRESHOLD,
    STREAM_STATE_INTERMITTENT,
    STREAM_STATE_OFFLINE,
    STREAM_STATE_ONLINE,
    ClimateZoneBaseline,
    FallbackCoverageMetrics,
    FallbackResolutionReport,
    ResolvedSiloFeatureRow,
    SiloMetadata,
)
from grain_silo_feats.regional_fallback.service import RegionalFallbackService

__all__ = [
    "FULL_WINDOW_EVENT_THRESHOLD",
    "STREAM_STATE_INTERMITTENT",
    "STREAM_STATE_OFFLINE",
    "STREAM_STATE_ONLINE",
    "ClimateZoneBaseline",
    "FallbackCoverageMetrics",
    "FallbackResolutionReport",
    "RegionalFallbackService",
    "ResolvedSiloFeatureRow",
    "SiloMetadata",
]

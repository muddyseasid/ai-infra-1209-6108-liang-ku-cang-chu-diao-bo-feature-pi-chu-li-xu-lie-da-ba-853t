"""Public facade for regional_fallback: tiered outage fallback cascade and safe coverage metrics."""

from grain_silo_feats.regional_fallback.contracts import (
    ClimateZoneBaseline,
    FallbackCoverageMetrics,
    FallbackResolutionReport,
    ResolvedSiloFeatureRow,
    SiloMetadata,
)
from grain_silo_feats.regional_fallback.service import RegionalFallbackService

__all__ = [
    "ClimateZoneBaseline",
    "FallbackCoverageMetrics",
    "FallbackResolutionReport",
    "RegionalFallbackService",
    "ResolvedSiloFeatureRow",
    "SiloMetadata",
]

"""Public facade for schema_bridge_v1v2: bidirectional v1/v2 feature contract adapter."""

from grain_silo_feats.schema_bridge_v1v2.contracts import (
    BridgedSiloFeatures,
    CanonicalSiloMetrics,
    CompiledBridgePlan,
)
from grain_silo_feats.schema_bridge_v1v2.service import SchemaBridgeService

__all__ = [
    "BridgedSiloFeatures",
    "CanonicalSiloMetrics",
    "CompiledBridgePlan",
    "SchemaBridgeService",
]

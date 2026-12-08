"""Public facade for contract_registry: WAL-backed contract versioning and digest propagation."""

from grain_silo_feats.contract_registry.contracts import (
    ActiveContractSnapshot,
    ContractTransitionResult,
    FeatureContractDefinition,
    InvalidationReceipt,
    InvalidationSubscriber,
)
from grain_silo_feats.contract_registry.service import ContractRegistryService

__all__ = [
    "ActiveContractSnapshot",
    "ContractRegistryService",
    "ContractTransitionResult",
    "FeatureContractDefinition",
    "InvalidationReceipt",
    "InvalidationSubscriber",
]

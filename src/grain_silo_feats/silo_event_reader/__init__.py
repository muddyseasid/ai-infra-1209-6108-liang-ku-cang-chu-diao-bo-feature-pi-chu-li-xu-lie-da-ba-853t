"""Public facade for silo_event_reader: telemetry parsing and half-open window bucketing."""

from grain_silo_feats.silo_event_reader.contracts import (
    HalfOpenWindowSpec,
    RejectedTelemetryRecord,
    SiloTelemetryEvent,
    SiloWindowBucket,
    TelemetryParseResult,
)
from grain_silo_feats.silo_event_reader.service import SiloEventReaderService

__all__ = [
    "HalfOpenWindowSpec",
    "RejectedTelemetryRecord",
    "SiloEventReaderService",
    "SiloTelemetryEvent",
    "SiloWindowBucket",
    "TelemetryParseResult",
]

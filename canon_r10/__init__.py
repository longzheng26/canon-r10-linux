"""Native Linux driver and scanner application for Canon imageFORMULA R10."""

__version__ = "0.2.0"

from .sense import (
    CanonR10Error,
    CoverOpenError,
    DoubleFeedError,
    HardwareError,
    NoPaperError,
    NotReadyError,
    PaperJamError,
    SenseInfo,
    TransportError,
)
from .scanner import CanonR10Scanner, ScanConfig, ScannedPage

__all__ = [
    "__version__",
    "CanonR10Scanner",
    "ScanConfig",
    "ScannedPage",
    "CanonR10Error",
    "CoverOpenError",
    "DoubleFeedError",
    "HardwareError",
    "NoPaperError",
    "NotReadyError",
    "PaperJamError",
    "SenseInfo",
    "TransportError",
]

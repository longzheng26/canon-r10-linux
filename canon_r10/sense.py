"""SCSI Sense decoding and exception hierarchy for Canon imageFORMULA R10.

Decoded from CCanoDR::DecodeSense in R10Lite.ds.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Optional


class CanonR10Error(Exception):
    """Base exception for Canon R10 scanner errors."""

    def __init__(self, message: str, sense: Optional["SenseInfo"] = None):
        super().__init__(message)
        self.sense = sense


class TransportError(CanonR10Error):
    """File-IO transport error (missing mount, timeout, I/O error)."""


class NotReadyError(CanonR10Error):
    """Scanner is not ready / unit attention."""


class NoPaperError(CanonR10Error):
    """No paper in ADF or card slot (ADF empty)."""


class PaperJamError(CanonR10Error):
    """Paper jam detected."""


class CoverOpenError(CanonR10Error):
    """Scanner cover is open."""


class DoubleFeedError(CanonR10Error):
    """Double feed detected."""


class HardwareError(CanonR10Error):
    """Hardware, lamp, or sensor error."""


class CommandSequenceError(CanonR10Error):
    """Invalid SCSI command sequence or parameter."""


@dataclass(frozen=True)
class SenseInfo:
    """Parsed 14-byte SCSI REQUEST SENSE response."""

    raw: bytes
    sense_key: int
    asc: int
    ascq: int
    eom: bool
    ili: bool
    residue: int

    @property
    def code(self) -> int:
        """24-bit combined sense code: (sense_key << 16) | (asc << 8) | ascq."""
        return (self.sense_key << 16) | (self.asc << 8) | self.ascq

    @property
    def is_eom(self) -> bool:
        return self.eom or (self.sense_key == 0 and self.ili)

    @property
    def is_unit_attention(self) -> bool:
        return self.sense_key == 0x06

    @property
    def is_no_paper(self) -> bool:
        return self.code in (0x033A00, 0x053A00)

    def __str__(self) -> str:
        return (
            f"Sense(key=0x{self.sense_key:02x}, asc=0x{self.asc:02x}, "
            f"ascq=0x{self.ascq:02x}, eom={int(self.eom)}, ili={int(self.ili)}, "
            f"residue={self.residue})"
        )


def parse_sense(data: bytes) -> SenseInfo:
    """Parse a 14-byte REQUEST SENSE buffer returned by the R10."""
    if len(data) < 14:
        data = data.ljust(14, b"\x00")
    sense_key = data[2] & 0x0F
    eom = bool((data[2] >> 6) & 0x01)
    ili = bool((data[2] >> 5) & 0x01)
    residue = struct.unpack(">I", data[3:7])[0] if ili else 0
    asc = data[12]
    ascq = data[13]
    return SenseInfo(
        raw=bytes(data[:14]),
        sense_key=sense_key,
        asc=asc,
        ascq=ascq,
        eom=eom,
        ili=ili,
        residue=residue,
    )


def decode_sense_to_exception(sense: SenseInfo, context: str = "") -> Optional[CanonR10Error]:
    """Map SenseInfo to a typed CanonR10Error (or None if OK / benign EOM).

    Exact mapping from CCanoDR::DecodeSense:
      - Key 0x0: OK (or EOM with ILI residue during READ)
      - Key 0x2: Not Ready
      - Key 0x3: 3A/00 No Paper, 80/00 Jam, 80/01 Cover Open, 81/01 Double Feed, 60/00 Lamp/Sensor
      - Key 0x4: Hardware Error
      - Key 0x5: 3A/00 No Paper, 2C/00 Command Sequence, 55/00 Memory/Resource, else Illegal Request
      - Key 0x6: Unit Attention (29/00 Power-On/Reset)
      - Key 0xB: Aborted / Timeout (80/00)
    """
    prefix = f"{context}: " if context else ""
    key = sense.sense_key
    asc_q = (sense.asc << 8) | sense.ascq

    if key == 0x00:
        return None
    if key == 0x02:
        return NotReadyError(f"{prefix}Scanner not ready ({sense})", sense)
    if key == 0x03:
        if asc_q == 0x3A00:
            return NoPaperError(f"{prefix}No paper in feeder", sense)
        if asc_q == 0x8000:
            return PaperJamError(f"{prefix}Paper jam detected", sense)
        if asc_q == 0x8001:
            return CoverOpenError(f"{prefix}Scanner cover is open", sense)
        if asc_q == 0x8101:
            return DoubleFeedError(f"{prefix}Double feed detected", sense)
        if asc_q == 0x6000:
            return HardwareError(f"{prefix}Lamp or CIS sensor error", sense)
        return HardwareError(f"{prefix}Medium error ({sense})", sense)
    if key == 0x04:
        return HardwareError(f"{prefix}Hardware error ({sense})", sense)
    if key == 0x05:
        if asc_q == 0x3A00:
            return NoPaperError(f"{prefix}No paper in feeder", sense)
        if asc_q == 0x2C00:
            return CommandSequenceError(f"{prefix}Command sequence error ({sense})", sense)
        if asc_q == 0x5500:
            return HardwareError(f"{prefix}Scanner memory/resource error ({sense})", sense)
        return CommandSequenceError(f"{prefix}Illegal request ({sense})", sense)
    if key == 0x06:
        return NotReadyError(f"{prefix}Unit attention / reset ({sense})", sense)
    if key == 0x0B:
        return TransportError(f"{prefix}Command aborted / timeout ({sense})", sense)

    return CanonR10Error(f"{prefix}SCSI error ({sense})", sense)

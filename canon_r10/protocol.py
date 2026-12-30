"""Canon imageFORMULA R10 SCSI command builders and device structures.

Every CDB and Data-Out payload matches CCanoDR::Exec* in R10Lite.ds.
"""

from __future__ import annotations

import logging
import struct
import time
from dataclasses import dataclass
from typing import Optional, Tuple

from .sense import (
    CanonR10Error,
    NotReadyError,
    SenseInfo,
    decode_sense_to_exception,
)
from .transport import MAX_READ_CHUNK, R10FileTransport

log = logging.getLogger(__name__)

# Composition values for SET WINDOW (0x24)
COMP_GRAY = 0x02
COMP_COLOR = 0x05

# Side mode values for DEFINE SCAN MODE page 0x32
SIDE_FRONT = 0x00
SIDE_BACK = 0x01
SIDE_DUPLEX = 0x02

# OBJECT POSITION (0x31) action codes
OBJ_EJECT_OR_CALIB_DONE = 0x00
OBJ_LOAD = 0x01
OBJ_UNLOAD = 0x04

# READ (0x28) type lookup table from R10Lite (0x41610 / 0x41620)
READ_TYPE_IMAGE = 0  # dtype=0x00, qual=0x0000
READ_TYPE_EDGE_0 = 1  # dtype=0x80, qual=0x0000
READ_TYPE_EDGE_4 = 2  # dtype=0x80, qual=0x0004
READ_TYPE_EDGE_1 = 3  # dtype=0x80, qual=0x0001
READ_TYPE_EZ_KEY = 4  # dtype=0x84, qual=0x0000
READ_TYPE_DOC_READY = 5  # dtype=0x8b, qual=0x0000
READ_TYPE_EEPROM = 6  # dtype=0x8c, qual=0x0000
READ_TYPE_PAGE_DONE = 8  # dtype=0xa1, qual=0x0000

_READ_TYPE_TABLE = {
    READ_TYPE_IMAGE: (0x00, 0x0000),
    READ_TYPE_EDGE_0: (0x80, 0x0000),
    READ_TYPE_EDGE_4: (0x80, 0x0004),
    READ_TYPE_EDGE_1: (0x80, 0x0001),
    READ_TYPE_EZ_KEY: (0x84, 0x0000),
    READ_TYPE_DOC_READY: (0x8B, 0x0000),
    READ_TYPE_EEPROM: (0x8C, 0x0000),
    READ_TYPE_PAGE_DONE: (0xA1, 0x0000),
}


@dataclass(frozen=True)
class InquiryInfo:
    peripheral_type: int
    vendor: str
    product: str
    revision: str
    firmware_date: str


@dataclass(frozen=True)
class DeviceCapabilities:
    basic_x_res: int
    basic_y_res: int
    max_x_res: int
    max_y_res: int
    min_x_res: int
    min_y_res: int
    max_width_1200: int  # in 1/1200 inch units (R10: 10208 -> 8.5067 in = 216.07 mm)
    max_length_1200: int  # in 1/1200 inch units (R10: 16968 -> 14.14 in = 359.16 mm)

    def line_width_px(self, x_res: int) -> int:
        return (self.max_width_1200 * x_res) // 1200


@dataclass(frozen=True)
class DocumentStatus:
    raw_byte: int
    has_paper: bool
    is_card_slot: bool


@dataclass
class AdjustSideParams:
    """20-byte AFE gain/offset + LED exposure register block for one CIS side."""

    gain_r: int = 0
    gain_g: int = 0
    gain_b: int = 0
    offset_r: int = 0x80
    offset_g: int = 0x80
    offset_b: int = 0x80
    led_r: int = 0
    led_g: int = 0
    led_b: int = 0

    def pack(self) -> bytes:
        return struct.pack(
            ">BBBBBBBBHHH6x",
            self.gain_r & 0xFF,
            self.gain_g & 0xFF,
            self.gain_b & 0xFF,
            0,
            self.offset_r & 0xFF,
            self.offset_g & 0xFF,
            self.offset_b & 0xFF,
            0,
            self.led_r & 0xFFFF,
            self.led_g & 0xFFFF,
            self.led_b & 0xFFFF,
        )

    def copy(self) -> "AdjustSideParams":
        return AdjustSideParams(
            gain_r=self.gain_r,
            gain_g=self.gain_g,
            gain_b=self.gain_b,
            offset_r=self.offset_r,
            offset_g=self.offset_g,
            offset_b=self.offset_b,
            led_r=self.led_r,
            led_g=self.led_g,
            led_b=self.led_b,
        )


@dataclass
class WindowParams:
    """Parameters for SCSI SET WINDOW (0x24)."""

    window_id: int  # 0 = front, 1 = back
    x_res: int  # hardware optical X DPI (300 or 600)
    y_res: int  # hardware Y DPI (150, 200, 240, 300, 400, 600)
    x_ul_1200: int = 0
    y_ul_1200: int = 0  # signed (0 or -472 for overscan/auto-size)
    width_1200: int = 10208
    length_1200: int = 16968
    composition: int = COMP_COLOR
    bits_per_sample: int = 8

    def pack(self) -> bytes:
        buf = bytearray(52)
        struct.pack_into(">IHH", buf, 0, 0, 0, 0x002C)
        buf[8] = self.window_id & 0xFF
        buf[9] = 0
        struct.pack_into(">HH", buf, 10, self.x_res, self.y_res)
        struct.pack_into(">Ii", buf, 14, self.x_ul_1200, self.y_ul_1200)
        struct.pack_into(">II", buf, 22, self.width_1200, self.length_1200)
        buf[33] = self.composition & 0xFF
        buf[34] = self.bits_per_sample & 0xFF
        buf[37] = 0x10
        return bytes(buf)


def hardware_x_res_for_dpi(dpi: int) -> int:
    """Canon R10 CIS operates optically at 300 DPI (for <=300 DPI) or 600 DPI (for 400/600 DPI)."""
    return 300 if dpi <= 300 else 600


def hardware_y_res_for_dpi(dpi: int) -> int:
    """Map requested DPI to the native R10 motor Y step resolution."""
    if dpi <= 150:
        return 150
    if dpi <= 200:
        return 200
    if dpi <= 240:
        return 240
    if dpi <= 300:
        return 300
    if dpi <= 400:
        return 400
    return 600


class R10Protocol:
    """Low-level SCSI command wrapper for Canon imageFORMULA R10."""

    def __init__(self, transport: R10FileTransport):
        self.transport = transport

    def _check_status(self, status: int, sense: Optional[SenseInfo], cmd_name: str) -> None:
        if status == 0:
            return
        if sense is not None:
            exc = decode_sense_to_exception(sense, cmd_name)
            if exc is not None:
                raise exc
        raise CanonR10Error(f"{cmd_name} failed with status=0x{status:08x}", sense)

    def test_unit_ready(self, retries: int = 3) -> None:
        """SCSI TEST UNIT READY (0x00), automatically absorbing Unit Attention 06/29/00."""
        cdb = bytes([0x00, 0x00, 0x00, 0x00, 0x00, 0x00])
        for attempt in range(retries):
            status, _, sense = self.transport.execute(cdb)
            if status == 0:
                return
            if sense is not None and sense.is_unit_attention and attempt + 1 < retries:
                log.debug("Absorbing Unit Attention on TUR attempt %d: %s", attempt + 1, sense)
                time.sleep(0.05)
                continue
            self._check_status(status, sense, "TEST UNIT READY")

    def inquiry(self) -> InquiryInfo:
        """SCSI INQUIRY (0x12) standard 64-byte response."""
        cdb = bytes([0x12, 0x00, 0x00, 0x00, 0x40, 0x00])
        status, data, sense = self.transport.execute(cdb, data_in_len=64)
        self._check_status(status, sense, "INQUIRY")
        vendor = data[8:16].decode("ascii", errors="replace").strip()
        product = data[16:32].decode("ascii", errors="replace").strip()
        revision = data[32:36].decode("ascii", errors="replace").strip()
        fw_date = data[40:48].decode("ascii", errors="replace").strip("\x00 ")
        return InquiryInfo(
            peripheral_type=data[0] & 0x1F,
            vendor=vendor,
            product=product,
            revision=revision,
            firmware_date=fw_date,
        )

    def inquiry_ex(self) -> DeviceCapabilities:
        """SCSI INQUIRY VPD 0xF0 (48 bytes) for scanner resolution & geometry limits."""
        cdb = bytes([0x12, 0x01, 0xF0, 0x00, 0x30, 0x00])
        status, data, sense = self.transport.execute(cdb, data_in_len=48)
        self._check_status(status, sense, "INQUIRY VPD 0xF0")
        basic_x = struct.unpack(">H", data[5:7])[0] or 600
        basic_y = struct.unpack(">H", data[7:9])[0] or 600
        max_x = struct.unpack(">H", data[10:12])[0] or 600
        max_y = struct.unpack(">H", data[12:14])[0] or 600
        min_x = struct.unpack(">H", data[14:16])[0] or 100
        min_y = struct.unpack(">H", data[16:18])[0] or 100
        raw_w = struct.unpack(">I", data[20:24])[0]
        raw_h = struct.unpack(">I", data[24:28])[0]
        max_w_1200 = (raw_w * 1200) // basic_x if raw_w else 10208
        max_h_1200 = (raw_h * 1200) // basic_y if raw_h else 16968
        return DeviceCapabilities(
            basic_x_res=basic_x,
            basic_y_res=basic_y,
            max_x_res=max_x,
            max_y_res=max_y,
            min_x_res=min_x,
            min_y_res=min_y,
            max_width_1200=max_w_1200,
            max_length_1200=max_h_1200,
        )

    def read_command(
        self, read_type: int, length: int, timeout: Optional[float] = None
    ) -> Tuple[bytes, Optional[SenseInfo]]:
        """SCSI READ (0x28) 10-byte CDB using Canon's type table.

        Returns (data_bytes, sense_info_or_none). For READ_TYPE_IMAGE, handles
        EOM/ILI (sense key 0x0) cleanly by trimming `sense.residue` bytes.
        """
        if read_type not in _READ_TYPE_TABLE:
            raise ValueError(f"Unknown READ type: {read_type}")
        dtype, qual = _READ_TYPE_TABLE[read_type]
        cdb = bytes(
            [
                0x28,
                0x00,
                dtype,
                0x00,
                (qual >> 8) & 0xFF,
                qual & 0xFF,
                (length >> 16) & 0xFF,
                (length >> 8) & 0xFF,
                length & 0xFF,
                0x00,
            ]
        )
        status, data, sense = self.transport.execute(cdb, data_in_len=length, timeout=timeout)
        if status == 0:
            return data, None

        if sense is not None and sense.sense_key == 0x00:
            # EOM / ILI short read on end of scanned sheet
            valid_len = max(0, length - sense.residue) if sense.ili else len(data)
            return data[:valid_len], sense

        self._check_status(status, sense, f"READ(type={read_type})")
        return data, sense

    def document_ready_status(self) -> DocumentStatus:
        """Query feeder paper / card-slot presence via READ type 5 (dtype 0x8b)."""
        data, _ = self.read_command(READ_TYPE_DOC_READY, 1)
        val = data[0] if data else 0
        # From R10Lite: (val & 0x09) == 0x08 -> card slot; bit 0 -> ADF document sensor
        is_card = (val & 0x09) == 0x08
        has_paper = bool(val & 0x01) or is_card
        return DocumentStatus(raw_byte=val, has_paper=has_paper, is_card_slot=is_card)

    def read_eeprom(self) -> bytes:
        """Read 128-byte device EEPROM via READ type 6 (dtype 0x8c)."""
        data, _ = self.read_command(READ_TYPE_EEPROM, 128)
        return data

    def read_cis_offset_um(self) -> int:
        """Return signed physical front/back CIS offset in micrometers from EEPROM[0:4]."""
        eeprom = self.read_eeprom()
        if len(eeprom) < 4:
            return 0
        offset_um = struct.unpack(">i", eeprom[0:4])[0]
        # Sanity bound (+/- 50 mm = 50,000 um); typical R10 offset is ~15-35 mm
        if abs(offset_um) > 100_000:
            log.warning("Unexpected EEPROM CIS offset %d um; clamping to 0", offset_um)
            return 0
        return offset_um

    def poll_page_complete(self, timeout: float = 15.0) -> bool:
        """Poll READ type 8 (dtype 0xa1, 1 byte) after image EOM until non-zero."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            data, _ = self.read_command(READ_TYPE_PAGE_DONE, 1)
            if data and data[0] != 0:
                return True
            time.sleep(0.02)
        return False

    def set_adjust_data(self, front: AdjustSideParams, back: AdjustSideParams) -> None:
        """SCSI SET ADJUST DATA (0xe1) — upload front & back AFE gain/offset + LED values."""
        cdb = bytes([0xE1, 0x00, 0x00, 0x00, 0x00, 0x03, 0x00, 0x00, 0x28, 0x00])
        payload = front.pack() + back.pack()
        status, _, sense = self.transport.execute(cdb, data_out=payload)
        self._check_status(status, sense, "SET ADJUST DATA (0xe1)")

    def set_window(self, params: WindowParams) -> None:
        """SCSI SET WINDOW (0x24) — configure one side window (52 bytes)."""
        cdb = bytes([0x24, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x34, 0x00])
        payload = params.pack()
        status, _, sense = self.transport.execute(cdb, data_out=payload)
        self._check_status(status, sense, f"SET WINDOW(id={params.window_id})")

    def define_scan_mode_page30(
        self, flag_a: bool = False, flag_b: bool = False, flag_c: bool = False
    ) -> None:
        """SCSI DEFINE SCAN MODE (0xd6) page 0x30 (general feed/ADF options)."""
        cdb = bytes([0xD6, 0x10, 0x00, 0x00, 0x14, 0x00])
        payload = bytearray(20)
        payload[4] = 0x30
        payload[5] = 0x0E
        if flag_a:
            payload[7] = 0x01
            if flag_b:
                payload[7] = 0x05
        elif flag_b:
            payload[7] = 0x04
        if flag_c:
            payload[9] = 0x10
        status, _, sense = self.transport.execute(cdb, data_out=bytes(payload))
        self._check_status(status, sense, "DEFINE SCAN MODE (page 0x30)")

    def define_scan_mode_page32(
        self,
        side_mode: int,
        continuous: bool = False,
        overscan: bool = False,
        card_slot: bool = False,
        extra_u16: int = 0,
    ) -> None:
        """SCSI DEFINE SCAN MODE (0xd6) page 0x32 (side mode, batch, overscan, card slot)."""
        cdb = bytes([0xD6, 0x10, 0x00, 0x00, 0x14, 0x00])
        payload = bytearray(20)
        payload[4] = 0x32
        payload[5] = 0x0E
        payload[6] = side_mode & 0xFF
        payload[7] = 0x01
        flags = 0
        if continuous:
            flags |= 0x40
        if overscan:
            flags |= 0x20
        if card_slot:
            flags |= 0x08
        payload[10] = flags
        struct.pack_into(">H", payload, 12, extra_u16 & 0xFFFF)
        status, _, sense = self.transport.execute(cdb, data_out=bytes(payload))
        self._check_status(status, sense, "DEFINE SCAN MODE (page 0x32)")

    def define_scan_mode_page36(self, dropout_bytes: bytes = b"\x00\x00\x00\x00") -> None:
        """SCSI DEFINE SCAN MODE (0xd6) page 0x36 (color dropout / emphasis)."""
        cdb = bytes([0xD6, 0x10, 0x00, 0x00, 0x14, 0x00])
        payload = bytearray(20)
        payload[4] = 0x36
        payload[5] = 0x0E
        db = dropout_bytes.ljust(4, b"\x00")[:4]
        payload[11:15] = db
        status, _, sense = self.transport.execute(cdb, data_out=bytes(payload))
        self._check_status(status, sense, "DEFINE SCAN MODE (page 0x36)")

    def object_position(self, op: int) -> None:
        """SCSI OBJECT POSITION (0x31): 0x00=eject/calib-done, 0x01=load, 0x04=unload."""
        cdb = bytes([0x31, op & 0xFF, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00])
        status, _, sense = self.transport.execute(cdb)
        self._check_status(status, sense, f"OBJECT POSITION(0x{op:02x})")

    def scan(self, window_ids: bytes) -> None:
        """SCSI SCAN (0x1b) with window list (e.g. b'\\x00', b'\\x00\\x01', b'\\xfe\\xfe', b'\\xff\\xff')."""
        cdb = bytes([0x1B, 0x00, 0x00, 0x00, len(window_ids) & 0xFF, 0x00])
        status, _, sense = self.transport.execute(cdb, data_out=window_ids)
        self._check_status(status, sense, f"SCAN({window_ids.hex()})")

    def stop_batch(self) -> None:
        """SCSI STOP BATCH (0xd8)."""
        cdb = bytes([0xD8, 0x00, 0x00, 0x00, 0x00, 0x00])
        status, _, sense = self.transport.execute(cdb)
        self._check_status(status, sense, "STOP BATCH (0xd8)")

    def error_clear(self) -> None:
        """SCSI ERROR CLEAR (0xc7)."""
        cdb = bytes([0xC7, 0x00, 0x00, 0x00, 0x00, 0x00])
        status, _, sense = self.transport.execute(cdb)
        self._check_status(status, sense, "ERROR CLEAR (0xc7)")

    def get_memory(self, address: int, length: int) -> bytes:
        """SCSI GET MEMORY (0x3b) — read scanner flash/RAM in chunks up to 64 KiB."""
        out = bytearray()
        offset = 0
        while offset < length:
            chunk = min(0x10000, length - offset)
            addr = address + offset
            cdb = struct.pack(
                ">BBIBBBB",
                0x3B,
                0x00,
                addr,
                (chunk >> 16) & 0xFF,
                (chunk >> 8) & 0xFF,
                chunk & 0xFF,
                0x00,
            )
            status, data, sense = self.transport.execute(cdb, data_in_len=chunk)
            self._check_status(status, sense, f"GET MEMORY(0x{addr:08x}, {chunk})")
            out.extend(data[:chunk])
            offset += chunk
        return bytes(out)

    def read_image_stream(self, chunk_size: int = MAX_READ_CHUNK) -> bytes:
        """Read all image chunks for a single sheet until EOM/ILI or zero bytes."""
        chunks: list[bytes] = []
        while True:
            data, sense = self.read_command(READ_TYPE_IMAGE, chunk_size, timeout=45.0)
            if data:
                chunks.append(data)
            if sense is not None and sense.is_eom:
                break
            if not data:
                break
        return b"".join(chunks)

"""Comprehensive unit and mock-hardware integration tests for canon-r10-linux."""

from __future__ import annotations

import os
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import List, Optional, Tuple

import numpy as np
from PIL import Image

from canon_r10.calibration import (
    CALIB_LINES,
    SHADING_TARGET_B,
    SHADING_TARGET_G,
    SHADING_TARGET_GRAY,
    SHADING_TARGET_R,
    _adjust_anapro_gain,
    _adjust_anapro_offset,
    _decide_led_registers,
    build_shading_table,
    unpack_12bit_calib_capture,
    unpack_12bit_line,
)
from canon_r10.escl import EsclScannerService
from canon_r10.processing import (
    auto_crop,
    auto_deskew,
    binarize_bw,
    is_blank_page,
    resample_to_target_dpi,
    save_pages,
)
from canon_r10.protocol import (
    AdjustSideParams,
    COMP_COLOR,
    COMP_GRAY,
    WindowParams,
)
from canon_r10.scanner import (
    CanonR10Scanner,
    ScanConfig,
    deinterleave_8bit_sheet,
    trim_duplex_offset,
)
from canon_r10.sense import (
    CoverOpenError,
    NoPaperError,
    PaperJamError,
    SenseInfo,
    decode_sense_to_exception,
    parse_sense,
)
from canon_r10.transport import R10FileTransport, TRANSFER_HEADER_BACKUP_SIZE


def pack_12bit_line(pixels: np.ndarray) -> bytes:
    """Inverse of unpack_12bit_line for generating synthetic 12-bit hardware frames."""
    px = np.asarray(pixels, dtype=np.uint16)
    if len(px) % 2 == 1:
        px = np.append(px, 0)
    out = bytearray()
    for i in range(0, len(px), 2):
        p0 = int(px[i]) & 0xFFF
        p1 = int(px[i + 1]) & 0xFFF
        b0 = p0 & 0xFF
        b1 = ((p0 >> 8) & 0x0F) | ((p1 & 0x0F) << 4)
        b2 = (p1 >> 4) & 0xFF
        out.extend((b0, b1, b2))
    if len(out) % 2 == 1:
        out.append(0)
    return bytes(out)


class MockR10Transport:
    """Simulates a Canon imageFORMULA R10 firmware responding to SCSI commands."""

    def __init__(self, sheets_in_adf: int = 1, offset_um: int = 2540, width_1200: int = 240):
        # Small width_1200=240 -> 60 px @ 300 dpi (fast tests, exact same protocol math!)
        self.mount_path = Path("/mock/ONTOUCHLITE")
        self.is_open = False
        self.sheets_remaining = sheets_in_adf
        self.offset_um = offset_um
        self.width_1200 = width_1200
        self.length_1200 = 16968

        self.tur_unit_attention_left = 1  # Simulate real R10 06/29/00 on first TUR!
        self.commands_log: List[Tuple[int, bytes, Optional[bytes]]] = []

        self.win_x_res = 300
        self.win_y_res = 300
        self.win_comp = COMP_COLOR
        self.win_bps = 8
        self.side_mode = 0
        self.led_front = (0, 0, 0)
        self.gain_front = (0, 0, 0)
        self.off_front = (0x80, 0x80, 0x80)
        self._pending_image = b""
        self._pending_pos = 0
        self._last_scan_was_calib = False
        self._page_done_polls = 0

    def open(self) -> None:
        self.is_open = True

    def close(self) -> None:
        self.is_open = False

    def execute(
        self,
        cdb: bytes,
        data_out: Optional[bytes] = None,
        data_in_len: int = 0,
        timeout: Optional[float] = None,
    ) -> Tuple[int, bytes, Optional[SenseInfo]]:
        op = cdb[0]
        self.commands_log.append((op, cdb, data_out))

        # TEST UNIT READY (0x00)
        if op == 0x00:
            if self.tur_unit_attention_left > 0:
                self.tur_unit_attention_left -= 1
                sense_raw = bytes.fromhex("f000060000000006000000002900")
                return 0x02000000, b"", parse_sense(sense_raw)
            return 0, b"", None

        # INQUIRY (0x12)
        if op == 0x12:
            if cdb[1] == 0x00:
                resp = bytearray(64)
                resp[0] = 0x06
                resp[8:16] = b"CANON   "
                resp[16:32] = b"R10             "
                resp[32:36] = b"2.02"
                resp[40:48] = b"20210517"
                return 0, bytes(resp[:data_in_len]), None
            if cdb[1] == 0x01 and cdb[2] == 0xF0:
                resp = bytearray(48)
                resp[0] = 0x06
                resp[1] = 0xF0
                struct.pack_into(">HH", resp, 5, 600, 600)
                struct.pack_into(">HHHH", resp, 10, 600, 600, 100, 100)
                # Raw width/length in basic_res (600 dpi)
                struct.pack_into(">II", resp, 20, self.width_1200 // 2, self.length_1200 // 2)
                return 0, bytes(resp[:data_in_len]), None

        # SET ADJUST DATA (0xe1)
        if op == 0xE1:
            assert data_out is not None and len(data_out) == 40
            self.gain_front = (data_out[0], data_out[1], data_out[2])
            self.off_front = (data_out[4], data_out[5], data_out[6])
            self.led_front = struct.unpack(">HHH", data_out[8:14])
            return 0, b"", None

        # SET WINDOW (0x24)
        if op == 0x24:
            assert data_out is not None and len(data_out) == 52
            self.win_x_res, self.win_y_res = struct.unpack(">HH", data_out[10:14])
            self.win_comp = data_out[33]
            self.win_bps = data_out[34]
            return 0, b"", None

        # DEFINE SCAN MODE (0xd6)
        if op == 0xD6:
            assert data_out is not None and len(data_out) == 20
            if data_out[4] == 0x32:
                self.side_mode = data_out[6]
            return 0, b"", None

        # OBJECT POSITION (0x31) / STOP BATCH (0xd8) / ERROR CLEAR (0xc7)
        if op in (0x31, 0xD8, 0xC7):
            return 0, b"", None

        # SCAN (0x1b)
        if op == 0x1B:
            assert data_out is not None
            n_sides = len(data_out)
            w = (self.width_1200 * self.win_x_res) // 1200
            n_planes = 3 if self.win_comp == COMP_COLOR else 1

            if data_out[0] in (0xFE, 0xFF):
                self._last_scan_was_calib = True
                led_on = data_out[0] == 0xFE
                buf = bytearray()
                for _ in range(CALIB_LINES):
                    for p in range(n_planes):
                        if not led_on:
                            val = 120
                        else:
                            led_v = self.led_front[p if p < 3 else 0]
                            gain_scale = 79.0 / max(10.0, 79.0 - self.gain_front[p if p < 3 else 0])
                            val = min(4095, int(120 + led_v * 1.1 * gain_scale))
                        line_px = np.full(w * n_sides, val, dtype=np.uint16)
                        buf.extend(pack_12bit_line(line_px))
                self._pending_image = bytes(buf)
                self._pending_pos = 0
                return 0, b"", None

            # Normal sheet scan
            self._last_scan_was_calib = False
            if self.sheets_remaining <= 0:
                sense_raw = bytes.fromhex("f000030000000006000000003a00")
                return 0x02000000, b"", parse_sense(sense_raw)

            self.sheets_remaining -= 1
            self._page_done_polls = 0
            h_lines = 80
            buf = bytearray()
            for y in range(h_lines):
                for p in range(n_planes):
                    if n_sides == 1:
                        # Create recognizable gradient (white page with dark stripe in middle)
                        row = np.full(w, 220, dtype=np.uint8)
                        if 20 <= y < 60:
                            row[10:20] = 30
                        # Hardware transmits front horizontally reversed
                        buf.extend(row[::-1].tobytes())
                    else:
                        f_row = np.full(w, 220, dtype=np.uint8)
                        b_row = np.full(w, 210, dtype=np.uint8)
                        if 20 <= y < 60:
                            f_row[10:20] = 30
                            b_row[30:40] = 40
                        interleaved = np.empty(w * 2, dtype=np.uint8)
                        interleaved[0::2] = f_row[::-1]
                        interleaved[1::2] = b_row
                        buf.extend(interleaved.tobytes())
            self._pending_image = bytes(buf)
            self._pending_pos = 0
            return 0, b"", None

        # READ (0x28)
        if op == 0x28:
            dtype = cdb[2]
            if dtype == 0x8B:  # DocumentReadyStatus
                return 0, bytes([0x01 if self.sheets_remaining > 0 else 0x00]), None
            if dtype == 0x8C:  # EEPROM
                resp = bytearray(128)
                struct.pack_into(">i", resp, 0, self.offset_um)
                return 0, bytes(resp[:data_in_len]), None
            if dtype == 0xA1:  # Page complete poll
                self._page_done_polls += 1
                return 0, bytes([1 if self._page_done_polls >= 2 else 0]), None
            if dtype == 0x00:  # Image data
                rem = len(self._pending_image) - self._pending_pos
                if rem >= data_in_len:
                    chunk = self._pending_image[self._pending_pos : self._pending_pos + data_in_len]
                    self._pending_pos += data_in_len
                    return 0, chunk, None
                # Short read -> return EOM + ILI with exact residue
                chunk = self._pending_image[self._pending_pos :]
                self._pending_pos = len(self._pending_image)
                residue = data_in_len - len(chunk)
                sense_buf = bytearray(14)
                sense_buf[0] = 0xF0
                sense_buf[2] = 0x60  # EOM | ILI, key=0
                struct.pack_into(">I", sense_buf, 3, residue)
                return 0x02000000, chunk.ljust(data_in_len, b"\x00"), parse_sense(bytes(sense_buf))

        raise AssertionError(f"Unhandled mock opcode 0x{op:02x}: {cdb.hex()}")


class TestCanonR10Driver(unittest.TestCase):
    def test_sense_decoding(self) -> None:
        s_nopaper = parse_sense(bytes.fromhex("f000030000000006000000003a00"))
        self.assertIsInstance(decode_sense_to_exception(s_nopaper), NoPaperError)

        s_jam = parse_sense(bytes.fromhex("f000030000000006000000008000"))
        self.assertIsInstance(decode_sense_to_exception(s_jam), PaperJamError)

        s_cover = parse_sense(bytes.fromhex("f000030000000006000000008001"))
        self.assertIsInstance(decode_sense_to_exception(s_cover), CoverOpenError)

        s_eom = parse_sense(bytes.fromhex("f000600000010006000000000000"))
        self.assertTrue(s_eom.is_eom)
        self.assertEqual(s_eom.residue, 256)
        self.assertIsNone(decode_sense_to_exception(s_eom))

    def test_file_transport_header_backup_and_framing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mnt = Path(tmp)
            orig_hdr = (b"\x00" * 0x1C + b"CANON   R10             2.02").ljust(
                TRANSFER_HEADER_BACKUP_SIZE, b"\xA5"
            )
            (mnt / "transfer.dat").write_bytes(orig_hdr + b"\x00" * 4096)
            (mnt / "INDATA.dat").write_bytes(b"\x00" * 4096)

            tr = R10FileTransport(mount_path=mnt, timeout=3.0, poll_interval=0.005, init_indata=False)

            # Background responder simulating R10 firmware writing response at offset 0x18
            stop = threading.Event()
            observed = {}

            def firmware_sim():
                tpath = mnt / "transfer.dat"
                ipath = mnt / "INDATA.dat"
                while not stop.is_set():
                    data = tpath.read_bytes()
                    if data[0x18:0x1C] == b"\xff\xff\xff\xff":
                        observed["cmd_pkt"] = data[0x00:0x18]
                        observed["data_pkt"] = data[0x1C:0x3C]
                        with open(ipath, "r+b") as f:
                            f.write(b"HELLO_R10")
                        with open(tpath, "r+b") as f:
                            f.seek(0x18)
                            f.write(b"\x00\x00\x00\x00")
                        break
                    time.sleep(0.005)

            th = threading.Thread(target=firmware_sim, daemon=True)
            th.start()
            try:
                with tr:
                    st, din = tr.execute_raw(
                        bytes([0xD6, 0x10, 0x00, 0x00, 0x14, 0x00]),
                        data_out=b"\x01" * 20,
                        data_in_len=9,
                    )
                    self.assertEqual(st, 0)
                    self.assertEqual(din, b"HELLO_R10")
            finally:
                stop.set()
                th.join(timeout=2.0)

            # Verify exact packet framing
            self.assertEqual(observed["cmd_pkt"][:12], struct.pack(">IHHI", 0x14, 1, 0x9000, 0))
            self.assertEqual(observed["data_pkt"][:12], struct.pack(">IHHI", 28, 2, 0xB000, 0))

            # Verify 512-byte header was restored byte-for-byte on close!
            restored = (mnt / "transfer.dat").read_bytes()[:TRANSFER_HEADER_BACKUP_SIZE]
            self.assertEqual(restored, orig_hdr)

    def test_12bit_unpack_and_shading(self) -> None:
        pixels = np.array([0, 1, 15, 256, 2048, 4095, 1234, 3456], dtype=np.uint16)
        packed = pack_12bit_line(pixels)
        unpacked = unpack_12bit_line(packed, len(pixels))
        np.testing.assert_array_equal(unpacked, pixels)

        # Shading math check (color)
        white = np.array([[2800] * 16, [2900] * 16, [2700] * 16], dtype=np.uint16)
        dark = np.array([[160] * 16, [160] * 16, [160] * 16], dtype=np.uint16)
        sh = build_shading_table(white, dark)
        self.assertEqual(int(sh.dark_8[0, 0]), 10)
        # Apply shading to a uniform white raw 8-bit frame -> should map near 255!
        raw_8 = np.zeros((4, 16, 3), dtype=np.uint8)
        raw_8[:, :, 0] = 2800 >> 4
        raw_8[:, :, 1] = 2900 >> 4
        raw_8[:, :, 2] = 2700 >> 4
        corr = sh.apply(raw_8)
        self.assertTrue(np.all(corr >= 250))

    def test_led_register_interpolation_and_limit_scaling(self) -> None:
        # Normal linear interpolation
        r, g, b = _decide_led_registers(
            x_res=300,
            sensor_dark_max=[100, 100, 100],
            sensor_sat_max=[4000, 4000, 4000],
            reg_low=200,
            level_low=[300, 300, 300],
            reg_high=1500,
            level_high=[2600, 2600, 2600],
        )
        self.assertTrue(200 < r < 1500)
        self.assertEqual((r, g, b), (r, r, r))

        # Proportional scaling when Red exceeds 2500 limit at 300 DPI
        r2, g2, b2 = _decide_led_registers(
            x_res=300,
            sensor_dark_max=[100, 100, 100],
            sensor_sat_max=[4000, 4000, 4000],
            reg_low=200,
            level_low=[150, 150, 150],
            reg_high=1500,
            level_high=[500, 1000, 1000],
        )
        self.assertLessEqual(r2, 2500)
        self.assertLess(g2, r2)

    def test_8bit_deinterleave_and_duplex_offset(self) -> None:
        w, h = 10, 20
        # Build duplex color raw stream where front has pixel x=1 bright and back has x=8 bright
        raw = bytearray()
        for y in range(h):
            for c in range(3):
                f_row = np.zeros(w, dtype=np.uint8)
                b_row = np.zeros(w, dtype=np.uint8)
                f_row[1] = 100 + c * 50 + y
                b_row[8] = 50 + c * 40 + y
                inter = np.empty(w * 2, dtype=np.uint8)
                inter[0::2] = f_row[::-1]
                inter[1::2] = b_row
                raw.extend(inter.tobytes())

        front, back = deinterleave_8bit_sheet(bytes(raw), w, COMP_COLOR, duplex=True)
        self.assertEqual(front.shape, (h, w, 3))
        self.assertEqual(back.shape, (h, w, 3))
        self.assertEqual(int(front[5, 1, 0]), 105)
        self.assertEqual(int(front[5, 1, 2]), 205)
        self.assertEqual(int(back[5, 8, 1]), 95)

        # Positive CIS offset: 2540 um @ 300 dpi = 30 lines? Use 254 um = 3 lines
        f_trim, b_trim = trim_duplex_offset(front, back, offset_um=254, y_res=300)
        self.assertEqual(f_trim.shape[0], h - 3)
        self.assertEqual(b_trim.shape[0], h - 3)
        self.assertEqual(int(f_trim[0, 1, 0]), 100)
        self.assertEqual(int(b_trim[0, 8, 0]), 53)

    def test_end_to_end_mock_simplex_and_duplex_scan(self) -> None:
        mock_tr = MockR10Transport(sheets_in_adf=2, offset_um=254, width_1200=240)
        sc = CanonR10Scanner()
        sc.transport = mock_tr
        sc.proto.transport = mock_tr

        with sc:
            self.assertEqual(sc.inquiry_info.product, "R10")
            self.assertEqual(sc.cis_offset_um, 254)
            self.assertTrue(sc.status().has_paper)

            # Duplex 2-sheet batch -> 4 pages
            cfg = ScanConfig(dpi=300, mode="color", duplex=True, auto_crop=False)
            pages = sc.scan_batch(cfg)
            self.assertEqual(len(pages), 4)
            self.assertEqual([p.side for p in pages], ["front", "back", "front", "back"])
            self.assertEqual(pages[0].width_px, 60)
            # 80 raw lines minus 3 CIS offset lines = 77
            self.assertEqual(pages[0].height_px, 77)

            # Verify PDF & PNG export
            with tempfile.TemporaryDirectory() as tmp:
                pdf_paths = save_pages([p.image for p in pages], Path(tmp) / "out.pdf", dpi=300)
                self.assertEqual(len(pdf_paths), 1)
                self.assertGreater(pdf_paths[0].stat().st_size, 500)

                png_paths = save_pages([p.image for p in pages], Path(tmp) / "out.png", dpi=300)
                self.assertEqual(len(png_paths), 4)

    def test_postprocessing_utilities(self) -> None:
        # Auto-crop dark platen border around a white page
        canvas = np.full((200, 160, 3), 15, dtype=np.uint8)
        canvas[20:180, 15:145] = 240
        cropped = auto_crop(canvas)
        self.assertLess(cropped.shape[0], 175)
        self.assertLess(cropped.shape[1], 145)

        # Blank page detection
        blank = np.full((200, 160, 3), 248, dtype=np.uint8)
        self.assertTrue(is_blank_page(blank))
        non_blank = blank.copy()
        non_blank[60:120, 40:100] = 20
        self.assertFalse(is_blank_page(non_blank))

        # Adaptive B&W binarization
        bw = binarize_bw(non_blank, method="adaptive")
        self.assertEqual(set(np.unique(bw).tolist()), {0, 255})

        # Resampling 300x150 -> 150x150
        rect = np.zeros((100, 200, 3), dtype=np.uint8)
        sq = resample_to_target_dpi(rect, hw_x_dpi=300, hw_y_dpi=150, target_dpi=150)
        self.assertEqual(sq.shape[:2], (100, 100))

    def test_escl_xml(self) -> None:
        svc = EsclScannerService()
        caps = svc.capabilities_xml()
        self.assertIn(b"Canon imageFORMULA R10", caps)
        self.assertIn(b"AdfDuplexInputCaps", caps)

        settings = b"""<?xml version="1.0" encoding="UTF-8"?>
        <scan:ScanSettings xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"
                           xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">
          <scan:ColorMode>Grayscale8</scan:ColorMode>
          <scan:XResolution>200</scan:XResolution>
          <scan:Duplex>true</scan:Duplex>
          <pwg:DocumentFormat>image/png</pwg:DocumentFormat>
        </scan:ScanSettings>"""
        cfg, mime = svc.parse_scan_settings(settings)
        self.assertEqual(cfg.dpi, 200)
        self.assertEqual(cfg.mode, "gray")
        self.assertTrue(cfg.duplex)
        self.assertEqual(mime, "image/png")

    def test_continuous_scan_feeds_and_times_out(self) -> None:
        mock_tr = MockR10Transport(sheets_in_adf=1, offset_um=0, width_1200=240)
        sc = CanonR10Scanner()
        sc.transport = mock_tr
        sc.proto.transport = mock_tr

        statuses: List[str] = []
        fed_second = [False]

        def on_status(state: str, remaining: float, count: int) -> None:
            statuses.append(state)
            # Simulate user inserting a 2nd sheet while scanner is anticipating
            if state == "waiting" and count == 1 and not fed_second[0]:
                fed_second[0] = True
                mock_tr.sheets_remaining = 1

        with sc:
            cfg = ScanConfig(dpi=300, mode="color", duplex=False, auto_crop=False)
            pages = sc.scan_continuous(
                cfg,
                idle_timeout_s=0.35,
                poll_interval_s=0.05,
                settle_delay_s=0.02,
                on_status=on_status,
            )
            self.assertEqual(len(pages), 2)
            self.assertEqual([p.sheet_index for p in pages], [1, 2])
            self.assertIn("calibrating", statuses)
            self.assertIn("waiting", statuses)
            self.assertIn("timeout", statuses)


if __name__ == "__main__":
    unittest.main()

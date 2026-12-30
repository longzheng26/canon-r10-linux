"""High-level Canon imageFORMULA R10 scanner session, de-interleaving, and batch ADF control."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, List, Optional, Tuple

import numpy as np
from PIL import Image

from .calibration import CalibrationData, R10Calibrator
from .processing import (
    adjust_brightness_contrast,
    array_to_pil,
    auto_crop,
    auto_deskew,
    binarize_bw,
    is_blank_page,
    resample_to_target_dpi,
)
from .protocol import (
    COMP_COLOR,
    COMP_GRAY,
    DeviceCapabilities,
    DocumentStatus,
    InquiryInfo,
    OBJ_EJECT_OR_CALIB_DONE,
    OBJ_LOAD,
    R10Protocol,
    SIDE_BACK,
    SIDE_DUPLEX,
    SIDE_FRONT,
    WindowParams,
    hardware_x_res_for_dpi,
    hardware_y_res_for_dpi,
)
from .sense import NoPaperError
from .transport import R10FileTransport

log = logging.getLogger(__name__)

SUPPORTED_DPIS = (100, 150, 200, 240, 300, 400, 600)
SUPPORTED_MODES = ("color", "gray", "bw")


@dataclass
class ScanConfig:
    """Configuration for a Canon R10 scan job."""

    dpi: int = 300
    mode: str = "color"  # 'color', 'gray', or 'bw'
    duplex: bool = False
    side: str = "front"  # 'front' or 'back' (when duplex=False)
    max_pages: int = 0  # 0 = scan all sheets in ADF until empty
    length_mm: float = 356.0  # Max capture length in mm (Legal=356mm, A4=297mm, Letter=279.4mm)
    overscan: bool = True  # Matches R10Lite auto-size overscan (y_ul=-472, flag 0x20)
    prefeed: bool = False  # Optional OBJECT POSITION 0x01 before scanning
    rotate_180: bool = True  # R10 feeds bottom-edge-first (CorrectUnusualScanningF180 in LLiPmDRP215)
    auto_crop: bool = True
    deskew: bool = False
    skip_blank: bool = False
    brightness: float = 0.0  # -100..+100
    contrast: float = 0.0  # -100..+100
    bw_method: str = "adaptive"  # 'adaptive', 'otsu', 'fixed'
    bw_threshold: int = 0  # 1..254 for fixed threshold
    apply_shading: bool = True
    force_calibrate: bool = False
    skip_calibrate: bool = False
    raw_dump_dir: Optional[Path] = None

    def validate(self) -> None:
        if self.mode not in SUPPORTED_MODES:
            raise ValueError(f"Unsupported mode '{self.mode}'. Choose from {SUPPORTED_MODES}.")
        if self.dpi < 100 or self.dpi > 600:
            raise ValueError(f"Unsupported DPI {self.dpi}. Valid range is 100..600.")
        if self.side not in ("front", "back"):
            raise ValueError(f"Unsupported side '{self.side}'. Choose 'front' or 'back'.")


@dataclass
class ScannedPage:
    """One scanned document side with metadata and PIL Image."""

    sheet_index: int  # 1-based sheet counter
    side: str  # 'front' or 'back'
    dpi: int
    mode: str
    image: Image.Image
    width_px: int = field(init=False)
    height_px: int = field(init=False)

    def __post_init__(self) -> None:
        self.width_px, self.height_px = self.image.size


def deinterleave_8bit_sheet(
    raw: bytes,
    width_px: int,
    composition: int,
    duplex: bool,
) -> Tuple[np.ndarray, Optional[np.ndarray]]:
    """De-interleave raw 8-bit R10 image stream into (front, back_or_none) arrays.

    Exact match to CCollectArray::Separate in LLiPmDRP215:
      - Simplex Gray:  lines of `W` bytes, horizontally reversed (`[::-1]`).
      - Simplex Color: line-interleaved R, G, B (3 lines of `W` bytes per row),
                       each plane horizontally reversed (`[::-1]`).
      - Duplex Gray:   lines of `2*W` bytes; even bytes reversed = Front,
                       odd bytes = Back.
      - Duplex Color:  line-interleaved R, G, B (each plane line = `2*W` bytes);
                       even bytes reversed = Front, odd bytes = Back.

    Returns:
        (front_img, back_img_or_none) as uint8 arrays of shape (H, W) or (H, W, 3).
    """
    n_planes = 3 if composition == COMP_COLOR else 1
    n_sides = 2 if duplex else 1
    row_bytes = width_px * n_sides * n_planes
    if row_bytes <= 0:
        raise ValueError(f"Invalid row_bytes={row_bytes}")

    n_lines = len(raw) // row_bytes
    if n_lines == 0:
        empty_shape = (0, width_px, 3) if n_planes == 3 else (0, width_px)
        empty = np.zeros(empty_shape, dtype=np.uint8)
        return empty, (empty.copy() if duplex else None)

    usable = raw[: n_lines * row_bytes]
    buf = np.frombuffer(usable, dtype=np.uint8)

    if not duplex:
        if n_planes == 1:
            # (H, W) horizontally reversed
            front = buf.reshape(n_lines, width_px)[:, ::-1].copy()
        else:
            # (H, 3, W) -> reverse W -> transpose to (H, W, 3)
            planes = buf.reshape(n_lines, 3, width_px)[:, :, ::-1]
            front = np.ascontiguousarray(planes.transpose(0, 2, 1))
        return front, None

    # Duplex: each plane row has 2*W bytes (even = front, odd = back)
    if n_planes == 1:
        rows = buf.reshape(n_lines, width_px * 2)
        front = rows[:, 0::2][:, ::-1].copy()
        back = rows[:, 1::2].copy()
    else:
        planes = buf.reshape(n_lines, 3, width_px * 2)
        front_planes = planes[:, :, 0::2][:, :, ::-1]
        back_planes = planes[:, :, 1::2]
        front = np.ascontiguousarray(front_planes.transpose(0, 2, 1))
        back = np.ascontiguousarray(back_planes.transpose(0, 2, 1))
    return front, back


def trim_duplex_offset(
    front: np.ndarray,
    back: np.ndarray,
    offset_um: int,
    y_res: int,
) -> Tuple[np.ndarray, np.ndarray]:
    """Align front and back duplex images for physical CIS sensor spacing (CCutOffset).

    Exact formula from LLiPmDRP215:
        offset_lines = int(offset_um * y_res / 25400.0)
        If offset_lines > 0: trim offset_lines from top of back & bottom of front.
        If offset_lines < 0: trim abs(offset_lines) from top of front & bottom of back.
    """
    offset_lines = int(offset_um * y_res / 25400.0)
    if offset_lines == 0:
        return front, back

    h = min(front.shape[0], back.shape[0])
    trim = abs(offset_lines)
    if trim >= h:
        log.warning("CIS offset_lines=%d exceeds sheet height=%d; skipping trim", trim, h)
        return front, back

    if offset_lines > 0:
        return front[: h - trim].copy(), back[trim:h].copy()
    return front[trim:h].copy(), back[: h - trim].copy()


class CanonR10Scanner:
    """High-level native Linux controller for the Canon imageFORMULA R10."""

    def __init__(self, mount_path: Optional[str | Path] = None, timeout: float = 30.0):
        self.transport = R10FileTransport(mount_path=mount_path, timeout=timeout)
        self.proto = R10Protocol(self.transport)
        self.inquiry_info: Optional[InquiryInfo] = None
        self.capabilities: Optional[DeviceCapabilities] = None
        self.cis_offset_um: int = 0
        self.calibrator: Optional[R10Calibrator] = None

    def open(self) -> None:
        self.transport.open()
        try:
            self.proto.test_unit_ready(retries=3)
            self.inquiry_info = self.proto.inquiry()
            self.capabilities = self.proto.inquiry_ex()
            try:
                self.cis_offset_um = self.proto.read_cis_offset_um()
            except Exception as exc:
                log.warning("Could not read EEPROM CIS offset (%s); defaulting to 0", exc)
                self.cis_offset_um = 0
            self.calibrator = R10Calibrator(self.proto, self.capabilities)
            log.info(
                "Opened %s %s (fw %s %s) @ %s | max %dx%d (1/1200 in) | CIS offset=%d um",
                self.inquiry_info.vendor,
                self.inquiry_info.product,
                self.inquiry_info.revision,
                self.inquiry_info.firmware_date,
                self.transport.mount_path,
                self.capabilities.max_width_1200,
                self.capabilities.max_length_1200,
                self.cis_offset_um,
            )
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        self.transport.close()

    def __enter__(self) -> "CanonR10Scanner":
        self.open()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def _require_open(self) -> Tuple[DeviceCapabilities, R10Calibrator]:
        if self.capabilities is None or self.calibrator is None or not self.transport.is_open:
            raise RuntimeError("Scanner is not open. Call open() or use 'with CanonR10Scanner():'.")
        return self.capabilities, self.calibrator

    def status(self) -> DocumentStatus:
        """Query live paper/card-slot presence."""
        self._require_open()
        return self.proto.document_ready_status()

    def calibrate(
        self,
        dpi: int = 300,
        mode: str = "color",
        duplex: bool = False,
        force: bool = True,
    ) -> CalibrationData:
        """Explicitly run AFE/LED + shading calibration and cache it for this session."""
        _, calibrator = self._require_open()
        x_res = hardware_x_res_for_dpi(dpi)
        y_res = hardware_y_res_for_dpi(dpi)
        comp = COMP_COLOR if mode == "color" else COMP_GRAY
        return calibrator.calibrate(x_res=x_res, y_res=y_res, composition=comp, duplex=duplex, force=force)

    def _process_side(
        self,
        arr: np.ndarray,
        hw_x_res: int,
        hw_y_res: int,
        config: ScanConfig,
    ) -> Optional[Image.Image]:
        """Run resampling, brightness/contrast, auto-crop, deskew, blank-check, and B&W."""
        if arr.shape[0] == 0 or arr.shape[1] == 0:
            return None

        if config.rotate_180:
            arr = arr[::-1, ::-1].copy()

        img = resample_to_target_dpi(arr, hw_x_res, hw_y_res, config.dpi)
        img = adjust_brightness_contrast(img, config.brightness, config.contrast)

        if config.auto_crop:
            img = auto_crop(img)

        if config.deskew:
            img = auto_deskew(img)

        if config.skip_blank and is_blank_page(img):
            log.info("Skipping blank page")
            return None

        if config.mode == "bw":
            img = binarize_bw(img, method=config.bw_method, threshold=config.bw_threshold)

        return array_to_pil(img, mode=config.mode)

    def scan_batch(
        self,
        config: Optional[ScanConfig] = None,
        on_page: Optional[Callable[[ScannedPage], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        sheet_offset: int = 0,
    ) -> List[ScannedPage]:
        """Scan one or more sheets from the ADF (or card slot) according to `config`.

        Args:
            config: ScanConfig parameters (defaults to 300 DPI Color Simplex).
            on_page: Optional callback invoked as each page finishes processing.
            cancel_check: Optional callable returning True to stop scanning cleanly.
            sheet_offset: Starting sheet number offset (used across batches in continuous scan).

        Returns:
            List of ScannedPage objects in reading order.
        """
        cfg = config or ScanConfig()
        cfg.validate()
        caps, calibrator = self._require_open()

        hw_x = hardware_x_res_for_dpi(cfg.dpi)
        hw_y = hardware_y_res_for_dpi(cfg.dpi)
        comp = COMP_COLOR if cfg.mode == "color" else COMP_GRAY
        width_px = caps.line_width_px(hw_x)

        # 1. Check document / card-slot presence
        doc_status = self.proto.document_ready_status()
        is_card = doc_status.is_card_slot
        log.info(
            "Document status: raw=0x%02x has_paper=%s card_slot=%s",
            doc_status.raw_byte,
            doc_status.has_paper,
            is_card,
        )

        # 2. Run CIS AFE/LED + shading calibration (cached per mode)
        calib: Optional[CalibrationData] = None
        if not cfg.skip_calibrate:
            calib = calibrator.calibrate(
                x_res=hw_x,
                y_res=hw_y,
                composition=comp,
                duplex=cfg.duplex,
                force=cfg.force_calibrate,
            )
            # Ensure firmware AFE/LED registers are loaded even on cache hit
            self.proto.set_adjust_data(calib.front_adjust, calib.back_adjust)

        # 3. StartScan setup: optional prefeed, SET WINDOW(0 & 1), DEFINE SCAN MODE (0x30/0x32/0x36)
        if cfg.prefeed and not is_card:
            self.proto.object_position(OBJ_LOAD)

        length_1200 = min(caps.max_length_1200, max(1200, int(round(cfg.length_mm * 1200.0 / 25.4))))
        y_ul_1200 = -472 if cfg.overscan else 0

        for win_id in (0, 1):
            win = WindowParams(
                window_id=win_id,
                x_res=hw_x,
                y_res=hw_y,
                x_ul_1200=0,
                y_ul_1200=y_ul_1200,
                width_1200=caps.max_width_1200,
                length_1200=length_1200,
                composition=comp,
                bits_per_sample=8,
            )
            self.proto.set_window(win)

        if cfg.duplex:
            side_mode = SIDE_DUPLEX
            scan_windows = b"\x00\x01"
        elif cfg.side == "back":
            side_mode = SIDE_BACK
            scan_windows = b"\x01"
        else:
            side_mode = SIDE_FRONT
            scan_windows = b"\x00"

        continuous = (cfg.max_pages != 1) and not is_card
        self.proto.define_scan_mode_page30()
        self.proto.define_scan_mode_page32(
            side_mode=side_mode,
            continuous=continuous,
            overscan=cfg.overscan,
            card_slot=is_card,
        )
        self.proto.define_scan_mode_page36()

        if cfg.raw_dump_dir is not None:
            Path(cfg.raw_dump_dir).mkdir(parents=True, exist_ok=True)

        pages: List[ScannedPage] = []
        sheet_idx = 0
        try:
            while True:
                if cancel_check and cancel_check():
                    log.info("Scan cancelled by user")
                    break
                if cfg.max_pages > 0 and len(pages) >= cfg.max_pages:
                    break

                sheet_idx += 1
                global_sheet_idx = sheet_offset + sheet_idx
                try:
                    self.proto.scan(scan_windows)
                except NoPaperError:
                    if sheet_idx == 1:
                        raise
                    log.info("ADF empty after %d sheet(s)", sheet_idx - 1)
                    break

                raw = self.proto.read_image_stream()
                self.proto.poll_page_complete(timeout=15.0)
                self.proto.object_position(OBJ_EJECT_OR_CALIB_DONE)

                log.info("Sheet %d: received %d raw bytes", global_sheet_idx, len(raw))
                if cfg.raw_dump_dir is not None:
                    dump_file = Path(cfg.raw_dump_dir) / f"sheet_{global_sheet_idx:03d}_raw.bin"
                    dump_file.write_bytes(raw)

                front_arr, back_arr = deinterleave_8bit_sheet(raw, width_px, comp, cfg.duplex)

                if cfg.raw_dump_dir is not None and front_arr.size > 0:
                    Image.fromarray(front_arr).save(
                        Path(cfg.raw_dump_dir) / f"sheet_{global_sheet_idx:03d}_front_preshading.png"
                    )
                    if back_arr is not None and back_arr.size > 0:
                        Image.fromarray(back_arr).save(
                            Path(cfg.raw_dump_dir) / f"sheet_{global_sheet_idx:03d}_back_preshading.png"
                        )

                # Apply flat-field shading correction
                if cfg.apply_shading and calib is not None:
                    if front_arr.size > 0:
                        front_arr = calib.front_shading.apply(front_arr)
                    if back_arr is not None and back_arr.size > 0 and calib.back_shading is not None:
                        back_arr = calib.back_shading.apply(back_arr)

                # Trim physical CIS front/back vertical offset for duplex sheets
                if cfg.duplex and back_arr is not None and self.cis_offset_um != 0:
                    front_arr, back_arr = trim_duplex_offset(
                        front_arr, back_arr, self.cis_offset_um, hw_y
                    )

                # Post-process front side
                front_label = "back" if (not cfg.duplex and cfg.side == "back") else "front"
                front_pil = self._process_side(front_arr, hw_x, hw_y, cfg)
                if front_pil is not None:
                    page = ScannedPage(
                        sheet_index=global_sheet_idx,
                        side=front_label,
                        dpi=cfg.dpi,
                        mode=cfg.mode,
                        image=front_pil,
                    )
                    pages.append(page)
                    if on_page:
                        on_page(page)

                # Post-process back side (duplex)
                if cfg.duplex and back_arr is not None:
                    if cfg.max_pages <= 0 or len(pages) < cfg.max_pages:
                        back_pil = self._process_side(back_arr, hw_x, hw_y, cfg)
                        if back_pil is not None:
                            page = ScannedPage(
                                sheet_index=global_sheet_idx,
                                side="back",
                                dpi=cfg.dpi,
                                mode=cfg.mode,
                                image=back_pil,
                            )
                            pages.append(page)
                            if on_page:
                                on_page(page)

                if is_card:
                    # Card slot only ever holds a single card
                    break

                # Check if another sheet is waiting before issuing next SCAN
                if cfg.max_pages == 0 or len(pages) < cfg.max_pages:
                    next_status = self.proto.document_ready_status()
                    if not next_status.has_paper:
                        log.info("Feeder empty after sheet %d", global_sheet_idx)
                        break
        finally:
            try:
                self.proto.stop_batch()
            except Exception as exc:
                log.debug("STOP BATCH cleanup notice: %s", exc)

        return pages

    def scan_continuous(
        self,
        config: Optional[ScanConfig] = None,
        idle_timeout_s: float = 120.0,
        poll_interval_s: float = 0.2,
        settle_delay_s: float = 0.2,
        on_page: Optional[Callable[[ScannedPage], None]] = None,
        on_status: Optional[Callable[[str, float, int], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> List[ScannedPage]:
        """Continuously anticipate and feed pages until stopped or idle timeout expires.

        Pre-calibrates once up front, then continuously polls the paper/card sensor.
        Whenever paper is placed into the feeder, it feeds and scans the entire stack
        immediately without recalibrating, then resets the idle timeout (default 120s)
        and waits for the next sheet(s).

        Args:
            config: ScanConfig parameters.
            idle_timeout_s: Seconds of empty-feeder idle time before auto-stopping (default 120s).
            poll_interval_s: Sensor poll interval in seconds while waiting.
            settle_delay_s: Brief pause after newly inserted paper is detected so the sheet seats cleanly.
            on_page: Callback invoked for each scanned page.
            on_status: Callback `(state, seconds_remaining, pages_count)` where `state` is one of
                `'calibrating'`, `'scanning'`, `'waiting'`, `'timeout'`, `'stopped'`.
            cancel_check: Callable returning True to stop continuous scanning immediately.

        Returns:
            List of all ScannedPage objects captured during the continuous session.
        """
        cfg = config or ScanConfig()
        cfg.validate()
        _, calibrator = self._require_open()

        hw_x = hardware_x_res_for_dpi(cfg.dpi)
        hw_y = hardware_y_res_for_dpi(cfg.dpi)
        comp = COMP_COLOR if cfg.mode == "color" else COMP_GRAY

        all_pages: List[ScannedPage] = []
        sheets_scanned = 0

        # Pre-calibrate once so newly fed pages start scanning instantaneously
        if not cfg.skip_calibrate:
            if on_status:
                on_status("calibrating", idle_timeout_s, 0)
            calibrator.calibrate(
                x_res=hw_x,
                y_res=hw_y,
                composition=comp,
                duplex=cfg.duplex,
                force=cfg.force_calibrate,
            )

        # Avoid re-running forced calibration on every subsequent sheet
        batch_cfg = replace(cfg, force_calibrate=False)
        last_activity = time.monotonic()
        was_waiting = False

        while True:
            if cancel_check and cancel_check():
                if on_status:
                    on_status("stopped", 0.0, len(all_pages))
                break

            if cfg.max_pages > 0 and len(all_pages) >= cfg.max_pages:
                if on_status:
                    on_status("stopped", 0.0, len(all_pages))
                break

            doc = self.proto.document_ready_status()
            if doc.has_paper:
                if was_waiting and settle_delay_s > 0:
                    # Give user a moment to seat the sheet straight against the guides
                    time.sleep(settle_delay_s)
                    if cancel_check and cancel_check():
                        if on_status:
                            on_status("stopped", 0.0, len(all_pages))
                        break
                    if not self.proto.document_ready_status().has_paper:
                        continue

                was_waiting = False
                if on_status:
                    on_status("scanning", idle_timeout_s, len(all_pages))

                # Respect max_pages budget if set
                if cfg.max_pages > 0:
                    remaining_budget = cfg.max_pages - len(all_pages)
                    run_cfg = replace(batch_cfg, max_pages=remaining_budget)
                else:
                    run_cfg = batch_cfg

                try:
                    batch_pages = self.scan_batch(
                        run_cfg,
                        on_page=on_page,
                        cancel_check=cancel_check,
                        sheet_offset=sheets_scanned,
                    )
                    all_pages.extend(batch_pages)
                    if batch_pages:
                        sheets_scanned = max(p.sheet_index for p in batch_pages)
                except NoPaperError:
                    # Sheet was removed just before pickup; return to waiting cleanly
                    log.debug("Sheet removed before pickup; continuing to wait")

                last_activity = time.monotonic()
                continue

            # Feeder is empty — update countdown and check 2-minute timeout
            was_waiting = True
            elapsed = time.monotonic() - last_activity
            remaining = max(0.0, idle_timeout_s - elapsed)
            if remaining <= 0.0:
                log.info("Continuous scan idle timeout (%.0fs) reached", idle_timeout_s)
                if on_status:
                    on_status("timeout", 0.0, len(all_pages))
                break

            if on_status:
                on_status("waiting", remaining, len(all_pages))

            # Sleep in small chunks so Stop responds rapidly
            step = min(poll_interval_s, remaining)
            end_sleep = time.monotonic() + step
            while time.monotonic() < end_sleep:
                if cancel_check and cancel_check():
                    break
                time.sleep(min(0.05, max(0.0, end_sleep - time.monotonic())))

        return all_pages


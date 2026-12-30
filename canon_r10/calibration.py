"""Canon imageFORMULA R10 CIS AFE/LED calibration and flat-field shading correction.

Exact implementation of Cei::LLiPm::DRHachi::CAdjustLight, CCollectArray, and
CShading reverse-engineered from LLiPmDRP215.framework.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

import numpy as np

from .protocol import (
    AdjustSideParams,
    COMP_COLOR,
    COMP_GRAY,
    DeviceCapabilities,
    OBJ_EJECT_OR_CALIB_DONE,
    READ_TYPE_IMAGE,
    R10Protocol,
    SIDE_BACK,
    SIDE_DUPLEX,
    SIDE_FRONT,
    WindowParams,
)

log = logging.getLogger(__name__)

# Exact CShading target constants from LLiPmDRP215 (0x9e320)
SHADING_TARGET_GRAY = 4316  # 0x10dc
SHADING_TARGET_R = 4306  # 0x10d2
SHADING_TARGET_G = 4317  # 0x10dd
SHADING_TARGET_B = 4349  # 0x10fd

# Exact CAdjustLight constants from LLiPmDRP215 (0x9cbb0, 0x9cba8)
GAIN_ADJ_TARGET = 2730.0  # 2730 / 4095 (~66.7% 12-bit full scale)
LED_TARGET_CAP = int(GAIN_ADJ_TARGET * 0.95)  # 2593
LED_TARGET_RATE = 31  # 31% of dynamic range at gain=0

CALIB_LINES = 8


def unpack_12bit_line(raw: bytes, num_pixels: int) -> np.ndarray:
    """Unpack Canon little-endian 12-bit packed pixels (Extend12To16BitCore).

    3 bytes -> 2 pixels:
        p0 = b0 | ((b1 & 0x0f) << 8)
        p1 = (b1 >> 4) | (b2 << 4)
    """
    needed_triplets = (num_pixels + 1) // 2
    needed_bytes = needed_triplets * 3
    if len(raw) < needed_bytes:
        raw = raw.ljust(needed_bytes, b"\x00")
    arr = np.frombuffer(raw[:needed_bytes], dtype=np.uint8).reshape(-1, 3).astype(np.uint16)
    out = np.empty(needed_triplets * 2, dtype=np.uint16)
    out[0::2] = arr[:, 0] | ((arr[:, 1] & 0x0F) << 8)
    out[1::2] = (arr[:, 1] >> 4) | (arr[:, 2] << 4)
    return out[:num_pixels]


def unpack_12bit_calib_capture(
    raw: bytes,
    width_px: int,
    n_planes: int,
    n_sides: int,
    n_lines: int = CALIB_LINES,
) -> Tuple[np.ndarray, Optional[np.ndarray]]:
    """Unpack a 12-bit calibration capture and vertically average `n_lines` lines.

    Matches CCollectArray::Separate + Extend12To16BitCore + execMackOneLineImage:
      - Simplex (n_sides=1): horizontally reversed (`[::-1]`).
      - Duplex  (n_sides=2): even samples reversed = Front, odd samples = Back.

    Returns:
        (front_avg, back_avg_or_none) where each array has shape (n_planes, width_px),
        dtype uint16, values in 0..4095.
    """
    total_samples_per_line = width_px * n_sides
    line_bytes = ((total_samples_per_line * 12) // 8 + 1) & ~1
    front_acc = np.zeros((n_planes, width_px), dtype=np.uint32)
    back_acc = np.zeros((n_planes, width_px), dtype=np.uint32) if n_sides == 2 else None

    offset = 0
    lines_read = 0
    for _ in range(n_lines):
        if offset + line_bytes * n_planes > len(raw):
            break
        for p in range(n_planes):
            chunk = raw[offset : offset + line_bytes]
            offset += line_bytes
            samples = unpack_12bit_line(chunk, total_samples_per_line)
            if n_sides == 1:
                front_acc[p] += samples[::-1]
            else:
                front_acc[p] += samples[0::2][::-1]
                back_acc[p] += samples[1::2]
        lines_read += 1

    denom = max(1, lines_read)
    front_avg = (front_acc // denom).astype(np.uint16)
    back_avg = (back_acc // denom).astype(np.uint16) if back_acc is not None else None
    return front_avg, back_avg


@dataclass
class ShadingTable:
    """Per-pixel flat-field dark offset (8-bit) and Q12 gain multiplier."""

    dark_8: np.ndarray  # shape (n_planes, width_px), uint8
    gain_q12: np.ndarray  # shape (n_planes, width_px), uint16 (Q12 fixed point, 4096 = 1.0)

    def apply(self, img: np.ndarray) -> np.ndarray:
        """Apply Canon CShading correction to an 8-bit image.

        Args:
            img: shape (H, W) for grayscale or (H, W, 3) for RGB, dtype uint8.

        Returns:
            Shading-corrected uint8 array with identical shape.
        """
        if img.ndim == 2:
            dark = self.dark_8[0].astype(np.int32)
            gain = self.gain_q12[0].astype(np.int32)
            diff = np.maximum(0, img.astype(np.int32) - dark[None, :])
            corr = (diff * gain[None, :]) >> 12
            return np.clip(corr, 0, 255).astype(np.uint8)
        elif img.ndim == 3 and img.shape[2] == 3:
            # dark_8 / gain_q12 have shape (3, W) -> transpose to (1, W, 3)
            dark = self.dark_8.T[None, :, :].astype(np.int32)
            gain = self.gain_q12.T[None, :, :].astype(np.int32)
            diff = np.maximum(0, img.astype(np.int32) - dark)
            corr = (diff * gain) >> 12
            return np.clip(corr, 0, 255).astype(np.uint8)
        raise ValueError(f"Unsupported image shape for shading: {img.shape}")


def build_shading_table(white_12: np.ndarray, dark_12: np.ndarray) -> ShadingTable:
    """Compute CShading dark_8 and Q12 gain arrays from 12-bit white & dark references.

    Exact math from CShading::makeShadingData:
        diff = max(0, white_12 - dark_12)
        gain_q12 = min(0xffff, (target << 12) // diff)  if diff * 16 > target else 0xffff
        dark_8 = dark_12 >> 4
    """
    n_planes, width = white_12.shape
    targets = (
        [SHADING_TARGET_R, SHADING_TARGET_G, SHADING_TARGET_B]
        if n_planes == 3
        else [SHADING_TARGET_GRAY]
    )
    dark_8 = (dark_12 >> 4).astype(np.uint8)
    gain_q12 = np.empty((n_planes, width), dtype=np.uint16)

    for p, target in enumerate(targets):
        w = white_12[p].astype(np.int64)
        d = dark_12[p].astype(np.int64)
        diff = np.maximum(0, w - d)
        # Prevent division by zero and overflow (exact threshold: diff * 16 > target)
        safe_diff = np.where(diff * 16 > target, diff, 1)
        g = np.where(diff * 16 > target, (target << 12) // safe_diff, 0xFFFF)
        gain_q12[p] = np.clip(g, 0, 0xFFFF).astype(np.uint16)

    return ShadingTable(dark_8=dark_8, gain_q12=gain_q12)


@dataclass
class CalibrationData:
    """Complete cached calibration state for a (x_res, y_res, composition, duplex) mode."""

    x_res: int
    y_res: int
    composition: int
    duplex: bool
    front_adjust: AdjustSideParams
    back_adjust: AdjustSideParams
    front_shading: ShadingTable
    back_shading: Optional[ShadingTable] = None


def _interior_slice(width: int) -> slice:
    """Exclude 16 edge pixels on each side when measuring min/max to ignore mechanical bezel."""
    margin = min(16, width // 16)
    return slice(margin, width - margin) if margin > 0 else slice(None)


def _adjust_anapro_offset(params: AdjustSideParams, dark_rgb: np.ndarray) -> None:
    """CAdjustLight::AdjustAnaproOffset — tune AFE dark offset per RGB channel."""
    sl = _interior_slice(dark_rgb.shape[1])
    gains = [params.gain_r, params.gain_g, params.gain_b]
    offsets = [params.offset_r, params.offset_g, params.offset_b]
    for c in range(3):
        min_val = int(dark_rgb[c, sl].min())
        # Exact formula from LLiPmDRP215 (0x41aa):
        # delta = int((min_val - 96) * 0.000244140625 * 1980.0 * (79 - gain) / 150.48)
        delta = int((min_val - 96) * (1.0 / 4096.0) * 1980.0 * (79 - gains[c]) / 150.48)
        offsets[c] = max(0, min(255, offsets[c] - delta))
    params.offset_r, params.offset_g, params.offset_b = offsets


def _adjust_anapro_gain(params: AdjustSideParams, white_rgb: np.ndarray) -> None:
    """CAdjustLight::AdjustAnaproGain — tune AFE analog gain per RGB channel."""
    sl = _interior_slice(white_rgb.shape[1])
    gains = [params.gain_r, params.gain_g, params.gain_b]
    for c in range(3):
        max_val = int(white_rgb[c, sl].max())
        if max_val <= 0:
            continue
        # Exact formula from LLiPmDRP215:
        # gain = clamp(79 - int((79 - gain) * (max_val / 2730.0)), 0, 255)
        new_gain = 79 - int((79 - gains[c]) * (max_val / GAIN_ADJ_TARGET))
        gains[c] = max(0, min(79, new_gain))
    params.gain_r, params.gain_g, params.gain_b = gains


def _decide_led_registers(
    x_res: int,
    sensor_dark_max: list[int],
    sensor_sat_max: list[int],
    reg_low: int,
    level_low: list[int],
    reg_high: int,
    level_high: list[int],
) -> Tuple[int, int, int]:
    """Exact implementation of ConvertTargetRate2TargetValue + DecideTargetLightLevel +
    DecideTargetRegister + GetMulRate + CorrectRegist from LLiPmDRP215 (0x4ae8..0x5076).
    """
    min_sat = min(sensor_sat_max)
    max_dark = max(sensor_dark_max)
    target_val = max_dark + ((min_sat - max_dark) * LED_TARGET_RATE) // 100
    target_val = min(target_val, LED_TARGET_CAP)

    regs = []
    for c in range(3):
        l1 = level_low[c]
        l2 = level_high[c]
        if l1 == l2:
            r = reg_high
        else:
            # Exact linear interpolation:
            # (r1 - r2) * target // (l1 - l2) + (r1 * l2 - r2 * l1) // (l2 - l1)
            r = (reg_low - reg_high) * target_val // (l1 - l2) + (
                reg_low * l2 - reg_high * l1
            ) // (l2 - l1)
        regs.append(max(0x10, int(r)))

    # GetMulRate + CorrectRegist: preserve white balance if any channel exceeds hardware limit
    limits = (5000, 6000, 6000) if x_res >= 600 else (2500, 3000, 3000)
    worst_idx = 0
    worst_ratio = regs[0] / limits[0]
    for c in (1, 2):
        ratio = regs[c] / limits[c]
        if ratio > worst_ratio:
            worst_ratio = ratio
            worst_idx = c

    if regs[worst_idx] > limits[worst_idx]:
        num = limits[worst_idx]
        den = regs[worst_idx]
        regs = [max(0x10, (r * num) // den) for r in regs]

    return regs[0], regs[1], regs[2]


class R10Calibrator:
    """Executes Canon R10 AFE/LED calibration and builds shading tables."""

    def __init__(self, proto: R10Protocol, caps: DeviceCapabilities):
        self.proto = proto
        self.caps = caps
        self._cache: Dict[Tuple[int, int, int, bool], CalibrationData] = {}

    def clear_cache(self) -> None:
        self._cache.clear()

    def _capture_calib_lines(
        self,
        front: AdjustSideParams,
        back: AdjustSideParams,
        x_res: int,
        y_res: int,
        composition: int,
        n_sides: int,
        led_on: bool,
    ) -> Tuple[np.ndarray, Optional[np.ndarray]]:
        """Run one 8-line 12-bit calibration scan against the internal white/dark strip.

        Exact sequence from CCanoDR::AdjustLight (0x1316f..0x13401):
          1. SET ADJUST DATA (0xe1)
          2. SET WINDOW (0x24) for window 0 (and 1 if duplex), length = 0x2580 // y_res, 12-bit
          3. DEFINE SCAN MODE page 0x32 (side_mode)
          4. DEFINE SCAN MODE page 0x36 (zeros)
          5. SCAN (0x1b) with 0xfe (LED on) or 0xff (LED off)
          6. READ (0x28, type 0) for exact 8-line byte count
          7. OBJECT POSITION (0x31, 0x00)
        """
        self.proto.set_adjust_data(front, back)

        calib_len_1200 = 0x2580 // y_res  # 8 lines in 1/1200-inch units
        for win_id in range(n_sides):
            win = WindowParams(
                window_id=win_id,
                x_res=x_res,
                y_res=y_res,
                x_ul_1200=0,
                y_ul_1200=0,
                width_1200=self.caps.max_width_1200,
                length_1200=calib_len_1200,
                composition=composition,
                bits_per_sample=12,
            )
            self.proto.set_window(win)

        side_mode = SIDE_DUPLEX if n_sides == 2 else SIDE_FRONT
        self.proto.define_scan_mode_page32(side_mode=side_mode, continuous=False, overscan=False)
        self.proto.define_scan_mode_page36()

        scan_byte = 0xFE if led_on else 0xFF
        self.proto.scan(bytes([scan_byte] * n_sides))

        width_px = self.caps.line_width_px(x_res)
        line_bytes = ((width_px * n_sides * 12) // 8 + 1) & ~1
        n_planes = 3 if composition == COMP_COLOR else 1
        total_bytes = line_bytes * n_planes * CALIB_LINES

        raw, _ = self.proto.read_command(READ_TYPE_IMAGE, total_bytes, timeout=30.0)
        self.proto.object_position(OBJ_EJECT_OR_CALIB_DONE)

        return unpack_12bit_calib_capture(raw, width_px, n_planes, n_sides, CALIB_LINES)

    def calibrate(
        self,
        x_res: int,
        y_res: int,
        composition: int,
        duplex: bool,
        force: bool = False,
    ) -> CalibrationData:
        """Run full 7-step AFE/LED calibration + white/dark shading capture (cached per mode)."""
        cache_key = (x_res, y_res, composition, duplex)
        if not force and cache_key in self._cache:
            log.debug("Using cached calibration for %s", cache_key)
            return self._cache[cache_key]

        n_sides = 2 if duplex else 1
        width_px = self.caps.line_width_px(x_res)
        sl = _interior_slice(width_px)

        front = AdjustSideParams(gain_r=0, gain_g=0, gain_b=0, offset_r=0x80, offset_g=0x80, offset_b=0x80)
        back = AdjustSideParams(gain_r=0, gain_g=0, gain_b=0, offset_r=0x80, offset_g=0x80, offset_b=0x80)

        log.info(
            "Running CIS calibration (x_res=%d, y_res=%d, comp=%d, duplex=%s)...",
            x_res,
            y_res,
            composition,
            duplex,
        )

        # Step 0: Initial dark offset adjustment (LED off, 0xff, always Color/3-plane)
        f_dark0, b_dark0 = self._capture_calib_lines(front, back, x_res, y_res, COMP_COLOR, n_sides, led_on=False)
        _adjust_anapro_offset(front, f_dark0)
        if duplex and b_dark0 is not None:
            _adjust_anapro_offset(back, b_dark0)

        # Step 1: Sensor dark level (LED=0, 0xfe)
        f_sdark, b_sdark = self._capture_calib_lines(front, back, x_res, y_res, COMP_COLOR, n_sides, led_on=True)
        f_sdark_max = [int(f_sdark[c, sl].max()) for c in range(3)]
        b_sdark_max = [int(b_sdark[c, sl].max()) for c in range(3)] if duplex and b_sdark is not None else [0, 0, 0]

        # Step 2: Sensor saturation level (LED=0x1fff, 0xfe)
        front.led_r = front.led_g = front.led_b = 0x1FFF
        back.led_r = back.led_g = back.led_b = 0x1FFF
        f_sat, b_sat = self._capture_calib_lines(front, back, x_res, y_res, COMP_COLOR, n_sides, led_on=True)
        f_sat_max = [int(f_sat[c, sl].max()) for c in range(3)]
        b_sat_max = [int(b_sat[c, sl].max()) for c in range(3)] if duplex and b_sat is not None else [4095, 4095, 4095]

        # Step 3: Low LED reference point (LED=0xc8 = 200, 0xfe)
        reg_low = 0xC8
        front.led_r = front.led_g = front.led_b = reg_low
        back.led_r = back.led_g = back.led_b = reg_low
        f_low, b_low = self._capture_calib_lines(front, back, x_res, y_res, COMP_COLOR, n_sides, led_on=True)
        f_low_max = [int(f_low[c, sl].max()) for c in range(3)]
        b_low_max = [int(b_low[c, sl].max()) for c in range(3)] if duplex and b_low is not None else [0, 0, 0]

        # Step 4: Bright LED reference point (1500 @300dpi, 3500 @600dpi, 0xfe)
        reg_high = 0xDAC if x_res >= 600 else 0x5DC
        front.led_r = front.led_g = front.led_b = reg_high
        back.led_r = back.led_g = back.led_b = reg_high
        f_high, b_high = self._capture_calib_lines(front, back, x_res, y_res, COMP_COLOR, n_sides, led_on=True)
        f_high_max = [int(f_high[c, sl].max()) for c in range(3)]
        b_high_max = [int(b_high[c, sl].max()) for c in range(3)] if duplex and b_high is not None else [2000, 2000, 2000]

        # Compute optimal white-balanced LED PWM registers
        front.led_r, front.led_g, front.led_b = _decide_led_registers(
            x_res, f_sdark_max, f_sat_max, reg_low, f_low_max, reg_high, f_high_max
        )
        if duplex:
            back.led_r, back.led_g, back.led_b = _decide_led_registers(
                x_res, b_sdark_max, b_sat_max, reg_low, b_low_max, reg_high, b_high_max
            )

        # Step 5: Analog gain adjustment at target LED registers (0xfe)
        f_gain, b_gain = self._capture_calib_lines(front, back, x_res, y_res, COMP_COLOR, n_sides, led_on=True)
        _adjust_anapro_gain(front, f_gain)
        if duplex and b_gain is not None:
            _adjust_anapro_gain(back, b_gain)

        # Step 6: Final dark offset adjustment at tuned gain (0xff)
        f_dark_fin, b_dark_fin = self._capture_calib_lines(front, back, x_res, y_res, COMP_COLOR, n_sides, led_on=False)
        _adjust_anapro_offset(front, f_dark_fin)
        if duplex and b_dark_fin is not None:
            _adjust_anapro_offset(back, b_dark_fin)

        log.info(
            "AFE calibrated: Front(gain=%d/%d/%d off=%d/%d/%d led=%d/%d/%d)",
            front.gain_r, front.gain_g, front.gain_b,
            front.offset_r, front.offset_g, front.offset_b,
            front.led_r, front.led_g, front.led_b,
        )
        if duplex:
            log.info(
                "AFE calibrated: Back (gain=%d/%d/%d off=%d/%d/%d led=%d/%d/%d)",
                back.gain_r, back.gain_g, back.gain_b,
                back.offset_r, back.offset_g, back.offset_b,
                back.led_r, back.led_g, back.led_b,
            )

        # Final shading captures in the actual requested composition (Color or Grayscale)
        f_white_sh, b_white_sh = self._capture_calib_lines(
            front, back, x_res, y_res, composition, n_sides, led_on=True
        )
        f_dark_sh, b_dark_sh = self._capture_calib_lines(
            front, back, x_res, y_res, composition, n_sides, led_on=False
        )

        # Upload final tuned AFE parameters so subsequent normal scans use them
        self.proto.set_adjust_data(front, back)

        front_shading = build_shading_table(f_white_sh, f_dark_sh)
        back_shading = (
            build_shading_table(b_white_sh, b_dark_sh)
            if duplex and b_white_sh is not None and b_dark_sh is not None
            else None
        )

        calib = CalibrationData(
            x_res=x_res,
            y_res=y_res,
            composition=composition,
            duplex=duplex,
            front_adjust=front,
            back_adjust=back,
            front_shading=front_shading,
            back_shading=back_shading,
        )
        self._cache[cache_key] = calib
        return calib

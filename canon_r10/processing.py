"""Image post-processing and export utilities for Canon imageFORMULA R10.

Uses only NumPy and Pillow (no OpenCV required) for fast, high-quality:
  - Aspect-ratio-accurate horizontal/vertical resampling (e.g., 300x150 -> 150x150)
  - Brightness / contrast adjustment
  - Auto-crop (removes dark scanner platen borders around the scanned sheet)
  - Auto-deskew (fast projection-variance angle detection in -5..+5 degrees)
  - Blank-page detection (for duplex scanning)
  - B&W binarization (Otsu global or fast integral-image local adaptive threshold)
  - Multi-page PDF, PNG, JPEG, and TIFF export
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable, Sequence

import numpy as np
from PIL import Image, ImageEnhance


def resample_to_target_dpi(
    img: np.ndarray,
    hw_x_dpi: int,
    hw_y_dpi: int,
    target_dpi: int,
) -> np.ndarray:
    """Resample an image from hardware (hw_x_dpi, hw_y_dpi) to square (target_dpi, target_dpi)."""
    if hw_x_dpi == target_dpi and hw_y_dpi == target_dpi:
        return img
    h, w = img.shape[:2]
    new_w = max(1, int(round(w * target_dpi / hw_x_dpi)))
    new_h = max(1, int(round(h * target_dpi / hw_y_dpi)))
    if new_w == w and new_h == h:
        return img
    pil = Image.fromarray(img)
    pil = pil.resize((new_w, new_h), Image.Resampling.LANCZOS)
    return np.asarray(pil)


def adjust_brightness_contrast(
    img: np.ndarray,
    brightness: float = 0.0,
    contrast: float = 0.0,
) -> np.ndarray:
    """Apply brightness (-100..+100) and contrast (-100..+100) adjustments."""
    if abs(brightness) < 1e-3 and abs(contrast) < 1e-3:
        return img
    pil = Image.fromarray(img)
    if abs(brightness) >= 1e-3:
        factor = max(0.1, 1.0 + brightness / 100.0)
        pil = ImageEnhance.Brightness(pil).enhance(factor)
    if abs(contrast) >= 1e-3:
        factor = max(0.1, 1.0 + contrast / 100.0)
        pil = ImageEnhance.Contrast(pil).enhance(factor)
    return np.asarray(pil)


def to_grayscale(img: np.ndarray) -> np.ndarray:
    """Convert RGB uint8 image to 2D uint8 grayscale using ITU-R BT.601 weights."""
    if img.ndim == 2:
        return img
    # Integer approximation: (77*R + 150*G + 29*B) >> 8
    r = img[:, :, 0].astype(np.uint16)
    g = img[:, :, 1].astype(np.uint16)
    b = img[:, :, 2].astype(np.uint16)
    return ((77 * r + 150 * g + 29 * b) >> 8).astype(np.uint8)


def otsu_threshold(gray: np.ndarray) -> int:
    """Compute optimal global Otsu threshold for a uint8 grayscale image."""
    hist = np.bincount(gray.ravel(), minlength=256).astype(np.float64)
    total = hist.sum()
    if total == 0:
        return 128
    bins = np.arange(256, dtype=np.float64)
    sum_total = np.dot(hist, bins)
    w_bg = np.cumsum(hist)
    w_fg = total - w_bg
    sum_bg = np.cumsum(hist * bins)

    valid = (w_bg > 0) & (w_fg > 0)
    if not np.any(valid):
        return 128
    mean_bg = np.zeros(256)
    mean_fg = np.zeros(256)
    mean_bg[valid] = sum_bg[valid] / w_bg[valid]
    mean_fg[valid] = (sum_total - sum_bg[valid]) / w_fg[valid]
    between_var = w_bg * w_fg * (mean_bg - mean_fg) ** 2
    return int(np.argmax(between_var))


def binarize_bw(
    img: np.ndarray,
    method: str = "adaptive",
    threshold: int = 0,
    block_size: int = 31,
    offset: int = 12,
) -> np.ndarray:
    """Convert image to crisp black-and-white (uint8 with values 0 or 255).

    Args:
        img: 2D grayscale or 3D RGB uint8 image.
        method: 'adaptive' (fast integral-image local mean), 'otsu', or 'fixed'.
        threshold: Manual 1..254 threshold when method='fixed' (or >0 override).
        block_size: Window size for adaptive thresholding.
        offset: Constant subtracted from local mean in adaptive thresholding.
    """
    gray = to_grayscale(img)
    if method == "fixed" or threshold > 0:
        t = threshold if threshold > 0 else 160
        return np.where(gray >= t, np.uint8(255), np.uint8(0))
    if method == "otsu":
        t = otsu_threshold(gray)
        return np.where(gray >= t, np.uint8(255), np.uint8(0))

    # Fast local mean via 2D summed-area table (integral image)
    h, w = gray.shape
    r = max(3, block_size // 2)
    padded = np.pad(gray.astype(np.int64), ((r + 1, r), (r + 1, r)), mode="edge")
    sat = padded.cumsum(axis=0).cumsum(axis=1)
    y0, y1 = 0, h
    x0, x1 = 0, w
    s = (
        sat[y0 + 2 * r + 1 : y1 + 2 * r + 1, x0 + 2 * r + 1 : x1 + 2 * r + 1]
        - sat[y0 : y1, x0 + 2 * r + 1 : x1 + 2 * r + 1]
        - sat[y0 + 2 * r + 1 : y1 + 2 * r + 1, x0 : x1]
        + sat[y0 : y1, x0 : x1]
    )
    area = (2 * r + 1) * (2 * r + 1)
    local_mean = s // area
    # Prevent dark uniform regions (e.g. solid black headers) from turning speckled white
    bw = np.where((gray.astype(np.int64) >= local_mean - offset) & (gray > 40), np.uint8(255), np.uint8(0))
    return bw


def auto_crop(
    img: np.ndarray,
    bg_threshold: int = 45,
    min_bright_fraction: float = 0.08,
    margin_px: int = 4,
) -> np.ndarray:
    """Auto-crop dark scanner platen margins around a scanned document sheet.

    The Canon R10 has a dark background behind the paper path; rows/columns outside
    the physical sheet have low brightness. We find the tightest bounding box of
    paper pixels while guarding against over-cropping dark documents.
    """
    h, w = img.shape[:2]
    if h < 32 or w < 32:
        return img

    gray = to_grayscale(img)
    bright = gray > bg_threshold

    row_frac = bright.mean(axis=1)
    col_frac = bright.mean(axis=0)

    valid_rows = np.flatnonzero(row_frac >= min_bright_fraction)
    valid_cols = np.flatnonzero(col_frac >= min_bright_fraction)

    if len(valid_rows) < h * 0.1 or len(valid_cols) < w * 0.1:
        # Image is too dark/unusual to safely auto-crop
        return img

    y0 = max(0, int(valid_rows[0]) - margin_px)
    y1 = min(h, int(valid_rows[-1]) + 1 + margin_px)
    x0 = max(0, int(valid_cols[0]) - margin_px)
    x1 = min(w, int(valid_cols[-1]) + 1 + margin_px)

    return img[y0:y1, x0:x1].copy()


def estimate_skew_angle(img: np.ndarray, max_angle: float = 5.0) -> float:
    """Estimate document skew angle in degrees using horizontal projection variance.

    Coarse-to-fine search over [-max_angle, +max_angle] on a downsampled thumbnail.
    """
    gray = to_grayscale(img)
    h, w = gray.shape
    if h < 64 or w < 64:
        return 0.0

    # Downsample to ~600px width for fast angle search
    scale = min(1.0, 600.0 / max(h, w))
    if scale < 1.0:
        small = np.asarray(
            Image.fromarray(gray).resize(
                (max(32, int(w * scale)), max(32, int(h * scale))),
                Image.Resampling.BILINEAR,
            )
        )
    else:
        small = gray

    # Edge / ink mask (dark pixels on light paper)
    t = min(210, max(80, otsu_threshold(small)))
    ink = (small < t).astype(np.uint8) * 255
    if ink.mean() < 0.5 or ink.mean() > 240.0:
        return 0.0

    pil_ink = Image.fromarray(ink)

    def score(angle: float) -> float:
        rot = np.asarray(pil_ink.rotate(angle, resample=Image.Resampling.BILINEAR, fillcolor=0))
        proj = rot.sum(axis=1, dtype=np.float64)
        return float(np.var(proj))

    # Coarse search: 0.5 deg steps
    best_angle = 0.0
    best_score = score(0.0)
    for a_10 in range(int(-max_angle * 10), int(max_angle * 10) + 1, 5):
        a = a_10 / 10.0
        s = score(a)
        if s > best_score:
            best_score = s
            best_angle = a

    # Fine search: 0.1 deg steps around best_angle
    center = int(round(best_angle * 10))
    for a_10 in range(center - 4, center + 5):
        a = a_10 / 10.0
        s = score(a)
        if s > best_score:
            best_score = s
            best_angle = a

    return best_angle if abs(best_angle) >= 0.2 else 0.0


def auto_deskew(img: np.ndarray, max_angle: float = 5.0) -> np.ndarray:
    """Detect and correct small feed skew angles (-max_angle..+max_angle degrees)."""
    angle = estimate_skew_angle(img, max_angle=max_angle)
    if abs(angle) < 0.2:
        return img
    fill = (255, 255, 255) if img.ndim == 3 else 255
    pil = Image.fromarray(img)
    rotated = pil.rotate(angle, resample=Image.Resampling.BICUBIC, expand=False, fillcolor=fill)
    return np.asarray(rotated)


def is_blank_page(
    img: np.ndarray,
    std_threshold: float = 8.0,
    ink_fraction_threshold: float = 0.0025,
) -> bool:
    """Heuristic check whether a scanned page is effectively blank (e.g. empty back side).

    Ignores a 5% border margin to avoid roller/edge shadow false positives.
    """
    gray = to_grayscale(img)
    h, w = gray.shape
    my, mx = max(4, h // 20), max(4, w // 20)
    interior = gray[my : h - my, mx : w - mx] if (h > 2 * my and w > 2 * mx) else gray
    if interior.size == 0:
        return True

    std = float(interior.std())
    median = float(np.median(interior))
    # Count pixels significantly darker than the paper background
    ink_thresh = max(40.0, median - 40.0)
    ink_fraction = float((interior < ink_thresh).mean())

    return std < std_threshold and ink_fraction < ink_fraction_threshold


def array_to_pil(img: np.ndarray, mode: str = "color") -> Image.Image:
    """Convert uint8 ndarray to a Pillow Image ('RGB', 'L', or '1')."""
    if mode == "bw":
        gray = to_grayscale(img)
        return Image.fromarray(gray, mode="L").convert("1", dither=Image.Dither.NONE)
    if img.ndim == 2:
        return Image.fromarray(img, mode="L")
    return Image.fromarray(img, mode="RGB")


def save_pages(
    images: Sequence[Image.Image],
    output_path: str | Path,
    dpi: int = 300,
    jpeg_quality: int = 92,
) -> list[Path]:
    """Save one or more PIL Images as multi-page PDF/TIFF or numbered PNG/JPEG files.

    Returns the list of written file paths.
    """
    if not images:
        return []
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    ext = out.suffix.lower()

    if ext == ".pdf":
        rgb_pages = [im.convert("RGB") if im.mode not in ("RGB", "L") else im for im in images]
        first, rest = rgb_pages[0], rgb_pages[1:]
        first.save(
            str(out),
            format="PDF",
            resolution=float(dpi),
            save_all=True,
            append_images=rest,
        )
        return [out]

    if ext in (".tif", ".tiff"):
        first, rest = images[0], list(images[1:])
        first.save(
            str(out),
            format="TIFF",
            dpi=(dpi, dpi),
            compression="tiff_deflate",
            save_all=True,
            append_images=rest,
        )
        return [out]

    written: list[Path] = []
    for idx, im in enumerate(images, start=1):
        if len(images) == 1:
            target = out
        else:
            target = out.with_name(f"{out.stem}_{idx:03d}{out.suffix or '.png'}")
        fmt_ext = target.suffix.lower()
        if fmt_ext in (".jpg", ".jpeg"):
            im_to_save = im.convert("RGB") if im.mode not in ("RGB", "L") else im
            im_to_save.save(str(target), format="JPEG", quality=jpeg_quality, dpi=(dpi, dpi))
        else:
            im.save(str(target), format="PNG", dpi=(dpi, dpi))
        written.append(target)
    return written

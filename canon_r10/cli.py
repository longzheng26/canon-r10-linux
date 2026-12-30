"""Command-line interface (`r10scan`) for Canon imageFORMULA R10 on Linux."""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path
from typing import List, Optional

from . import __version__
from .processing import save_pages
from .scanner import CanonR10Scanner, SUPPORTED_DPIS, SUPPORTED_MODES, ScanConfig, ScannedPage
from .sense import CanonR10Error, NoPaperError


def _setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(levelname)s %(name)s: %(message)s" if verbose else "%(message)s",
    )
    if not verbose:
        # Keep non-verbose output clean; only warnings/errors from internal modules
        logging.getLogger("canon_r10").setLevel(logging.WARNING)


def _cmd_status(args: argparse.Namespace) -> int:
    with CanonR10Scanner(mount_path=args.mount) as scanner:
        inq = scanner.inquiry_info
        caps = scanner.capabilities
        doc = scanner.status()
        print(f"Mount path   : {scanner.transport.mount_path}")
        if inq:
            print(f"Device       : {inq.vendor} {inq.product} (rev {inq.revision}, fw {inq.firmware_date})")
        if caps:
            w_mm = caps.max_width_1200 * 25.4 / 1200.0
            h_mm = caps.max_length_1200 * 25.4 / 1200.0
            print(
                f"Resolution   : {caps.min_x_res}..{caps.max_x_res} DPI "
                f"(basic {caps.basic_x_res}x{caps.basic_y_res})"
            )
            print(
                f"Max scan area: {w_mm:.1f} x {h_mm:.1f} mm "
                f"({caps.max_width_1200}x{caps.max_length_1200} @ 1200 DPI)"
            )
        print(f"CIS offset   : {scanner.cis_offset_um} um")
        if doc.is_card_slot:
            feeder_str = "Card detected in card slot"
        elif doc.has_paper:
            feeder_str = "Paper ready in ADF"
        else:
            feeder_str = "Empty (no paper loaded)"
        print(f"Feeder status: {feeder_str} (raw=0x{doc.raw_byte:02x})")
    return 0


def _cmd_calibrate(args: argparse.Namespace) -> int:
    t0 = time.monotonic()
    with CanonR10Scanner(mount_path=args.mount) as scanner:
        calib = scanner.calibrate(dpi=args.dpi, mode=args.mode, duplex=args.duplex, force=True)
        dt = time.monotonic() - t0
        f = calib.front_adjust
        print(f"Calibration succeeded in {dt:.2f}s (hw {calib.x_res}x{calib.y_res} DPI)")
        print(
            f"  Front AFE : gain=({f.gain_r},{f.gain_g},{f.gain_b}) "
            f"offset=({f.offset_r},{f.offset_g},{f.offset_b}) "
            f"led=({f.led_r},{f.led_g},{f.led_b})"
        )
        print(
            f"  Front Shad: dark_8 mean={calib.front_shading.dark_8.mean():.1f}, "
            f"gain_q12 mean={calib.front_shading.gain_q12.mean():.1f}"
        )
        if args.duplex and calib.back_shading is not None:
            b = calib.back_adjust
            print(
                f"  Back AFE  : gain=({b.gain_r},{b.gain_g},{b.gain_b}) "
                f"offset=({b.offset_r},{b.offset_g},{b.offset_b}) "
                f"led=({b.led_r},{b.led_g},{b.led_b})"
            )
            print(
                f"  Back Shad : dark_8 mean={calib.back_shading.dark_8.mean():.1f}, "
                f"gain_q12 mean={calib.back_shading.gain_q12.mean():.1f}"
            )
    return 0


def _cmd_scan(args: argparse.Namespace) -> int:
    cfg = ScanConfig(
        dpi=args.dpi,
        mode=args.mode,
        duplex=args.duplex,
        side=args.side,
        max_pages=args.max_pages,
        length_mm=args.length_mm,
        overscan=not args.no_overscan,
        prefeed=args.prefeed,
        rotate_180=not args.no_rotate_180,
        auto_crop=not args.no_auto_crop,
        deskew=args.deskew,
        skip_blank=args.skip_blank,
        brightness=args.brightness,
        contrast=args.contrast,
        bw_method=args.bw_method,
        bw_threshold=args.bw_threshold,
        apply_shading=not args.no_shading,
        skip_calibrate=args.skip_calibrate,
        raw_dump_dir=Path(args.dump_raw) if args.dump_raw else None,
    )

    t0 = time.monotonic()

    captured: List[ScannedPage] = []

    def _on_page(page: ScannedPage) -> None:
        captured.append(page)
        print(
            f"  Scanned sheet {page.sheet_index} ({page.side}): "
            f"{page.width_px}x{page.height_px} px @ {page.dpi} DPI [{page.mode}]"
        )

    with CanonR10Scanner(mount_path=args.mount) as scanner:
        mode_desc = f"{cfg.dpi} DPI, {cfg.mode}, {'duplex' if cfg.duplex else 'simplex'}"
        if args.continuous:
            print(
                f"Continuous scan active on {scanner.inquiry_info.product if scanner.inquiry_info else 'R10'} "
                f"({mode_desc}, idle timeout {int(args.idle_timeout)}s). Press Ctrl+C to finish & save."
            )
            last_sec = [-1]

            def _on_status(state: str, remaining: float, count: int) -> None:
                if state == "calibrating":
                    print("  Calibrating CIS sensor...")
                elif state == "waiting":
                    sec = int(remaining)
                    if sec != last_sec[0] and (sec % 10 == 0 or sec <= 10 or last_sec[0] < 0):
                        last_sec[0] = sec
                        m, s = divmod(sec, 60)
                        print(f"\r  Waiting for next page... ({m}:{s:02d} left, {count} scanned)   ", end="", flush=True)
                elif state == "scanning":
                    if last_sec[0] >= 0:
                        print()
                        last_sec[0] = -1
                elif state == "timeout":
                    print("\n  Idle timeout reached. Finishing session.")

            stop_flag = [False]
            try:
                pages = scanner.scan_continuous(
                    cfg,
                    idle_timeout_s=args.idle_timeout,
                    on_page=_on_page,
                    on_status=_on_status,
                    cancel_check=lambda: stop_flag[0],
                )
            except KeyboardInterrupt:
                print("\n  Stopping continuous scan and saving captured pages...")
                pages = captured
        else:
            print(
                f"Scanning on {scanner.inquiry_info.product if scanner.inquiry_info else 'R10'} "
                f"({mode_desc})..."
            )
            pages = scanner.scan_batch(cfg, on_page=_on_page)

    if not pages:
        print("No non-blank pages were captured.")
        return 1

    written = save_pages(
        [p.image for p in pages],
        output_path=args.output,
        dpi=cfg.dpi,
        jpeg_quality=args.jpeg_quality,
    )
    dt = time.monotonic() - t0
    print(f"Saved {len(pages)} page(s) in {dt:.2f}s:")
    for path in written:
        print(f"  -> {path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="r10scan",
        description="Native Linux CLI for Canon imageFORMULA R10 portable document scanner.",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument(
        "--mount",
        default=None,
        help="Path to mounted ONTOUCHLITE volume (auto-detected if omitted).",
    )
    p.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging.")

    sub = p.add_subparsers(dest="command", required=True)

    # status
    sub.add_parser("status", help="Show R10 device info, capabilities, and paper sensor status.")

    # calibrate
    p_cal = sub.add_parser("calibrate", help="Run CIS AFE/LED + shading calibration test.")
    p_cal.add_argument("--dpi", type=int, default=300, choices=SUPPORTED_DPIS)
    p_cal.add_argument("--mode", default="color", choices=SUPPORTED_MODES)
    p_cal.add_argument("--duplex", action="store_true")

    # scan
    p_scan = sub.add_parser("scan", help="Scan document(s) from the ADF or card slot.")
    p_scan.add_argument(
        "-o",
        "--output",
        default="scan.pdf",
        help="Output file path (.pdf, .png, .jpg, .tiff). Default: scan.pdf",
    )
    p_scan.add_argument(
        "--dpi",
        type=int,
        default=300,
        choices=SUPPORTED_DPIS,
        help="Scan resolution in DPI (default: 300).",
    )
    p_scan.add_argument(
        "--mode",
        default="color",
        choices=SUPPORTED_MODES,
        help="Color mode: color, gray, or bw (default: color).",
    )
    p_scan.add_argument("--duplex", action="store_true", help="Scan both sides (duplex).")
    p_scan.add_argument(
        "--side",
        default="front",
        choices=("front", "back"),
        help="Side to scan in simplex mode (default: front).",
    )
    p_scan.add_argument(
        "--continuous",
        action="store_true",
        help="Keep anticipating and feeding pages until Ctrl+C or idle timeout expires.",
    )
    p_scan.add_argument(
        "--idle-timeout",
        type=float,
        default=120.0,
        help="Idle timeout in seconds for --continuous mode (default: 120 = 2 minutes).",
    )
    p_scan.add_argument(
        "--max-pages",
        type=int,
        default=0,
        help="Maximum number of pages to scan (0 = scan entire ADF stack).",
    )
    p_scan.add_argument(
        "--length-mm",
        type=float,
        default=356.0,
        help="Maximum page capture length in mm (default: 356 = Legal).",
    )
    p_scan.add_argument("--no-auto-crop", action="store_true", help="Disable platen auto-crop.")
    p_scan.add_argument("--deskew", action="store_true", help="Enable automatic deskew.")
    p_scan.add_argument(
        "--skip-blank", action="store_true", help="Skip blank pages (useful for duplex)."
    )
    p_scan.add_argument(
        "--brightness", type=float, default=0.0, help="Brightness adjustment (-100..+100)."
    )
    p_scan.add_argument(
        "--contrast", type=float, default=0.0, help="Contrast adjustment (-100..+100)."
    )
    p_scan.add_argument(
        "--bw-method",
        default="adaptive",
        choices=("adaptive", "otsu", "fixed"),
        help="Binarization method for --mode bw (default: adaptive).",
    )
    p_scan.add_argument(
        "--bw-threshold",
        type=int,
        default=0,
        help="Manual threshold (1..254) for --mode bw --bw-method fixed.",
    )
    p_scan.add_argument("--jpeg-quality", type=int, default=92, help="JPEG quality (default: 92).")
    p_scan.add_argument("--no-overscan", action="store_true", help="Disable overscan y_ul offset.")
    p_scan.add_argument(
        "--no-rotate-180",
        action="store_true",
        help="Disable default 180-degree feed orientation correction (for top-edge-first feeding).",
    )
    p_scan.add_argument("--prefeed", action="store_true", help="Send OBJECT POSITION 0x01 prefeed.")
    p_scan.add_argument("--no-shading", action="store_true", help="Disable shading correction.")
    p_scan.add_argument(
        "--skip-calibrate",
        action="store_true",
        help="Skip CIS calibration (diagnostic only).",
    )
    p_scan.add_argument(
        "--dump-raw",
        default=None,
        help="Directory to dump raw pre-shading diagnostic buffers and PNGs.",
    )

    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args.verbose)

    try:
        if args.command == "status":
            return _cmd_status(args)
        if args.command == "calibrate":
            return _cmd_calibrate(args)
        if args.command == "scan":
            return _cmd_scan(args)
        parser.print_help()
        return 2
    except NoPaperError as exc:
        print(f"Error: {exc}. Please insert paper into the R10 feeder and try again.", file=sys.stderr)
        return 1
    except CanonR10Error as exc:
        print(f"Scanner error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

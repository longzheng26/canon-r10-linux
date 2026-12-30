#!/usr/bin/env python3
"""First-run hardware diagnostic & 1-page test scan for Canon imageFORMULA R10.

Usage:
    python3 test_scan.py                      # Auto-detect ONTOUCHLITE, 300 DPI color simplex
    python3 test_scan.py --duplex             # Test 2-sided duplex scan
    python3 test_scan.py --dpi 200 --mode gray
    python3 test_scan.py --dump-raw ./debug   # Save raw + pre-shading frames for inspection
    python3 test_scan.py --status-only        # Probe device without feeding paper
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

from canon_r10.processing import save_pages
from canon_r10.scanner import CanonR10Scanner, ScanConfig
from canon_r10.sense import CanonR10Error, NoPaperError


def main() -> int:
    p = argparse.ArgumentParser(description="Canon R10 Linux diagnostic & 1-sheet test scan")
    p.add_argument("--mount", default=None, help="Explicit ONTOUCHLITE mount path")
    p.add_argument("--dpi", type=int, default=300)
    p.add_argument("--mode", default="color", choices=("color", "gray", "bw"))
    p.add_argument("--duplex", action="store_true")
    p.add_argument("--output", "-o", default="r10_test_scan.png")
    p.add_argument("--status-only", action="store_true", help="Only query status & calibration info")
    p.add_argument("--dump-raw", default=None, help="Save raw diagnostic frames to directory")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )

    try:
        with CanonR10Scanner(mount_path=args.mount) as sc:
            inq = sc.inquiry_info
            caps = sc.capabilities
            doc = sc.status()

            print("=== Canon imageFORMULA R10 Diagnostic ===")
            print(f"Mount      : {sc.transport.mount_path}")
            print(f"Device     : {inq.vendor} {inq.product} rev {inq.revision} (fw {inq.firmware_date})")
            print(f"Max area   : {caps.max_width_1200}x{caps.max_length_1200} (1/1200 in)")
            print(f"CIS offset : {sc.cis_offset_um} um")
            print(f"Feeder     : raw=0x{doc.raw_byte:02x} has_paper={doc.has_paper} card_slot={doc.is_card_slot}")

            if args.status_only:
                return 0

            if not doc.has_paper:
                print("\n[!] No paper detected in feeder. Insert 1 sheet and re-run test_scan.py.")
                return 1

            cfg = ScanConfig(
                dpi=args.dpi,
                mode=args.mode,
                duplex=args.duplex,
                max_pages=2 if args.duplex else 1,
                auto_crop=True,
                raw_dump_dir=Path(args.dump_raw) if args.dump_raw else None,
            )

            print(f"\nRunning calibration + 1-sheet test scan ({args.dpi} DPI, {args.mode}, duplex={args.duplex})...")
            t0 = time.monotonic()
            pages = sc.scan_batch(cfg)
            dt = time.monotonic() - t0

            if not pages:
                print("No pages captured.")
                return 1

            written = save_pages([pg.image for pg in pages], args.output, dpi=args.dpi)
            print(f"\nSUCCESS! Captured {len(pages)} page(s) in {dt:.2f}s:")
            for pg, path in zip(pages, written if len(written) == len(pages) else [written[0]] * len(pages)):
                print(f"  - sheet {pg.sheet_index} ({pg.side}): {pg.width_px}x{pg.height_px} px -> {path}")
            return 0
    except NoPaperError:
        print("Feeder is empty. Insert a sheet of paper into the R10 and run again.", file=sys.stderr)
        return 1
    except CanonR10Error as exc:
        print(f"Scanner error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

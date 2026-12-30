"""Unified entry point for the standalone Canon imageFORMULA R10 Linux application.

Dispatches to:
  - Sleek Qt6 desktop GUI by default (or `r10gui`)
  - CLI (`--cli` or invoked as `r10scan`)
  - Local eSCL / AirScan bridge (`--escl` or invoked as `r10-escl`)
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def main() -> int:
    prog = Path(sys.argv[0]).name.lower()

    if prog == "r10scan" or (len(sys.argv) > 1 and sys.argv[1] == "--cli"):
        if len(sys.argv) > 1 and sys.argv[1] == "--cli":
            sys.argv = [sys.argv[0]] + sys.argv[2:]
        from canon_r10.cli import main as cli_main

        return cli_main()

    if prog == "r10-escl" or (len(sys.argv) > 1 and sys.argv[1] == "--escl"):
        if len(sys.argv) > 1 and sys.argv[1] == "--escl":
            sys.argv = [sys.argv[0]] + sys.argv[2:]
        from canon_r10.escl import main as escl_main

        return escl_main()

    # Ensure crisp HiDPI scaling across Ubuntu X11 & Wayland displays
    os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
    os.environ.setdefault("QT_AUTO_SCREEN_SCALE_FACTOR", "1")

    try:
        from canon_r10.qt_gui import main as qt_main

        return qt_main()
    except ImportError:
        from canon_r10.gui import main as tk_main

        return tk_main()


if __name__ == "__main__":
    raise SystemExit(main())

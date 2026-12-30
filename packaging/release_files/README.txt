Canon imageFORMULA R10 Linux Studio — Standalone Edition (Ubuntu x86_64)
========================================================================

Works on Ubuntu 20.04, 22.04, 24.04+ (and Ubuntu-based distros like Linux Mint
and Pop!_OS) on both AMD and Intel 64-bit CPUs. No Python, pip, venv, or sudo
required!

QUICK START
-----------
1. Extract this archive anywhere (for example, ~/Apps/CanonR10Scanner-ubuntu-x86_64).
2. Plug in your Canon imageFORMULA R10 and open its feed tray so Ubuntu mounts
   the ONTOUCHLITE volume automatically.
3. Launch the app directly:

      ./CanonR10Scanner

4. (Optional) Add "Canon R10 Scanner" to your Ubuntu Applications menu & dock,
   plus `r10gui`, `r10scan`, and `r10-escl` commands:

      ./install-desktop.sh

HIGHLIGHTS
----------
- Continuous Scan (2-Minute Auto-Feed): Click "Continuous Scan (2m Auto-Feed)"
  and simply feed sheets one by one or in small stacks. The app anticipates each
  new sheet with zero recalibration lag and resets the 2:00 idle countdown after
  every sheet until you click Stop or 2 minutes pass with an empty feeder.
- Smooth Zooming & Panning: Scroll wheel zooms smoothly under the cursor, drag
  to pan, double-click to toggle Fit Page / 100%, or use the bottom zoom bar.
- Output Folder Selector: Pick your preferred destination folder, filename
  prefix, and format (PDF, PNG, JPEG, TIFF) in the sidebar — remembered across
  restarts — with optional one-click Auto-Save when scanning finishes.
- Command-Line & SANE/AirScan included:
    ./r10scan status
    ./r10scan scan --duplex --continuous --idle-timeout 120 -o document.pdf
    ./r10-escl

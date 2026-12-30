# Canon imageFORMULA R10 — Native Linux Driver & Studio App

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

A native, rootless Linux driver, sleek Qt6 desktop studio (`CanonR10Scanner`), CLI (`r10scan`), and local eSCL/AirScan bridge (`r10-escl`) for the **Canon imageFORMULA R10** portable document scanner (`USB ID 1083:167f`).

---

## Features

- **Rootless File-IO SCSI Transport**: Talks directly to the R10's mounted `ONTOUCHLITE` FAT volume (`transfer.dat` + `INDATA.dat`) — no `sudo`, kernel modules, or detaching `usb-storage` needed. Automatically backs up and restores the 512-byte `transfer.dat` header on exit.
- **Continuous Scan (2-Minute Auto-Feed)**: Pre-calibrates once up front and continuously monitors the paper/card sensor. Insert sheets one by one or in stacks — the R10 feeds and scans immediately with zero recalibration lag, resetting a live 2:00 idle countdown after each sheet until you click **Stop** or 2 minutes elapse.
- **Sleek Qt6 Desktop Studio**:
  - Dark Studio & Light themes (1-click toggle)
  - Smooth animated cursor-anchored mouse-wheel zooming (`8%–800%`), click-drag panning, Fit Page / Fit Width / 100%, and double-click toggle
  - Live scanned page thumbnail strip (rotate `90° / 180°`, reorder, delete)
  - Persistent **Output Folder** selector, filename prefix, format picker, and optional auto-save
- **Full CIS Calibration & Flat-Field Shading**: Exact 7-step AFE offset/gain + RGB LED exposure calibration and 12-bit dark/white flat-field shading correction (cached per session), simplex & duplex front/back de-interleaving, native `180°` bottom-edge-first feed orientation fix, and factory EEPROM CIS vertical offset alignment.
- **Multi-Format Export & Post-Processing**: Multi-page **PDF**, **TIFF**, **PNG**, and **JPEG** with auto-crop, auto-deskew, blank-page skip, adaptive/Otsu B&W binarization, and brightness/contrast sliders.
- **SANE / GNOME Document Scanner Bridge**: Built-in local eSCL (AirScan) HTTP + Avahi mDNS bridge (`r10-escl`).

---

## Download & Run (Ubuntu AppImage — Recommended)

Download **`CanonR10Scanner-0.2.0-x86_64.AppImage`** from [GitHub Releases](https://github.com/longzheng26/canon-r10-linux/releases) (works on **Ubuntu 20.04, 22.04, 24.04+**, Linux Mint, and Pop!_OS on both **AMD and Intel x86_64** CPUs — no Python, pip, venv, or `sudo` needed):

1. Plug in your Canon imageFORMULA R10 and open its feed tray so Ubuntu mounts the `ONTOUCHLITE` volume automatically.
2. Mark the AppImage executable and run it:

```bash
chmod +x CanonR10Scanner-0.2.0-x86_64.AppImage
./CanonR10Scanner-0.2.0-x86_64.AppImage
```

*(Or right-click the file → **Properties** → **Permissions** → **Executable as Program**, then double-click it.)*

The same single AppImage also exposes the CLI and eSCL bridge:

```bash
./CanonR10Scanner-0.2.0-x86_64.AppImage --cli status
./CanonR10Scanner-0.2.0-x86_64.AppImage --cli scan --duplex --continuous --idle-timeout 120 -o batch.pdf
./CanonR10Scanner-0.2.0-x86_64.AppImage --escl
```

---

## Install from Source

```bash
git clone https://github.com/longzheng26/canon-r10-linux.git
cd canon-r10-linux
./install.sh
# Optional: install Qt6 studio GUI dependencies inside the venv
.venv/bin/pip install "PySide6-Essentials>=6.6"
```

Run tests (no hardware required — uses a full mock R10 firmware transport):

```bash
python3 -m unittest discover -s tests -v
```

---

## CLI Usage (`r10scan`)

```bash
# Check scanner status, EEPROM CIS offset, and live paper sensor
r10scan status

# Scan an entire ADF stack in color at 300 DPI to a multi-page PDF
r10scan scan -o document.pdf

# Continuous scan: keep anticipating & feeding sheets until Ctrl+C or 2-minute idle timeout
r10scan scan --continuous --idle-timeout 120 --duplex --skip-blank -o batch.pdf

# Crisp black-and-white text scan at 200 DPI
r10scan scan --dpi 200 --mode bw -o receipt.png
```

---

## License

Licensed under the [MIT License](LICENSE).

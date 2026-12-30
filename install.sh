#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${APP_DIR}/.venv"
BIN_DIR="${HOME}/.local/bin"
DESKTOP_DIR="${HOME}/.local/share/applications"

echo "=== Installing Canon imageFORMULA R10 Linux Scanner ==="
echo "Install directory: ${APP_DIR}"

if ! command -v python3 >/dev/null 2>&1; then
    echo "Error: python3 is required." >&2
    exit 1
fi

install_mode="venv"

# Recreate broken/partial venv if pip is missing
if [ -d "${VENV_DIR}" ] && [ ! -x "${VENV_DIR}/bin/pip" ]; then
    echo "Removing incomplete virtual environment at ${VENV_DIR}..."
    rm -rf "${VENV_DIR}"
fi

if [ ! -x "${VENV_DIR}/bin/pip" ]; then
    echo "Creating Python virtual environment at ${VENV_DIR}..."
    if ! python3 -m venv --system-site-packages "${VENV_DIR}"; then
        rm -rf "${VENV_DIR}"
        echo ""
        echo "Warning: 'python3 -m venv' failed (on Debian/Ubuntu, install: sudo apt install python3-venv)."
        if python3 -m pip --version >/dev/null 2>&1; then
            echo "Falling back to user-level pip install..."
            install_mode="user-pip"
        elif python3 -c "import numpy, PIL" >/dev/null 2>&1; then
            echo "System numpy & Pillow detected; installing wrapper scripts without venv..."
            install_mode="wrappers"
        else
            echo "Error: Neither python3-venv nor pip is available." >&2
            echo "Install them with:" >&2
            echo "  Ubuntu/Debian/Mint : sudo apt install python3-venv python3-tk" >&2
            echo "  Fedora             : sudo dnf install python3-pip python3-tkinter" >&2
            echo "  Arch Linux         : sudo pacman -S python-pip tk" >&2
            exit 1
        fi
    fi
fi

mkdir -p "${BIN_DIR}"

if [ "${install_mode}" = "venv" ]; then
    echo "Installing dependencies (numpy, Pillow) and canon-r10-linux into .venv..."
    "${VENV_DIR}/bin/python3" -m pip install --upgrade pip >/dev/null 2>&1 || true
    "${VENV_DIR}/bin/python3" -m pip install -e "${APP_DIR}"
    ln -sf "${VENV_DIR}/bin/r10scan" "${BIN_DIR}/r10scan"
    ln -sf "${VENV_DIR}/bin/r10gui" "${BIN_DIR}/r10gui"
    ln -sf "${VENV_DIR}/bin/r10-escl" "${BIN_DIR}/r10-escl"
    PYTHON_RUN="${VENV_DIR}/bin/python3"
elif [ "${install_mode}" = "user-pip" ]; then
    python3 -m pip install --user --break-system-packages -e "${APP_DIR}" 2>/dev/null \
        || python3 -m pip install --user -e "${APP_DIR}"
    PYTHON_RUN="python3"
else
    for pair in "r10scan:canon_r10.cli" "r10gui:canon_r10.gui" "r10-escl:canon_r10.escl"; do
        name="${pair%%:*}"
        mod="${pair##*:}"
        cat > "${BIN_DIR}/${name}" <<EOF
#!/usr/bin/env bash
PYTHONPATH="${APP_DIR}\${PYTHONPATH:+:\$PYTHONPATH}" exec python3 -m ${mod} "\$@"
EOF
        chmod +x "${BIN_DIR}/${name}"
    done
    PYTHON_RUN="python3"
fi

mkdir -p "${DESKTOP_DIR}"
cat > "${DESKTOP_DIR}/canon-r10-scanner.desktop" <<EOF
[Desktop Entry]
Name=Canon R10 Scanner
Comment=Native Linux scanner app for Canon imageFORMULA R10
Exec=${BIN_DIR}/r10gui
Icon=scanner
Terminal=false
Type=Application
Categories=Graphics;Scanning;Office;
EOF

echo ""
echo "Installation complete! (mode: ${install_mode})"
echo "Commands installed to ${BIN_DIR}:"
echo "  r10scan   - Command-line scanner (status, calibrate, scan)"
echo "  r10gui    - Native desktop GUI (also added to your Applications menu)"
echo "  r10-escl  - Local eSCL/AirScan bridge for GNOME Document Scanner / sane-airscan"
echo ""
if [[ ":${PATH}:" != *":${BIN_DIR}:"* ]]; then
    echo "Note: Add ~/.local/bin to your PATH if not already present:"
    echo '  export PATH="$HOME/.local/bin:$PATH"'
fi
echo ""
echo "Quick test (with the R10 plugged in and ONTOUCHLITE mounted):"
echo "  ${PYTHON_RUN} ${APP_DIR}/test_scan.py --status-only"
echo "  ${PYTHON_RUN} ${APP_DIR}/test_scan.py"

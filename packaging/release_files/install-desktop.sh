#!/usr/bin/env bash
set -euo pipefail

APP_ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
DESKTOP_DIR="${HOME}/.local/share/applications"
ICON_DIR="${HOME}/.local/share/icons/hicolor/scalable/apps"

mkdir -p "${BIN_DIR}" "${DESKTOP_DIR}" "${ICON_DIR}"

ln -sf "${APP_ROOT}/CanonR10Scanner" "${BIN_DIR}/canon-r10-scanner"
ln -sf "${APP_ROOT}/CanonR10Scanner" "${BIN_DIR}/r10gui"
ln -sf "${APP_ROOT}/r10scan" "${BIN_DIR}/r10scan"
ln -sf "${APP_ROOT}/r10-escl" "${BIN_DIR}/r10-escl"

cp -f "${APP_ROOT}/canon-r10.svg" "${ICON_DIR}/canon-r10-scanner.svg"

cat > "${DESKTOP_DIR}/canon-r10-scanner.desktop" <<EOF
[Desktop Entry]
Name=Canon R10 Scanner
GenericName=Document Scanner
Comment=Native Linux studio for Canon imageFORMULA R10 (Simplex, Duplex, Continuous Auto-Feed)
Exec=${APP_ROOT}/CanonR10Scanner
Icon=canon-r10-scanner
Terminal=false
Type=Application
Categories=Graphics;Scanning;Office;Utility;
StartupWMClass=CanonR10Scanner-bin
EOF

update-desktop-database "${DESKTOP_DIR}" 2>/dev/null || true

echo "Installed Canon R10 Scanner desktop launcher and CLI shortcuts!"
echo "  Applications menu : Canon R10 Scanner"
echo "  Terminal commands : r10gui, r10scan, r10-escl (in ${BIN_DIR})"
if [[ ":${PATH}:" != *":${BIN_DIR}:"* ]]; then
    echo ""
    echo "Tip: Add ~/.local/bin to your PATH so commands work in any terminal:"
    echo '  echo '\''export PATH="$HOME/.local/bin:$PATH"'\'' >> ~/.bashrc && source ~/.bashrc'
fi

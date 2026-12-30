#!/usr/bin/env bash
set -euo pipefail

rm -f "${HOME}/.local/bin/canon-r10-scanner" \
      "${HOME}/.local/bin/r10gui" \
      "${HOME}/.local/bin/r10scan" \
      "${HOME}/.local/bin/r10-escl" \
      "${HOME}/.local/share/applications/canon-r10-scanner.desktop" \
      "${HOME}/.local/share/icons/hicolor/scalable/apps/canon-r10-scanner.svg"

update-desktop-database "${HOME}/.local/share/applications" 2>/dev/null || true
echo "Removed Canon R10 Scanner shortcuts and desktop entry."

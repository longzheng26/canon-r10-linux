#!/usr/bin/env bash
set -euo pipefail

# Build self-contained CanonR10Scanner Linux x86_64 bundle inside Ubuntu 20.04 (glibc 2.31)
# so it runs across Ubuntu 20.04, 22.04, 24.04+ on both AMD and Intel x86_64 systems.

export DEBIAN_FRONTEND=noninteractive

apt-get update -qq
apt-get install -y -qq --no-install-recommends \
    ca-certificates curl binutils patchelf \
    libgl1 libegl1 libxkbcommon0 libxkbcommon-x11-0 \
    libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-randr0 \
    libxcb-render-util0 libxcb-shape0 libxcb-xfixes0 libxcb-xinerama0 \
    libxcb-xkb1 libdbus-1-3 libfontconfig1 libglib2.0-0 libxi6 \
    libwayland-client0 libwayland-cursor0 libwayland-egl1

# Install uv and a portable manylinux Python 3.11 runtime (glibc 2.17/2.28 compatible)
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="/root/.local/bin:${PATH}"

uv venv --python 3.11 /opt/build-venv
# PySide6-Essentials 6.7.3 is manylinux_2_28 (works on Ubuntu 20.04 glibc 2.31+) and much smaller than full PySide6
uv pip install --python /opt/build-venv/bin/python \
    "numpy>=1.26,<2.2" \
    "Pillow>=10.0" \
    "PySide6-Essentials==6.7.3" \
    "pyinstaller>=6.10"

cd /src
/opt/build-venv/bin/pyinstaller \
    --noconfirm \
    --clean \
    --onedir \
    --name CanonR10Scanner-bin \
    --distpath /out/pyi_dist \
    --workpath /tmp/pyi_work \
    --specpath /tmp/pyi_spec \
    --add-data "/src/canon_r10/assets/canon-r10.svg:canon_r10/assets" \
    --collect-submodules canon_r10 \
    --exclude-module tkinter \
    --exclude-module PySide6.QtWebEngine \
    --exclude-module PySide6.QtWebEngineCore \
    --exclude-module PySide6.QtWebEngineWidgets \
    --exclude-module PySide6.QtMultimedia \
    --exclude-module PySide6.QtMultimediaWidgets \
    --exclude-module PySide6.Qt3DCore \
    --exclude-module PySide6.Qt3DRender \
    --exclude-module PySide6.QtQml \
    --exclude-module PySide6.QtQuick \
    --exclude-module PySide6.QtSql \
    --exclude-module PySide6.QtNetwork \
    --exclude-module PySide6.QtPrintSupport \
    --exclude-module PySide6.QtTest \
    --exclude-module PySide6.QtXml \
    --exclude-module PySide6.QtOpenGL \
    --exclude-module PySide6.QtOpenGLWidgets \
    /src/canon_r10/app.py

# Prune host-ABI-sensitive system libraries so host AMD/Intel Mesa/GL/Wayland/X11/glibc are used cleanly
INTERNAL="/out/pyi_dist/CanonR10Scanner-bin/_internal"
for pat in \
    "libc.so*" "libm.so*" "libdl.so*" "libpthread.so*" "librt.so*" \
    "libGL.so*" "libGLX.so*" "libEGL.so*" "libGLdispatch.so*" "libdrm.so*" \
    "libX11.so*" "libxcb.so*" "libwayland-*.so*" \
    "libfontconfig.so*" "libfreetype.so*" "libglib-2.0.so*" "libgobject-2.0.so*" \
    "libdbus-1.so*" "libstdc++.so*" "libgcc_s.so*"
do
    find "${INTERNAL}" -maxdepth 2 -name "${pat}" -delete 2>/dev/null || true
done

# Trim unused Qt6 translation/qml/sql/network plugins if any snuck in
QT_PLUGINS="${INTERNAL}/PySide6/Qt/plugins"
if [ -d "${QT_PLUGINS}" ]; then
    rm -rf "${QT_PLUGINS}/sqldrivers" "${QT_PLUGINS}/networkinformation" \
           "${QT_PLUGINS}/tls" "${QT_PLUGINS}/generic" "${QT_PLUGINS}/egldeviceintegrations" 2>/dev/null || true
fi
rm -rf "${INTERNAL}/PySide6/Qt/translations" "${INTERNAL}/PySide6/Qt/qml" 2>/dev/null || true

# Check max GLIBC version required by main executable and libpython
echo "=== Max GLIBC symbols in CanonR10Scanner-bin ==="
objdump -T /out/pyi_dist/CanonR10Scanner-bin/CanonR10Scanner-bin | grep -oE 'GLIBC_[0-9]+\.[0-9]+' | sort -uV | tail -n 5 || true
echo "=== Build inside Ubuntu 20.04 complete ==="

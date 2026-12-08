#!/bin/bash
# Nova on macOS 10.15 Catalina (an Intel Mac whose last macOS that is).  Two things stand in the way there:
#  - Qt 6.5 and later cannot run on 10.15 (QtCore refuses it, and macOS 10.15's Objective-C runtime cannot load
#    what Qt >= 6.5 is built with), and PySide6 6.4.3, the last that runs, crashes on Python 3.12, which Nova and
#    PyAV need.  Qt's own fixes for Python 3.12 (PySide 6.6) are backported onto PySide 6.4.3's two runtime
#    libraries: tools/catalina/pyside-6.4.3-python-3.12.patch; this script builds those two libraries from Qt's
#    source tarball with that patch and puts them over the wheel's.
#  - the av wheel is built for macOS 11: PyAV is built from source against FFmpeg 9 (built here, with
#    VideoToolbox and x264), and PyAudio against PortAudio (built here).
# Nothing needs root: everything is built into $NOVA_DEPS (default ~/nova-deps); the venv is Nova's.
#
#   cd nova && python3.12 -m venv venv && . venv/bin/activate && tools/catalina/macos-catalina.sh
#
# Needs Xcode's Command Line Tools (xcode-select --install) and Python 3.12: MacPorts' python312, as
# docs/macos-catalina.md says, or uv's.  With MacPorts' Python, PyAudio links MacPorts' PortAudio where that port is
# installed (its Python links with /opt/local/lib first); the PortAudio built here is for a Python from elsewhere.
# About 15 minutes on a 4-core Mac of 2012; 1 GB in $NOVA_DEPS.  Running it again skips what is done.
set -euo pipefail
NOVA=$(cd "$(dirname "$0")/../.." && pwd)
D=${NOVA_DEPS:-$HOME/nova-deps}
S=$D/src
PY=$(command -v python)
PIP="$PY -m pip"
J=$(sysctl -n hw.ncpu)
export MACOSX_DEPLOYMENT_TARGET=10.15
export PATH=$D/bin:$PATH
export PKG_CONFIG=$D/bin/pkg-config PKG_CONFIG_PATH=$D/lib/pkgconfig

say() { echo "== $(date +%H:%M:%S) $*"; }
fetch() { [ -s "$S/$2" ] || curl -fsSL -o "$S/$2" "$1"; }
unpack() { rm -rf "${S:?}/$2"; mkdir "$S/$2"; tar xf "$S/$1" -C "$S/$2" --strip-components 1; cd "$S/$2"; }

[ "$(uname)" = Darwin ] || { echo "this is for macOS"; exit 1; }
"$PY" -c 'import sys; sys.exit(sys.version_info[:2] != (3, 12) or sys.prefix == sys.base_prefix)' || {
    echo "activate Nova's venv of Python 3.12 first (python3.12 -m venv venv && . venv/bin/activate)"; exit 1; }
xcode-select -p >/dev/null 2>&1 || { echo "Xcode's Command Line Tools are missing: xcode-select --install"; exit 1; }
mkdir -p "$D/bin" "$S"

# ---- tools for the build: pkg-config (a wheel), NASM
$PIP install -q -U pip
if [ ! -x "$D/bin/pkg-config" ]; then
    say pkg-config
    $PIP install -q pkgconf
    # the wheel's program itself, not its Python wrapper: pip builds PyAV in an isolated environment, where the
    # wrapper's Python cannot import the wrapper's own package
    cp "$("$PY" -c 'import os, pkgconf; print(os.path.join(os.path.dirname(pkgconf.__file__), ".bin", "pkgconf"))')" "$D/bin/pkg-config"
fi
if [ ! -x "$D/bin/nasm" ]; then
    say NASM
    fetch https://www.nasm.us/pub/nasm/releasebuilds/2.16.03/nasm-2.16.03.tar.xz nasm.tar.xz
    unpack nasm.tar.xz nasm
    ./configure --prefix="$D" >/dev/null
    make -j"$J" >/dev/null 2>&1
    make install >/dev/null
fi

# ---- libraries: x264, PortAudio, FFmpeg 9.0.2
if [ ! -f "$D/lib/libx264.dylib" ]; then
    say x264
    fetch https://code.videolan.org/videolan/x264/-/archive/stable/x264-stable.tar.bz2 x264.tar.bz2
    unpack x264.tar.bz2 x264
    ./configure --prefix="$D" --enable-shared --disable-cli >/dev/null
    make -j"$J" >/dev/null 2>&1
    make install >/dev/null
fi
if [ ! -f "$D/lib/libportaudio.dylib" ]; then
    say PortAudio
    fetch https://files.portaudio.com/archives/pa_stable_v190700_20210406.tgz portaudio.tgz
    unpack portaudio.tgz portaudio
    ./configure --prefix="$D" --disable-mac-universal >/dev/null
    make -j"$J" >/dev/null 2>&1
    make install >/dev/null
    cp include/pa_mac_core.h "$D/include/"       # PyAudio includes it; PortAudio's make install does not copy it
fi
if [ ! -f "$D/lib/libavcodec.dylib" ]; then
    say "FFmpeg 9.0.2 (the longest step)"
    fetch https://ffmpeg.org/releases/ffmpeg-9.0.2.tar.xz ffmpeg.tar.xz
    unpack ffmpeg.tar.xz ffmpeg
    ./configure --prefix="$D" --enable-shared --disable-static --enable-gpl --enable-libx264 \
        --enable-videotoolbox --enable-audiotoolbox --disable-doc --extra-ldflags="-Wl,-rpath,$D/lib" >/dev/null
    make -j"$J" >/dev/null 2>&1
    make install >/dev/null
fi

# ---- Nova's packages: PySide6 6.4.3 (its wheels say Python < 3.12: the two libraries below are what makes 3.12
#      work), PyAV and PyAudio from source, the rest as requirements.txt pins them
say "Python packages"
cd "$NOVA"
$PIP install -q --ignore-requires-python PySide6_Essentials==6.4.3 shiboken6==6.4.3
grep -v -E "^(PySide6_Essentials|shiboken6|av|PyAudio)[=>]" requirements.txt > "$D/requirements-catalina.txt"
$PIP install -q -r "$D/requirements-catalina.txt"
$PIP install -q --no-binary av "$(grep -E '^av[=>]' requirements.txt)"
CFLAGS="-I$D/include" LDFLAGS="-L$D/lib" $PIP install -q --no-binary pyaudio "$(grep -E '^PyAudio[=>]' requirements.txt)"

# ---- PySide 6.4.3's runtime libraries with Qt's Python 3.12 fixes (built once; put over the wheel's every time, since
#      a reinstalled wheel brings its own back)
SITE=$("$PY" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')
B=$S/pyside-build
if [ ! -f "$B/libpyside6.abi3.6.4.dylib" ]; then
    say "PySide 6.4.3 runtime for Python 3.12"
    fetch https://download.qt.io/official_releases/QtForPython/pyside6/PySide6-6.4.3-src/pyside-setup-everywhere-src-6.4.3.tar.xz pyside.tar.xz
    echo "ab344f369eb949354f1069ce24962be5a5f03b93b27da081e3a01e5bc3581d4e  $S/pyside.tar.xz" | shasum -a 256 -c - >/dev/null
    unpack pyside.tar.xz pyside
    patch -p1 -s < "$NOVA/tools/catalina/pyside-6.4.3-python-3.12.patch"
    # Qt 6.4.3's headers (QtCore's, private ones included) come from Qt's own archive, through aqtinstall
    if [ ! -d "$D/qt/6.4.3/macos/lib/QtCore.framework/Headers" ]; then
        "$PY" -m venv "$D/aqt"
        "$D/aqt/bin/python" -m pip install -q aqtinstall
        "$D/aqt/bin/aqt" install-qt mac desktop 6.4.3 clang_64 --archives qtbase -O "$D/qt" >/dev/null
    fi
    # the venv's Python: its headers, its NumPy (NumPy support in libshiboken), its setuptools (PySide's embedding step)
    rm -rf "$B"
    "$NOVA/tools/catalina/build-pyside-runtime.sh" "$S/pyside" "$PY" "$D/qt/6.4.3/macos" "$B" >/dev/null
fi
cp "$B/libshiboken6.abi3.6.4.dylib" "$SITE/shiboken6/"
cp "$B/libpyside6.abi3.6.4.dylib" "$SITE/PySide6/"
"$PY" -c 'import av, pyaudio; from PySide6 import QtCore; print("Nova can start: Qt", QtCore.qVersion(), "/ FFmpeg", av.ffmpeg_version_info)'
say done

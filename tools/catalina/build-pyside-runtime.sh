#!/bin/bash
# Builds PySide6 6.4.3's two runtime libraries, libshiboken6 and libpyside6, from Qt's source with
# pyside-6.4.3-python-3.12.patch applied, the way the 6.4.3 wheels have them: limited API 3.6 (abi3), Qt prefix
# "Qt" for libpyside.  They take the place of the wheel's two files; the wheel's modules (QtCore.abi3.so, ...) stay
# as they are.  NumPy support in libshiboken when PYTHON has NumPy: built against NumPy 2's headers it works with
# NumPy 1.x and 2.x (the wheel's was built against 1.x and warns under 2).  macos-catalina.sh calls it; it also
# builds on Linux (where Nova's tests were run with its result).
#
#   build-pyside-runtime.sh SRC PYTHON QTPREFIX OUT
#     SRC       pyside-setup 6.4.3 with the patch applied
#     PYTHON    the Python 3.12 the libraries are for (its headers, NumPy; setuptools for PySide's embedding step)
#     QTPREFIX  Qt 6.4.3 with its headers (aqtinstall: .../6.4.3/macos or .../6.4.3/gcc_64)
#     OUT       build folder; the two libraries end up in OUT/
set -euo pipefail
SRC=$(cd "$1" && pwd); PY=$2; QT=$(cd "$3" && pwd); OUT=$(mkdir -p "$4" && cd "$4" && pwd)
SBK=$SRC/sources/shiboken6/libshiboken
LPS=$SRC/sources/pyside6/libpyside
PYINC=$("$PY" -c 'import sysconfig; print(sysconfig.get_paths()["include"])')
PYV=$("$PY" -c 'import sys; print(*sys.version_info[:3])')
JOBS=$(getconf _NPROCESSORS_ONLN)
CXX=${CXX:-c++}
case "$(uname)" in
    Darwin) MAC=1; SO_SBK=libshiboken6.abi3.6.4.dylib; SO_PS=libpyside6.abi3.6.4.dylib
            : "${MACOSX_DEPLOYMENT_TARGET:=10.14}"; export MACOSX_DEPLOYMENT_TARGET
            ARCH="-arch x86_64"; QTINC_CORE="$QT/lib/QtCore.framework/Headers"
            QTINC="-F$QT/lib -I$QTINC_CORE -I$QTINC_CORE/6.4.3 -I$QTINC_CORE/6.4.3/QtCore" ;;
    *)      MAC=0; SO_SBK=libshiboken6.abi3.so.6.4; SO_PS=libpyside6.abi3.so.6.4; ARCH=""
            QTINC="-I$QT/include -I$QT/include/QtCore -I$QT/include/QtCore/6.4.3 -I$QT/include/QtCore/6.4.3/QtCore" ;;
esac
NPINC=$("$PY" -c 'import numpy; print(numpy.get_include())' 2>/dev/null || true)
NUMPY=""; [ -n "$NPINC" ] && NUMPY="-DHAVE_NUMPY -DNPY_NO_DEPRECATED_API=NPY_1_7_API_VERSION -I$NPINC"
echo "NumPy: ${NPINC:-none}"
FLAGS="$ARCH -std=c++17 -O2 -DNDEBUG -fPIC -fvisibility=hidden -DPy_LIMITED_API=0x03060000 -Wno-deprecated-declarations"

# ---- libshiboken
mkdir -p "$OUT/sbk/embed" "$OUT/sbk/obj/signature"
read -r MA MI PA <<< "$PYV"
sed -e 's/@shiboken_MAJOR_VERSION@/6/; s/@shiboken_MINOR_VERSION@/4/; s/@shiboken_MICRO_VERSION@/3/' \
    -e "s/@PYTHON_VERSION_MAJOR@/$MA/; s/@PYTHON_VERSION_MINOR@/$MI/; s/@PYTHON_VERSION_PATCH@/$PA/" \
    "$SBK/sbkversion.h.in" > "$OUT/sbk/sbkversion.h"
cp "$SBK/embed/signature_bootstrap.py" "$OUT/sbk/embed/"
"$PY" -E "$SBK/embed/embedding_generator.py" --cmake-dir "$OUT/sbk/embed" --use-pyc false --quiet
SBK_SRC="basewrapper debugfreehook gilstate helper sbkarrayconverter sbkcontainer sbkconverter sbkenum sbkerrors
sbkfeature_base sbkmodule sbknumpy sbkcppstring sbkstring sbkstaticstrings sbktypefactory bindingmanager
threadstatesaver shibokenbuffer pep384impl voidptr bufferprocs_py37 signature/signature signature/signature_globals
signature/signature_extend signature/signature_helper"
# (xargs -n 1 + $1, not -I: BSD xargs leaves a replaced argument longer than 255 bytes empty)
printf '%s\n' $SBK_SRC | xargs -P "$JOBS" -n 1 sh -c \
    "$CXX $FLAGS $NUMPY -DBUILD_LIBSHIBOKEN -I$SBK -I$OUT/sbk -I$OUT/sbk/embed -I$PYINC -c $SBK/\$1.cpp -o $OUT/sbk/obj/\$1.o" sh
OBJS=$(for s in $SBK_SRC; do echo "$OUT/sbk/obj/$s.o"; done)
if [ $MAC = 1 ]; then
    $CXX $ARCH -dynamiclib -undefined dynamic_lookup -install_name @rpath/$SO_SBK \
        -compatibility_version 6.4 -current_version 6.4.3 -Wl,-rpath,@loader_path $OBJS -o "$OUT/$SO_SBK"
else
    $CXX -shared -Wl,-soname,$SO_SBK $OBJS -o "$OUT/$SO_SBK"
fi
echo "built $OUT/$SO_SBK"

# ---- libpyside
mkdir -p "$OUT/ps/obj"
RCC=$QT/libexec/rcc; [ -x "$RCC" ] || RCC=$QT/bin/rcc
LD_LIBRARY_PATH="$QT/lib" DYLD_FRAMEWORK_PATH="$QT/lib" "$RCC" --name libpyside "$LPS/libpyside.qrc" -o "$OUT/ps/qrc_libpyside.cpp"
PS_SRC="class_property dynamicqmetaobject feature_select signalmanager globalreceiverv2 pysideclassdecorator
pysideclassinfo pysideqenum pysidemetafunction pysidesignal pysideslot pysideproperty pysideqflags pysideweakref
pyside pyside_numpy pysidestaticstrings qobjectconnect"
printf '%s\n' $PS_SRC | xargs -P "$JOBS" -n 1 sh -c \
    "$CXX $FLAGS -DBUILD_LIBPYSIDE -DQT_LEAN_HEADERS=1 '-DPYSIDE_QT_CONF_PREFIX=\"Qt\"' -I$LPS -I$SBK -I$OUT/sbk -I$PYINC $QTINC -c $LPS/\$1.cpp -o $OUT/ps/obj/\$1.o" sh
$CXX $FLAGS $QTINC -c "$OUT/ps/qrc_libpyside.cpp" -o "$OUT/ps/obj/qrc_libpyside.o"
POBJS=$(for s in $PS_SRC qrc_libpyside; do echo "$OUT/ps/obj/$s.o"; done)
if [ $MAC = 1 ]; then
    $CXX $ARCH -dynamiclib -undefined dynamic_lookup -install_name @rpath/$SO_PS \
        -compatibility_version 6.4 -current_version 6.4.3 $POBJS -F"$QT/lib" -framework QtCore \
        "$OUT/$SO_SBK" -Wl,-rpath,@loader_path -Wl,-rpath,@loader_path/Qt/lib -o "$OUT/$SO_PS"
else
    $CXX -shared -Wl,-soname,$SO_PS $POBJS -L"$QT/lib" -lQt6Core "$OUT/$SO_SBK" -o "$OUT/$SO_PS"
fi
echo "built $OUT/$SO_PS"

#!/usr/bin/env bash
# Build the libcamera Python bindings (needed by picamera2) for the Python 3.14 venv.
# libcamera itself is already installed in /usr/local (raspberrypi fork, built for the Pi 5 PiSP);
# this compiles only the same source again against Python 3.14 and installs just the Python module
# into the venv (meson install tag "python-runtime"), so no sudo is needed.
# Requires: sudo apt install python3.14-dev
set -euo pipefail
VENV=${VENV:-$HOME/venvs/edge}
SRC=${SRC:-$HOME/build/libcamera}
BUILD=$SRC/build-py314
SITE=$("$VENV/bin/python" -c 'import sysconfig; print(sysconfig.get_paths()["platlib"])')

"$VENV/bin/pip" install -q pybind11 pyyaml jinja2 ply  # meson runs the venv python for code generation
export PATH="$VENV/bin:$PATH"   # so meson finds the venv python and pybind11-config

cd "$SRC"
cat > /tmp/libcamera-py314.ini <<EOF
[binaries]
python3 = '$VENV/bin/python'
EOF
[[ -d $BUILD ]] || meson setup "$BUILD" --native-file /tmp/libcamera-py314.ini --buildtype=release \
  -Dpipelines=rpi/vc4,rpi/pisp -Dipas=rpi/vc4,rpi/pisp -Dv4l2=disabled -Dgstreamer=disabled \
  -Dpycamera=enabled -Dpython.platlibdir="$SITE" -Dpython.purelibdir="$SITE" \
  -Dtest=false -Dlc-compliance=disabled -Dcam=disabled -Dqcam=disabled -Ddocumentation=disabled
ninja -C "$BUILD" -j3
meson install -C "$BUILD" --tags python-runtime --no-rebuild
LD_LIBRARY_PATH=/usr/local/lib/aarch64-linux-gnu "$VENV/bin/python" -c \
  "import libcamera; cm = libcamera.CameraManager.singleton(); print('libcamera (py3.14) OK, cameras:', [c.id for c in cm.cameras])"
# The compiled extension is not tagged python-runtime, so copy it explicitly.
cp "$BUILD"/src/py/libcamera/_libcamera.cpython-*.so "$SITE/libcamera/"

#!/usr/bin/env bash
# Builds the transcribe.cpp engine (Vulkan when the toolchain is present, always with CPU)
# into <install dir>/gpu. Separate from scripts/build-gpu.sh so a failure here cannot
# remove the existing whisper.cpp / parakeet.cpp engine.
#   scripts/build-transcribe.sh [INSTALL_DIR]
# Needs: git, cmake, a C++ compiler, make or ninja. Vulkan also needs glslc and Vulkan headers.
# Runs as your user; no sudo.
set -euo pipefail
SRC="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
DATA="${1:-${XDG_DATA_HOME:-$HOME/.local/share}/gnome-voice-typing}"
# transcribe.cpp (MIT) pinned to the 0.6.0 commit that added Cohere Transcribe 2.
TRANSCRIBE_REPO=https://github.com/handy-computer/transcribe.cpp
TRANSCRIBE_COMMIT=fcdf11ce393741db1bf7a84c9d3b6d74c6684866
BUILD="${GVT_BUILD_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/gnome-voice-typing/build}"
JOBS="${GVT_JOBS:-$(nproc 2>/dev/null || echo 4)}"
# Prefer g++. On some machines /usr/bin/c++ is clang and cannot see gcc's libstdc++.
CXX="${CXX:-}"
if [ -z "$CXX" ]; then command -v g++ >/dev/null && CXX=g++ || CXX=c++; fi
CC="${CC:-}"
if [ -z "$CC" ]; then command -v gcc >/dev/null && CC=gcc || CC=cc; fi
# ggml's Vulkan shader tool is a nested CMake project and reads CC/CXX from the environment.
export CC CXX
for c in git cmake "$CXX"; do command -v "$c" >/dev/null || { echo "build-transcribe: missing '$c'" >&2; exit 2; }; done
command -v ninja >/dev/null || command -v make >/dev/null || { echo "build-transcribe: missing 'make' or 'ninja'" >&2; exit 2; }
GPUSRC="$SRC/src/gpu"; [ -f "$GPUSRC/transcribe_shim.cpp" ] || GPUSRC="$SRC/gpu"
VULKAN=OFF
if command -v glslc >/dev/null && { [ -f /usr/include/vulkan/vulkan.h ] || pkg-config --exists vulkan 2>/dev/null; }; then
  VULKAN=ON
else
  echo "build-transcribe: glslc or Vulkan headers not found; building the CPU engine only." >&2
  echo "build-transcribe: install the graphics-card build packages and run this again for Vulkan." >&2
fi
echo "GVT_PROGRESS:0:Fetching Transcribe engine source…"
mkdir -p "$BUILD/transcribe.cpp" "$DATA/gpu/transcribe"
cd "$BUILD/transcribe.cpp"
if [ "$(git rev-parse HEAD 2>/dev/null || true)" != "$TRANSCRIBE_COMMIT" ]; then
  [ -d .git ] || git init -q .
  git fetch -q --depth 1 "$TRANSCRIBE_REPO" "$TRANSCRIBE_COMMIT"
  git checkout -q --force FETCH_HEAD
fi
[ "$(git rev-parse HEAD)" = "$TRANSCRIBE_COMMIT" ] || { echo "build-transcribe: unexpected source commit" >&2; exit 3; }
GEN=(); command -v ninja >/dev/null && GEN=(-G Ninja)
echo "GVT_PROGRESS:10:Configuring Transcribe engine…"
cmake -S . -B build "${GEN[@]}" -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_C_COMPILER="$CC" -DCMAKE_CXX_COMPILER="$CXX" \
  -DTRANSCRIBE_VULKAN="$VULKAN" -DTRANSCRIBE_METAL=OFF -DTRANSCRIBE_CUDA=OFF -DTRANSCRIBE_HIP=OFF \
  -DTRANSCRIBE_BUILD_SHARED=ON -DTRANSCRIBE_GGML_BACKEND_DL=ON \
  -DTRANSCRIBE_BUILD_TESTS=OFF -DTRANSCRIBE_BUILD_EXAMPLES=OFF -DTRANSCRIBE_BUILD_TOOLS=OFF \
  -DCMAKE_BUILD_WITH_INSTALL_RPATH=ON -DCMAKE_INSTALL_RPATH='$ORIGIN' \
  >"$BUILD/transcribe-cmake.log" 2>&1 || { tail -40 "$BUILD/transcribe-cmake.log" >&2; exit 4; }
echo "GVT_PROGRESS:20:Compiling Transcribe engine (this stage can take several minutes)…"
cmake --build build -j "$JOBS" --config Release >"$BUILD/transcribe-build.log" 2>&1 || { tail -50 "$BUILD/transcribe-build.log" >&2; exit 5; }
echo "GVT_PROGRESS:90:Installing Transcribe engine…"
rm -f "$DATA"/gpu/transcribe/lib*.so* "$DATA"/gpu/transcribe/*ggml*.so* "$DATA"/gpu/libtranscribeshim.so
find build -name 'libtranscribe.so*' -o -name 'libggml*.so*' -o -name 'ggml-*.so' | while read -r f; do cp -a "$f" "$DATA/gpu/transcribe/"; done
# Dynamic backend modules are sometimes named without the lib prefix and live next to the library.
find build -type f -name '*.so' | while read -r f; do
  case "$(basename "$f")" in
    libtranscribe.so*|libggml*.so*|ggml-*.so) cp -a "$f" "$DATA/gpu/transcribe/";;
  esac
done
ls "$DATA/gpu/transcribe"/libtranscribe.so* >/dev/null
"$CXX" -O2 -shared -fPIC -std=c++17 -I include "$GPUSRC/transcribe_shim.cpp" -o "$DATA/gpu/libtranscribeshim.so" \
  -L "$DATA/gpu/transcribe" -ltranscribe -Wl,-rpath,'$ORIGIN/transcribe' -Wl,-rpath-link,"$DATA/gpu/transcribe" \
  >"$BUILD/transcribe-shim.log" 2>&1 || { cat "$BUILD/transcribe-shim.log" >&2; exit 6; }
[ "$GPUSRC/transcribe_backend.py" -ef "$DATA/gpu/transcribe_backend.py" ] || cp "$GPUSRC/transcribe_backend.py" "$DATA/gpu/transcribe_backend.py"
cp LICENSE "$DATA/gpu/LICENSE.transcribe.cpp" 2>/dev/null || true
python3 - "$DATA/gpu/transcribe/build.json" "$VULKAN" <<'PY'
import json, sys
json.dump({"vulkan": sys.argv[2] == "ON", "commit": "fcdf11ce393741db1bf7a84c9d3b6d74c6684866"}, open(sys.argv[1], "w"))
PY
echo "GVT_PROGRESS:95:Checking the Transcribe engine…"
PYBIN="$DATA/venv/bin/python"; [ -x "$PYBIN" ] || PYBIN=python3
"$PYBIN" "$DATA/gpu/transcribe_backend.py" --probe >"$BUILD/transcribe-probe.log" 2>&1 || { cat "$BUILD/transcribe-probe.log" >&2; exit 7; }
echo "GVT_PROGRESS:100:Transcribe engine built"
echo "build-transcribe: OK (vulkan=$VULKAN, $(find "$DATA/gpu/transcribe" -name '*.so' -o -name '*.so.*' | wc -l) libraries)"

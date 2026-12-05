#!/usr/bin/env bash
# Build the ps3recomp runtime for Android arm64 (arm64-v8a) with the Vulkan RSX backend.
# Run on Linux or WSL. Needs: git, cmake (3.20+), ninja, python3, curl, unzip.
#
#   ./build-android.sh            # everything goes in ./ps3-android
#
# Produces:
#   ps3-android/build-android/libps3recomp_runtime.a   the runtime, Android arm64
#   ps3-android/build-android/ps3recomp_boot_smoke     the synthetic boot test, Android arm64
set -euo pipefail

ROOT="$(pwd)/ps3-android"
NDK_VER=r28c
API=31
PATCH="$(cd "$(dirname "$0")" && pwd)/0001-Android-ELF-arm64-aarch64-host-fiber-switch-on-ELF-b.patch"
mkdir -p "$ROOT" && cd "$ROOT"

# 1. Android NDK
if [ ! -d "android-ndk-$NDK_VER" ]; then
  curl -sSLo ndk.zip "https://dl.google.com/android/repository/android-ndk-$NDK_VER-linux.zip"
  unzip -q ndk.zip && rm ndk.zip
fi
NDK="$ROOT/android-ndk-$NDK_VER"
TC=(-DCMAKE_TOOLCHAIN_FILE="$NDK/build/cmake/android.toolchain.cmake"
    -DANDROID_ABI=arm64-v8a -DANDROID_PLATFORM=android-$API)

# 2. Sources
[ -d ps3recomp ] || git clone https://github.com/sp00nznet/ps3recomp.git
[ -d SDL2 ] || git clone --depth 1 -b release-2.32.x https://github.com/libsdl-org/SDL.git SDL2
[ -d Vulkan-Headers ] || git clone --depth 1 https://github.com/KhronosGroup/Vulkan-Headers.git

# 3. Android patch (fiber context switch on ELF arm64, bionic thread affinity)
( cd ps3recomp
  for p in "$PATCH" "$(dirname "$PATCH")"/0002-*.patch; do
    if git apply --check "$p" 2>/dev/null; then git apply "$p"; echo "applied $(basename "$p")"
    else echo "$(basename "$p") already applied or upstream changed; check 'git status'"; fi
  done )

# 4. SDL2 for Android (cellPad / cellAudio backends)
cmake -S SDL2 -B sdl-build -G Ninja "${TC[@]}" -DCMAKE_BUILD_TYPE=Release \
  -DSDL_STATIC=OFF -DSDL_SHARED=ON -DSDL_TEST=OFF -DCMAKE_INSTALL_PREFIX="$ROOT/sdl-install"
cmake --build sdl-build && cmake --install sdl-build

# 5. ps3recomp runtime
cmake -S ps3recomp -B build-android -G Ninja "${TC[@]}" -DCMAKE_BUILD_TYPE=RelWithDebInfo \
  -DSDL2_DIR="$ROOT/sdl-install/lib/cmake/SDL2" -DCMAKE_FIND_ROOT_PATH="$ROOT/sdl-install" \
  -DPS3RECOMP_RSX_VULKAN=ON -DPS3RECOMP_VULKAN_INCLUDE_DIR="$ROOT/Vulkan-Headers/include"
cmake --build build-android

echo
echo "Done: $ROOT/build-android/libps3recomp_runtime.a"
echo "Smoke test on a rooted device or via adb (needs libSDL2.so next to it):"
echo "  adb push build-android/ps3recomp_boot_smoke build-android/smoke/smoke.elf sdl-install/lib/libSDL2.so /data/local/tmp/"
echo "  adb shell 'cd /data/local/tmp && LD_LIBRARY_PATH=. ./ps3recomp_boot_smoke smoke.elf'"

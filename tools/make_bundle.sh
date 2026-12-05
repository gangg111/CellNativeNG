#!/usr/bin/env bash
# Build bundle/: everything the CellNative converter ships besides its own code.
#
#   bundle/ps3recomp         ps3recomp at the pinned commit, with patches/0001-*.patch applied
#   bundle/sdl-android       SDL 2 for Android arm64 (libSDL2.so + headers)
#   bundle/glslang-android   glslang, static, Android arm64 (PS3 shaders -> SPIR-V on the phone)
#   bundle/vulkan-headers    Vulkan headers
#   bundle/BUNDLE_ID         what the converter records in each build
#
# Run on Linux or WSL. Needs git, cmake (3.20+), ninja and an Android NDK r28c:
#
#   ANDROID_NDK=/path/to/android-ndk-r28c tools/make_bundle.sh
#
# Sources and build trees go in ./.bundle-work (delete it afterwards if you like).
set -euo pipefail

PS3RECOMP_COMMIT=e85647a33ce5f9391788f0e3f52ab395a7fe6a89
SDL_COMMIT=2e5b9a860e69afc9fa5259c7b1f0bd52857d475e      # release-2.32.x (2.32.11)
GLSLANG_TAG=15.1.0
VULKAN_HEADERS_TAG=v1.4.369
API=31

REPO="$(cd "$(dirname "$0")/.." && pwd)"
OUT="$REPO/bundle"
WORK="$REPO/.bundle-work"
: "${ANDROID_NDK:?set ANDROID_NDK to an Android NDK r28c folder}"
TC=(-G Ninja -DCMAKE_TOOLCHAIN_FILE="$ANDROID_NDK/build/cmake/android.toolchain.cmake"
    -DANDROID_ABI=arm64-v8a -DANDROID_PLATFORM=android-$API -DCMAKE_BUILD_TYPE=Release)
STRIP="$(ls -d "$ANDROID_NDK"/toolchains/llvm/prebuilt/*/bin/llvm-strip | head -1)"
mkdir -p "$WORK" "$OUT"
cd "$WORK"

fetch() {   # fetch <dir> <url> <commit-or-tag>
    if [ ! -d "$1/.git" ]; then git clone -q "$2" "$1"; fi
    git -C "$1" fetch -q --tags origin
    git -C "$1" checkout -q --force "$3"
}

echo "== ps3recomp $PS3RECOMP_COMMIT + CellNative patch"
fetch ps3recomp https://github.com/sp00nznet/ps3recomp.git "$PS3RECOMP_COMMIT"
git -C ps3recomp clean -qfdx
for p in "$REPO"/patches/0*.patch; do git -C ps3recomp apply "$p"; done
rm -rf "$OUT/ps3recomp"
mkdir -p "$OUT/ps3recomp"
git -C ps3recomp ls-files -co --exclude-standard | grep -v '^scratch/' \
    | (cd ps3recomp && tar -cf - -T -) | tar -xf - -C "$OUT/ps3recomp"

echo "== Vulkan-Headers $VULKAN_HEADERS_TAG"
fetch Vulkan-Headers https://github.com/KhronosGroup/Vulkan-Headers.git "$VULKAN_HEADERS_TAG"
rm -rf "$OUT/vulkan-headers" && mkdir -p "$OUT/vulkan-headers"
cp -r Vulkan-Headers/include "$OUT/vulkan-headers/"

echo "== SDL $SDL_COMMIT"
fetch SDL2 https://github.com/libsdl-org/SDL.git "$SDL_COMMIT"
rm -rf sdl-build "$OUT/sdl-android"
cmake -S SDL2 -B sdl-build "${TC[@]}" -DSDL_STATIC=OFF -DSDL_SHARED=ON -DSDL_TEST=OFF \
      -DCMAKE_INSTALL_PREFIX="$OUT/sdl-android" > /dev/null
cmake --build sdl-build > /dev/null
cmake --install sdl-build > /dev/null
rm -rf "$OUT/sdl-android/share" "$OUT/sdl-android/bin"
"$STRIP" --strip-unneeded "$OUT/sdl-android/lib/libSDL2.so"

echo "== glslang $GLSLANG_TAG"
fetch glslang https://github.com/KhronosGroup/glslang.git "$GLSLANG_TAG"
rm -rf glslang-build "$OUT/glslang-android"
cmake -S glslang -B glslang-build "${TC[@]}" -DBUILD_SHARED_LIBS=OFF -DENABLE_OPT=OFF -DENABLE_HLSL=ON \
      -DENABLE_GLSLANG_BINARIES=OFF -DGLSLANG_TESTS=OFF -DBUILD_EXTERNAL=OFF \
      -DCMAKE_INSTALL_PREFIX="$OUT/glslang-android" > /dev/null
cmake --build glslang-build > /dev/null
cmake --install glslang-build > /dev/null
rm -rf "$OUT/glslang-android/bin" "$OUT/glslang-android/share"
"$STRIP" -g "$OUT"/glslang-android/lib/*.a
cp glslang/LICENSE.txt "$OUT/glslang-android/LICENSE-glslang.txt"

echo "ps3recomp-${PS3RECOMP_COMMIT:0:7}+android19;sdl-2.32;glslang-$GLSLANG_TAG;$(date +%Y%m%d)" > "$OUT/BUNDLE_ID"
echo "Done: $OUT"

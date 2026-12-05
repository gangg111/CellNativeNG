# Help wanted

CellNative converts a PS3 game you own into native Android code (static recompilation, built on
[ps3recomp](https://github.com/sp00nznet/ps3recomp)) and runs it with a runtime that stands in for the PS3's
system software, graphics chip and sound. The first game is SSX (BLUS30849) on a Galaxy Z Fold8.

**Where it stands (December 2026):** SSX boots, plays its intro at a steady 30 fps, gets through the title
screen and into its main menu. The problems below are what is in the way.

## Test a game (no programming needed)

The most useful thing anyone can do. Convert a game you own, run it, and open a **Game test report** issue
with the log. A report of a crash at boot is as useful as a success. `docs/sending-a-log.md` says how.

## Open problems

Runtime changes live in `patches/0*.patch`, diffs against a pinned ps3recomp commit: check out
ps3recomp at the commit named in `tools/make_bundle.sh`, apply the patches in order, and work there.

### 1. Render targets in 16-bit two-channel formats (graphics)

SSX's main menu computes average brightness (auto exposure) by drawing into `G8B8` colour surfaces
(pitch = width x 2) and into each mip level of an `X16` texture in turn, sampling the level above.
`libs/video/rsx_draw_engine.c` maps every surface format it does not know to RGBA8 and has no notion of a
texture whose mip levels are separate render targets, so the chain reads stale data. The picture is close
to right without it, but exposure is not. Needed: a real two-channel surface format, the X16 view of it,
and render-to-mip. A graphics capture of this frame (see docs/sending-a-log.md) shows every pass.

(Fixed in 0.6.30, to be confirmed on a phone: the green tint on this screen was the colour-grading lookup,
a 32x32x32 volume texture, sampled as its first slice only. The Vulkan backend had no 3D textures.)

### 2. GPU round trips per frame (graphics, performance)

Unbatched, the Vulkan backend submits every draw on its own and waits on a fence: about 1.6 ms a draw on
an Adreno, 100 ms a frame on SSX's menu. 0.6.30 turns on the backend's draw batching (`VK_DRAW_BATCH=1`),
which leaves one wait per flush. The `[RSX FPS]` log line prints `syncs=` per frame. Still open: each
batched draw is its own render pass with a full barrier (costly on a tile-based GPU), and render-target
readbacks to guest memory still flush. Needed: keep one render pass open across draws to the same targets.

### 3. No sound (audio)

`cellAudioInit`, `cellAudioPortOpen` (8 channels) and `cellAudioPortStart` succeed and the mixing thread
runs, but nothing is heard. With CPU profile on, the log prints `[cellAudio] peak` and rate lines once a
second, which say whether the game mixes silence or the output loses the samples. Code:
`libs/audio/cellAudio.c`.

### 4. A game thread that never rests (CPU)

SSX's "DLC" thread uses a whole core from boot on, calling `cellFsOpendir`/`cellFsReaddir` in a loop. The
log counts `opendir` calls. Either a directory listing differs from what a real console returns, or a call
it waits on never reports completion. Code: `runtime/ppu/ppu_fs.cpp`.

### 5. Missing system functions

The log lists each `UNRESOLVED NID` a game imports. For SSX: `cellSearchInitialize` and one unidentified
function (NID `0xF80E31E5`) are still answered with a fake success. Identifying NIDs and writing honest
implementations (in `libs/`) is self-contained work.

### 6. Converter speed

A full convert of SSX compiles about 28,600 translated functions and takes around two hours on a 12-thread
laptop. Ideas: a compiler cache keyed by function content, smaller translation units, distributing the build.

## Smaller things

- A scheduling model for Qualcomm Oryon cores (the NDK's clang has none; `cortex-x4` stands in).
- Translating shaders at convert time instead of on first use.
- A render-resolution option for GPU-limited scenes.

## Ground rules

See `CONTRIBUTING.md`. In short: no game content of any kind in issues or pull requests; say how you tested
a change; keep the test scripts passing.

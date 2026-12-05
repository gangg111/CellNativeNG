# CellNative

**PS3 games, recompiled to native Android code.** A Windows converter turns your own PS3 game dump into a
small per-game pack; one phone app runs every converted game, reading the game data from your dump in place.
The idea is the same as Peanuts Native for Switch games. CellNative is built on the
[ps3recomp](https://github.com/sp00nznet/ps3recomp) static recompiler.

> **Status: early and experimental.** One game has been tested. SSX (BLUS30849) boots, plays its EA Sports
> intro and reaches the "Press Start" title screen on a Galaxy Z Fold8 (Adreno 840) at about 20-30 fps.
> It is not playable yet. Expect every new game to need fixes.

## How it works

```
 PC (Windows)                                              Phone (Android, arm64, Vulkan)
 ──────────────────────────────────────────                ─────────────────────────────────────
 your dump (.iso or folder)                                CellNative app (org.cellnative.app)
   │ EBOOT decrypted (RPCS3 --decrypt)                       │ library, settings, saves, controls
   ▼                                                         ▼
 ps3recomp: PPU code ──► C++ ──► clang (NDK) ─┐            libgame.so from the pack
            SPU programs ─► C ─────────────────┼─► .cnpack ──► runtime: LV2 syscalls, HLE libraries,
 + runtime, SDL, glslang                       ┘              SPU threads, RSX ──► Vulkan
                                                             game data read from your dump on the phone
```

- **PPU code** (the main CPU) is translated ahead of time into C++ and compiled for arm64. No interpreter, no JIT.
- **SPU programs** (the helper processors) are lifted to C the same way and run as host threads.
- **System calls and system libraries** are reimplemented in the ps3recomp runtime.
- **Graphics**: RSX commands become Vulkan at run time; the game's own shaders are translated to SPIR-V
  with glslang when first used.
- No game files, keys or firmware are included or downloaded. You supply your own dump.

## Using it

**Download:** [CellNative-Setup-0.6.30.exe](releases/CellNative-Setup-0.6.30.exe) (Windows, 25 MB). Open the link and press the download button. This is an early test build; the installer is not code-signed, so Windows SmartScreen will ask before running it. Checksum in [releases/README.md](releases/README.md).

The Windows installer sets up everything else on first run: the Android NDK and SDK tools, a Java runtime,
CMake and Ninja.

1. Pick your game (`.iso` or folder) in the CellNative window and press **Convert**. A big game takes a
   while the first time; later conversions reuse what they can.
2. Connect the phone by USB (USB debugging on) and press **Send to phone**. This installs the CellNative
   app, copies the game data and adds the game to the library.
3. Play from the app. Back opens the in-game panel (frame-rate cap, overlay, on-screen controls, stop).

Making it faster: turn on **CPU profile** on the game's page, play a few minutes, then Convert again with the
phone connected: the busiest functions get full optimisation. **Maximum optimization** in the converter
compiles all of the game's code at -O2 (several hours; an overnight build).
[docs/performance.md](docs/performance.md) explains the performance lines in the log and the switches for
each optimisation.

Phone app features so far: game library with play time, per-game settings, save backup and restore, on-screen
controls (hidden automatically when a controller is used), frame-rate cap (changeable while playing),
refresh-rate choice, performance overlay, landscape that follows the phone (also on foldables), and optional
Lossless Scaling frame generation through lsfg-vk (with your own copy of Lossless Scaling).

## Building from source

The converter is Python (`cellnative.py`, with a Tk window in `cellnative_gui.py`). It expects two things
the repo does not carry:

- **`bundle/`**: ps3recomp (pinned commit + `patches/0*.patch`), SDL 2, glslang and the Vulkan headers,
  built for Android. `tools/make_bundle.sh` builds it from source (needs an Android NDK r28c). This
  script follows the steps used to build the working bundle, but has not yet been run from scratch;
  please report problems.
- **`player/classes.dex`**: the phone app's Java, compiled. `tools/build_player_dex.sh` builds it.

Then, on Windows or Linux with Python 3.12:

```
python cellnative.py setup              # downloads the NDK, SDK tools, JRE, CMake, Ninja
python cellnative.py test               # converts a built-in test title (no game needed)
python cellnative.py gui                # the converter window
```

Optional: `player/lib/` can hold the lsfg-vk Android build for frame generation; see `lsfg/README.md`.
The Windows installer (`installer/`) is NSIS and packs an embeddable Python alongside the app.

### Layout

| Path | What |
|------|------|
| `cellnative.py` | converter: ISO/EBOOT handling, ps3recomp lifting, CMake/Ninja build, pack, phone install |
| `cellnative_gui.py`, `cellnative_iso.py` | converter window; ISO 9660 reader |
| `native/` | phone-side entry point compiled into every game (`android_entry.cpp`), VFS, CMake glue |
| `player/` | the phone app: Java sources (CellNative UI + SDL's Android glue), manifest, resources |
| `patches/` | the CellNative changes to ps3recomp (arm64/Android host, SPU fixes, touch pad, idle back-off, ...) |
| `lsfg/` | lsfg-vk Android patch and the Vulkan layer shim for frame generation |
| `tools/` | bundle and dex build scripts |
| `tests/android/` | Robolectric tests for the phone app's screens and on-screen controls |
| `installer/` | NSIS installer script and the small Windows launcher |

## Contributing

Help is welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). The most useful things right now:

- **Testing other games.** Convert your own dump, play, and open an issue with the log
  (game page > Share log). Never attach game files, keys or dumps.
- **Performance.** The phone log prints per-thread CPU use every 5 s (`[cpu] ...`) and frame times (`[RSX FPS]`).
- **Graphics.** RSX-to-Vulkan translation and shader conversion in the ps3recomp runtime.
- **Missing system functions.** Logs list them as `UNRESOLVED NID 0x...`.

## Legal

CellNative is not affiliated with Sony. It contains no Sony code, firmware, keys or game data, and does not
help obtain any. Use it only with games you own and dumped yourself.

## License

MIT, see [LICENSE](LICENSE). Third-party components and their licenses: [THIRD-PARTY.md](THIRD-PARTY.md).

## Want to help?

Testers and developers are welcome: see [docs/HELP-WANTED.md](docs/HELP-WANTED.md) for the open problems and
[docs/sending-a-log.md](docs/sending-a-log.md) for how to report a test. Never share game files, keys or converted packs.

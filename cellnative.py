#!/usr/bin/env python3
"""
CellNative - turn your own PS3 game into a standalone Android app.

    CellNative.exe                                   # the window (Windows)
    python3 cellnative.py gui                        # the same window anywhere
    python3 cellnative.py setup                      # one time: download the tools
    python3 cellnative.py build  /path/to/GAME       # GAME holds PS3_GAME (decrypted EBOOT)
    python3 cellnative.py test                       # the built-in test title

The game's EBOOT must be decrypted: RPCS3 can do that (Utilities > Decrypt PS3
Binaries). Nothing else needs installing: setup downloads the Android NDK and
build tools, a Java runtime, CMake, Ninja and (on Windows) Python into the
CellNative data folder. ps3recomp, SDL2 for Android and the player app ship
with CellNative itself.
"""

import argparse
import glob
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import time
import urllib.request
import zipfile

APP_NAME = "CellNative"
APP_VERSION = "0.6.30"
PACKAGE_PREFIX = "org.cellnative.game."

# Where CellNative's own files are: next to this script, or inside the .exe.
HERE = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
FROZEN = getattr(sys, "frozen", False)
BUNDLE = os.path.join(HERE, "bundle")
IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"


def data_home():
    if os.environ.get("CELLNATIVE_HOME"):
        return os.environ["CELLNATIVE_HOME"]
    if IS_WIN:
        return os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), APP_NAME)
    return os.path.join(os.path.expanduser("~"), "." + APP_NAME.lower())


def default_output_dir():
    docs = os.path.join(os.path.expanduser("~"), "Documents")
    return os.path.join(docs if os.path.isdir(docs) else os.path.expanduser("~"), APP_NAME)


HOME = data_home()

NDK_VER = "r28c"
API_LEVEL = 31
JRE_MAJOR = 21
CMAKE_VER = "3.31.6"
NINJA_VER = "1.12.1"
PY_EMBED_VER = "3.12.10"
GOOGLE = "https://dl.google.com/android/repository/"


class CellNativeError(Exception):
    pass


# ---------------------------------------------------------------------------
# reporting: the window and the command line both implement this
# ---------------------------------------------------------------------------
class Reporter:
    def log(self, msg):
        print(f"[{APP_NAME.lower()}] {msg}", flush=True)

    def stage(self, name):
        self.log(f"== {name}")

    def progress(self, fraction, detail=""):
        """fraction of the whole job, 0..1; detail like '412/1630 files, about 9 min left'."""
        pass

    def cancelled(self):
        return False


def human_time(seconds):
    seconds = int(max(0, seconds))
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 5400:
        return f"{round(seconds / 60)} min"
    return f"{seconds // 3600} h {round((seconds % 3600) / 60)} min"


def host_ram_gb():
    try:
        if IS_WIN:
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            m = MS()
            m.dwLength = ctypes.sizeof(MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
            return m.ullTotalPhys / (1024 ** 3)
        if IS_MAC:
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True).stdout
            return int(out) / (1024 ** 3)
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) / (1024 * 1024)
    except Exception:
        pass
    return 8.0


def default_jobs(largest_mb=None):
    """Compilers to run at once. Each needs RAM in proportion to the biggest lifted file
    (about 0.1 GB per MB of C++ at -O1, plus 1 GB); keep 4 GB for Windows and the rest."""
    per_job = 3.0 if largest_mb is None else max(2.0, 1.0 + 0.1 * largest_mb)
    return max(1, min(os.cpu_count() or 1, int(max(0.0, host_ram_gb() - 4) // per_job)))


def fwd(p):
    return str(p).replace("\\", "/")


# ---------------------------------------------------------------------------
# running tools
# ---------------------------------------------------------------------------
_NO_WINDOW = 0x08000000 if IS_WIN else 0


def run(cmd, rep, cwd=None, env=None, log=None, on_line=None, quiet=False):
    """Run a tool, streaming its output to the log file (and on_line); stop on failure."""
    cmd = [str(c) for c in cmd]
    if not quiet:
        rep.log("$ " + " ".join(os.path.basename(cmd[0]) if i == 0 else c for i, c in enumerate(cmd))[:240])
    logf = open(log, "a", encoding="utf-8", errors="replace") if log else None
    if logf:
        logf.write("$ " + " ".join(cmd) + "\n")
    tail = []
    try:
        p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, text=True, errors="replace", bufsize=1,
                             creationflags=_NO_WINDOW)
    except FileNotFoundError:
        raise CellNativeError(f"tool not found: {cmd[0]} (run setup)")
    for line in p.stdout:
        if logf:
            logf.write(line)
        tail.append(line)
        if len(tail) > 60:
            tail.pop(0)
        if on_line:
            on_line(line.rstrip("\n"))
        if rep.cancelled():
            p.kill()
            raise CellNativeError("cancelled")
    p.wait()
    if logf:
        logf.close()
    if p.returncode != 0:
        for line in tail[-25:]:
            rep.log("  | " + line.rstrip())
        raise CellNativeError(f"{os.path.basename(cmd[0])} failed (exit {p.returncode})"
                              + (f"; full output: {log}" if log else ""))


# ---------------------------------------------------------------------------
# downloads and archives
# ---------------------------------------------------------------------------
def download(url, dest, rep, label, attempts=3):
    """Download with retries; a server hiccup (GitHub's signed links do this) gets two more tries."""
    for attempt in range(1, attempts + 1):
        try:
            return _download_once(url, dest, rep, label)
        except CellNativeError:
            raise
        except Exception as e:
            if attempt == attempts:
                raise CellNativeError(f"Could not download {label} ({e}). Check the internet connection and "
                                      f"press Install tools again; finished parts are kept.\n{url}")
            rep.log(f"{label}: download failed ({e}); retrying in {5 * attempt} s")
            time.sleep(5 * attempt)


def _download_once(url, dest, rep, label):
    if os.path.exists(dest):
        return dest
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".part"
    req = urllib.request.Request(url, headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"})
    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
        if (r.headers.get("Content-Type") or "").lower().startswith("text/html"):
            raise CellNativeError(f"{label}: the server sent a web page instead of the file "
                                  "(it may be asking for a browser check). Try again later.\n" + url)
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        last = 0.0
        while True:
            if rep.cancelled():
                raise CellNativeError("cancelled")
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            now = time.time()
            if now - last > 0.5:
                last = now
                rep.progress(None, f"{label}: {done / 1e6:.0f}" + (f" of {total / 1e6:.0f} MB" if total else " MB"))
    os.replace(tmp, dest)
    return dest


def extract(archive, dest, rep, label):
    """zip or tar.gz, keeping executable bits and symlinks (the NDK has both)."""
    rep.progress(None, f"unpacking {label}")
    os.makedirs(dest, exist_ok=True)
    if archive.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                mode = (info.external_attr >> 16) & 0xFFFF
                target = os.path.join(dest, info.filename)
                if info.is_dir():
                    os.makedirs(target, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                if stat.S_ISLNK(mode) and not IS_WIN:
                    link = z.read(info).decode()
                    if os.path.lexists(target):
                        os.remove(target)
                    os.symlink(link, target)
                    continue
                with z.open(info) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out, 1 << 20)
                if mode & 0o111 and not IS_WIN:
                    os.chmod(target, mode & 0o777)
    else:
        with tarfile.open(archive) as t:
            t.extractall(dest)


def single_subdir(path):
    subs = [d for d in os.listdir(path) if os.path.isdir(os.path.join(path, d))]
    return os.path.join(path, subs[0]) if len(subs) == 1 else path


# ---------------------------------------------------------------------------
# the toolchain
# ---------------------------------------------------------------------------
class Toolchain:
    def __init__(self, home=HOME):
        self.home = home
        self.tools = os.path.join(home, "tools")
        self.dl = os.path.join(home, "downloads")
        self.ndk = os.path.join(self.tools, f"android-ndk-{NDK_VER}")
        self.build_tools = os.path.join(self.tools, "android-build-tools")
        self.android_jar = os.path.join(self.tools, "android-platform", "android.jar")
        self.jre = os.path.join(self.tools, "jre")
        self.keystore = os.path.join(home, f"{APP_NAME.lower()}.keystore")
        # shipped with CellNative, copied to a stable path so CMake caches stay valid
        self.ps3recomp = os.path.join(self.tools, "ps3recomp")
        self.sdl = os.path.join(self.tools, "sdl-android")
        self.vulkan_headers = os.path.join(self.tools, "vulkan-headers", "include")
        # glslang for Android (static): lets the game's PS3 shaders run on Vulkan
        self.glslang = os.path.join(self.tools, "glslang-android")
        self.rpcs3_dir = os.path.join(self.tools, "rpcs3")      # only used to decrypt EBOOTs

    # -- locations of individual tools ------------------------------------
    def ndk_bin(self, name):
        tag = "windows-x86_64" if IS_WIN else ("darwin-x86_64" if IS_MAC else "linux-x86_64")
        return os.path.join(self.ndk, "toolchains", "llvm", "prebuilt", tag, "bin", name + (".exe" if IS_WIN else ""))

    def toolchain_file(self):
        return os.path.join(self.ndk, "build", "cmake", "android.toolchain.cmake")

    def bt(self, name):
        return os.path.join(self.build_tools, name + (".exe" if IS_WIN else ""))

    def java(self, tool="java"):
        local = os.path.join(self.jre, "bin", tool + (".exe" if IS_WIN else ""))
        if os.path.exists(local):
            return local
        return shutil.which(tool) or local

    def cmake(self):
        local = os.path.join(self.tools, "cmake", "bin", "cmake" + (".exe" if IS_WIN else ""))
        return local if os.path.exists(local) else (shutil.which("cmake") or local)

    def ninja(self):
        local = os.path.join(self.tools, "ninja", "ninja" + (".exe" if IS_WIN else ""))
        return local if os.path.exists(local) else (shutil.which("ninja") or local)

    def python(self):
        """The Python that runs ps3recomp's tools: the one running CellNative (on Windows the
        bundled one; pythonw.exe has a console twin, python.exe, which tools need)."""
        if FROZEN:
            return os.path.join(self.tools, "python", "python" + (".exe" if IS_WIN else ""))
        exe = sys.executable
        if IS_WIN and os.path.basename(exe).lower() == "pythonw.exe":
            twin = os.path.join(os.path.dirname(exe), "python.exe")
            if os.path.exists(twin):
                exe = twin
        return exe

    def adb(self):
        return os.path.join(self.tools, "platform-tools", "adb" + (".exe" if IS_WIN else ""))

    def rpcs3(self):
        """RPCS3, used headless (--decrypt) to decrypt EBOOT.BIN and .sprx files."""
        if os.environ.get("CELLNATIVE_RPCS3"):
            return os.environ["CELLNATIVE_RPCS3"]
        if IS_WIN:
            return os.path.join(self.rpcs3_dir, "rpcs3.exe")
        local = os.path.join(self.rpcs3_dir, "rpcs3.AppImage")
        return local if os.path.exists(local) else (shutil.which("rpcs3") or local)

    # -- state --------------------------------------------------------------
    def missing(self):
        need = {
            "Android NDK": self.toolchain_file(),
            "Android build tools": self.bt("aapt2"),
            "Android platform": self.android_jar,
            "Java runtime": self.java("java"),
            "CMake": self.cmake(),
            "Ninja": self.ninja(),
            "Python": self.python(),
            "ps3recomp": os.path.join(self.ps3recomp, "tools", "ppu_lifter.py"),
            "SDL2 for Android": os.path.join(self.sdl, "lib", "libSDL2.so"),
            "Vulkan headers": os.path.join(self.vulkan_headers, "vulkan", "vulkan.h"),
        }
        need["adb (installs on your phone over USB)"] = self.adb()
        return [k for k, p in need.items() if not os.path.exists(p)]

    def ready(self):
        return not self.missing()


def _host():
    if IS_WIN:
        return "windows"
    return "darwin" if IS_MAC else "linux"


def _cmake_ok():
    exe = shutil.which("cmake")
    if not exe:
        return False
    out = subprocess.run([exe, "--version"], capture_output=True, text=True).stdout
    m = re.search(r"(\d+)\.(\d+)", out)
    return bool(m) and (int(m.group(1)), int(m.group(2))) >= (3, 20)


def setup(rep=None):
    """Download and unpack everything a conversion needs. Safe to run again."""
    rep = rep or Reporter()
    tc = Toolchain()
    os.makedirs(tc.tools, exist_ok=True)
    host = _host()
    steps = []

    if not os.path.exists(tc.toolchain_file()):
        steps.append(("Android NDK (about 700 MB)", lambda: _get(
            rep, tc, f"{GOOGLE}android-ndk-{NDK_VER}-{host}.zip", tc.tools, "Android NDK")))
    if not os.path.exists(tc.bt("aapt2")):
        bt_zip = {"windows": "build-tools_r35_windows.zip", "linux": "build-tools_r35_linux.zip",
                  "darwin": "build-tools_r35_macosx.zip"}[host]
        steps.append(("Android build tools", lambda u=GOOGLE + bt_zip: _get_into(rep, tc, u, tc.build_tools,
                                                                                 "Android build tools")))
    if not os.path.exists(tc.android_jar):
        steps.append(("Android platform", lambda: _get_into(rep, tc, GOOGLE + "platform-35_r02.zip",
                                                            os.path.dirname(tc.android_jar), "Android platform")))
    if not os.path.exists(os.path.join(tc.jre, "bin")) and not (not IS_WIN and shutil.which("keytool")):
        os_name = {"windows": "windows", "linux": "linux", "darwin": "mac"}[host]
        arch = "aarch64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"
        jre_url = f"https://api.adoptium.net/v3/binary/latest/{JRE_MAJOR}/ga/{os_name}/{arch}/jre/hotspot/normal/eclipse"
        steps.append(("Java runtime", lambda u=jre_url: _get_into(
            rep, tc, u, tc.jre, "Java runtime", ext=".zip" if IS_WIN else ".tar.gz")))
    if IS_WIN or not _cmake_ok():
        if not os.path.exists(os.path.join(tc.tools, "cmake", "bin")):
            cmake_name = {"windows": f"cmake-{CMAKE_VER}-windows-x86_64.zip",
                          "linux": f"cmake-{CMAKE_VER}-linux-x86_64.tar.gz",
                          "darwin": f"cmake-{CMAKE_VER}-macos-universal.tar.gz"}[host]
            cmake_url = f"https://github.com/Kitware/CMake/releases/download/v{CMAKE_VER}/{cmake_name}"
            steps.append(("CMake", lambda u=cmake_url: _get_into(
                rep, tc, u, os.path.join(tc.tools, "cmake"), "CMake", mac_app=IS_MAC)))
    if IS_WIN or not shutil.which("ninja"):
        if not os.path.exists(os.path.join(tc.tools, "ninja")):
            ninja_name = {"windows": "ninja-win.zip", "linux": "ninja-linux.zip", "darwin": "ninja-mac.zip"}[host]
            ninja_url = f"https://github.com/ninja-build/ninja/releases/download/v{NINJA_VER}/{ninja_name}"
            steps.append(("Ninja", lambda u=ninja_url: _get_into(
                rep, tc, u, os.path.join(tc.tools, "ninja"), "Ninja", flat=True)))
    if FROZEN and not os.path.exists(tc.python()):
        steps.append(("Python", lambda: _get_python(rep, tc)))
    if not os.path.exists(tc.adb()):
        pt = {"windows": "platform-tools-latest-windows.zip", "linux": "platform-tools-latest-linux.zip",
              "darwin": "platform-tools-latest-darwin.zip"}[host]
        steps.append(("adb (installs apps on your phone over USB)", lambda u=GOOGLE + pt: _get_into(
            rep, tc, u, os.path.join(tc.tools, "platform-tools"), "adb")))
    if IS_WIN and not os.path.exists(tc.rpcs3()):
        steps.append(("RPCS3 (decrypts your EBOOTs)", lambda: _get_rpcs3(rep, tc)))
    if IS_WIN and not _vcredist_ok():
        steps.append(("Microsoft Visual C++ runtime (RPCS3 needs it)", lambda: _get_vcredist(rep, tc)))
    elif not IS_WIN and not IS_MAC and not os.path.exists(tc.rpcs3()):
        steps.append(("RPCS3 (decrypts your EBOOTs)", lambda: _get_rpcs3_appimage(rep, tc)))
    steps.append(("CellNative's own files", lambda: install_bundled(rep, tc)))

    for i, (label, fn) in enumerate(steps):
        rep.stage(f"Setup {i + 1}/{len(steps)}: {label}")
        rep.progress(i / len(steps), label)
        if label.startswith("RPCS3") or label.startswith("Microsoft"):
            try:
                fn()        # only needed for encrypted EBOOTs: a failure here must not block the rest
            except CellNativeError as e:
                rep.log(f"Note: {label} could not be installed ({e}). Everything else works; "
                        "encrypted EBOOTs can be decrypted once it is installed (press Install tools again).")
        else:
            fn()
    if not os.path.exists(tc.keystore):
        make_keystore(rep, tc)
    rep.progress(1.0, "tools ready")
    missing = tc.missing()
    if missing:
        raise CellNativeError("setup finished but these are still missing: " + ", ".join(missing))
    rep.log(f"Tools ready in {tc.tools}")
    return tc


def _get(rep, tc, url, dest_parent, label):
    name = url.rsplit("/", 1)[-1]
    a = download(url, os.path.join(tc.dl, name), rep, label)
    extract(a, dest_parent, rep, label)
    os.remove(a)


def _get_into(rep, tc, url, dest, label, ext=None, flat=False, mac_app=False):
    """Download an archive whose single top folder becomes dest (or, flat, whose files do)."""
    name = url.rsplit("/", 1)[-1]
    if ext and not name.endswith(ext):
        name = label.replace(" ", "-").lower() + ext
    a = download(url, os.path.join(tc.dl, name), rep, label)
    tmp = dest + ".unpack"
    if os.path.isdir(tmp):
        shutil.rmtree(tmp)
    extract(a, tmp, rep, label)
    src = tmp if flat else single_subdir(tmp)
    if mac_app and os.path.isdir(os.path.join(src, "CMake.app")):
        src = os.path.join(src, "CMake.app", "Contents")
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    shutil.move(src, dest)
    if os.path.isdir(tmp):
        shutil.rmtree(tmp)
    os.remove(a)


def _get_python(rep, tc):
    dest = os.path.join(tc.tools, "python")
    url = f"https://www.python.org/ftp/python/{PY_EMBED_VER}/python-{PY_EMBED_VER}-embed-amd64.zip"
    _get_into(rep, tc, url, dest, "Python", flat=True)
    # The ._pth file pins sys.path and drops the script's own folder from it;
    # ps3recomp's tools import their neighbours, so remove it.
    for pth in glob.glob(os.path.join(dest, "python*._pth")):
        os.remove(pth)


def _rpcs3_win_url(rep):
    """The latest official RPCS3 Windows build (.7z): GitHub's release list, then rpcs3.net."""
    try:
        req = urllib.request.Request("https://api.github.com/repos/RPCS3/rpcs3-binaries-win/releases/latest",
                                     headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}",
                                              "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            rel = json.load(r)
        for a in rel.get("assets", []):
            if a.get("name", "").endswith(".7z") and "win64" in a["name"]:
                return a["browser_download_url"]
    except Exception as e:
        rep.log(f"GitHub release list unavailable ({e}); trying rpcs3.net")
    try:
        req = urllib.request.Request("https://rpcs3.net/download", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            html = r.read().decode("utf-8", "replace")
        m = re.search(r'https://[^"\']+win64[^"\']*\.7z', html)
        if m:
            return m.group(0)
    except Exception as e:
        rep.log(f"rpcs3.net unavailable ({e})")
    raise CellNativeError("Could not find the RPCS3 download. Check the internet connection and press "
                          "Install tools again.")


def _get_rpcs3(rep, tc):
    url = _rpcs3_win_url(rep)
    rep.log(f"RPCS3: {url.rsplit('/', 1)[-1]}")
    seven = download("https://www.7-zip.org/a/7zr.exe", os.path.join(tc.dl, "7zr.exe"), rep, "7-Zip extractor")
    a = download(url, os.path.join(tc.dl, "rpcs3.7z"), rep, "RPCS3")
    tmp = tc.rpcs3_dir + ".unpack"
    if os.path.isdir(tmp):
        shutil.rmtree(tmp)
    rep.progress(None, "unpacking RPCS3")
    run([seven, "x", "-y", f"-o{tmp}", a], rep, quiet=True)
    src = tmp if os.path.exists(os.path.join(tmp, "rpcs3.exe")) else single_subdir(tmp)
    if not os.path.exists(os.path.join(src, "rpcs3.exe")):
        raise CellNativeError("The RPCS3 download did not contain rpcs3.exe")
    if os.path.isdir(tc.rpcs3_dir):
        shutil.rmtree(tc.rpcs3_dir)
    shutil.move(src, tc.rpcs3_dir)
    if os.path.isdir(tmp):
        shutil.rmtree(tmp)
    os.remove(a)


def _get_rpcs3_appimage(rep, tc):
    dest = os.path.join(tc.rpcs3_dir, "rpcs3.AppImage")
    download("https://rpcs3.net/latest-appimage", dest, rep, "RPCS3")
    os.chmod(dest, 0o755)


def _vcredist_ok():
    sysdir = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    return all(os.path.exists(os.path.join(sysdir, d)) for d in ("msvcp140.dll", "vcruntime140_1.dll"))


def _get_vcredist(rep, tc):
    exe = download("https://aka.ms/vs/17/release/vc_redist.x64.exe", os.path.join(tc.dl, "vc_redist.x64.exe"),
                   rep, "Visual C++ runtime")
    rep.log("Installing the Microsoft Visual C++ runtime: Windows will ask for permission once.")
    p = subprocess.run([exe, "/install", "/passive", "/norestart"])
    if p.returncode not in (0, 1638, 3010):      # 1638: newer already installed, 3010: reboot pending
        raise CellNativeError(f"The Visual C++ runtime installer stopped (code {p.returncode}). "
                              "Install it from https://aka.ms/vs/17/release/vc_redist.x64.exe and press Install tools again.")


def install_bundled(rep, tc):
    """Copy ps3recomp, SDL2 and the Vulkan headers shipped with CellNative to the tools folder."""
    stamp = os.path.join(tc.tools, "bundle.stamp")
    want = APP_VERSION + ":" + _bundle_id()
    if os.path.exists(stamp) and open(stamp).read().strip() == want and not tc.missing():
        return
    pairs = [("ps3recomp", tc.ps3recomp), ("sdl-android", tc.sdl),
             ("vulkan-headers", os.path.dirname(tc.vulkan_headers)), ("glslang-android", tc.glslang)]
    for name, dest in pairs:
        src = os.path.join(BUNDLE, name)
        if name == "glslang-android" and not os.path.isdir(src):
            continue                 # optional: without it the Vulkan backend has no guest shaders
        if not os.path.isdir(src):
            raise CellNativeError(f"{APP_NAME} is missing its bundled {name} ({src})")
        rep.progress(None, f"copying {name}")
        sync_tree(src, dest)
    with open(stamp, "w") as f:
        f.write(want)


def sync_tree(src, dest, touch_all=False):
    """Replace dest with a copy of src, giving every file whose content changed (or is new)
    the current time. copytree keeps the source's times, which come from the installer and can
    be older than the game's compiled objects: Ninja would then skip the changed file."""
    before = {}
    if os.path.isdir(dest):
        for root, _, files in os.walk(dest):
            for fn in files:
                fp = os.path.join(root, fn)
                before[os.path.relpath(fp, dest)] = (os.path.getsize(fp), sha256(fp))
        shutil.rmtree(dest)
    shutil.copytree(src, dest, symlinks=False, ignore=shutil.ignore_patterns("__pycache__"))
    now = time.time()
    for root, _, files in os.walk(dest):
        for fn in files:
            fp = os.path.join(root, fn)
            old = before.get(os.path.relpath(fp, dest))
            if touch_all or old is None or old[0] != os.path.getsize(fp) or old[1] != sha256(fp):
                os.utime(fp, (now, now))


def _bundle_id():
    p = os.path.join(BUNDLE, "BUNDLE_ID")
    return open(p).read().strip() if os.path.exists(p) else "dev"


def make_keystore(rep, tc):
    """One signing key per PC. Keep it: Android only installs an update signed with the same key."""
    os.makedirs(os.path.dirname(tc.keystore), exist_ok=True)
    run([tc.java("keytool"), "-genkeypair", "-keystore", tc.keystore, "-storepass", "cellnative",
         "-keypass", "cellnative", "-alias", "cellnative", "-keyalg", "RSA", "-keysize", "2048",
         "-validity", "36500", "-dname", f"CN={APP_NAME}, O={APP_NAME}"], rep, quiet=True)
    rep.log(f"Created your signing key: {tc.keystore} (back it up: app updates must be signed with it)")


# ---------------------------------------------------------------------------
# the game
# ---------------------------------------------------------------------------
def read_sfo(path):
    with open(path, "rb") as f:
        data = f.read()
    if data[:4] != b"\0PSF":
        raise CellNativeError(f"{path} is not a PARAM.SFO")
    key_table, data_table, count = struct.unpack_from("<III", data, 8)
    out = {}
    for i in range(count):
        key_off, fmt, length, _max, data_off = struct.unpack_from("<HHIII", data, 20 + i * 16)
        end = data.index(b"\0", key_table + key_off)
        key = data[key_table + key_off:end].decode("ascii", "replace")
        raw = data[data_table + data_off:data_table + data_off + length]
        out[key] = struct.unpack("<I", raw[:4])[0] if fmt == 0x0404 else raw.rstrip(b"\0").decode("utf-8", "replace")
    return out


def find_game_dir(path):
    path = os.path.abspath(path)
    for cand in (path, os.path.join(path, "PS3_GAME")):
        if os.path.isfile(os.path.join(cand, "PARAM.SFO")) and os.path.isdir(os.path.join(cand, "USRDIR")):
            return cand
    raise CellNativeError("That folder has no PARAM.SFO and USRDIR. Choose the folder that holds "
                          "PS3_GAME (a disc dump) or the game's own folder (PSN / RPCS3 dev_hdd0/game/<ID>).")


def elf_kind(path):
    with open(path, "rb") as f:
        head = f.read(64)
    if head[:4] == b"SCE\0":
        return "encrypted"
    if head[:4] == b"\x7fELF":
        ok = head[4] == 2 and head[5] == 2 and struct.unpack(">H", head[18:20])[0] == 21
        return "elf" if ok else "not-ppu"
    return "unknown"


def folder_size(path):
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(dirpath, f))
            except OSError:
                pass
    return total


def _eboot_status(info, head):
    if head[:4] == b"SCE\0":
        info["elf_status"] = "encrypted"
        info["elf_message"] = ("Encrypted EBOOT: it will be decrypted automatically when you convert."
                               + (" PSN games also need their license file (.rap)." if info["psn"] else ""))
    elif head[:4] == b"\x7fELF":
        info["elf_status"] = "elf"
        info["elf_message"] = "Decrypted EBOOT found"
    else:
        info["elf_status"] = "unknown"
        info["elf_message"] = "The EBOOT is not a PS3 executable."


def iso_view_dir(iso_path):
    """Where the few files the converter needs from an .iso are copied (PARAM.SFO, ICON0, EBOOT, modules)."""
    h = hashlib.sha1(os.path.abspath(iso_path).encode("utf-8")).hexdigest()[:12]
    return os.path.join(HOME, "work", "_iso", h, "PS3_GAME")


def open_iso(path, disc_key=None):
    import cellnative_iso
    try:
        return cellnative_iso.IsoImage(path, disc_key or None)
    except cellnative_iso.IsoError as e:
        raise CellNativeError(str(e))
    except ValueError:
        raise CellNativeError("The disc key must be 32 hex digits (0-9, A-F).")


def inspect_game(path, elf=None, disc_key=None):
    """Everything the window shows about a game before converting it: a game folder or a .iso."""
    disc_key = (disc_key or "").strip().replace(" ", "") or None
    if os.path.isfile(path) and path.lower().endswith(".iso"):
        return _inspect_iso(path, elf, disc_key)
    if os.path.isfile(path) and path.lower().endswith(".pkg"):
        return _inspect_pkg(path, elf)
    game = find_game_dir(path)
    sfo = read_sfo(os.path.join(game, "PARAM.SFO"))
    usr = os.path.join(game, "USRDIR")
    chosen = os.path.abspath(path).rstrip("/\\")
    info = {
        "game_dir": game,
        "title": (sfo.get("TITLE") or "PS3 game").replace("\n", " "),
        "title_id": sfo.get("TITLE_ID", "UNKNOWN00"),
        "version": sfo.get("APP_VER") or sfo.get("VERSION") or "01.00",
        "icon": os.path.join(game, "ICON0.PNG") if os.path.isfile(os.path.join(game, "ICON0.PNG")) else None,
        "sprx": sorted(os.path.relpath(p, usr).replace(os.sep, "/")
                       for p in glob.glob(os.path.join(usr, "**", "*.sprx"), recursive=True)),
        "elf": None, "elf_status": "missing", "elf_message": "",
        "psn": sfo.get("TITLE_ID", "").upper().startswith("NP"),
        "content_id": sfo.get("CONTENT_ID", ""),
        "source_kind": "dir", "source_path": chosen, "source_name": os.path.basename(chosen),
        "disc_key": None, "needs_key": False,
    }
    cands = [elf] if elf else [os.path.join(usr, n) for n in ("EBOOT.elf", "EBOOT.ELF", "EBOOT.BIN.elf",
                                                              "EBOOT.BIN.ELF", "EBOOT.BIN")]
    for c in cands:
        if c and os.path.isfile(c):
            kind = elf_kind(c)
            info["elf"] = os.path.abspath(c)
            info["elf_status"] = kind
            if kind == "elf":
                info["elf_message"] = f"Decrypted EBOOT found ({os.path.getsize(c) / 1e6:.1f} MB)"
                break
            if kind == "encrypted":
                info["elf_message"] = ("Encrypted EBOOT: it will be decrypted automatically when you convert."
                                       + (" PSN games also need their license file (.rap)." if info["psn"] else ""))
                continue        # a decrypted copy next to it wins
            info["elf_message"] = f"{os.path.basename(c)} is not a PS3 game executable ({kind})."
    if info["elf_status"] == "missing":
        info["elf_message"] = "No EBOOT found in USRDIR."
    info["data_bytes"] = folder_size(chosen)
    return info


def _inspect_iso(path, elf, disc_key):
    im = open_iso(path, disc_key)
    try:
        info = {
            "title": os.path.splitext(os.path.basename(path))[0], "title_id": "UNKNOWN00", "version": "01.00",
            "icon": None, "sprx": [], "elf": None, "elf_status": "missing", "elf_message": "",
            "psn": False, "content_id": "",
            "source_kind": "iso", "source_path": os.path.abspath(path), "source_name": os.path.basename(path),
            "disc_key": disc_key, "needs_key": False, "data_bytes": os.path.getsize(path),
        }
        view = iso_view_dir(path)
        info["game_dir"] = view
        eb = im.find("PS3_GAME/USRDIR/EBOOT.BIN")
        if not eb:
            raise CellNativeError("This image has no PS3_GAME/USRDIR/EBOOT.BIN: is it a PS3 game disc?")
        head = im.read_at(im.files[eb][0][0], 4)
        # A file in an encrypted region that does not read as what it is means the image needs
        # its disc key (or the key given is wrong). PARAM.SFO and the EBOOT are the two checked.
        unreadable = False
        sfo_check = im.find("PS3_GAME/PARAM.SFO")
        for rel, ok in ((eb, lambda b: b in (b"SCE\0", b"\x7fELF")),
                        (sfo_check, lambda b: b == b"\0PSF")):
            if rel and im.has_encrypted_regions() and im._encrypted(im.files[rel][0][0] // 2048):
                if not ok(im.read_at(im.files[rel][0][0], 4)):
                    unreadable = True
        if unreadable:
            info["needs_key"] = True
            info["elf_status"] = "needs_key"
            info["elf_message"] = ("This .iso is encrypted (a raw disc rip). Enter the game's disc key: 32 hex "
                                   "digits, from the game's .dkey file or its redump.org entry."
                                   if not disc_key else
                                   "That disc key does not decrypt this image. Check it matches this exact disc "
                                   "(region and version).")
        os.makedirs(os.path.join(view, "USRDIR"), exist_ok=True)
        sfo_rel = im.find("PS3_GAME/PARAM.SFO")
        if sfo_rel and not info["needs_key"]:
            with open(os.path.join(view, "PARAM.SFO"), "wb") as f:
                f.write(im.read(sfo_rel))
            try:
                sfo = read_sfo(os.path.join(view, "PARAM.SFO"))
                info["title"] = (sfo.get("TITLE") or info["title"]).replace("\n", " ")
                info["title_id"] = sfo.get("TITLE_ID", "UNKNOWN00")
                info["version"] = sfo.get("APP_VER") or sfo.get("VERSION") or "01.00"
                info["psn"] = info["title_id"].upper().startswith("NP")
                info["content_id"] = sfo.get("CONTENT_ID", "")
            except CellNativeError:
                pass
        icon_rel = im.find("PS3_GAME/ICON0.PNG")
        if icon_rel and not info["needs_key"]:
            with open(os.path.join(view, "ICON0.PNG"), "wb") as f:
                f.write(im.read(icon_rel))
            info["icon"] = os.path.join(view, "ICON0.PNG")
        info["sprx"] = sorted(k[len("PS3_GAME/USRDIR/"):] for k in im.files
                              if k.upper().startswith("PS3_GAME/USRDIR/") and k.lower().endswith(".sprx"))
        if elf:
            info["elf"] = os.path.abspath(elf)
            info["elf_status"] = elf_kind(elf)
            info["elf_message"] = ("Decrypted EBOOT chosen" if info["elf_status"] == "elf"
                                   else f"{os.path.basename(elf)} is not a decrypted PS3 executable")
            if info["elf_status"] == "elf":
                info["needs_key"] = False
        elif not info["needs_key"]:
            info["elf"] = os.path.join(view, "USRDIR", "EBOOT.BIN")       # copied out at convert time
            _eboot_status(info, head)
        return info
    finally:
        im.close()


def extract_from_iso(info, rep):
    """Copy the EBOOT and the game's modules out of the image for decryption (small files)."""
    im = open_iso(info["source_path"], info.get("disc_key"))
    try:
        view = info["game_dir"]
        rep.stage("Reading the EBOOT from the disc image")
        for rel in ["EBOOT.BIN"] + info["sprx"]:
            src = im.find("PS3_GAME/USRDIR/" + rel)
            if not src:
                continue
            dst = os.path.join(view, "USRDIR", rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            im.extract(src, dst)
        info["elf"] = os.path.join(view, "USRDIR", "EBOOT.BIN")
        info["elf_status"] = elf_kind(info["elf"])
    finally:
        im.close()


def can_convert(info):
    return info["elf_status"] in ("elf", "encrypted", "pkg") and not info.get("needs_key")


def read_pkg_header(path):
    """The plain part of a PS3 .pkg header (no keys needed): revision, content ID, title ID, size."""
    with open(path, "rb") as f:
        head = f.read(0x60)
    if len(head) < 0x60 or head[:4] != b"\x7fPKG":
        raise CellNativeError(f"{os.path.basename(path)} is not a PS3 package (.pkg).")
    revision, pkg_type = struct.unpack_from(">HH", head, 4)
    item_count, = struct.unpack_from(">I", head, 0x14)
    data_size, = struct.unpack_from(">Q", head, 0x28)
    if pkg_type != 1:
        raise CellNativeError(f"{os.path.basename(path)} is a package for another console (PSP or Vita), "
                              "not a PS3 game.")
    content_id = head[0x30:0x54].split(b"\0")[0].decode("ascii", "replace")
    title_id = content_id[7:16] if len(content_id) >= 16 and content_id[6] == "-" else ""
    if not re.fullmatch(r"[A-Z]{4}\d{5}", title_id):
        raise CellNativeError(f"{os.path.basename(path)}: no title ID in the package header "
                              f"(content ID '{content_id}').")
    return {"content_id": content_id, "title_id": title_id, "debug": revision == 0,
            "size": os.path.getsize(path), "items": item_count, "data_size": data_size}


def _pkg_stamp_path(title_id):
    return os.path.join(HOME, "work", "_pkg", title_id + ".json")


def _pkg_stamp(path):
    st = os.stat(path)
    return {"pkg": os.path.abspath(path), "size": st.st_size, "mtime": int(st.st_mtime)}


def pkg_installed_dir(tc, path, hdr=None):
    """The game folder RPCS3 made from this exact package earlier, or None."""
    hdr = hdr or read_pkg_header(path)
    game = os.path.join(tc.rpcs3_dir, "dev_hdd0", "game", hdr["title_id"])
    try:
        with open(_pkg_stamp_path(hdr["title_id"])) as f:
            done = json.load(f)
    except (OSError, ValueError):
        return None
    if done != _pkg_stamp(path) or not os.path.isfile(os.path.join(game, "PARAM.SFO")):
        return None
    return game


def _inspect_pkg(path, elf):
    hdr = read_pkg_header(path)
    tc = Toolchain()
    done = pkg_installed_dir(tc, path, hdr)
    if done:
        info = inspect_game(done, elf)        # unpacked before: show the real title, icon and EBOOT
        info["pkg_path"] = os.path.abspath(path)
        info["content_id"] = info["content_id"] or hdr["content_id"]
        return info
    return {
        "game_dir": None, "title": os.path.splitext(os.path.basename(path))[0], "title_id": hdr["title_id"],
        "version": "01.00", "icon": None, "sprx": [], "elf": elf and os.path.abspath(elf),
        "elf_status": "pkg", "psn": hdr["title_id"].startswith("NP"), "content_id": hdr["content_id"],
        "elf_message": (f"PS3 package ({hdr['content_id']}). It is unpacked when you convert: that needs "
                        f"about {hdr['size'] / 1e9:.1f} GB free in {os.path.join(tc.rpcs3_dir, 'dev_hdd0')}."),
        "source_kind": "pkg", "source_path": os.path.abspath(path), "source_name": os.path.basename(path),
        "pkg_path": os.path.abspath(path), "disc_key": None, "needs_key": False, "data_bytes": hdr["size"],
    }


def install_pkg(tc, info, rep, log):
    """Unpack a PS3 .pkg with the private RPCS3 (rpcs3 --headless --installpkg): RPCS3 holds the
    package keys, CellNative carries none. Returns the game folder dev_hdd0/game/<TITLE ID>."""
    path = info["pkg_path"]
    hdr = read_pkg_header(path)
    done = pkg_installed_dir(tc, path, hdr)
    if done:
        rep.log(f"{os.path.basename(path)} was unpacked before: {done}")
        return done
    rpcs3 = tc.rpcs3()
    if not os.path.exists(rpcs3):
        raise CellNativeError("Unpacking a .pkg needs RPCS3, which is not installed. Press Install tools "
                              "(it downloads RPCS3).")
    rep.stage(f"Unpacking {os.path.basename(path)} ({hdr['size'] / 1e9:.1f} GB)")
    rep.progress(None, "unpacking the package with RPCS3")
    hdd = os.path.join(tc.rpcs3_dir, "dev_hdd0")
    game = os.path.join(hdd, "game", hdr["title_id"])
    os.makedirs(os.path.join(hdd, "game"), exist_ok=True)
    stamp = _pkg_stamp_path(hdr["title_id"])
    if os.path.exists(stamp):
        os.remove(stamp)
    # A folder left by another package or an interrupted run would mix with this one.
    if os.path.isdir(game):
        shutil.rmtree(game)
    free = shutil.disk_usage(hdd).free
    if free < hdr["size"] * 1.05:
        raise CellNativeError(f"Not enough space to unpack the package: {hdr['size'] / 1e9:.1f} GB needed, "
                              f"{free / 1e9:.1f} GB free in {hdd}. Set CELLNATIVE_HOME to a folder on a "
                              "bigger drive and run setup again.")
    env = dict(os.environ)
    if not IS_WIN:
        env["APPIMAGE_EXTRACT_AND_RUN"] = "1"
        env["QT_QPA_PLATFORM"] = "offscreen"
    t0 = time.time()
    try:
        run([rpcs3, "--headless", "--installpkg", os.path.abspath(path)], rep, cwd=os.path.dirname(rpcs3),
            env=env, log=log, quiet=True)
    except CellNativeError as e:
        if IS_WIN and "exit 3221225781" in str(e):
            raise CellNativeError("RPCS3 could not start: the Microsoft Visual C++ runtime is missing. "
                                  "Press Install tools to add it.")
        if str(e) == "cancelled":
            shutil.rmtree(game, ignore_errors=True)
            raise
        # RPCS3 0.0.44 headless crashes while shutting down after a finished install (0xC0000409 in
        # ~manual_typemap) and writes no log, while a failed install exits 0. Neither its exit code
        # nor its log says anything: the unpacked folder is checked against the package header.
        rep.log(f"RPCS3 exited with an error ({e}); checking what it unpacked")
    entries = 0
    for _dirpath, dirs, names in os.walk(game):
        entries += len(dirs) + len(names)
    if entries < hdr["items"]:
        shutil.rmtree(game, ignore_errors=True)
        raise CellNativeError(f"RPCS3 could not unpack {os.path.basename(path)}: {entries} of its {hdr['items']} "
                              f"files and folders came out. An update or DLC package does not unpack on its own: choose the "
                              f"game's own package. Full output: {log}")
    if not os.path.isfile(os.path.join(game, "PARAM.SFO")):
        raise CellNativeError(f"{os.path.basename(path)} unpacked, but not into {game}: it is not a game "
                              "package (DLC or a theme?).")
    sfo = read_sfo(os.path.join(game, "PARAM.SFO"))
    eboot = os.path.isfile(os.path.join(game, "USRDIR", "EBOOT.BIN"))
    if sfo.get("CATEGORY") == "GD" or not eboot:
        shutil.rmtree(game, ignore_errors=True)
        raise CellNativeError(f"{os.path.basename(path)} is an update or add-on (category "
                              f"{sfo.get('CATEGORY', '?')}{', no EBOOT' if not eboot else ''}), not the game "
                              "itself. Choose the game's own package.")
    os.makedirs(os.path.dirname(stamp), exist_ok=True)
    with open(stamp, "w") as f:
        json.dump(_pkg_stamp(path), f)
    rep.log(f"Unpacked to {game} ({folder_size(game) / 1e9:.1f} GB, {human_time(time.time() - t0)})")
    return game


def decrypt_game(tc, info, work, rep, log, rap=None):
    """Decrypt EBOOT.BIN (and the game's .sprx modules) with RPCS3's headless --decrypt.
    Works on copies in the work folder; the game folder is never changed."""
    rep.stage("Decrypting the EBOOT")
    dec = os.path.join(work, "decrypt")
    if os.path.isdir(dec):
        shutil.rmtree(dec)
    os.makedirs(dec)
    # Debug/fake-signed EBOOTs (homebrew, prototypes) are not encrypted at all:
    # ps3recomp's unfself rebuilds the ELF without keys or RPCS3.
    fself_out = os.path.join(dec, "EBOOT.elf")
    p = subprocess.run([tc.python(), os.path.join(tc.ps3recomp, "tools", "unfself.py"), info["elf"],
                        "-o", fself_out], capture_output=True, text=True, creationflags=_NO_WINDOW)
    if p.returncode == 0 and os.path.exists(fself_out) and elf_kind(fself_out) == "elf":
        rep.log(f"Fake-signed EBOOT unwrapped without keys ({os.path.getsize(fself_out) / 1e6:.1f} MB)")
        return fself_out
    if os.path.exists(fself_out):
        os.remove(fself_out)
    rpcs3 = tc.rpcs3()
    if not os.path.exists(rpcs3):
        raise CellNativeError("This EBOOT is encrypted and the decrypter (RPCS3) is not installed. Press "
                              "Install tools (it downloads RPCS3), or use Use a decrypted EBOOT… instead.")
    usr = os.path.join(info["game_dir"], "USRDIR")
    files = [("EBOOT.BIN", info["elf"])]
    files += [(rel, os.path.join(usr, rel)) for rel in info["sprx"]]
    inputs = []
    for rel, src in files:
        dst = os.path.join(dec, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy(src, dst)
        inputs.append(dst)
    if rap:
        exdata = os.path.join(tc.rpcs3_dir, "dev_hdd0", "home", "00000001", "exdata")
        os.makedirs(exdata, exist_ok=True)
        # RPCS3 looks the license up as <CONTENT_ID>.rap (lowercase extension), whatever the user's copy is called.
        name = (info["content_id"] + ".rap") if info.get("content_id") else os.path.basename(rap)
        shutil.copy(rap, os.path.join(exdata, name))
        rep.log(f"License file: {os.path.basename(rap)}" + (f" (as {name})" if name != os.path.basename(rap) else ""))
    env = dict(os.environ)
    if not IS_WIN:
        env["APPIMAGE_EXTRACT_AND_RUN"] = "1"      # no FUSE needed
        env["QT_QPA_PLATFORM"] = "offscreen"
    try:
        run([rpcs3, "--decrypt"] + inputs, rep, cwd=os.path.dirname(rpcs3), env=env, log=log, quiet=True)
    except CellNativeError as e:
        if IS_WIN and "exit 3221225781" in str(e):  # 0xC0000135: a DLL is missing
            raise CellNativeError("RPCS3 could not start: the Microsoft Visual C++ runtime is missing. "
                                  "Press Install tools to add it.")
        raise
    elf = os.path.join(dec, "EBOOT.elf")
    if not os.path.exists(elf) or elf_kind(elf) != "elf":
        if info["psn"]:
            raise CellNativeError("The EBOOT could not be decrypted. PSN games need their license file: "
                                  "choose the game's .rap file (named after its content ID"
                                  + (f", {info['content_id']}.rap" if info["content_id"] else "") + ") and try again.")
        raise CellNativeError("The EBOOT could not be decrypted. Check that the game folder is a complete, "
                              "unmodified dump of your disc.")
    done = [rel for rel, _ in files[1:] if os.path.exists(os.path.splitext(os.path.join(dec, rel))[0] + ".prx")]
    rep.log(f"Decrypted EBOOT ({os.path.getsize(elf) / 1e6:.1f} MB)"
            + (f" and {len(done)} of {len(files) - 1} modules" if len(files) > 1 else ""))
    return elf


def package_name(title_id):
    return PACKAGE_PREFIX + re.sub(r"[^a-z0-9]", "", title_id.lower())


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# conversion steps
# ---------------------------------------------------------------------------
# Lines per lifted C++ file. ps3recomp's default (600,000) makes ~60 MB files that need well over
# 10 GB of RAM each to compile; at 150,000 each needs about 2 GB at -O1.
CHUNK_LINES = 150_000


# The PPU lifter of ps3recomp e85647a (bundles "ps3recomp-e85647a+..." of CellNative 0.6.1-0.6.2
# stamped the bundle id instead of the lifter itself).
_E85647A_LIFTER = "471c73de98e35df4255cdab7bd6a4bb7cab59c70164565d0453a6281f384947d:" \
                  "b3479997d6efd362e291417b235b681f99741b2c28195ea8880a25726d21724e"


def _lifter_key(tools):
    return sha256(os.path.join(tools, "ppu_lifter.py")) + ":" + sha256(os.path.join(tools, "ppu_loader.py"))


def _stamp_hot(stamp_path):
    try:
        return json.loads(open(stamp_path).read()).get("hot", "")
    except (OSError, ValueError):
        return None


def _same_lift(stamp_path, want):
    """An earlier translation is reused only if the EBOOT, the lifter and the file size all match."""
    try:
        have = json.loads(open(stamp_path).read())
    except (OSError, ValueError):
        return False
    want = json.loads(want)
    if "bundle" in have:      # 0.6.1 / 0.6.2 stamp
        have = {"elf": have.get("elf"), "chunk_lines": have.get("chunk_lines"),
                "lifter": _E85647A_LIFTER if str(have["bundle"]).startswith("ps3recomp-e85647a") else None}
    have.setdefault("hot", "")    # stamps before hot-function lists
    return have == want


HOT_MAX = 400          # at most this many functions get the extra optimisation
HOT_SHARE = 0.90
HOT_KEEP = 0.80       # keep the previous hot list while it covers this share of what a new one would       # ... chosen busiest first until they cover this share of the game code's samples


def hot_functions(tc, tid, work, rep):
    """The game's busiest PPU functions, from the CPU profile the phone app records (game page >
    Performance > CPU profile). The profile is fetched from a connected phone when there is one,
    else the last one fetched (or one put in <CellNative>/profiles/<ID>.txt by hand) is used.
    Writes <work>/hot_functions.txt and returns its path, or None without a profile."""
    local_dir = os.path.join(tc.home, "profiles")
    os.makedirs(local_dir, exist_ok=True)
    local = os.path.join(local_dir, f"{tid}.txt")
    try:
        if os.path.exists(tc.adb()):
            out = _adb(tc, ["devices"], check=False, timeout=15)
            devices = [l.split()[0] for l in out.splitlines()[1:] if l.strip().endswith("\tdevice") or l.strip().endswith(" device")]
            if len(devices) == 1:
                p = subprocess.run([tc.adb(), "pull", f"{PHONE_DIR}/profiles/{tid}.txt", local + ".new"],
                                   capture_output=True, text=True, errors="replace", creationflags=_NO_WINDOW, timeout=60)
                if p.returncode == 0 and os.path.exists(local + ".new") and os.path.getsize(local + ".new") > 0:
                    os.replace(local + ".new", local)
                    rep.log("Fetched this game's CPU profile from the phone")
    except Exception:
        pass
    for leftover in (local + ".new",):
        if os.path.exists(leftover):
            os.remove(leftover)
    hot_path = os.path.join(work, "hot_functions.txt")
    if not os.path.exists(local):
        if os.path.exists(hot_path):
            os.remove(hot_path)
        return None
    counts = {}
    total = 0
    with open(local, encoding="utf-8", errors="replace") as f:
        for line in f:
            parts = line.split()
            if len(parts) < 2 or line.startswith("#") or not parts[0].isdigit():
                continue
            n = int(parts[0])
            total += n
            # func_00F4FDE4, or the C++ name the profiler wrote before 0.6.27
            # (_Z13func_00F4FDE4P11ppu_context), which this used to skip: no hot list at all.
            m = re.search(r"func_[0-9A-Fa-f]{8}", parts[1])
            if m and (parts[1].startswith("func_") or parts[1].startswith("_Z")):
                name = m.group(0)
                counts[name] = counts.get(name, 0) + n
    game = sum(counts.values())
    if game == 0:
        return None
    picked, acc = [], 0
    for name, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        if len(picked) >= HOT_MAX or acc >= HOT_SHARE * game or n * 2000 < game:
            break
        picked.append(name)
        acc += n
    # Keep the list the game was last built with while it still covers most of the hot time
    # (HOT_KEEP of it). Every play session gives a slightly different profile, and a changed list
    # moves functions between source files: a near-complete recompile of the game for nothing.
    try:
        with open(hot_path) as f:
            kept = [w for w in f.read().split() if w.startswith("func_")]
    except OSError:
        kept = []
    if kept:
        covered = sum(counts.get(name, 0) for name in kept)
        if covered >= HOT_KEEP * acc:
            rep.log(f"CPU profile: keeping the {len(kept)} functions already built with full optimisation "
                    f"(they cover {100.0 * covered / game:.0f}% of the game code's time; a new list would be "
                    f"{100.0 * acc / game:.0f}%). Delete {hot_path} to rebuild with a new list.")
            return hot_path
    with open(hot_path, "w") as f:
        f.write("\n".join(sorted(picked)) + "\n")
    rep.log(f"CPU profile: {len(picked)} busiest game functions ({100.0 * acc / game:.0f}% of the game code's time, "
            f"{total:,} samples) get full optimisation")
    return hot_path


def pgo_profile(tc, tid, work, rep, generate=False):
    """Profile-guided optimisation (PGO). A counting build (generate=True) is compiled with
    -fprofile-generate; playing it on the phone writes <PHONE_DIR>/profiles/<ID>.profraw, the
    exact counts of every branch and call. Every later Convert fetches that file from a
    connected phone, merges it into <CellNative>/profiles/<ID>.profdata with llvm-profdata, and
    compiles all of the game's code with -fprofile-use, so the compiler lays out the code the
    way the game actually runs. Returns ("generate", None), ("use", <profdata in work>) or
    ("off", None). Delete <CellNative>/profiles/<ID>.profdata to stop using it."""
    local_dir = os.path.join(tc.home, "profiles")
    os.makedirs(local_dir, exist_ok=True)
    data = os.path.join(local_dir, f"{tid}.profdata")
    raw = os.path.join(local_dir, f"{tid}.profraw")
    try:
        if os.path.exists(tc.adb()):
            out = _adb(tc, ["devices"], check=False, timeout=15)
            devices = [l.split()[0] for l in out.splitlines()[1:] if l.strip().endswith("\tdevice") or l.strip().endswith(" device")]
            if len(devices) == 1:
                p = subprocess.run([tc.adb(), "pull", f"{PHONE_DIR}/profiles/{tid}.profraw", raw],
                                   capture_output=True, text=True, errors="replace", creationflags=_NO_WINDOW, timeout=300)
                if p.returncode == 0 and os.path.exists(raw) and os.path.getsize(raw) > 0:
                    inputs = [raw] + ([data] if os.path.exists(data) else [])
                    m = subprocess.run([tc.ndk_bin("llvm-profdata"), "merge", "-o", data + ".new"] + inputs,
                                       capture_output=True, text=True, errors="replace", creationflags=_NO_WINDOW)
                    if m.returncode == 0 and os.path.exists(data + ".new"):
                        os.replace(data + ".new", data)
                        _adb(tc, ["shell", "rm", "-f", f"{PHONE_DIR}/profiles/{tid}.profraw"], check=False)
                        rep.log("Fetched the play data of the counting build from the phone "
                                f"({os.path.getsize(raw) / 1e6:.1f} MB) and added it to this game's profile")
                    else:
                        rep.log("The counting build's play data could not be read: "
                                + (m.stderr or m.stdout).strip()[-300:])
    except Exception:
        pass
    for leftover in (raw, data + ".new"):
        if os.path.exists(leftover):
            os.remove(leftover)
    if generate:
        rep.log("Counting build: the game runs slower, and counts every branch it takes. Play the parts "
                "you want fast for a few minutes, close the game, then Convert again with the phone "
                "connected (without this option) to build with the counts.")
        return "generate", None
    if not os.path.exists(data):
        return "off", None
    # A copy named after its contents: a new profile is a new compiler flag, so Ninja rebuilds.
    h = sha256(data)[:12]
    used = os.path.join(work, f"pgo-{h}.profdata")
    if not os.path.exists(used):
        for old in glob.glob(os.path.join(work, "pgo-*.profdata")):
            os.remove(old)
        shutil.copy(data, used)
    rep.log("Profile-guided optimisation: compiling with the play data from the counting build")
    return "use", used


def lift(tc, elf, work, log, rep, hot=None):
    tools = os.path.join(tc.ps3recomp, "tools")
    analysis = os.path.join(work, "analysis")
    recomp = os.path.join(work, "recompiled")
    stamp_path = os.path.join(work, "lift.stamp")
    hot_key = sha256(hot) if hot else ""
    stamp = json.dumps({"elf": sha256(elf), "lifter": _lifter_key(tools), "chunk_lines": CHUNK_LINES, "hot": hot_key})
    if _same_lift(stamp_path, stamp) and os.path.exists(os.path.join(recomp, "lift.json")):
        with open(os.path.join(recomp, "lift.json")) as f:
            lstats = json.load(f)
        rep.log(f"Reusing the earlier translation ({lstats['cpp_files']} C++ files): the EBOOT has not changed")
        return recomp, lstats
    # Only the hot list changed: keep the function list and the files, so the lifter's
    # write-if-changed leaves every chunk without a hot function as it was (no recompile).
    only_hot = _same_lift(stamp_path, json.dumps(dict(json.loads(stamp), hot=_stamp_hot(stamp_path))))
    if os.path.exists(stamp_path):
        os.remove(stamp_path)
    funcs = glob.glob(os.path.join(analysis, "*.functions.json")) if only_hot else []
    if not funcs:
        # The translated files stay: the lifter rewrites only those whose text changed and
        # removes the ones it no longer makes, so after a CellNative update (or a new hot list)
        # Ninja recompiles just what is really different instead of every file of the game.
        if os.path.isdir(analysis):
            shutil.rmtree(analysis)
        rep.stage("Finding the game's functions")
        run([tc.python(), os.path.join(tools, "ppu_loader.py"), elf, "-o", analysis], rep, log=log)
        funcs = glob.glob(os.path.join(analysis, "*.functions.json"))
    else:
        rep.log("Only the hot-function list changed: re-translating without searching for functions again")
    if not funcs:
        raise CellNativeError("the function finder produced no function list (see the log)")
    funcs = funcs[0]
    imports = funcs.replace(".functions.json", ".imports.json")
    with open(funcs) as f:
        n_funcs = len(json.load(f))
    rep.log(f"{n_funcs:,} functions found")
    rep.stage("Translating PS3 code to C++")
    t0 = time.time()
    # This step can run for a long time on a big game and the translator is another program:
    # a clock in the status line every second, plus the translator's own progress lines.
    import threading
    state = {"what": "starting", "frac": 0.0}
    stop = threading.Event()

    def tick():
        while not stop.wait(1.0):
            rep.progress(0.01 + 0.11 * state["frac"],
                         f"translating: {human_time(time.time() - t0)} so far, {state['what']}")

    def on_line(line):
        m = re.search(r"lifted (\d+)/(\d+) functions.*?eta ([\d.]+)m", line)
        if m:
            done, n = int(m.group(1)), int(m.group(2))
            state["frac"] = 0.8 * done / max(1, n)
            state["what"] = f"{done:,} of {n:,} functions, about {human_time(float(m.group(3)) * 60)} left"
        elif "Host idioms:" in line:
            state["frac"] = max(state["frac"], 0.8)
            state["what"] = "checking the game's memory routines (4 min at most)"
        elif re.search(r"emitting \d+/", line):
            state["frac"] = max(state["frac"], 0.9)
            state["what"] = "writing the C++ files"
        if re.search(r"lifted \d+/|Host idioms:|parallel lift|source files changed", line):
            rep.log("  " + line.strip())

    threading.Thread(target=tick, daemon=True).start()
    try:
        run([tc.python(), os.path.join(tools, "ppu_lifter.py"), elf, "--functions", funcs,
             "--hle-stubs", imports, "--output", recomp, "--chunk-lines", str(CHUNK_LINES),
             # the game's own memcpy/memset/strlen/memcmp, found by running them, call the phone's
             "--host-idioms"]
            + (["--hot-functions", hot] if hot else []), rep, log=log, on_line=on_line)
    finally:
        stop.set()
    try:
        with open(os.path.join(recomp, "host_idioms.json")) as f:
            idioms = json.load(f)
        if idioms:
            kinds = {}
            for k in idioms.values():
                k = k.split("_")[0]
                kinds[k] = kinds.get(k, 0) + 1
            rep.log("The game's own " + ", ".join(f"{k} (x{n})" if n > 1 else k for k, n in sorted(kinds.items()))
                    + " found by running them: they now use the phone's fast versions")
    except (OSError, ValueError):
        pass
    srcs = [f for f in os.listdir(recomp) if f.endswith((".c", ".cpp"))]
    sizes = [os.path.getsize(os.path.join(recomp, f)) for f in srcs]
    size = sum(sizes)
    rep.log(f"{len(srcs)} C++ files, {size / 1e6:,.0f} MB of code, in {human_time(time.time() - t0)}")
    ordered = sorted(sizes or [0])
    lstats = {"functions": n_funcs, "cpp_files": len(srcs), "cpp_mb": round(size / 1e6, 1),
              "largest_mb": round(ordered[-1] / 1e6, 1),
              "typical_mb": round(ordered[int(len(ordered) * 0.9) if len(ordered) > 1 else 0] / 1e6, 1)}
    with open(os.path.join(recomp, "lift.json"), "w") as f:
        json.dump(lstats, f)
    with open(stamp_path, "w") as f:
        f.write(stamp)
    return recomp, lstats


def smoke_lift(tc, work, log, rep):
    recomp = os.path.join(work, "recompiled")
    if os.path.isdir(recomp):
        shutil.rmtree(recomp)
    os.makedirs(recomp)
    elf = os.path.join(work, "smoke.elf")
    run([tc.python(), os.path.join(tc.ps3recomp, "tools", "make_smoke_elf.py"), "--out", elf,
         "--header", os.path.join(recomp, "ppu_recomp.h")], rep, log=log, quiet=True)
    shutil.copy(os.path.join(tc.ps3recomp, "runtime", "ppu", "tests", "smoke", "smoke_recomp.c"), recomp)
    return elf, recomp


def make_project(tc, work, max_opt=False):
    """ps3recomp's templates/project, with the game target turned into libmain.so for Android."""
    proj = os.path.join(work, "project")
    if os.path.isdir(proj):
        shutil.rmtree(proj)
    shutil.copytree(os.path.join(tc.ps3recomp, "templates", "project"), proj,
                    ignore=shutil.ignore_patterns("tests", "build*"))
    cml = os.path.join(proj, "CMakeLists.txt")
    with open(cml, encoding="utf-8") as f:
        s = f.read()
    # Build the phone-side code from a copy in the tools folder, not from the install folder:
    # a stable path for Ninja (the .exe unpacks to a new temp folder each run), and files an
    # update changed get a fresh time, so they are compiled again even when the installer
    # gave them an older date than the last build.
    stable = os.path.join(tc.tools, "native")
    ver = os.path.join(tc.tools, "native.version")
    new_version = not os.path.exists(ver) or open(ver).read().strip() != APP_VERSION
    sync_tree(os.path.join(HERE, "native"), stable, touch_all=new_version)   # a few small files
    with open(ver, "w") as f:
        f.write(APP_VERSION)
    native = fwd(os.path.join(stable, "cellnative.cmake"))
    s, n = re.subn(r"add_executable\(\$\{PROJECT_NAME\}\s*\n",
                   'include("' + native + '")\ncellnative_game_target(${PROJECT_NAME}\n', s, count=1)
    if n != 1:
        raise CellNativeError("ps3recomp's project template changed shape; this CellNative needs an update")
    # The lifted files: -O1, as ps3recomp intends (Release's -O3 on them takes hours and many GB),
    # and no debug info (the NDK's default -g roughly doubles the compiler's memory on them).
    # Maximum optimisation (an overnight build): -O2 for all of the game's code.
    level = "-O2" if max_opt else "-O1"
    s, n = re.subn(r'COMPILE_OPTIONS "-w;-ffp-contract=off"\)', 'COMPILE_OPTIONS "-w;-ffp-contract=off;' + level + ';-g0")', s)
    if n != 1:
        raise CellNativeError("ps3recomp's project template changed shape (lifted-file flags); this CellNative needs an update")
    # Files the compiler crashed on even one at a time are listed in <work>/o0_sources.txt
    # (compile_native) and built with -O0, which skips the passes that crash on giant functions.
    at = s.index("endif()", s.index(level + ';-g0")')) + len("endif()")
    s = s[:at] + HOT_SNIPPET + O1_SNIPPET + O0_SNIPPET + s[at:]
    s = s.replace("install(TARGETS ${PROJECT_NAME} RUNTIME DESTINATION bin)",
                  "install(TARGETS ${PROJECT_NAME} RUNTIME DESTINATION bin LIBRARY DESTINATION lib)")
    with open(cml, "w", encoding="utf-8") as f:
        f.write(s)
    return proj


# The busiest functions (from the phone's CPU profile, see hot_functions) are lifted into
# ppu_recomp_hot.cpp, a few hundred functions: small enough for -O2 to be cheap.
HOT_SNIPPET = r"""
file(GLOB CELLNATIVE_HOT_SOURCES "${RECOMP_DIR}/*_hot.cpp")
if(CELLNATIVE_HOT_SOURCES)
    message(STATUS "CellNative: hot functions built with -O2")
    set_source_files_properties(${CELLNATIVE_HOT_SOURCES} PROPERTIES
        COMPILE_OPTIONS "-w;-ffp-contract=off;-O2;-g0")
endif()
"""

# Maximum optimisation: files the compiler crashed on at -O2 are listed in <work>/o1_sources.txt
# and built at the normal -O1 instead (before the -O0 list, which still wins).
O1_SNIPPET = r"""
set(CELLNATIVE_O1_LIST "${CMAKE_CURRENT_SOURCE_DIR}/../o1_sources.txt")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${CELLNATIVE_O1_LIST}")
if(EXISTS "${CELLNATIVE_O1_LIST}")
    file(STRINGS "${CELLNATIVE_O1_LIST}" CELLNATIVE_O1_SOURCES)
    if(CELLNATIVE_O1_SOURCES)
        set_source_files_properties(${CELLNATIVE_O1_SOURCES} PROPERTIES
            COMPILE_OPTIONS "-w;-ffp-contract=off;-O1;-g0")
    endif()
endif()
"""

O0_SNIPPET = r"""
set(CELLNATIVE_O0_LIST "${CMAKE_CURRENT_SOURCE_DIR}/../o0_sources.txt")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${CELLNATIVE_O0_LIST}")
if(EXISTS "${CELLNATIVE_O0_LIST}")
    file(STRINGS "${CELLNATIVE_O0_LIST}" CELLNATIVE_O0_SOURCES)
    if(CELLNATIVE_O0_SOURCES)
        list(LENGTH CELLNATIVE_O0_SOURCES _n)
        message(STATUS "CellNative: ${_n} lifted file(s) built with -O0")
        set_source_files_properties(${CELLNATIVE_O0_SOURCES} PROPERTIES
            COMPILE_OPTIONS "-w;-ffp-contract=off;-O0;-g0")
    endif()
endif()
"""


def _build_where(stamp_path):
    """Where the last build was configured (paths), from build.stamp; None if unknown."""
    try:
        have = json.loads(open(stamp_path).read())
    except (OSError, ValueError):
        return None
    if "where" in have:
        return have["where"]
    cfg = have.get("cfg") or []        # 0.6.1 / 0.6.2 stamp: the whole cmake command
    try:
        d = {a.split("=", 1)[0]: a.split("=", 1)[1] for a in cfg if a.startswith("-D") and "=" in a}
        return [fwd(cfg[cfg.index("-S") + 1]), fwd(cfg[cfg.index("-B") + 1]),
                d["-DCMAKE_TOOLCHAIN_FILE"], d["-DCMAKE_MAKE_PROGRAM"], d["-DPS3RECOMP_DIR"]]
    except (ValueError, KeyError, IndexError):
        return None


# The game library is built for ARMv8.2 (every phone chip since 2018: Cortex-A55/A75 and later).
# The default, ARMv8.0, makes each atomic operation (locks, counters, reservations) a call to a
# helper that checks the chip at run time; v8.2 uses the single instruction in line.
CPU_FLAGS = "-march=armv8.2-a"
# "Tune for the connected phone": extra instruction sets clang may use, by the name
# /proc/cpuinfo gives each (all must be present), and the architecture level they add up to.
_TUNE_EXTRAS = [("asimddp", "+dotprod"), ("lrcpc", "+rcpc"), ("i8mm", "+i8mm"), ("bf16", "+bf16")]
_TUNE_LEVELS = [("armv8.3-a", ["jscvt", "fcma", "paca"]), ("armv8.4-a", ["flagm", "dit", "ilrcpc"]),
                ("armv8.5-a", ["flagm2", "frint", "sb", "ssbs"])]
# Scheduling model by CPU part (ARM cores; newer ones use the nearest model this clang knows).
_TUNE_ARM = {0xd85: (9, "cortex-x4"), 0xd82: (9, "cortex-x4"), 0xd4e: (8, "cortex-x3"), 0xd48: (7, "cortex-x2"),
             0xd44: (6, "cortex-x1"), 0xd87: (5, "cortex-a720"), 0xd81: (5, "cortex-a720"), 0xd4d: (4, "cortex-a715"),
             0xd47: (3, "cortex-a710"), 0xd41: (2, "cortex-a78"), 0xd0d: (1, "cortex-a77"), 0xd0b: (0, "cortex-a76")}


def cpu_flags_from_cpuinfo(text):
    """(compiler flags, cpuinfo features the pack then needs, description) for a phone's
    /proc/cpuinfo, or None if it is not an ARMv8.2 chip. Only what every core lists is used
    (big and little cores can differ). SVE/SME are left alone: little gain for this code."""
    feats, parts = None, set()
    impl = part = None
    for line in text.splitlines():
        k, _, v = line.partition(":")
        k, v = k.strip(), v.strip()
        if k == "Features":
            f = set(v.split())
            feats = f if feats is None else feats & f
        elif k == "CPU implementer":
            impl = int(v, 0)
        elif k == "CPU part":
            part = int(v, 0)
            parts.add((impl, part))
    if not feats or "atomics" not in feats:
        return None
    arch, need = "armv8.2-a", ["atomics"]
    for name, req in _TUNE_LEVELS:
        if not all(r in feats for r in req):
            break
        arch, need = name, need + req
    extras = ""
    for feat, flag in _TUNE_EXTRAS:
        if feat in feats:
            extras += flag
            need.append(feat)
    if "fphp" in feats and "asimdhp" in feats:
        extras += "+fp16"
        need += ["fphp", "asimdhp"]
    tune = None
    best = max((_TUNE_ARM[p] for i, p in parts if i == 0x41 and p in _TUNE_ARM), default=None)
    if best:
        tune = best[1]
    elif any(i == 0x51 for i, _ in parts):
        tune = "cortex-x4"          # Qualcomm Oryon: no model of its own in this clang; the widest one
    flags = f"-march={arch}{extras}" + (f" -mtune={tune}" if tune else "")
    return flags, sorted(set(need)), f"{arch}{extras}" + (f", scheduled like {tune}" if tune else "")


def phone_cpu(tc, rep):
    """cpu_flags_from_cpuinfo for the one phone connected by USB, or None (generic build)."""
    try:
        out = _adb(tc, ["devices"], check=False, timeout=15)
        devices = [l.split()[0] for l in out.splitlines()[1:] if l.strip().endswith("\tdevice") or l.strip().endswith(" device")]
        if len(devices) != 1:
            rep.log("Tune for the connected phone: no phone (or more than one) is connected by USB; "
                    "building for any phone from 2018 on instead.")
            return None
        got = cpu_flags_from_cpuinfo(_adb(tc, ["shell", "cat", "/proc/cpuinfo"], check=False, timeout=15))
        model = _adb(tc, ["shell", "getprop", "ro.product.model"], check=False, timeout=15).strip()
    except Exception as e:
        rep.log(f"Tune for the connected phone: could not read the phone's processor ({e}); building for any phone.")
        return None
    if not got:
        rep.log("Tune for the connected phone: this phone's processor was not recognised; building for any phone.")
        return None
    rep.log(f"Tuned for the connected phone ({model or 'unknown model'}): {got[2]}. "
            "This pack will only start on phones with the same processor features or newer.")
    return got


PGO_USE_FLAGS = "-Wno-profile-instr-unprofiled -Wno-profile-instr-out-of-date -Wno-profile-instr-missing"


def configure(tc, work, recomp, spu_inputs, log, rep, build_type, max_opt=False, pgo=("off", None), cpu=None):
    proj = make_project(tc, work, max_opt)
    build = os.path.join(work, "build-android")
    cfg = [tc.cmake(), "-S", proj, "-B", build, "-G", "Ninja",
           f"-DCMAKE_MAKE_PROGRAM={fwd(tc.ninja())}",
           f"-DCMAKE_TOOLCHAIN_FILE={fwd(tc.toolchain_file())}",
           "-DANDROID_ABI=arm64-v8a", f"-DANDROID_PLATFORM=android-{API_LEVEL}",
           f"-DCMAKE_BUILD_TYPE={build_type}",
           f"-DPS3RECOMP_DIR={fwd(tc.ps3recomp)}", f"-DRECOMP_DIR={fwd(recomp)}",
           f"-DPython3_EXECUTABLE={fwd(tc.python())}",
           f"-DSDL2_DIR={fwd(os.path.join(tc.sdl, 'lib', 'cmake', 'SDL2'))}",
           "-DCMAKE_FIND_ROOT_PATH=" + ";".join(fwd(p) for p in [tc.sdl, tc.glslang] if os.path.isdir(p)),
           *([f"-Dglslang_DIR={fwd(os.path.join(tc.glslang, 'lib', 'cmake', 'glslang'))}"]
             if os.path.isdir(tc.glslang) else []),
           "-DPS3RECOMP_RSX_VULKAN=ON", f"-DPS3RECOMP_VULKAN_INCLUDE_DIR={fwd(tc.vulkan_headers)}",
           "-DPS3RECOMP_ATRAC_LGPL=ON"]
    # PGO (pgo_profile): the same flags for every file, the runtime's included. Always passed,
    # empty when off, so switching back also reaches the compiler (a full rebuild either way).
    mode, prof = pgo
    flags = ("-fprofile-generate" if mode == "generate"
             else f'-fprofile-use="{fwd(prof)}" {PGO_USE_FLAGS}' if mode == "use" else "")
    flags = ((cpu[0] if cpu else CPU_FLAGS) + " " + flags).strip()
    link = "-fprofile-generate" if mode == "generate" else ""
    cfg += [f"-DCMAKE_C_FLAGS={flags}", f"-DCMAKE_CXX_FLAGS={flags}", f"-DCMAKE_SHARED_LINKER_FLAGS={link}"]
    cfg += (["-DPORT_ENABLE_SPU=ON", "-DPORT_SPU_INPUTS=" + ";".join(fwd(s) for s in spu_inputs)]
            if spu_inputs else ["-DPORT_ENABLE_SPU=OFF", "-DPORT_SPU_INPUTS="])
    # Keep the build folder (and every compiled file in it) unless it moved or the tools moved:
    # Ninja itself recompiles only what a changed setting or file affects, so a second Convert,
    # or one after a CellNative update, carries on instead of starting over.
    stamp_path = os.path.join(work, "build.stamp")
    where = [fwd(proj), fwd(build), fwd(tc.toolchain_file()), fwd(tc.ninja()), fwd(tc.ps3recomp)]
    stamp = json.dumps({"where": where})
    if os.path.isdir(build) and _build_where(stamp_path) != where:
        shutil.rmtree(build)
    if os.path.exists(stamp_path):
        os.remove(stamp_path)
    run(cfg, rep, log=log)
    with open(stamp_path, "w") as f:
        f.write(stamp)
    return build


def compile_native(tc, work, build, jobs, log, rep, frac0, frac1, max_opt=False):
    """Compile with live progress and a time estimate from Ninja's [n/total] lines."""
    rep.stage(f"Compiling for Android ({jobs} at a time)")
    t0 = time.time()
    state = {"first": None}

    def on_line(line):
        m = re.match(r"\[(\d+)/(\d+)\]", line)
        if not m:
            return
        n, total = int(m.group(1)), int(m.group(2))
        now = time.time()
        if state["first"] is None:
            state["first"] = (now, n)
        f0, n0 = state["first"]
        detail = f"{n:,} of {total:,} files"
        if n - n0 >= max(3, jobs) and now > f0:
            rate = (n - n0) / (now - f0)
            detail += f", about {human_time((total - n) / rate)} left"
        rep.progress(frac0 + (frac1 - frac0) * n / total, detail)

    failed = set()
    recomp = os.path.join(work, "recompiled")

    def on_any(line):
        m = re.match(r"FAILED: .*?[/\\](ppu_recomp_\d+\.cpp)\.o\b", line)
        if m:
            failed.add(m.group(1))
        on_line(line)

    o0_list = os.path.join(work, "o0_sources.txt")
    o1_list = os.path.join(work, "o1_sources.txt")

    def listed(path):
        return set(open(path).read().split("\n")) - {""} if os.path.exists(path) else set()

    # 1: everything; 2: what failed, fewer at once (memory); then what still fails, one at a time
    # with lighter settings: -O1 (maximum optimisation only), then -O0.
    plan = ([(jobs, None)] + ([(max(1, jobs // 3), None)] if jobs > 1 else [])
            + ([(1, "-O1")] if max_opt else []) + [(1, "-O0")])
    for i, (j, lighter) in enumerate(plan):
        try:
            if i:
                state["first"] = None
                if lighter:
                    names = sorted(failed)
                    if not names:
                        raise CellNativeError("the compiler failed on a file that is not game code; see build.log")
                    path = o1_list if lighter == "-O1" else o0_list
                    with open(path, "w") as f:
                        f.write("\n".join(sorted(listed(path) | {fwd(os.path.join(recomp, n)) for n in names})) + "\n")
                    if lighter == "-O1":
                        rep.log(f"Building {', '.join(names)} at the normal setting (-O1): the compiler crashes on "
                                "them at maximum optimisation. Everything else keeps -O2.")
                    else:
                        rep.log(f"Building {', '.join(names)} with lighter compiler settings (-O0): the compiler "
                                "crashes on them at the normal setting. Those parts of the game run a bit slower.")
                    rep.stage(f"Compiling the last files with lighter settings ({lighter})")
                    run([tc.cmake(), "-S", os.path.join(work, "project"), "-B", build], rep, log=log, quiet=True)
                else:
                    rep.stage(f"Compiling the rest, {j} at a time")
                failed.clear()
            run([tc.cmake(), "--build", build, "--target", "MyGameRecomp", "-j", str(j), "--", "-k", "0"],
                rep, log=log, on_line=on_any, quiet=True)
            break
        except CellNativeError as e:
            if str(e) == "cancelled" or i == len(plan) - 1:
                raise
            if not plan[i + 1][1]:
                rep.log(f"The compiler stopped on {len(failed) or 'a'} file(s) (usually not enough memory with "
                        f"{j} at a time). Everything else is compiled; trying them again with {plan[i + 1][0]} at a time.")
    secs = time.time() - t0
    rep.log(f"Compiled in {human_time(secs)}")
    so = os.path.join(build, "libmain.so")
    if not os.path.exists(so):
        raise CellNativeError("the build finished but produced no libmain.so")
    stripped = os.path.join(work, "libmain.so")
    run([tc.ndk_bin("llvm-strip"), "--strip-debug", so, "-o", stripped], rep, log=log, quiet=True)
    rep.log(f"Game code: {os.path.getsize(stripped) / 1e6:.1f} MB "
            f"(full debug copy kept for crash reports: {so})")
    return stripped, secs


# ---------------------------------------------------------------------------
# APK
# ---------------------------------------------------------------------------
def make_icon(src_png, dest_png, label):
    """ICON0.PNG is 320x176; launchers want a square. Center it on a dark tile."""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        shutil.copy(src_png or os.path.join(HERE, "player", "default_icon.png"), dest_png)
        return
    size = 432
    tile = Image.new("RGBA", (size, size), (18, 20, 28, 255))
    if src_png and os.path.exists(src_png):
        img = Image.open(src_png).convert("RGBA")
        img.thumbnail((size - 24, size - 24))
        tile.alpha_composite(img, ((size - img.width) // 2, (size - img.height) // 2))
    else:
        d = ImageDraw.Draw(tile)
        d.ellipse((96, 96, 336, 336), outline=(90, 170, 255, 255), width=18)
        d.text((size // 2, size // 2), label[:10], fill=(230, 235, 245, 255), anchor="mm")
    tile.save(dest_png)


def _link(tc, manifest_text, apk_dir, name, res_zip, log, rep):
    man_path = os.path.join(apk_dir, name + ".AndroidManifest.xml")
    with open(man_path, "w", encoding="utf-8") as f:
        f.write(manifest_text)
    out = os.path.join(apk_dir, name + ".linked.apk")
    cmd = [tc.bt("aapt2"), "link", "-o", out, "-I", tc.android_jar, "--manifest", man_path]
    if res_zip:
        cmd.append(res_zip)
    run(cmd, rep, log=log, quiet=True)
    return out


def _finish_apk(tc, unaligned, out, log, rep):
    aligned = unaligned + ".aligned"
    run([tc.bt("zipalign"), "-f", "-P", "16", "4", unaligned, aligned], rep, log=log, quiet=True)
    os.remove(unaligned)            # game data makes these big; keep one copy at a time
    apksigner = [tc.java("java"), "-jar", os.path.join(tc.build_tools, "lib", "apksigner.jar")]
    run(apksigner + ["sign", "--ks", tc.keystore, "--ks-pass", "pass:cellnative", "--key-pass", "pass:cellnative",
                     "--ks-key-alias", "cellnative", "--out", out, aligned], rep, log=log, quiet=True)
    run(apksigner + ["verify", out], rep, log=log, quiet=True)
    for p in (unaligned, aligned, out + ".idsig"):
        if os.path.exists(p):
            os.remove(p)
    return out


PHONE_APP_ID = "org.cellnative.app"
PACK_FORMAT = 1


def _app_version_code():
    a, b, c = (int(x) for x in APP_VERSION.split("."))
    return a * 10000 + b * 100 + c


def make_app_icon(dest_png):
    try:
        from PIL import Image
        img = Image.open(os.path.join(HERE, "app.ico")).convert("RGBA").resize((432, 432))
        img.save(dest_png)
    except Exception:
        shutil.copy(os.path.join(HERE, "player", "default_icon.png"), dest_png)


def build_phone_app(tc, rep, log=None):
    """The CellNative app for the phone (one install; games are added to its library).
    Rebuilt only when CellNative itself changes."""
    out = os.path.join(tc.tools, f"{APP_NAME}-app.apk")
    selftest = os.path.join(HERE, "player", "selftest.cnpack")
    # Native libraries shipped with the app itself: Lossless Scaling frame generation (lsfg-vk,
    # MIT) as a Vulkan layer the game's process can enable (Android finds app layers in the
    # app's own native-library folder, so these are extracted on install).
    app_libs = sorted(glob.glob(os.path.join(HERE, "player", "lib", "*.so")))
    stamp_want = (APP_VERSION + ":" + sha256(os.path.join(HERE, "player", "classes.dex"))
                  + (":" + sha256(selftest) if os.path.exists(selftest) else "")
                  + "".join(":" + sha256(p) for p in app_libs))
    stamp = out + ".stamp"
    if os.path.exists(out) and os.path.exists(stamp) and open(stamp).read().strip() == stamp_want:
        return out
    rep.stage("Building the CellNative phone app")
    work = os.path.join(HOME, "work", "_app")
    if os.path.isdir(work):
        shutil.rmtree(work)
    res = os.path.join(work, "res", "mipmap-xxxhdpi")
    os.makedirs(res)
    make_app_icon(os.path.join(res, "ic_launcher.png"))
    # Android Game Mode: the app supports the "performance" mode, and the system may not
    # downscale the picture or override the frame rate behind the game's back.
    os.makedirs(os.path.join(work, "res", "xml"))
    with open(os.path.join(work, "res", "xml", "game_mode_config.xml"), "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="utf-8"?>\n'
                '<game-mode-config xmlns:android="http://schemas.android.com/apk/res/android"\n'
                '    android:supportsBatteryGameMode="false"\n'
                '    android:supportsPerformanceGameMode="true"\n'
                '    android:allowGameDownscaling="false"\n'
                '    android:allowGameFpsOverride="false" />\n')
    if not os.path.exists(tc.keystore):
        make_keystore(rep, tc)
    with open(os.path.join(HERE, "player", "AndroidManifest.xml.in"), encoding="utf-8") as f:
        manifest = (f.read().replace("@PACKAGE@", PHONE_APP_ID).replace("@LABEL@", APP_NAME)
                    .replace("@VERSION_CODE@", str(_app_version_code())).replace("@VERSION_NAME@", APP_VERSION))
    res_zip = os.path.join(work, "res.zip")
    run([tc.bt("aapt2"), "compile", "--dir", os.path.join(work, "res"), "-o", res_zip], rep, log=log, quiet=True)
    base = _link(tc, manifest, work, "app", res_zip, log, rep)
    sdl_so = os.path.join(work, "libSDL2.so")
    run([tc.ndk_bin("llvm-strip"), "--strip-unneeded", os.path.join(tc.sdl, "lib", "libSDL2.so"), "-o", sdl_so],
        rep, log=log, quiet=True)
    with zipfile.ZipFile(base, "a") as z:
        z.write(os.path.join(HERE, "player", "classes.dex"), "classes.dex", compress_type=zipfile.ZIP_DEFLATED)
        z.write(sdl_so, "lib/arm64-v8a/libSDL2.so", compress_type=zipfile.ZIP_STORED)
        for lib in app_libs:
            z.write(lib, "lib/arm64-v8a/" + os.path.basename(lib), compress_type=zipfile.ZIP_STORED)
        if os.path.exists(selftest):     # Settings > Graphics self-test
            z.write(selftest, "assets/selftest.cnpack", compress_type=zipfile.ZIP_STORED)
    _finish_apk(tc, base, out, log, rep)
    with open(stamp, "w") as f:
        f.write(stamp_want)
    return out


def make_pack(out_path, *, title, title_id, version, libmain, elf, icon, info, rep, cpu=None):
    """A .cnpack: the game's code for the phone, plus what the library shows. The game's own
    files are not in it: the phone reads them where they sit (folder or .iso)."""
    rep.stage("Writing the pack")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    meta = {
        "format": PACK_FORMAT, "cellnative": APP_VERSION, "title": title, "title_id": title_id,
        "version": version, "source_kind": info.get("source_kind", "none") if info else "none",
        "source_name": info.get("source_name", "") if info else "",
        "elf_sha256": sha256(elf), "built": time.strftime("%Y-%m-%d %H:%M"),
        "cpu": "armv8.2",      # see CPU_FLAGS; the app refuses to start it on an older chip
    }
    if cpu:                # tuned for one phone: the features the app checks before starting it
        meta["cpu_features"] = cpu[1]
    if info and info.get("disc_key"):
        meta["disc_key"] = info["disc_key"]
    tmp_icon = out_path + ".icon.png"
    make_icon(icon, tmp_icon, title_id)
    tmp = out_path + ".part"
    with zipfile.ZipFile(tmp, "w") as z:
        z.writestr("pack.json", json.dumps(meta, indent=2), compress_type=zipfile.ZIP_DEFLATED)
        z.write(libmain, "libgame.so", compress_type=zipfile.ZIP_DEFLATED)
        z.write(elf, "EBOOT.elf", compress_type=zipfile.ZIP_DEFLATED)
        z.write(tmp_icon, "icon.png", compress_type=zipfile.ZIP_STORED)
    os.remove(tmp_icon)
    os.replace(tmp, out_path)
    return out_path


# ---------------------------------------------------------------------------
# the phone, over USB
# ---------------------------------------------------------------------------
PHONE_DIR = "/sdcard/CellNative"


def _adb(tc, args, check=True, timeout=None):
    p = subprocess.run([tc.adb()] + args, capture_output=True, text=True, errors="replace",
                       creationflags=_NO_WINDOW, timeout=timeout)
    if check and p.returncode != 0:
        raise CellNativeError("adb " + " ".join(args[:2]) + " failed: " + (p.stderr or p.stdout).strip()[-400:])
    return p.stdout


def _one_phone(tc):
    if not os.path.exists(tc.adb()):
        raise CellNativeError("adb is not installed yet. Press Install tools.")
    out = _adb(tc, ["devices"])
    lines = [l for l in out.splitlines()[1:] if l.strip()]
    devices = [l.split()[0] for l in lines if l.split()[-1] == "device"]
    if not devices:
        if any("unauthorized" in l for l in lines):
            raise CellNativeError("The phone is connected but has not allowed this PC yet. Unlock it and tap "
                                  "Allow on the USB debugging prompt, then try again.")
        raise CellNativeError("No phone found. Connect it with a USB cable and turn on USB debugging: "
                              "Settings > About phone > Software information > tap Build number 7 times, then "
                              "Settings > Developer options > USB debugging.")
    if len(devices) > 1:
        raise CellNativeError("More than one phone is connected; connect only the one to use.")
    return devices[0]


def install_phone_app(rep):
    tc = Toolchain()
    _one_phone(tc)
    apk = build_phone_app(tc, rep)
    rep.stage("Installing the CellNative app on the phone")
    rep.progress(None, "installing")
    p = subprocess.run([tc.adb(), "install", "-r", apk], capture_output=True, text=True, errors="replace",
                       creationflags=_NO_WINDOW)
    if p.returncode != 0 and "UPDATE_INCOMPATIBLE" in (p.stdout + p.stderr):
        # A CellNative app signed on another PC (e.g. a test build) is installed: Android only
        # updates an app signed with the same key, so replace it. Its library is reset.
        rep.log("The CellNative app on the phone was signed elsewhere; replacing it (its library is reset).")
        _adb(tc, ["uninstall", PHONE_APP_ID], check=False)
        run([tc.adb(), "install", apk], rep, quiet=True)
    elif p.returncode != 0:
        raise CellNativeError("Installing the app failed: " + (p.stdout + p.stderr).strip()[-400:])
    # Reading games in place needs all files access; adb can grant it, so the phone does not have to ask.
    _adb(tc, ["shell", "appops", "set", "--uid", PHONE_APP_ID, "MANAGE_EXTERNAL_STORAGE", "allow"], check=False)
    rep.log("CellNative app installed on the phone.")


def _remote_size(tc, path):
    out = _adb(tc, ["shell", "stat", "-c", "%s", path], check=False).strip()
    return int(out) if out.isdigit() else -1


def send_to_phone(pack, info, rep, send_game=True):
    """Install/refresh the app, copy the game (if needed) and its pack, add it to the library."""
    tc = Toolchain()
    _one_phone(tc)
    install_phone_app(rep)
    _adb(tc, ["shell", "mkdir", "-p", PHONE_DIR])
    remote_source = ""
    if info and info.get("source_kind") in ("iso", "dir") and send_game:
        src = info["source_path"]
        remote_source = f"{PHONE_DIR}/{info['source_name']}"
        size = os.path.getsize(src) if info["source_kind"] == "iso" else info.get("data_bytes", 0)
        if info["source_kind"] == "iso" and _remote_size(tc, remote_source) == size:
            rep.log(f"{info['source_name']} is already on the phone")
        else:
            rep.stage(f"Copying {info['source_name']} to the phone ({size / 1e9:.1f} GB)")
            rep.progress(None, "copying the game (keep the phone unlocked and connected)")
            if info["source_kind"] == "iso":
                run([tc.adb(), "push", src, remote_source], rep, quiet=True)
            else:
                run([tc.adb(), "push", "--sync", src, PHONE_DIR + "/"], rep, quiet=True)
    remote_pack = f"{PHONE_DIR}/{os.path.basename(pack)}"
    rep.stage("Copying the pack and adding the game to the library")
    run([tc.adb(), "push", pack, remote_pack], rep, quiet=True)
    args = ["shell", "am", "start", "-n", f"{PHONE_APP_ID}/org.cellnative.player.LibraryActivity",
            "--es", "import_pack", f"'{remote_pack}'"]
    if remote_source:
        args += ["--es", "import_source", f"'{remote_source}'"]
    _adb(tc, args)
    rep.progress(1.0, "on the phone")
    rep.log("Done: the game is in CellNative's library on the phone.")


def _prepare(rep):
    tc = Toolchain()
    missing = tc.missing()
    if missing:
        raise CellNativeError("The tools are not installed yet (missing: " + ", ".join(missing) + "). Run setup first.")
    install_bundled(rep, tc)
    return tc


def convert(game_path, *, elf=None, rap=None, disc_key=None, output_dir=None, jobs=None, no_spu=False,
            title=None, build_type="Release", rep=None, max_opt=False, pgo_generate=False, tune_phone=False):
    """A game folder or .iso -> <Title> [ID].cnpack (and the phone app next to it)."""
    rep = rep or Reporter()
    tc = _prepare(rep)
    info = inspect_game(game_path, elf, disc_key)
    if not can_convert(info):
        raise CellNativeError(info["elf_message"])
    title_arg = title
    title = title or info["title"]
    tid = info["title_id"]
    jobs = jobs or default_jobs()
    rep.log(f"{title} [{tid}] v{info['version']}  ({info['source_kind']}: {info['source_path']})")
    if info["sprx"]:
        rep.log(f"Note: the game ships {len(info['sprx'])} extra code module(s) ({', '.join(info['sprx'][:4])}"
                f"{'...' if len(info['sprx']) > 4 else ''}). They are not converted yet; the game may stop "
                "when it loads one.")

    work = os.path.join(HOME, "work", tid)
    os.makedirs(work, exist_ok=True)
    log = os.path.join(work, "build.log")
    open(log, "w").close()
    t_start = time.time()
    stats = {"title": title, "title_id": tid, "jobs": jobs, "ram_gb": round(host_ram_gb()), "cpus": os.cpu_count(),
             "source": info["source_kind"]}

    if info["source_kind"] == "pkg":
        # From here on the unpacked folder is the source: decrypting and sending work as for any folder.
        info = dict(inspect_game(install_pkg(tc, info, rep, log), elf), pkg_path=info["pkg_path"])
        # Some PSN PARAM.SFOs carry no CONTENT_ID; the package header always does (the .rap is named after it).
        info["content_id"] = info["content_id"] or read_pkg_header(info["pkg_path"])["content_id"]
        if not can_convert(info):
            raise CellNativeError(info["elf_message"])
        stats["source"] = "pkg"
        title = title_arg or info["title"]
        stats["title"] = title
    if info["source_kind"] == "iso" and not elf:
        extract_from_iso(info, rep)
    if info["elf_status"] == "encrypted":
        info["elf"] = decrypt_game(tc, info, work, rep, log, rap=rap)
    rep.log(f"EBOOT: {info['elf']}")

    rep.progress(0.01, "finding functions")
    hot = hot_functions(tc, tid, work, rep)
    pgo = pgo_profile(tc, tid, work, rep, generate=pgo_generate)
    cpu = phone_cpu(tc, rep) if tune_phone else None
    recomp, lstats = lift(tc, info["elf"], work, log, rep, hot=hot)
    stats.update(lstats)
    stats["lift_s"] = round(time.time() - t_start)
    rep.progress(0.12, "configuring")

    # Compilers at once: what was asked for, but no more than this PC's memory allows for files this big.
    # Sized for nearly all files; the odd giant one that runs out of memory is retried with fewer at once.
    typical = lstats.get("typical_mb") or lstats.get("largest_mb")
    safe = default_jobs(typical)
    if jobs > safe:
        rep.log(f"Compiling {safe} at a time instead of {jobs}: most files are up to "
                f"{typical:.0f} MB and this PC has {host_ram_gb():.0f} GB of memory")
        jobs = safe
    if max_opt:
        # -O2 needs roughly twice the memory and time of -O1 per file.
        jobs = max(1, jobs // 2)
        rep.log(f"Maximum optimisation: all game code at -O2, {jobs} files at a time. This takes several "
                "hours (switching back to the normal setting later recompiles everything again).")
    stats["jobs"] = jobs
    stats["optimisation"] = "maximum" if max_opt else "normal"
    stats["pgo"] = pgo[0]
    stats["cpu"] = cpu[2] if cpu else "any (armv8.2)"

    rep.stage("Preparing the build")
    spu_failed = os.path.join(work, "spu.failed")
    spu_known_bad = os.path.exists(spu_failed) and open(spu_failed).read() == sha256(info["elf"]) + _bundle_id()
    if spu_known_bad and not no_spu:
        rep.log("Building without SPU programs (they could not be prepared last time either).")
    try:
        if no_spu or spu_known_bad:
            raise CellNativeError("no SPU")
        build = configure(tc, work, recomp, [info["elf"]], log, rep, build_type, max_opt, pgo, cpu)
        stats["spu"] = True
    except CellNativeError:
        if not no_spu and not spu_known_bad:
            rep.log("The SPU programs could not be prepared; trying again without them "
                    "(the game may stop where it needs them).")
            with open(spu_failed, "w") as f:
                f.write(sha256(info["elf"]) + _bundle_id())
            spu_report = os.path.join(work, "build-android", "generated_spu", "inventory.json")
            if os.path.exists(spu_report):
                shutil.copy(spu_report, os.path.join(work, "spu_inventory.json"))
        build = configure(tc, work, recomp, [], log, rep, build_type, max_opt, pgo, cpu)
        stats["spu"] = False
    libmain, compile_s = compile_native(tc, work, build, jobs, log, rep, 0.15, 0.95, max_opt)
    stats["compile_s"] = round(compile_s)

    out_dir = output_dir or default_output_dir()
    safe = re.sub(r"[^A-Za-z0-9 _.-]", "", title).strip() or tid
    pack = make_pack(os.path.join(out_dir, f"{safe} [{tid}].cnpack"), title=title, title_id=tid,
                     version=info["version"], libmain=libmain, elf=info["elf"], icon=info["icon"], info=info, rep=rep, cpu=cpu)
    app = build_phone_app(tc, rep, log)
    shutil.copy(app, os.path.join(out_dir, f"{APP_NAME} phone app.apk"))
    stats["total_s"] = round(time.time() - t_start)
    stats["pack_mb"] = round(os.path.getsize(pack) / 1e6, 1)
    stats["game_gb"] = round(info.get("data_bytes", 0) / 1e9, 2)
    with open(os.path.join(work, "stats.json"), "w") as f:
        json.dump(stats, f, indent=2)
    rep.progress(1.0, f"done in {human_time(stats['total_s'])}")
    rep.log(f"Done in {human_time(stats['total_s'])}: {pack} ({stats['pack_mb']} MB)")
    return pack, stats, info


def build_test(*, output_dir=None, jobs=None, rep=None, pgo=("off", None)):
    """The toolkit's synthetic boot title as a pack (no game files needed)."""
    rep = rep or Reporter()
    tc = _prepare(rep)
    jobs = jobs or default_jobs()
    work = os.path.join(HOME, "work", "CELLTEST1")
    os.makedirs(work, exist_ok=True)
    log = os.path.join(work, "build.log")
    open(log, "w").close()
    t0 = time.time()
    rep.stage("Building the test title")
    elf, recomp = smoke_lift(tc, work, log, rep)
    rep.progress(0.1, "configuring")
    build = configure(tc, work, recomp, [], log, rep, "Release", pgo=pgo)
    libmain, _ = compile_native(tc, work, build, jobs, log, rep, 0.15, 0.95)
    out_dir = output_dir or default_output_dir()
    pack = make_pack(os.path.join(out_dir, f"{APP_NAME}-Test.cnpack"), title=f"{APP_NAME} Test",
                     title_id="CELLTEST1", version="1.0", libmain=libmain, elf=elf, icon=None, info=None, rep=rep)
    app = build_phone_app(tc, rep, log)
    shutil.copy(app, os.path.join(out_dir, f"{APP_NAME} phone app.apk"))
    rep.progress(1.0, "done")
    rep.log(f"Done in {human_time(time.time() - t0)}: {pack}")
    return pack


# ---------------------------------------------------------------------------
# command line
# ---------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(prog=APP_NAME, description=f"{APP_NAME}: PS3 game -> standalone Android app",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("gui", help="open the window (the default)")
    sub.add_parser("setup", help="download the tools (one time)")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-o", "--output-dir", help=f"where APKs go (default {default_output_dir()})")
    common.add_argument("-j", "--jobs", type=int, help=f"compile jobs (default {default_jobs()})")
    b = sub.add_parser("build", parents=[common], help="convert a game")
    b.add_argument("game", help="a .iso, the folder holding PS3_GAME, or the game's own folder")
    b.add_argument("--elf", help="a decrypted EBOOT to use instead of decrypting USRDIR/EBOOT.BIN")
    b.add_argument("--rap", help="PSN games: the game's license file (.rap)")
    b.add_argument("--disc-key", help="encrypted .iso: the game's disc key (32 hex digits)")
    b.add_argument("--title", help="app name (default: the game's title)")
    b.add_argument("--no-spu", action="store_true", help="skip SPU programs")
    b.add_argument("--send", action="store_true", help="send the game and its pack to the USB-connected phone")
    b.add_argument("--build-type", default="Release", choices=["Release", "RelWithDebInfo"])
    b.add_argument("--max-opt", action="store_true",
                   help="maximum optimisation: all game code at -O2 (several hours; an overnight build)")
    b.add_argument("--tune-phone", action="store_true",
                   help="build for the processor of the USB-connected phone (the pack then needs that chip or newer)")
    b.add_argument("--counting-build", action="store_true",
                   help="profile-guided optimisation, step 1: a build that counts every branch while you play; "
                        "the next Convert with the phone connected compiles with those counts")
    t = sub.add_parser("test", parents=[common], help="build the built-in test title")
    t.add_argument("--send", action="store_true", help="send the test pack to the USB-connected phone")
    t.add_argument("--pgo", choices=["off", "generate", "use"], default="off", help=argparse.SUPPRESS)
    t.add_argument("--pgo-file", help=argparse.SUPPRESS)
    sub.add_parser("phone-app", parents=[common], help="write the CellNative phone app (.apk) to the output folder")
    r = sub.add_parser("run-script", help=argparse.SUPPRESS)       # used by the .exe to run Python tools
    r.add_argument("script")
    r.add_argument("args", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)

    if args.cmd in (None, "gui"):
        import cellnative_gui
        return cellnative_gui.main()
    if args.cmd == "run-script":
        import runpy
        sys.argv = [args.script] + args.args
        sys.path.insert(0, os.path.dirname(os.path.abspath(args.script)))
        runpy.run_path(args.script, run_name="__main__")
        return 0
    try:
        if args.cmd == "setup":
            setup()
        elif args.cmd == "build":
            pack, _, info = convert(args.game, elf=args.elf, rap=args.rap, disc_key=args.disc_key,
                                    output_dir=args.output_dir, jobs=args.jobs, no_spu=args.no_spu,
                                    title=args.title, build_type=args.build_type, max_opt=args.max_opt,
                                    pgo_generate=args.counting_build, tune_phone=args.tune_phone)
            if args.send:
                send_to_phone(pack, info, Reporter())
        elif args.cmd == "test":
            pack = build_test(output_dir=args.output_dir, jobs=args.jobs,
                              pgo=(args.pgo, os.path.abspath(args.pgo_file) if args.pgo_file else None))
            if args.send:
                send_to_phone(pack, None, Reporter())
        elif args.cmd == "phone-app":
            tc = _prepare(Reporter())
            out = os.path.join(args.output_dir or default_output_dir(), f"{APP_NAME} phone app.apk")
            os.makedirs(os.path.dirname(out), exist_ok=True)
            shutil.copy(build_phone_app(tc, Reporter()), out)
            print(out)
    except CellNativeError as e:
        print(f"[{APP_NAME.lower()}] ERROR: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

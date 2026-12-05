"""
CellNative window: pick a PS3 game folder, press Convert, get an Android APK.

All the work happens in cellnative.py on a background thread; this file only
shows its progress.
"""

import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

import cellnative as cn

BG = "#14161d"
PANEL = "#1c1f29"
FG = "#e6e9f0"
DIM = "#9aa1b2"
ACCENT = "#4c9dff"
OK = "#5fd38d"
WARN = "#f2c14e"
BAD = "#ff6b6b"


class QueueReporter(cn.Reporter):
    """Runs on the worker thread; hands every event to the window through a queue."""

    def __init__(self, q, cancel_flag):
        self.q = q
        self.cancel_flag = cancel_flag

    def log(self, msg):
        self.q.put(("log", msg))

    def stage(self, name):
        self.q.put(("stage", name))
        self.q.put(("log", "== " + name))

    def progress(self, fraction, detail=""):
        self.q.put(("progress", fraction, detail))

    def cancelled(self):
        return self.cancel_flag.is_set()


class App:
    def __init__(self, root):
        self.root = root
        self.q = queue.Queue()
        self.cancel_flag = threading.Event()
        self.worker = None
        self.game = None
        self.icon_img = None
        self.started = None
        self.last_pack = None
        self.last_info = None
        self.settings_path = os.path.join(cn.HOME, "settings.json")
        self.settings = self._load_settings()

        root.title(f"{cn.APP_NAME} – PS3 games to Android apps")
        root.configure(bg=BG)
        root.minsize(760, 660)
        self._style()
        self._build()
        self.refresh_tools()
        if self.settings.get("last_game") and os.path.exists(self.settings["last_game"]):
            self.load_game(self.settings["last_game"], quiet=True)
        root.after(100, self.poll)
        root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ---------------------------------------------------------------- layout
    def _style(self):
        s = ttk.Style(self.root)
        s.theme_use("clam")
        s.configure(".", background=BG, foreground=FG, fieldbackground=PANEL, bordercolor="#2a2f3c",
                    font=("Segoe UI", 10))
        s.configure("TFrame", background=BG)
        s.configure("Panel.TFrame", background=PANEL)
        s.configure("TLabel", background=BG, foreground=FG)
        s.configure("Panel.TLabel", background=PANEL, foreground=FG)
        s.configure("Dim.TLabel", background=PANEL, foreground=DIM)
        s.configure("DimBG.TLabel", background=BG, foreground=DIM)
        s.configure("Title.TLabel", background=PANEL, foreground=FG, font=("Segoe UI", 15, "bold"))
        s.configure("App.TLabel", background=BG, foreground=FG, font=("Segoe UI", 17, "bold"))
        s.configure("Head.TLabel", background=BG, foreground=DIM, font=("Segoe UI", 9, "bold"))
        s.configure("TButton", background="#2a2f3c", foreground=FG, borderwidth=0, padding=(12, 6))
        s.map("TButton", background=[("active", "#353b4b"), ("disabled", "#20232d")],
              foreground=[("disabled", "#5d6475")])
        s.configure("Accent.TButton", background=ACCENT, foreground="#0b1220", font=("Segoe UI", 11, "bold"),
                    padding=(18, 10))
        s.map("Accent.TButton", background=[("active", "#6aafff"), ("disabled", "#2a3a55")],
              foreground=[("disabled", "#7b8aa5")])
        s.configure("TCheckbutton", background=PANEL, foreground=FG)
        s.map("TCheckbutton", background=[("active", PANEL)])
        s.configure("TSpinbox", arrowsize=12, foreground=FG)
        s.configure("TEntry", foreground=FG)
        s.configure("Horizontal.TProgressbar", troughcolor=PANEL, background=ACCENT, bordercolor=PANEL,
                    lightcolor=ACCENT, darkcolor=ACCENT, thickness=14)

    def _build(self):
        r = self.root
        outer = ttk.Frame(r, padding=16)
        outer.pack(fill="both", expand=True)

        top = ttk.Frame(outer)
        top.pack(fill="x")
        ttk.Label(top, text=cn.APP_NAME, style="App.TLabel").pack(side="left")
        ttk.Label(top, text=f"  v{cn.APP_VERSION} · PS3 → Android", style="DimBG.TLabel").pack(side="left", pady=(6, 0))
        self.tools_btn = ttk.Button(top, text="Install tools", command=self.install_tools)
        self.tools_btn.pack(side="right")
        self.tools_lbl = ttk.Label(top, text="", style="DimBG.TLabel")
        self.tools_lbl.pack(side="right", padx=10)

        # game
        ttk.Label(outer, text="GAME", style="Head.TLabel").pack(anchor="w", pady=(16, 4))
        g = ttk.Frame(outer, style="Panel.TFrame", padding=14)
        g.pack(fill="x")
        self.icon_lbl = tk.Label(g, bg=PANEL, width=20, height=6, text="no game", fg=DIM)
        self.icon_lbl.grid(row=0, column=0, rowspan=5, sticky="nw", padx=(0, 14))
        self.title_lbl = ttk.Label(g, text="Choose your game: a folder, a .iso or a .pkg", style="Title.TLabel")
        self.title_lbl.grid(row=0, column=1, sticky="w")
        self.id_lbl = ttk.Label(g, text="A disc image (.iso), a PS3 package (.pkg), the folder that holds PS3_GAME, "
                                        "or the game's own folder (for example RPCS3's dev_hdd0/game/<ID>).", style="Dim.TLabel",
                                wraplength=430, justify="left")
        self.id_lbl.grid(row=1, column=1, sticky="w")
        self.elf_lbl = tk.Label(g, text="", bg=PANEL, fg=DIM, wraplength=430, justify="left", anchor="w",
                                font=("Segoe UI", 10))
        self.elf_lbl.grid(row=2, column=1, sticky="we", pady=(6, 0))
        self.sprx_lbl = tk.Label(g, text="", bg=PANEL, fg=WARN, wraplength=430, justify="left", anchor="w",
                                 font=("Segoe UI", 9))
        self.sprx_lbl.grid(row=3, column=1, sticky="we")
        self.key_row = ttk.Frame(g, style="Panel.TFrame")
        ttk.Label(self.key_row, text="Disc key", style="Panel.TLabel").pack(side="left")
        self.disc_key = tk.StringVar()
        ttk.Entry(self.key_row, textvariable=self.disc_key, width=36).pack(side="left", padx=6)
        ttk.Button(self.key_row, text="Apply", command=self.apply_key).pack(side="left")
        self.key_row.grid(row=4, column=1, sticky="w", pady=(6, 0))
        self.key_row.grid_remove()
        btns = ttk.Frame(g, style="Panel.TFrame")
        btns.grid(row=0, column=2, rowspan=5, sticky="ne")
        ttk.Button(btns, text="Choose game folder…", command=self.pick_game).pack(fill="x")
        ttk.Button(btns, text="Choose .iso or .pkg…", command=self.pick_iso).pack(fill="x", pady=(6, 0))
        self.elf_btn = ttk.Button(btns, text="Use a decrypted EBOOT…", command=self.pick_elf)
        self.elf_btn.pack(fill="x", pady=(6, 0))
        self.rap_btn = ttk.Button(btns, text="Choose license (.rap)…", command=self.pick_rap)
        g.columnconfigure(1, weight=1)

        # options
        ttk.Label(outer, text="OPTIONS", style="Head.TLabel").pack(anchor="w", pady=(16, 4))
        o = ttk.Frame(outer, style="Panel.TFrame", padding=14)
        o.pack(fill="x")
        ttk.Label(o, text="Compile jobs", style="Panel.TLabel").grid(row=0, column=0, sticky="w")
        self.jobs = tk.IntVar(value=self.settings.get("jobs") or cn.default_jobs())
        ttk.Spinbox(o, from_=1, to=max(64, os.cpu_count() or 1), textvariable=self.jobs, width=5).grid(
            row=0, column=1, sticky="w", padx=8)
        ttk.Label(o, text=f"This PC: {os.cpu_count()} threads, {cn.host_ram_gb():.0f} GB RAM. "
                          f"Each job needs about 3 GB.", style="Dim.TLabel").grid(row=0, column=2, sticky="w")
        ttk.Label(o, text="Save packs to", style="Panel.TLabel").grid(row=1, column=0, sticky="w", pady=(10, 0))
        self.out_dir = tk.StringVar(value=self.settings.get("output_dir") or cn.default_output_dir())
        ttk.Entry(o, textvariable=self.out_dir).grid(row=1, column=1, columnspan=2, sticky="we", padx=8, pady=(10, 0))
        ttk.Button(o, text="Change…", command=self.pick_out).grid(row=1, column=3, pady=(10, 0))
        self.no_spu = tk.BooleanVar(value=False)
        ttk.Checkbutton(o, text="Skip SPU programs (only if a conversion fails at the SPU step)",
                        variable=self.no_spu).grid(row=2, column=0, columnspan=4, sticky="w", pady=(10, 0))
        self.max_opt = tk.BooleanVar(value=bool(self.settings.get("max_opt")))
        ttk.Checkbutton(o, text="Maximum optimization: all game code compiled at full speed settings "
                               "(takes several hours, good for an overnight run)",
                        variable=self.max_opt).grid(row=3, column=0, columnspan=4, sticky="w", pady=(6, 0))
        self.tune_phone = tk.BooleanVar(value=bool(self.settings.get("tune_phone")))
        ttk.Checkbutton(o, text="Tune for the connected phone: build for its exact processor "
                               "(the pack then only runs on that chip or newer; recompiles everything once)",
                        variable=self.tune_phone).grid(row=6, column=0, columnspan=4, sticky="w", pady=(6, 0))
        # Not remembered between runs: a counting build is a one-off step.
        self.counting = tk.BooleanVar(value=False)
        ttk.Checkbutton(o, text="Counting build (profile-guided optimization, step 1): plays slower and counts "
                               "what the game runs; Convert again afterwards with the phone connected",
                        variable=self.counting).grid(row=4, column=0, columnspan=4, sticky="w", pady=(6, 0))
        self.send_after = tk.BooleanVar(value=bool(self.settings.get("send_after")))
        ttk.Checkbutton(o, text="Send to phone when finished (leave the phone connected by USB)",
                        variable=self.send_after).grid(row=5, column=0, columnspan=4, sticky="w", pady=(6, 0))
        o.columnconfigure(2, weight=1)

        # actions
        a = ttk.Frame(outer)
        a.pack(fill="x", pady=(16, 0))
        self.go_btn = ttk.Button(a, text="Convert", style="Accent.TButton", command=self.convert)
        self.go_btn.pack(side="left")
        self.test_btn = ttk.Button(a, text="Build test pack", command=self.build_test)
        self.test_btn.pack(side="left", padx=8)
        self.cancel_btn = ttk.Button(a, text="Cancel", command=self.cancel, state="disabled")
        self.cancel_btn.pack(side="left")
        self.open_btn = ttk.Button(a, text="Open output folder", command=self.open_out)
        self.open_btn.pack(side="right")
        self.install_btn = ttk.Button(a, text="Send to phone (USB)", command=self.send_phone, state="disabled")
        self.install_btn.pack(side="right", padx=8)
        self.app_btn = ttk.Button(a, text="Get phone app", command=self.get_app)
        self.app_btn.pack(side="right")

        # progress
        p = ttk.Frame(outer)
        p.pack(fill="x", pady=(14, 0))
        self.stage_lbl = ttk.Label(p, text="Ready.", font=("Segoe UI", 10, "bold"))
        self.stage_lbl.pack(anchor="w")
        self.bar = ttk.Progressbar(p, mode="determinate", maximum=1000)
        self.bar.pack(fill="x", pady=4)
        row = ttk.Frame(p)
        row.pack(fill="x")
        self.detail_lbl = ttk.Label(row, text="", style="DimBG.TLabel")
        self.detail_lbl.pack(side="left")
        self.time_lbl = ttk.Label(row, text="", style="DimBG.TLabel")
        self.time_lbl.pack(side="right")

        self.logbox = ScrolledText(outer, height=10, bg="#0e1015", fg="#c9cfdb", insertbackground=FG,
                                   relief="flat", font=("Consolas", 9), wrap="word")
        self.logbox.pack(fill="both", expand=True, pady=(10, 0))
        self.logbox.configure(state="disabled")

    # ---------------------------------------------------------------- state
    def _load_settings(self):
        try:
            with open(self.settings_path) as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_settings(self):
        self.settings.update({"jobs": int(self.jobs.get() or 0) or None, "output_dir": self.out_dir.get()})
        try:
            os.makedirs(os.path.dirname(self.settings_path), exist_ok=True)
            with open(self.settings_path, "w") as f:
                json.dump(self.settings, f, indent=2)
        except Exception:
            pass

    def busy(self):
        return self.worker is not None and self.worker.is_alive()

    def refresh_tools(self):
        missing = cn.Toolchain().missing()
        if missing:
            self.tools_lbl.configure(text="One-time setup needed (downloads about 1.6 GB)", foreground=WARN)
            self.tools_btn.configure(state="normal" if not self.busy() else "disabled", text="Install tools")
        else:
            self.tools_lbl.configure(text="✓ Tools ready", foreground=OK)
            self.tools_btn.configure(text="Reinstall tools", state="disabled" if self.busy() else "normal")
        self.update_buttons()

    def update_buttons(self):
        ready = not cn.Toolchain().missing()
        game_ok = bool(self.game and cn.can_convert(self.game))
        b = self.busy()
        self.go_btn.configure(state="normal" if (ready and game_ok and not b) else "disabled")
        self.test_btn.configure(state="normal" if (ready and not b) else "disabled")
        self.cancel_btn.configure(state="normal" if b else "disabled")
        self.install_btn.configure(state="normal" if (self.last_pack and ready and not b) else "disabled")
        self.app_btn.configure(state="normal" if (ready and not b) else "disabled")

    # ---------------------------------------------------------------- game
    def pick_game(self):
        d = filedialog.askdirectory(title="Choose the PS3 game folder", initialdir=self.settings.get("last_game"))
        if d:
            self.load_game(d)

    def pick_iso(self):
        f = filedialog.askopenfilename(title="Choose the game's disc image or package",
                                       initialdir=os.path.dirname(self.settings.get("last_game") or "") or None,
                                       filetypes=[("PS3 disc image or package", "*.iso *.ISO *.pkg *.PKG"),
                                                  ("All files", "*")])
        if f:
            self.load_game(f)

    def apply_key(self):
        if self.game:
            k = self.disc_key.get().strip().replace(" ", "")
            self.settings.setdefault("keys", {})[self.game["source_path"]] = k
            self._save_settings()
            self.load_game(self.game["source_path"])

    def pick_elf(self):
        start = (os.path.join(self.game["game_dir"], "USRDIR") if self.game and self.game["source_kind"] == "dir"
                 else None)
        f = filedialog.askopenfilename(title="Choose the decrypted EBOOT (EBOOT.elf)", initialdir=start,
                                       filetypes=[("Decrypted EBOOT", "*.elf *.ELF *.bin *.BIN"), ("All files", "*")])
        if f and self.game:
            self.load_game(self.game["source_path"], elf=f)
        elif f:
            messagebox.showinfo(cn.APP_NAME, "Choose the game folder first.")

    def pick_rap(self):
        if not self.game:
            return
        f = filedialog.askopenfilename(title=f"Choose the license file for {self.game['title_id']}",
                                       filetypes=[("PS3 license", "*.rap *.RAP"), ("All files", "*")])
        if f:
            self.settings.setdefault("raps", {})[self.game["source_path"]] = f
            self._save_settings()
            self.load_game(self.game["source_path"], quiet=True)

    def load_game(self, path, elf=None, quiet=False):
        try:
            key = self.settings.get("keys", {}).get(os.path.abspath(path), "")
            info = cn.inspect_game(path, elf or self.settings.get("elfs", {}).get(os.path.abspath(path)), key)
        except cn.CellNativeError as e:
            if not quiet:
                messagebox.showerror(cn.APP_NAME, str(e))
            return
        except Exception as e:
            if not quiet:
                messagebox.showerror(cn.APP_NAME, f"Could not read that game: {e}")
            return
        self.game = info
        self.settings["last_game"] = path
        if elf:
            self.settings.setdefault("elfs", {})[os.path.abspath(path)] = elf
        self._save_settings()
        self.title_lbl.configure(text=info["title"])
        kind = {"iso": "disc image", "pkg": "package"}.get(info["source_kind"], "folder")
        self.id_lbl.configure(text=f"{info['title_id']}  ·  version {info['version']}  ·  "
                                   f"{info['data_bytes'] / 1e9:.1f} GB {kind}: {info['source_name']}")
        if info["source_kind"] == "iso":
            self.disc_key.set(info.get("disc_key") or "")
            self.key_row.grid()
        else:
            self.key_row.grid_remove()
        status = info["elf_status"]
        mark, color = {"elf": ("✓ ", OK), "encrypted": ("● ", ACCENT), "pkg": ("● ", ACCENT), "needs_key": ("● ", WARN)}.get(status, ("✗ ", BAD))
        msg = info["elf_message"]
        rap = self.settings.get("raps", {}).get(info["source_path"])
        if info["psn"] and status == "encrypted":
            msg += f"\nLicense: {os.path.basename(rap)}" if rap else "\nLicense: not chosen yet"
        self.elf_lbl.configure(text=mark + msg, fg=color)
        if info["psn"] and status == "encrypted":
            self.rap_btn.pack(fill="x", pady=(6, 0))
        else:
            self.rap_btn.pack_forget()
        if info["sprx"]:
            self.sprx_lbl.configure(text=f"Note: {len(info['sprx'])} extra code module(s) in USRDIR "
                                         f"({', '.join(info['sprx'][:3])}{'…' if len(info['sprx']) > 3 else ''}). "
                                         "These are not converted yet; the game may stop when it loads one.")
        else:
            self.sprx_lbl.configure(text="")
        self._show_icon(info["icon"])
        self.update_buttons()

    def _show_icon(self, path):
        self.icon_img = None
        if path:
            try:
                from PIL import Image, ImageTk
                img = Image.open(path)
                img.thumbnail((192, 106))
                self.icon_img = ImageTk.PhotoImage(img)
            except Exception:
                try:
                    self.icon_img = tk.PhotoImage(file=path).subsample(2, 2)
                except Exception:
                    self.icon_img = None
        if self.icon_img:
            self.icon_lbl.configure(image=self.icon_img, text="", width=192, height=106)
        else:
            self.icon_lbl.configure(image="", text="no icon", width=20, height=6)

    def pick_out(self):
        d = filedialog.askdirectory(title="Where should the APKs go?", initialdir=self.out_dir.get())
        if d:
            self.out_dir.set(d)
            self._save_settings()

    def open_out(self):
        d = self.out_dir.get()
        os.makedirs(d, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(d)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", d])
        else:
            subprocess.Popen(["xdg-open", d])

    # ---------------------------------------------------------------- jobs
    def _start(self, label, fn):
        if self.busy():
            return
        self._save_settings()
        self.cancel_flag.clear()
        self.started = time.time()
        self.bar.configure(value=0)
        self.stage_lbl.configure(text=label)
        self.detail_lbl.configure(text="")
        self.log_line(f"--- {label} ({time.strftime('%H:%M:%S')}) ---")
        rep = QueueReporter(self.q, self.cancel_flag)

        def body():
            try:
                result = fn(rep)
                self.q.put(("done", result))
            except cn.CellNativeError as e:
                self.q.put(("error", str(e)))
            except Exception as e:  # keep the window alive whatever happens
                import traceback
                self.q.put(("log", traceback.format_exc()))
                self.q.put(("error", f"Unexpected error: {e}"))

        self.worker = threading.Thread(target=body, daemon=True)
        self.worker.start()
        self.refresh_tools()
        self.tick()

    def install_tools(self):
        self._start("Installing tools", lambda rep: (cn.setup(rep), "tools")[1])

    def convert(self):
        g = self.game
        jobs = int(self.jobs.get() or cn.default_jobs())
        rap = self.settings.get("raps", {}).get(g["source_path"])
        chosen_elf = self.settings.get("elfs", {}).get(g["source_path"])

        max_opt, send_after, counting = self.max_opt.get(), self.send_after.get(), self.counting.get()
        self.settings["max_opt"], self.settings["send_after"] = max_opt, send_after
        tune_phone = self.tune_phone.get()
        self.settings["tune_phone"] = tune_phone
        try:
            self._save_settings()
        except Exception:
            pass

        def job(rep):
            pack, stats, info = cn.convert(g["source_path"], elf=chosen_elf, rap=rap, disc_key=g.get("disc_key"),
                                           output_dir=self.out_dir.get(), jobs=jobs, no_spu=self.no_spu.get(),
                                           rep=rep, max_opt=max_opt and not counting, pgo_generate=counting, tune_phone=tune_phone)
            if send_after:
                try:
                    cn.send_to_phone(pack, info, rep)
                    rep.log("Sent to the phone.")
                except cn.CellNativeError as e:
                    rep.log(f"Could not send to the phone automatically ({e}). Press Send to phone when it is connected.")
            return ("built", pack, info)
        self._start(f"Converting {g['title']}", job)

    def build_test(self):
        jobs = int(self.jobs.get() or cn.default_jobs())
        def job(rep):
            pack = cn.build_test(output_dir=self.out_dir.get(), jobs=jobs, rep=rep)
            return ("built", pack, None)
        self._start("Building the test pack", job)

    def send_phone(self):
        if not self.last_pack:
            return
        pack, info = self.last_pack, self.last_info
        self._start("Sending to the phone", lambda rep: (cn.send_to_phone(pack, info, rep), ("sent",))[1])

    def get_app(self):
        out_dir = self.out_dir.get()

        def job(rep):
            tc = cn.Toolchain()
            out = os.path.join(out_dir, f"{cn.APP_NAME} phone app.apk")
            os.makedirs(out_dir, exist_ok=True)
            import shutil
            shutil.copy(cn.build_phone_app(tc, rep), out)
            return ("app", out)
        self._start("Building the phone app", job)

    def cancel(self):
        if self.busy():
            self.cancel_flag.set()
            self.stage_lbl.configure(text="Cancelling…")

    def on_close(self):
        if self.busy() and not messagebox.askyesno(cn.APP_NAME, "A job is running. Stop it and close?"):
            return
        self.cancel_flag.set()
        self.root.destroy()

    # ---------------------------------------------------------------- events
    def log_line(self, text):
        self.logbox.configure(state="normal")
        self.logbox.insert("end", text + "\n")
        self.logbox.see("end")
        self.logbox.configure(state="disabled")

    def tick(self):
        if self.busy() and self.started:
            self.time_lbl.configure(text=f"elapsed {cn.human_time(time.time() - self.started)}")
            self.root.after(1000, self.tick)

    def poll(self):
        try:
            while True:
                ev = self.q.get_nowait()
                kind = ev[0]
                if kind == "log":
                    self.log_line(ev[1])
                elif kind == "stage":
                    self.stage_lbl.configure(text=ev[1])
                elif kind == "progress":
                    frac, detail = ev[1], ev[2]
                    if frac is None:
                        if str(self.bar.cget("mode")) != "indeterminate":
                            self.bar.configure(mode="indeterminate")
                            self.bar.start(15)
                    else:
                        if str(self.bar.cget("mode")) != "determinate":
                            self.bar.stop()
                            self.bar.configure(mode="determinate")
                        self.bar.configure(value=int(frac * 1000))
                    if detail:
                        self.detail_lbl.configure(text=detail)
                elif kind == "done":
                    self.finish(ok=True, result=ev[1])
                elif kind == "error":
                    self.finish(ok=False, result=ev[1])
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def finish(self, ok, result):
        self.bar.stop()
        self.bar.configure(mode="determinate", value=1000 if ok else self.bar.cget("value"))
        took = cn.human_time(time.time() - (self.started or time.time()))
        self.worker = None
        self.refresh_tools()
        if not ok:
            self.stage_lbl.configure(text="Stopped" if result == "cancelled" else "Failed")
            self.log_line("ERROR: " + result)
            if result != "cancelled":
                messagebox.showerror(cn.APP_NAME, result + "\n\nThe log at the bottom of the window has the details.")
            return
        if result == "tools":
            self.stage_lbl.configure(text=f"Tools installed ({took}).")
            return
        if result[0] == "sent":
            self.stage_lbl.configure(text=f"Sent to the phone ({took}).")
            messagebox.showinfo(cn.APP_NAME, "Done. The game is in the CellNative app's library on the phone: "
                                             "open CellNative and press Play.")
            return
        if result[0] == "app":
            self.stage_lbl.configure(text="Phone app ready.")
            if messagebox.askyesno(cn.APP_NAME, f"The CellNative phone app:\n{result[1]}\n\nInstall it once on the "
                                                "phone (copy it over and open it). Open the folder now?"):
                self.open_out()
            return
        _, pack, info = result
        self.last_pack, self.last_info = pack, info
        self.refresh_tools()
        self.stage_lbl.configure(text=f"Finished in {took}.")
        self.detail_lbl.configure(text=os.path.basename(pack))
        how = f"The pack is ready:\n{pack}\n\n"
        how += ("Easiest: connect the phone by USB (USB debugging on) and press Send to phone. It installs the "
                "CellNative app, copies the game and the pack, and adds the game to the library.\n\n"
                "By hand: install 'CellNative phone app.apk' (in the same folder) on the phone once")
        if info:
            how += (f", copy {info['source_name']} and the .cnpack into the same folder on the phone, then in "
                    "CellNative tap + and pick either one (anything in Internal storage/CellNative shows up by itself).")
        else:
            how += ", copy the .cnpack to the phone, then in CellNative tap + and pick it."
        if messagebox.askyesno(cn.APP_NAME, how + "\n\nOpen the output folder now?"):
            self.open_out()


def main():
    root = tk.Tk()
    try:
        ico = os.path.join(cn.HERE, "app.ico")
        if sys.platform == "win32" and os.path.exists(ico):
            root.iconbitmap(ico)
    except Exception:
        pass
    App(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""
SFX Editor - add a ding or a camera shutter to a video at the exact moments you choose.

  Ding            -> bell chime + full-frame green flash
  Camera shutter  -> shutter click + full-frame white flash

Pick videos, add timestamps (12.5 / 0:12.5 / 00:01:02.5), preview the flash,
then render. The result is saved next to the video as <name>_fx.mp4.

Sounds are CC0 downloads in voices/SFX/ (no attribution needed). Settings live
in work/effects_settings.json and are shared with Clip Studio Pro's Effects page.

Run:    python effects_app.py
"""
import json
import os
import queue
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import effects_engine as fx

STATE = os.path.join(HERE, "work", "effects_app.json")

PALETTE = dict(bg="#0b0e16", card="#141a2a", card2="#1c2438", border="#27314d", text="#e9ebf5", muted="#8d94ab",
               accent="#7c5cff", accent_hover="#9678ff", accent_soft="#b9a9ff", ok="#36d399", bad="#ff6b81",
               entry="#0f1420", term="#080a10")

EFFECTS = {"Ding (green flash)": "ding", "Camera shutter (white flash)": "shutter"}
BUILTIN = "Built-in (downloaded)"


def _pick(root, names, fallback):
    from tkinter import font as tkfont
    have = set(tkfont.families(root))
    return next((n for n in names if n in have), fallback)


def apply_theme(root):
    from tkinter import ttk
    P = PALETTE
    fam = _pick(root, ("Segoe UI", "Inter", "SF Pro Text", "Helvetica Neue", "DejaVu Sans", "Arial"), "TkDefaultFont")
    mono = _pick(root, ("Cascadia Mono", "Consolas", "DejaVu Sans Mono", "Courier New"), "TkFixedFont")
    base, bold, head, small = (fam, 10), (fam, 10, "bold"), (fam, 11, "bold"), (fam, 9)
    root.configure(bg=P["bg"])
    root.option_add("*TCombobox*Listbox.background", P["entry"])
    root.option_add("*TCombobox*Listbox.foreground", P["text"])
    root.option_add("*TCombobox*Listbox.selectBackground", P["accent"])
    root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
    root.option_add("*TCombobox*Listbox.font", base)
    st = ttk.Style(root)
    st.theme_use("clam")
    st.configure(".", background=P["card"], foreground=P["text"], fieldbackground=P["entry"], bordercolor=P["border"],
                 lightcolor=P["card"], darkcolor=P["card"], troughcolor=P["entry"], focuscolor=P["card"], font=base)
    st.configure("TFrame", background=P["card"])
    st.configure("Bg.TFrame", background=P["bg"])
    st.configure("Card.TFrame", background=P["card"])
    st.configure("TLabel", background=P["card"], foreground=P["text"])
    st.configure("Bg.TLabel", background=P["bg"], foreground=P["text"])
    st.configure("Card.TLabel", background=P["card"], foreground=P["text"])
    st.configure("Head.TLabel", background=P["card"], foreground=P["accent_soft"], font=head)
    st.configure("Hint.TLabel", background=P["card"], foreground=P["muted"], font=small)
    st.configure("Card.Hint.TLabel", background=P["card"], foreground=P["muted"], font=small)
    st.configure("TLabelframe", background=P["card"], bordercolor=P["border"], lightcolor=P["border"],
                 darkcolor=P["border"], relief="solid", borderwidth=1)
    st.configure("TLabelframe.Label", background=P["card"], foreground=P["accent_soft"], font=head)
    st.configure("TButton", background=P["card2"], foreground=P["text"], bordercolor=P["border"],
                 lightcolor=P["card2"], darkcolor=P["card2"], padding=(14, 8), relief="flat", font=base)
    st.map("TButton", background=[("disabled", P["card"]), ("active", P["border"])],
           foreground=[("disabled", P["muted"])], bordercolor=[("disabled", P["card"])])
    st.configure("Accent.TButton", background=P["accent"], foreground="#ffffff", bordercolor=P["accent"],
                 lightcolor=P["accent"], darkcolor=P["accent"], padding=(18, 9), font=bold)
    st.map("Accent.TButton", background=[("disabled", "#2f2a52"), ("active", P["accent_hover"])],
           foreground=[("disabled", "#7d77a8")], bordercolor=[("disabled", "#2f2a52"), ("active", P["accent_hover"])],
           lightcolor=[("active", P["accent_hover"])], darkcolor=[("active", P["accent_hover"])])
    st.configure("TEntry", fieldbackground=P["entry"], foreground=P["text"], insertcolor=P["text"], padding=7,
                 bordercolor=P["border"], lightcolor=P["border"], darkcolor=P["border"])
    st.map("TEntry", bordercolor=[("focus", P["accent"])], lightcolor=[("focus", P["accent"])],
           darkcolor=[("focus", P["accent"])])
    st.configure("TCombobox", fieldbackground=P["entry"], background=P["card2"], foreground=P["text"],
                 arrowcolor=P["text"], padding=6, bordercolor=P["border"], lightcolor=P["border"],
                 darkcolor=P["border"])
    st.map("TCombobox", fieldbackground=[("readonly", P["entry"])], foreground=[("readonly", P["text"])],
           selectbackground=[("readonly", P["entry"])], selectforeground=[("readonly", P["text"])],
           bordercolor=[("focus", P["accent"])], background=[("active", P["border"])])
    st.configure("Treeview", background=P["entry"], fieldbackground=P["entry"], foreground=P["text"], rowheight=30,
                 bordercolor=P["border"], borderwidth=1, relief="flat")
    st.map("Treeview", background=[("selected", P["accent"])], foreground=[("selected", "#ffffff")])
    st.configure("Treeview.Heading", background=P["card2"], foreground=P["muted"], font=bold, padding=7, relief="flat")
    st.map("Treeview.Heading", background=[("active", P["border"])])
    for sbn in ("TScrollbar", "Vertical.TScrollbar"):
        st.configure(sbn, background=P["border"], troughcolor=P["entry"], bordercolor=P["entry"],
                     arrowcolor=P["muted"], lightcolor=P["border"], darkcolor=P["border"], gripcount=0, relief="flat")
        st.map(sbn, background=[("active", P["accent"]), ("pressed", P["accent"])],
               lightcolor=[("active", P["accent"])], darkcolor=[("active", P["accent"])])
    st.configure("Horizontal.TProgressbar", troughcolor=P["entry"], background=P["accent"], bordercolor=P["card"],
                 lightcolor=P["accent"], darkcolor=P["accent"], thickness=8)
    return {"fam": fam, "mono": mono, "base": base, "bold": bold}


class ScrollPage:
    def __init__(self, parent, tk, ttk, bg):
        self.outer = ttk.Frame(parent, style="Bg.TFrame")
        self.canvas = tk.Canvas(self.outer, bg=bg, highlightthickness=0, bd=0)
        self.sb = ttk.Scrollbar(self.outer, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.sb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.body = ttk.Frame(self.canvas, style="Bg.TFrame", padding=(0, 0, 6, 0))
        self.win = self.canvas.create_window((0, 0), window=self.body, anchor="nw")
        self.body.bind("<Configure>", lambda e: self.sync())
        self.canvas.bind("<Configure>", lambda e: (self.canvas.itemconfigure(self.win, width=e.width), self.sync()))

    def sync(self):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        need = self.body.winfo_reqheight() > self.canvas.winfo_height() + 1
        if need and not self.sb.winfo_ismapped():
            self.sb.pack(side="right", fill="y")
        elif not need and self.sb.winfo_ismapped():
            self.sb.pack_forget()
            self.canvas.yview_moveto(0)

    def scroll(self, units):
        if self.sb.winfo_ismapped():
            self.canvas.yview_scroll(units, "units")


class App:
    def __init__(self, root):
        import tkinter as tk
        from tkinter import ttk
        self.tk, self.ttk = tk, ttk
        self.root = root
        root.title("SFX Editor")
        root.geometry("1180x900")
        root.minsize(980, 700)
        self.F = apply_theme(root)
        self.q = queue.Queue()
        self.busy = False
        self.last_out = ""
        self.preview_png = ""
        self.fx_photo = None
        self.durs = {}
        self.current = None
        self.opts = fx.load_opts()
        self.state = self._load_state()
        self.videos = [v for v in self.state.get("videos", []) if isinstance(v, str)]
        self.db = fx.load_events_db()
        self.sound_map = self._sound_map()
        self.ev_rows = []
        self.fd_var = tk.StringVar(value=str(self.opts["ding"]["flash_ms"]))
        self.fs_var = tk.StringVar(value=str(self.opts["shutter"]["flash_ms"]))
        self.vd_var = tk.StringVar(value=str(self.opts["ding"]["volume"]))
        self.vs_var = tk.StringVar(value=str(self.opts["shutter"]["volume"]))
        self.ad_var = tk.StringVar(value=str(self.opts["ding"]["alpha"]))
        self.as_var = tk.StringVar(value=str(self.opts["shutter"]["alpha"]))
        self.time_var = tk.StringVar()
        self.kind_var = tk.StringVar(value="Ding (green flash)")
        self.ding_snd_var = tk.StringVar(value=self._label_for(self.opts["ding"]["file"]))
        self.shutter_snd_var = tk.StringVar(value=self._label_for(self.opts["shutter"]["file"]))
        self.build()
        self.root.bind_all("<MouseWheel>", self._wheel)
        self.root.bind_all("<Button-4>", lambda e: self._wheel(e, -1))
        self.root.bind_all("<Button-5>", lambda e: self._wheel(e, 1))
        self.refresh_videos()
        self.pump()
        self.log("Ready. Add videos, type a timestamp, and add a ding or camera shutter.")

    # ---- plumbing ----
    def log(self, msg):
        self.q.put(msg)

    def pump(self):
        try:
            while True:
                m = self.q.get_nowait()
                if callable(m):
                    m()
                else:
                    self._append_log(m)
        except queue.Empty:
            pass
        self.root.after(120, self.pump)

    def _append_log(self, msg):
        self.logbox.configure(state="normal")
        self.logbox.insert("end", f"[{time.strftime('%H:%M:%S')}] {msg}\n")
        lines = int(self.logbox.index("end-1c").split(".")[0])
        if lines > 500:
            self.logbox.delete("1.0", "101.0")
        self.logbox.see("end")
        self.logbox.configure(state="disabled")

    def _status(self, text, color=None):
        self.status.configure(text=text, fg=color or PALETTE["ok"])

    def _set_progress(self, p):
        self.progress.configure(value=max(0, min(100, p)))

    def prog(self, p):
        self.q.put(lambda: self._set_progress(p))

    def job(self, label, fn):
        from tkinter import messagebox
        if self.busy:
            messagebox.showinfo("SFX Editor", "One job is already running. Wait for it to finish.")
            return False
        self.busy = True
        self._status("Working...", PALETTE["accent_soft"])
        self._set_progress(0)
        self.log(label)

        def runner():
            try:
                fn(self.log)
            except Exception as e:
                self.log("ERROR: " + str(e))
            finally:
                self.q.put(self._job_done)
        threading.Thread(target=runner, daemon=True).start()
        return True

    def _job_done(self):
        self.busy = False
        self._status("Ready")
        self._set_progress(0)
        self.refresh_videos()

    def _wheel(self, event, direction=None):
        if isinstance(event.widget, (self.tk.Listbox, self.tk.Text, self.ttk.Treeview)):
            return
        steps = direction if direction is not None else (-1 if event.delta > 0 else 1)
        self.page.scroll(steps * 2)

    # ---- state ----
    def _load_state(self):
        try:
            with open(STATE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_state(self):
        try:
            os.makedirs(os.path.dirname(STATE), exist_ok=True)
            with open(STATE, "w", encoding="utf-8") as f:
                json.dump({"videos": self.videos}, f, indent=2)
        except OSError:
            pass

    def _sound_map(self):
        out = {BUILTIN: ""}
        try:
            for name in sorted(os.listdir(fx.SFX_DIR)):
                if name.lower().endswith((".wav", ".mp3", ".ogg", ".m4a", ".aiff", ".aif", ".flac")):
                    out[name] = os.path.join(fx.SFX_DIR, name)
        except OSError:
            pass
        for kind in ("ding", "shutter"):
            p = self.opts[kind].get("file") or ""
            if p and os.path.exists(p) and os.path.basename(p) not in out:
                out["Custom: " + os.path.basename(p)] = p
        return out

    def _label_for(self, path):
        if path:
            for label, p in self.sound_map.items():
                if p and os.path.normcase(os.path.abspath(p)) == os.path.normcase(os.path.abspath(path)):
                    return label
            return "Custom: " + os.path.basename(path)
        return BUILTIN

    def _duration(self, path):
        if not path:
            return 0.0
        k = os.path.normcase(os.path.abspath(path))
        if k not in self.durs:
            self.durs[k] = fx.probe_duration(path) if os.path.exists(path) else 0.0
        return self.durs[k]

    # ---- layout ----
    def build(self):
        tk, ttk = self.tk, self.ttk
        P = PALETTE
        shell = tk.Frame(self.root, bg=P["bg"])
        shell.pack(fill="both", expand=True)
        head = tk.Frame(shell, bg=P["bg"])
        head.pack(fill="x", padx=20, pady=(14, 6))
        brand = tk.Frame(head, bg=P["bg"])
        brand.pack(side="left")
        tk.Label(brand, text="SFX EDITOR", bg=P["bg"], fg=P["text"],
                 font=(self.F["fam"], 18, "bold")).pack(anchor="w")
        tk.Label(brand, text="Ding = green flash   ·   Camera shutter = white flash", bg=P["bg"],
                 fg=P["muted"], font=(self.F["fam"], 9)).pack(anchor="w")
        self.status = tk.Label(head, text="Ready", bg=P["bg"], fg=P["ok"], font=(self.F["fam"], 10, "bold"))
        self.status.pack(side="right")
        self.progress = ttk.Progressbar(head, mode="determinate", maximum=100, length=190)
        self.progress.pack(side="right", padx=(0, 14))

        body = tk.Frame(shell, bg=P["bg"])
        body.pack(fill="both", expand=True, padx=14, pady=(4, 0))
        self._build_video_list(body)
        right = tk.Frame(body, bg=P["bg"])
        right.pack(side="left", fill="both", expand=True, padx=(12, 0))
        self.page = ScrollPage(right, tk, ttk, P["bg"])
        self.page.outer.pack(fill="both", expand=True)
        self._build_editor(self.page.body)
        self._build_log(shell)

    def _build_video_list(self, parent):
        tk, ttk = self.tk, self.ttk
        P = PALETTE
        left = tk.Frame(parent, bg=P["bg"], width=360)
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        card = ttk.Frame(left, style="Card.TFrame", padding=12)
        card.pack(fill="both", expand=True)
        head = ttk.Frame(card, style="Card.TFrame")
        head.pack(fill="x")
        ttk.Label(head, text="Videos", style="Head.TLabel").pack(side="left")
        self.counts = ttk.Label(head, text="0 video(s)", style="Card.Hint.TLabel")
        self.counts.pack(side="right")
        tree = ttk.Treeview(card, columns=("video", "info"), show="headings", selectmode="extended", height=18)
        tree.heading("video", text="Video")
        tree.heading("info", text="Effects")
        tree.column("video", width=230)
        tree.column("info", width=95, anchor="center")
        tree.pack(fill="both", expand=True, pady=(8, 8))
        tree.bind("<<TreeviewSelect>>", lambda e: self._on_select())
        self.tree = tree
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x")
        ttk.Button(row, text="Add videos...", command=self.on_add_files).pack(side="left")
        ttk.Button(row, text="Add folder...", command=self.on_add_folder).pack(side="left", padx=6)
        row2 = ttk.Frame(card, style="Card.TFrame")
        row2.pack(fill="x", pady=(6, 0))
        ttk.Button(row2, text="Remove", command=self.on_remove_video).pack(side="left")
        ttk.Button(row2, text="Clear list", command=self.on_clear_videos).pack(side="left", padx=6)
        ttk.Button(row2, text="Open folder", command=self.on_open_folder).pack(side="right")
        ttk.Label(card, text="Tip: use the vertical or captioned version here.\nEffects are meant to be the last step before posting.",
                  style="Card.Hint.TLabel", wraplength=330, justify="left").pack(anchor="w", pady=(10, 0))

    def _build_editor(self, page):
        tk, ttk = self.tk, self.ttk
        F, P = self.F, PALETTE

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 10))
        ttk.Label(card, text="Selected video", style="Head.TLabel").pack(anchor="w")
        self.video_lbl = ttk.Label(card, text="No video selected", style="Card.TLabel",
                                   font=(F["fam"], 13, "bold"))
        self.video_lbl.pack(anchor="w", pady=(6, 0))
        self.info_lbl = ttk.Label(card, text="Pick a video on the left.", style="Card.Hint.TLabel")
        self.info_lbl.pack(anchor="w", pady=(2, 0))

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 10))
        ttk.Label(card, text="Add an effect at a timestamp", style="Head.TLabel").pack(anchor="w")
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x", pady=(8, 0))
        ttk.Label(row, text="Time", style="Card.TLabel").pack(side="left")
        ttk.Entry(row, textvariable=self.time_var, width=12).pack(side="left", padx=(6, 14))
        ttk.Combobox(row, textvariable=self.kind_var, values=list(EFFECTS), state="readonly",
                     width=28).pack(side="left")
        ttk.Button(row, text="Add event", style="Accent.TButton", command=self.on_add_event).pack(side="left", padx=8)
        ttk.Label(card, text="Use 12.5, 0:12.5 or 00:01:02.5. Events are kept per video.",
                  style="Card.Hint.TLabel").pack(anchor="w", pady=(6, 0))
        cols = ("n", "time", "effect")
        self.ev_tree = ttk.Treeview(card, columns=cols, show="headings", height=6, selectmode="extended")
        for c, w, t, a in (("n", 44, "#", "center"), ("time", 120, "Time", "center"), ("effect", 240, "Effect", "w")):
            self.ev_tree.heading(c, text=t)
            self.ev_tree.column(c, width=w, anchor=a)
        self.ev_tree.pack(fill="x", pady=(8, 6))
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x")
        ttk.Button(row, text="Remove selected", command=self.on_remove_event).pack(side="left")
        ttk.Button(row, text="Clear events", command=self.on_clear_events).pack(side="left", padx=6)
        self.ev_count = ttk.Label(row, text="0 event(s)", style="Card.Hint.TLabel")
        self.ev_count.pack(side="right")

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 10))
        ttk.Label(card, text="Preview and render", style="Head.TLabel").pack(anchor="w")
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x", pady=(8, 6))
        ttk.Button(row, text="Preview selected event", command=self.on_preview).pack(side="left")
        ttk.Button(row, text="Apply to selected", style="Accent.TButton",
                   command=lambda: self.on_apply(False)).pack(side="left", padx=8)
        ttk.Button(row, text="Apply all with events", command=lambda: self.on_apply(True)).pack(side="left")
        ttk.Button(row, text="Open result", command=self.on_open_result).pack(side="right")
        self.pv_img = tk.Label(card, bg=P["entry"], fg=P["muted"],
                               text="Preview shows the actual flash frame at the chosen moment.",
                               font=(F["fam"], 9), justify="center")
        self.pv_img.pack(pady=8)
        self.pv_note = ttk.Label(card, text="", style="Card.Hint.TLabel", wraplength=690, justify="left")
        self.pv_note.pack(anchor="w")
        ttk.Label(card, text="Saved as <name>_fx.mp4 next to the video. Applying again replaces that file. "
                             "Recommended order: vertical -> captions -> effects -> post.",
                  style="Card.Hint.TLabel", wraplength=690).pack(anchor="w", pady=(8, 0))

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 10))
        ttk.Label(card, text="Settings", style="Head.TLabel").grid(row=0, column=0, columnspan=4, sticky="w")
        ttk.Label(card, text="Ding flash (ms)", style="Card.TLabel").grid(row=1, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(card, textvariable=self.fd_var, width=8).grid(row=1, column=1, sticky="w", padx=(6, 18), pady=(8, 0))
        ttk.Label(card, text="Shutter flash (ms)", style="Card.TLabel").grid(row=1, column=2, sticky="w", pady=(8, 0))
        ttk.Entry(card, textvariable=self.fs_var, width=8).grid(row=1, column=3, sticky="w", padx=(6, 0), pady=(8, 0))
        ttk.Label(card, text="Ding volume", style="Card.TLabel").grid(row=2, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(card, textvariable=self.vd_var, width=8).grid(row=2, column=1, sticky="w", padx=(6, 18), pady=(6, 0))
        ttk.Label(card, text="Shutter volume", style="Card.TLabel").grid(row=2, column=2, sticky="w", pady=(6, 0))
        ttk.Entry(card, textvariable=self.vs_var, width=8).grid(row=2, column=3, sticky="w", padx=(6, 0), pady=(6, 0))
        ttk.Label(card, text="Green opacity (0-1)", style="Card.TLabel").grid(row=3, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(card, textvariable=self.ad_var, width=8).grid(row=3, column=1, sticky="w", padx=(6, 18), pady=(6, 0))
        ttk.Label(card, text="White opacity (0-1)", style="Card.TLabel").grid(row=3, column=2, sticky="w", pady=(6, 0))
        ttk.Entry(card, textvariable=self.as_var, width=8).grid(row=3, column=3, sticky="w", padx=(6, 0), pady=(6, 0))
        ttk.Label(card, text="Ding sound", style="Card.TLabel").grid(row=4, column=0, sticky="w", pady=(8, 0))
        ttk.Combobox(card, textvariable=self.ding_snd_var, values=list(self.sound_map), state="readonly",
                     width=22).grid(row=4, column=1, columnspan=2, sticky="w", padx=(6, 0), pady=(8, 0))
        ttk.Label(card, text="Shutter sound", style="Card.TLabel").grid(row=5, column=0, sticky="w", pady=(6, 0))
        ttk.Combobox(card, textvariable=self.shutter_snd_var, values=list(self.sound_map), state="readonly",
                     width=22).grid(row=5, column=1, columnspan=2, sticky="w", padx=(6, 0), pady=(6, 0))
        row = ttk.Frame(card, style="Card.TFrame")
        row.grid(row=6, column=0, columnspan=4, sticky="w", pady=(10, 0))
        ttk.Button(row, text="Reset defaults", command=self.on_reset_settings).pack(side="left")
        ttk.Label(row, text="Sounds are CC0 downloads (no attribution needed).", style="Card.Hint.TLabel").pack(
            side="left", padx=10)

    def _build_log(self, shell):
        tk = self.tk
        P = PALETTE
        wrap = tk.Frame(shell, bg=P["bg"])
        wrap.pack(fill="x", padx=20, pady=(8, 12))
        tk.Label(wrap, text="ACTIVITY", bg=P["bg"], fg=P["muted"],
                 font=(self.F["fam"], 8, "bold")).pack(anchor="w")
        box = tk.Frame(wrap, bg=P["term"])
        box.pack(fill="x", pady=(4, 0))
        self.logbox = tk.Text(box, height=6, bg=P["term"], fg=P["text"], insertbackground=P["text"],
                              relief="flat", bd=0, wrap="word", font=(self.F["mono"], 9), padx=10, pady=8)
        sb = self.ttk.Scrollbar(box, orient="vertical", command=self.logbox.yview)
        self.logbox.configure(yscrollcommand=sb.set)
        self.logbox.pack(side="left", fill="x", expand=True)
        sb.pack(side="right", fill="y")
        self.logbox.configure(state="disabled")

    # ---- video list ----
    def _path_at(self, iid):
        try:
            i = int(iid)
        except ValueError:
            return None
        return self.videos[i] if 0 <= i < len(self.videos) else None

    def _selected_paths(self):
        return [p for p in (self._path_at(i) for i in self.tree.selection()) if p]

    def _primary(self):
        sel = self.tree.selection()
        return self._path_at(sel[0]) if sel else None

    def _add_paths(self, paths):
        added = []
        for p in paths:
            p = os.path.abspath(p)
            low = os.path.basename(p).lower()
            if not low.endswith(fx.VIDEO_EXTS):
                continue
            if os.path.splitext(low)[0].endswith("_fx"):
                continue
            if any(os.path.normcase(x) == os.path.normcase(p) for x in self.videos):
                continue
            self.videos.append(p)
            added.append(p)
        if added:
            self._save_state()
            self.refresh_videos(select=added[-1])
        return added

    def refresh_videos(self, select=None):
        tree = self.tree
        keep = select or ""
        if not keep:
            sel = {self._path_at(i) for i in tree.selection()}
        else:
            sel = {select}
        tree.delete(*tree.get_children())
        for i, p in enumerate(self.videos):
            name = os.path.basename(p)
            if not os.path.exists(p):
                info = "missing"
            else:
                n = len(self.db.get(fx.key_for(p)) or [])
                info = f"{n} fx" if n else ""
                if os.path.exists(fx.default_dst(p)):
                    info = (info + " · " if info else "") + "FX"
            tree.insert("", "end", iid=str(i), values=(name, info))
        rows = [str(i) for i, p in enumerate(self.videos) if p in sel]
        if rows:
            tree.selection_set(rows)
        self.counts.configure(text=f"{len(self.videos)} video(s)")
        self._on_select()

    def _on_select(self):
        path = self._primary()
        if path != self.current:
            self.current = path
            self._clear_preview()
        if not path:
            self.video_lbl.configure(text="No video selected")
            self.info_lbl.configure(text="Pick a video on the left.")
            self._fill_events()
            return
        self.video_lbl.configure(text=os.path.basename(path))
        if not os.path.exists(path):
            self.info_lbl.configure(text="File is missing: " + path, foreground=PALETTE["bad"])
        else:
            dur = self._duration(path)
            span = fx.fmt_time(dur) if dur else "unknown"
            self.info_lbl.configure(text=f"{span}   ·   {os.path.dirname(path)}", foreground=PALETTE["muted"])
        self._fill_events()

    def on_add_files(self):
        from tkinter import filedialog
        ps = filedialog.askopenfilenames(title="Choose video file(s)",
                                         filetypes=[("Video", "*.mp4 *.mov *.mkv *.webm *.avi *.m4v"),
                                                    ("All files", "*.*")])
        if ps:
            added = self._add_paths(ps)
            self.log(f"Added {len(added)} video(s).")

    def on_add_folder(self):
        from tkinter import filedialog
        d = filedialog.askdirectory(title="Choose a folder with videos")
        if not d:
            return
        paths = []
        try:
            for entry in os.scandir(d):
                if entry.is_file() and entry.name.lower().endswith(fx.VIDEO_EXTS):
                    paths.append(entry.path)
        except OSError as e:
            self.log("Could not read that folder: " + str(e))
            return
        added = self._add_paths(paths)
        self.log(f"Added {len(added)} video(s) from {os.path.basename(d) or d}.")

    def on_remove_video(self):
        sel = {
            self._path_at(i) for i in self.tree.selection()}
        if not sel:
            self.log("Select one or more videos in the list first.")
            return
        self.videos = [p for p in self.videos if p not in sel]
        self._save_state()
        self.refresh_videos()
        self.log("Removed from the list. The files on disk were not touched.")

    def on_clear_videos(self):
        from tkinter import messagebox
        if not self.videos:
            return
        if not messagebox.askyesno("SFX Editor", "Clear the video list? The files on disk stay."):
            return
        self.videos = []
        self._save_state()
        self.refresh_videos()
        self.log("Video list cleared.")

    def on_open_folder(self):
        path = self._primary()
        if not path:
            self.log("Select a video first.")
            return
        folder = os.path.dirname(path)
        if os.name == "nt":
            import subprocess
            subprocess.Popen(["explorer", "/select,", path])
        else:
            self.log("Folder: " + folder)

    # ---- events ----
    def _events(self, path=None):
        path = path or self._primary()
        if not path:
            return []
        return fx.events_for(self.db, path)

    def _save_events(self, path, events):
        fx.set_events_for(self.db, path, events)
        fx.save_events_db(self.db)

    def _fill_events(self, select=None):
        tree = self.ev_tree
        tree.delete(*tree.get_children())
        evs = self._events()
        self.ev_rows = evs
        for i, ev in enumerate(evs):
            label = "Ding" if ev["kind"] == "ding" else "Camera shutter"
            tree.insert("", "end", iid=str(i), values=(i + 1, fx.fmt_time(ev["t"]), label))
        if evs:
            i = 0 if select is None else max(0, min(int(select), len(evs) - 1))
            tree.selection_set(str(i))
        self.ev_count.configure(text=f"{len(evs)} event(s)")
        if not self._primary():
            self.ev_count.configure(text="0 event(s)")

    def on_add_event(self):
        from tkinter import messagebox
        path = self._primary()
        if not path:
            messagebox.showinfo("SFX Editor", "Select a video in the list first.")
            return
        if not os.path.exists(path):
            messagebox.showerror("SFX Editor", "That file is missing:\n" + path)
            return
        t = fx.parse_time(self.time_var.get())
        if t is None:
            messagebox.showerror("SFX Editor", "Type the timestamp as 12.5, 0:12.5 or 00:01:02.5.")
            return
        dur = self._duration(path)
        if dur and t >= dur - 0.02:
            messagebox.showerror("SFX Editor", f"That time is past the end of the video ({fx.fmt_time(dur)}).")
            return
        kind = EFFECTS.get(self.kind_var.get(), "ding")
        events = self._events(path) + [{"t": t, "kind": kind}]
        events = fx.clean_events(events, dur or None)
        self._save_events(path, events)
        idx = next((i for i, e in enumerate(events) if abs(e["t"] - t) < 0.005 and e["kind"] == kind), 0)
        self.refresh_videos(select=path)
        self._fill_events(select=idx)
        self.log(f"Added {kind} at {fx.fmt_time(t)} to {os.path.basename(path)}.")

    def on_remove_event(self):
        path = self._primary()
        if not path:
            return
        picks = {int(i) for i in self.ev_tree.selection()}
        if not picks:
            self.log("Select an event in the table first.")
            return
        events = [e for i, e in enumerate(self._events(path)) if i not in picks]
        self._save_events(path, events)
        self.refresh_videos(select=path)
        self._fill_events()

    def on_clear_events(self):
        from tkinter import messagebox
        path = self._primary()
        if not path:
            return
        if not self._events(path):
            return
        if not messagebox.askyesno("SFX Editor", "Remove every event from this video?"):
            return
        self._save_events(path, [])
        self.refresh_videos(select=path)
        self._fill_events()
        self.log("Cleared the events for " + os.path.basename(path) + ".")

    # ---- settings ----
    def _opts(self):
        opts = fx.load_opts()
        opts["ding"]["flash_ms"] = self._num(self.fd_var.get(), opts["ding"]["flash_ms"])
        opts["shutter"]["flash_ms"] = self._num(self.fs_var.get(), opts["shutter"]["flash_ms"])
        opts["ding"]["volume"] = self._num(self.vd_var.get(), opts["ding"]["volume"])
        opts["shutter"]["volume"] = self._num(self.vs_var.get(), opts["shutter"]["volume"])
        opts["ding"]["alpha"] = self._num(self.ad_var.get(), opts["ding"]["alpha"])
        opts["shutter"]["alpha"] = self._num(self.as_var.get(), opts["shutter"]["alpha"])
        opts["ding"]["file"] = self.sound_map.get(self.ding_snd_var.get(), "")
        opts["shutter"]["file"] = self.sound_map.get(self.shutter_snd_var.get(), "")
        return fx.save_opts(opts)

    @staticmethod
    def _num(text, fallback):
        try:
            return float(str(text).strip())
        except ValueError:
            return fallback

    def on_reset_settings(self):
        o = fx.normalize_opts(fx.DEFAULTS)
        self.fd_var.set(str(o["ding"]["flash_ms"]))
        self.fs_var.set(str(o["shutter"]["flash_ms"]))
        self.vd_var.set(str(o["ding"]["volume"]))
        self.vs_var.set(str(o["shutter"]["volume"]))
        self.ad_var.set(str(o["ding"]["alpha"]))
        self.as_var.set(str(o["shutter"]["alpha"]))
        self.ding_snd_var.set(BUILTIN)
        self.shutter_snd_var.set(BUILTIN)
        self._opts()
        self.log("Settings reset to the defaults.")

    # ---- preview ----
    def _clear_preview(self):
        self.pv_img.configure(image="", text="Preview shows the actual flash frame at the chosen moment.")
        self.fx_photo = None
        self.pv_note.configure(text="")

    def on_preview(self):
        from tkinter import messagebox
        path = self._primary()
        if not path or not os.path.exists(path):
            messagebox.showinfo("SFX Editor", "Select a video in the list first.")
            return
        evs = self._events(path)
        if not evs:
            messagebox.showinfo("SFX Editor", "Add an event first.")
            return
        sel = self.ev_tree.selection()
        i = int(sel[0]) if sel else 0
        ev = evs[max(0, min(i, len(evs) - 1))]
        opts = self._opts()
        self.job("Making a preview...", lambda log: self._preview_worker(path, ev, opts, log))

    def _preview_worker(self, path, ev, opts, log):
        png = os.path.join(tempfile.gettempdir(), "sfx_editor_preview_" + str(int(time.time() * 1000)) + ".png")
        out = fx.preview_frame(path, ev["t"], ev["kind"], opts, out_png=png, log=log)
        self.q.put(lambda: self._show_preview(out, ev))

    def _show_preview(self, png, ev):
        try:
            img = self.tk.PhotoImage(file=png)
        except Exception as e:
            self.log("Could not show the preview: " + str(e))
            return
        k = max(1, -(-img.width() // 320), -(-img.height() // 480))
        if k > 1:
            img = img.subsample(k)
        self.fx_photo = img
        self.pv_img.configure(image=img, text="")
        label = "Ding" if ev["kind"] == "ding" else "Camera shutter"
        self.pv_note.configure(text=f"{label} at {fx.fmt_time(ev['t'])} — this is a frame from the middle of the flash.")
        if self.preview_png and self.preview_png != png and os.path.exists(self.preview_png):
            try:
                os.remove(self.preview_png)
            except OSError:
                pass
        self.preview_png = png

    # ---- apply ----
    def on_apply(self, every):
        from tkinter import messagebox
        if every:
            paths = [p for p in self.videos if fx.events_for(self.db, p)]
        else:
            paths = [p for p in self._selected_paths() if fx.events_for(self.db, p)]
        if not paths:
            messagebox.showinfo("SFX Editor",
                                "No events yet. Add a timestamp and effect to at least one video."
                                if every else "Select a video that already has events first.")
            return
        pairs = [(p, fx.events_for(self.db, p)) for p in paths]
        opts = self._opts()
        self.job(f"Applying effects to {len(pairs)} video(s)...",
                 lambda log: self._apply_worker(pairs, opts, log))

    def _apply_worker(self, pairs, opts, log):
        made = []
        for n, (path, events) in enumerate(pairs, 1):
            log(f"Video {n}/{len(pairs)}: {os.path.basename(path)}")
            if not os.path.exists(path):
                log("   file missing, skipping.")
            else:
                try:
                    made.append(fx.apply(path, None, events, opts, log))
                except Exception as e:
                    log("   ERROR: " + str(e))
            self.prog(n * 100 // len(pairs))
        self.q.put(lambda: self._after_apply(made))

    def _after_apply(self, made):
        if made:
            self.last_out = made[-1]
            self.log(f"Done. {len(made)} video(s) rendered with effects. Result: {os.path.basename(made[-1])}")
        else:
            self.log("Nothing was rendered.")

    def on_open_result(self):
        from tkinter import messagebox
        path = self.last_out
        if not path or not os.path.exists(path):
            base = self._primary()
            path = fx.default_dst(base) if base else ""
        if path and os.path.exists(path):
            if os.name == "nt":
                os.startfile(path)
            else:
                self.log("Result: " + path)
        else:
            messagebox.showinfo("SFX Editor", "No rendered video yet. Press Apply first.")


def main():
    import tkinter as tk
    from tkinter import messagebox
    root = tk.Tk()
    try:
        App(root)
    except Exception as e:
        root.withdraw()
        messagebox.showerror("SFX Editor", "Could not start:\n" + str(e))
        return
    root.mainloop()


if __name__ == "__main__":
    main()

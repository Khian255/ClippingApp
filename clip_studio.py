#!/usr/bin/env python3
"""
Clip Studio - the whole flow in one window.

  1. Clips    paste a Twitch, Kick, YouTube or podcast link (or a local podcast
              file), find the best moments from chat, subtitles or speech,
              download only those clips
  2. Make     pick the facecam layout automatically and add captions
  3. Post     (optional) post to YouTube with your own title and caption

It uses the other files in this folder, so keep them all together:
  clip_app.py  chat_clipper.py  layout_app.py  caption_app.py  post_app.py

Setup:  python -m pip install "yt-dlp[default]" faster-whisper keyring "opencv-python-headless<5" \
                    google-api-python-client google-auth-oauthlib
        Node.js 22+ for YouTube (and its PO-token provider; see README)
        TwitchDownloaderCLI.exe in this folder (Twitch only), ffmpeg installed
Run:    python clip_studio.py
"""
import glob
import math
import os
import queue
import shutil
import sys
import tempfile
import threading
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

MISSING = None
try:
    import clip_app as ca
    import layout_app as la
    import caption_app as cap
    import post_app as pa
except ImportError as _e:  # reported nicely in main()
    MISSING = str(_e)

OUT_DIR = os.path.join(HERE, "studio_output")


def run(cmd, log, cwd=None):
    """Runs a command and logs only the useful lines (drops ffmpeg's encoder statistics)."""
    return ca.run(cmd, lambda m: None if "[lib" in m else log(m), cwd)


def check_versions():
    """Clip Studio needs the latest version of its helper files. Returns a list of problems (empty if all good)."""
    import inspect

    def params(fn):
        return list(inspect.signature(fn).parameters)

    problems = []
    checks = [
        ("clip_app.py", lambda: hasattr(ca, "analyze") and hasattr(ca, "ytdlp_cmd") and hasattr(ca, "parse_link") and hasattr(ca, "hms")),
        ("layout_app.py", lambda: hasattr(la, "detect_cam") and hasattr(la, "vertical_cmd") and hasattr(la, "L_CAM_FULL") and "cam" in params(la.vertical_cmd)),
        ("caption_app.py", lambda: params(cap.build_ass)[:3] == ["words", "W", "H"] and hasattr(cap, "burn_cmd") and hasattr(cap, "LANGS") and hasattr(cap, "load_audio")),
        ("post_app.py", lambda: hasattr(pa, "build_body") and hasattr(pa, "post_to_youtube") and hasattr(pa, "link_youtube")),
    ]
    for name, ok in checks:
        try:
            good = ok()
        except Exception:
            good = False
        if not good:
            problems.append(name)
    return problems


# ======================= core logic (no window) =======================
def new_item(name, raw, group=None):
    return {"name": name, "raw": raw, "group": group or name, "start": 0.0, "end": 0.0,
            "title": name[:100], "caption": "", "final": None, "status": "new"}


def get_chat(plat, vid, url, chat_file, log):
    """Gets only the chat (never the video). Returns the path of a chat file."""
    work = os.path.join(HERE, "work")
    os.makedirs(work, exist_ok=True)
    if plat == "Twitch":
        chat = os.path.join(work, f"{vid}_chat.json")
        if os.path.exists(chat):
            log("Using chat saved from last time.")
            return chat
        cli = ca.find_cli()
        if not cli:
            raise RuntimeError("TwitchDownloaderCLI not found. Put TwitchDownloaderCLI.exe in this folder.")
        log("Downloading chat only (no video)... this can take a few minutes for long streams.")
        if run([cli, "chatdownload", "-u", vid, "-o", chat], log) != 0 or not os.path.exists(chat):
            raise RuntimeError("Chat download failed. Check the link, or that the VOD still exists.")
        return chat
    if plat == "YouTube":
        chat = os.path.join(work, f"yt_{vid}.live_chat.json")
        if os.path.exists(chat):
            log("Using chat saved from last time.")
            return chat
        log("Downloading the chat replay only (no video)...")
        run(ca.ytdlp_base("--skip-download", "--write-subs", "--sub-langs", "live_chat",
                "-o", os.path.join(work, f"yt_{vid}.%(ext)s"), url), log)
        if not os.path.exists(chat):
            raise RuntimeError("No chat replay found. This only works on videos that were live streams with chat replay.")
        return chat
    if not chat_file or not os.path.exists(chat_file):  # Kick
        raise RuntimeError("For Kick, export the chat first (for example with the Streams Charts chat downloader), "
                           "then press 'Choose chat file' and try again.")
    return chat_file


def get_moments(info, pre, post, top, sens, chat_file, log):
    """Chat spikes normally; subtitles/speech for YouTube videos without chat and podcasts."""
    plat, vid, url = info
    opts = {"pre": pre, "post": post, "top": top, "sens": sens,
            "model": "base", "lang": "Auto-detect"}
    if plat == "Podcast":
        log("Reading the podcast speech to find moments...")
        import speech_clipper as sp
        return sp.moments_for(info, opts, log)
    try:
        chat = get_chat(plat, vid, url, chat_file, log)
        log("Looking for chat spikes...")
        return ca.analyze(chat, plat, pre, post, sens, top)
    except Exception as e:
        if plat != "YouTube":
            raise
        log(f"Live-chat moments were not available ({e})")
        log("Reading the video speech and subtitles instead...")
        import speech_clipper as sp
        return sp.moments_for(info, opts, log)


def download_clip(info, clip, quality, log):
    """Downloads just one short segment. Returns (name, path)."""
    plat, vid, url = info
    raw_dir = os.path.join(HERE, "clips", "raw")
    os.makedirs(raw_dir, exist_ok=True)
    name = f"{plat.lower()}_{vid}_{ca.hms(clip['start']).replace(':', '-')}"
    stem = os.path.join(raw_dir, name)
    if plat == "Podcast":
        import speech_clipper as sp
        try:
            sp.cut_clip(info, clip, stem + ".mp4", quality, log)
        except Exception as e:
            raise RuntimeError("download failed (" + str(e) + ")")
    elif run(ca.ytdlp_cmd(url, clip, stem, quality), log) != 0 or not os.path.exists(stem + ".mp4"):
        raise RuntimeError("download failed")
    return name, stem + ".mp4"


def final_size(layout, W, H):
    return (W, H) if layout == la.L_WIDE else (1080, 1920)


def cam_for(item, S, cache, log):
    """Facecam settings for this clip; auto-detects once per stream."""
    cam = dict(S["manual_cam"])
    if la.needs_cam(S["layout"]) and S["auto_cam"]:
        g = item["group"]
        if g not in cache:
            log("Looking for the facecam...")
            cache[g] = la.detect_cam(item["raw"], log=log)
            log("Facecam found." if cache[g] else "Could not find a facecam, using the blurred layout.")
        if cache[g]:
            cam["box"] = cache[g]
        else:
            return None
    return cam


def pass1_cmd(src, dst, layout, cam, start, end):
    """Trim + layout, in one ffmpeg run."""
    cmd = la.vertical_cmd(src, dst, layout, cam)
    i = cmd.index("-i")
    if start > 0:
        cmd[i:i] = ["-ss", f"{start:.2f}"]
    if end:
        j = cmd.index("-i") + 2
        cmd[j:j] = ["-t", f"{max(0.1, end - start):.2f}"]
    return cmd


def build_pass1(item, S, tmp, dst, cache, log, end_override=0.0):
    """Returns (command, source_dims)."""
    src = item["raw"]
    W, H, dur = la.probe(src)
    start, end = item["start"], end_override or item["end"]
    if start >= dur - 0.5:
        raise RuntimeError(f"The start time ({start:.1f}s) is past the end of the clip ({dur:.1f}s).")
    if end and end <= start:
        raise RuntimeError("The end time must be after the start time.")
    cam = cam_for(item, S, cache, log)
    layout = S["layout"] if cam is not None else la.L_BLUR
    return pass1_cmd(src, dst, layout, cam, start, end), (W, H)


def make_one(item, S, log, cache):
    """The whole pipeline for one clip. Returns the finished file's path."""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise RuntimeError("ffmpeg not found. Install it with: winget install ffmpeg (then restart this app).")
    os.makedirs(OUT_DIR, exist_ok=True)
    final = os.path.join(OUT_DIR, item["name"] + "_final.mp4")
    tmp = tempfile.mkdtemp()
    try:
        src = item["raw"]
        nothing_to_do = (S["layout"] == la.L_WIDE and item["start"] <= 0 and not item["end"])
        if nothing_to_do:
            cur = src
        else:
            cur = os.path.join(tmp, "p1.mp4")
            log("Trimming and adding the layout...")
            cmd, _dims = build_pass1(item, S, tmp, cur, cache, log)
            if run(cmd, log, cwd=tmp) != 0 or not os.path.exists(cur):
                raise RuntimeError("ffmpeg failed while making the layout. See the messages above.")
        # optional captions
        if S["caps_on"]:
            try:
                log("Listening to the clip for captions...")
                words = cap.transcribe(cur, S["caps_model"], S["caps_lang"], log)
            except RuntimeError as e:
                log("Captions skipped: " + str(e))
                words = None
            if words:
                CW, CH = cap.probe_size(cur)
                with open(os.path.join(tmp, "cap.ass"), "w", encoding="utf-8") as f:
                    f.write(cap.build_ass(words, CW, CH, S["caps_pos"], S["caps_per"], S["caps_upper"]))
                log("Adding captions...")
                if run(cap.burn_cmd(cur, final, "cap.ass"), log, cwd=tmp) != 0 or not os.path.exists(final):
                    raise RuntimeError("ffmpeg failed while adding captions (does your ffmpeg support subtitles?).")
                return final
            if words is not None:
                log("No speech found, so no captions were added.")
        shutil.copy(cur, final)
        return final
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def render_preview(item, S, log, cache):
    """A single frame from the start of the finished look (layout + captions). Returns a PNG path."""
    tmp = tempfile.mkdtemp()
    try:
        p1 = os.path.join(tmp, "p1.mp4")
        end = item["start"] + 1.5
        cmd, _ = build_pass1(item, S, tmp, p1, cache, log, end_override=end)
        if run(cmd, log, cwd=tmp) != 0 or not os.path.exists(p1):
            raise RuntimeError("Could not make the preview.")
        png = os.path.join(tempfile.gettempdir(), "studio_preview.png")
        if os.path.exists(png):
            os.remove(png)
        run(["ffmpeg", "-y", "-nostats", "-i", p1, "-ss", "0.4", "-frames:v", "1", png], log)
        if not os.path.exists(png):
            raise RuntimeError("Could not make the preview.")
        return png
    finally:
        shutil.rmtree(tmp, ignore_errors=True)



# ======================= look and feel =======================
PALETTE = dict(bg="#0e1016", card="#161922", card2="#1f2330", border="#2b3042", text="#e9ebf5", muted="#8d94ab",
               accent="#7c5cff", accent_hover="#957bff", accent_soft="#b9a9ff", ok="#41dca0", bad="#ff6b81",
               entry="#0f1219", term="#0a0c11")


def _pick(root, names, fallback):
    from tkinter import font as tkfont
    have = set(tkfont.families(root))
    return next((n for n in names if n in have), fallback)


def apply_theme(root):
    """Dark, modern look for every widget. Returns the fonts in use."""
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
    st.configure("TLabel", background=P["card"], foreground=P["text"])
    st.configure("Bg.TLabel", background=P["bg"])
    st.configure("Title.TLabel", background=P["bg"], foreground=P["text"], font=(fam, 20, "bold"))
    st.configure("Sub.TLabel", background=P["bg"], foreground=P["muted"], font=base)
    st.configure("Status.TLabel", background=P["bg"], foreground=P["ok"], font=bold)
    st.configure("Hint.TLabel", background=P["card"], foreground=P["muted"], font=small)
    st.configure("Bg.Hint.TLabel", background=P["bg"], foreground=P["muted"], font=(fam, 8, "bold"))
    st.configure("TLabelframe", background=P["card"], bordercolor=P["border"], lightcolor=P["border"], darkcolor=P["border"],
                 relief="solid", borderwidth=1)
    st.configure("TLabelframe.Label", background=P["card"], foreground=P["accent_soft"], font=head)
    # notebook tabs
    st.configure("TNotebook", background=P["bg"], borderwidth=0, tabmargins=(0, 0, 0, 0),
                 bordercolor=P["bg"], lightcolor=P["bg"], darkcolor=P["bg"])
    st.configure("TNotebook.Tab", background=P["bg"], foreground=P["muted"], padding=(24, 11), font=bold, borderwidth=0,
                 bordercolor=P["bg"], lightcolor=P["bg"], darkcolor=P["bg"])
    st.map("TNotebook.Tab", background=[("selected", P["card"]), ("active", P["card2"])],
           foreground=[("selected", P["accent_soft"]), ("active", P["text"])],
           bordercolor=[("selected", P["card"])], lightcolor=[("selected", P["card"])], darkcolor=[("selected", P["card"])])
    # buttons
    st.configure("TButton", background=P["card2"], foreground=P["text"], bordercolor=P["border"], lightcolor=P["card2"],
                 darkcolor=P["card2"], padding=(14, 8), relief="flat", font=base)
    st.map("TButton", background=[("disabled", P["card"]), ("active", P["border"])],
           foreground=[("disabled", P["muted"])], bordercolor=[("disabled", P["card"])])
    st.configure("Accent.TButton", background=P["accent"], foreground="#ffffff", bordercolor=P["accent"],
                 lightcolor=P["accent"], darkcolor=P["accent"], padding=(18, 9), font=bold)
    st.map("Accent.TButton", background=[("disabled", "#2f2a52"), ("active", P["accent_hover"])],
           foreground=[("disabled", "#7d77a8")], bordercolor=[("disabled", "#2f2a52"), ("active", P["accent_hover"])],
           lightcolor=[("active", P["accent_hover"])], darkcolor=[("active", P["accent_hover"])])
    st.configure("Danger.TButton", foreground=P["bad"])
    # inputs
    st.configure("TEntry", fieldbackground=P["entry"], foreground=P["text"], insertcolor=P["text"], padding=7,
                 bordercolor=P["border"], lightcolor=P["border"], darkcolor=P["border"])
    st.map("TEntry", bordercolor=[("focus", P["accent"])], lightcolor=[("focus", P["accent"])], darkcolor=[("focus", P["accent"])])
    st.configure("TCombobox", fieldbackground=P["entry"], background=P["card2"], foreground=P["text"], arrowcolor=P["text"],
                 padding=6, bordercolor=P["border"], lightcolor=P["border"], darkcolor=P["border"])
    st.map("TCombobox", fieldbackground=[("readonly", P["entry"])], foreground=[("readonly", P["text"])],
           selectbackground=[("readonly", P["entry"])], selectforeground=[("readonly", P["text"])],
           bordercolor=[("focus", P["accent"])], background=[("active", P["border"])])
    st.configure("TCheckbutton", background=P["card"], foreground=P["text"], indicatorcolor=P["entry"],
                 indicatorbackground=P["entry"], indicatorforeground="#ffffff", upperbordercolor=P["border"],
                 lowerbordercolor=P["border"], indicatormargin=(0, 0, 8, 0))
    st.map("TCheckbutton", indicatorcolor=[("selected", P["accent"]), ("!selected", P["entry"])],
           indicatorbackground=[("selected", P["accent"]), ("!selected", P["entry"])],
           upperbordercolor=[("selected", P["accent"])], lowerbordercolor=[("selected", P["accent"])],
           background=[("active", P["card"])], foreground=[("disabled", P["muted"])])
    # table, scrollbar, progress, separator
    st.configure("Treeview", background=P["entry"], fieldbackground=P["entry"], foreground=P["text"], rowheight=30,
                 bordercolor=P["border"], borderwidth=1, relief="flat")
    st.map("Treeview", background=[("selected", P["accent"])], foreground=[("selected", "#ffffff")])
    st.configure("Treeview.Heading", background=P["card2"], foreground=P["muted"], font=bold, padding=7, relief="flat")
    st.map("Treeview.Heading", background=[("active", P["border"])])
    for sbn in ("TScrollbar", "Vertical.TScrollbar"):
        st.configure(sbn, background=P["border"], troughcolor=P["entry"], bordercolor=P["entry"], arrowcolor=P["muted"],
                     lightcolor=P["border"], darkcolor=P["border"], gripcount=0, relief="flat")
        st.map(sbn, background=[("active", P["accent"]), ("pressed", P["accent"])],
               lightcolor=[("active", P["accent"])], darkcolor=[("active", P["accent"])])
    st.configure("Horizontal.TProgressbar", troughcolor=P["entry"], background=P["accent"], bordercolor=P["card"],
                 lightcolor=P["accent"], darkcolor=P["accent"], thickness=10)
    st.configure("TSeparator", background=P["border"])
    return {"fam": fam, "mono": mono, "base": base, "bold": bold}

# ======================= the window =======================
class ScrollFrame:
    """A tab body that scrolls when the window is too short, so nothing is ever cut off."""
    def __init__(self, parent, tk, ttk):
        self.outer = ttk.Frame(parent)
        self.canvas = tk.Canvas(self.outer, bg=PALETTE["card"], highlightthickness=0, bd=0)
        self.sb = ttk.Scrollbar(self.outer, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.sb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.body = ttk.Frame(self.canvas, padding=16)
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


class Studio:
    def __init__(self, root):
        import tkinter as tk
        from tkinter import ttk
        self.tk, self.ttk = tk, ttk
        self.root = root
        self.F = apply_theme(root)
        self.q = queue.Queue()
        self.items, self.cur, self.found, self.info = [], None, [], None
        self.cache = {}
        self.buttons = []
        self.build()
        self.pump()
        self.refresh_all()
        self.log("Welcome! Tab 1 finds clips, tab 2 makes them, tab 3 posts (optional).")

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
                    good = m.lstrip().startswith(("Done", "All done", "Saved", "Linked", "Found", "Downloaded", "Facecam found"))
                    tag = ("err",) if "ERROR" in m else (("ok",) if good else ())
                    self.logbox.configure(state="normal")
                    self.logbox.insert("end", m + "\n", tag)
                    self.logbox.see("end")
                    self.logbox.configure(state="disabled")
        except queue.Empty:
            pass
        self.root.after(150, self.pump)

    def busy(self, b):
        def _():
            for x in self.buttons:
                x.configure(state="disabled" if b else "normal")
            self.status_lbl.configure(text="\u25cf  Working..." if b else "\u25cf  Ready",
                                      foreground=PALETTE["accent_soft"] if b else PALETTE["ok"])
            if not b:
                self.refresh_all()
        self.q.put(_)

    def btn(self, parent, text, cmd, kind="secondary"):
        style = {"accent": "Accent.TButton", "danger": "Danger.TButton"}.get(kind, "TButton")
        b = self.ttk.Button(parent, text=text, command=cmd, style=style, cursor="hand2")
        self.buttons.append(b)
        return b

    def err(self, msg):
        from tkinter import messagebox
        messagebox.showerror("Clip Studio", msg)

    def section(self, parent, title, expand=False, side=None, last=False):
        lf = self.ttk.LabelFrame(parent, text="  " + title + "  ", padding=(14, 10))
        if side:   # sits next to another section
            lf.pack(side=side, fill="both", expand=last, padx=(0, 0 if last else 12), pady=(0, 12))
        else:
            lf.pack(fill="both" if expand else "x", expand=expand, pady=(0, 12))
        return lf

    def style_tk(self, w, kind="text"):
        """Colour the classic tk widgets (Text / Listbox) to match."""
        P = PALETTE
        opts = dict(bg=P["term"] if kind == "log" else P["entry"], fg=P["muted"] if kind == "log" else P["text"],
                    relief="flat", highlightthickness=1, highlightbackground=P["border"], highlightcolor=P["accent"],
                    selectbackground=P["accent"], selectforeground="#ffffff",
                    font=(self.F["mono"], 9) if kind == "log" else self.F["base"], bd=0)
        if kind == "list":
            opts["activestyle"] = "none"
            opts["width"] = 10
        else:
            opts["insertbackground"] = P["text"]
            opts["padx"], opts["pady"] = 8, 6
            opts["width"] = 10  # stretches to fit; the default (80 characters) would force the layout wider
        w.configure(**opts)
        return w

    # ---- layout ----
    def build(self):
        tk, ttk = self.tk, self.ttk
        hdr = ttk.Frame(self.root, style="Bg.TFrame")
        hdr.pack(fill="x", padx=20, pady=(12, 6))
        ttk.Label(hdr, text="Clip Studio", style="Title.TLabel").pack(side="left")
        ttk.Label(hdr, text="   find the moment  \u00b7  make it pop  \u00b7  post it", style="Sub.TLabel").pack(side="left", pady=(9, 0))
        self.status_lbl = ttk.Label(hdr, text="\u25cf  Ready", style="Status.TLabel")
        self.status_lbl.pack(side="right", pady=(9, 0))
        lg = ttk.Frame(self.root, style="Bg.TFrame")
        lg.pack(side="bottom", fill="x", padx=20, pady=(0, 16))
        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill="both", expand=True, padx=20, pady=(0, 10))
        self.frames = [ScrollFrame(self.nb, tk, ttk) for _ in range(3)]
        for sf, label in zip(self.frames, ("1   Clips", "2   Make", "3   Post (optional)")):
            self.nb.add(sf.outer, text=label)
        self.build_clips(self.frames[0].body)
        self.build_make(self.frames[1].body)
        self.build_post(self.frames[2].body)
        # mouse wheel scrolls the current tab (lists and text boxes scroll themselves)
        self.root.bind_all("<MouseWheel>", lambda e: self.wheel(-1 if e.delta > 0 else 1, e.widget))
        self.root.bind_all("<Button-4>", lambda e: self.wheel(-1, e.widget))
        self.root.bind_all("<Button-5>", lambda e: self.wheel(1, e.widget))
        ttk.Label(lg, text="ACTIVITY", style="Bg.Hint.TLabel").pack(anchor="w", pady=(0, 4))
        self.logbox = self.style_tk(tk.Text(lg, height=4, state="disabled", wrap="word"), "log")
        self.logbox.pack(fill="x")
        self.logbox.tag_configure("err", foreground=PALETTE["bad"])
        self.logbox.tag_configure("ok", foreground=PALETTE["ok"])

    def wheel(self, units, widget):
        if isinstance(widget, (self.tk.Listbox, self.tk.Text, self.ttk.Treeview)):
            return
        self.frames[self.nb.index("current")].scroll(units * 2)

    # ---- tab 1 ----
    def build_clips(self, f):
        tk, ttk = self.tk, self.ttk
        top = ttk.Frame(f)
        top.pack(fill="x")
        s1 = self.section(top, "1   Stream link", side="left", last=True)
        self.url_var = tk.StringVar()
        ttk.Entry(s1, textvariable=self.url_var).pack(fill="x")
        ttk.Label(s1, text="Paste a Twitch, Kick, YouTube or podcast link, or choose a podcast file",
                  style="Hint.TLabel").pack(anchor="w", pady=(4, 8))
        r = ttk.Frame(s1)
        r.pack(fill="x")
        self.plat_var, self.chat_var = tk.StringVar(value="Auto-detect"), tk.StringVar()
        ttk.Label(r, text="Platform").pack(side="left")
        ttk.Combobox(r, textvariable=self.plat_var, values=ca.PLATFORMS, state="readonly", width=12).pack(side="left", padx=10)
        self.btn(r, "Choose audio/video...", self.pick_media).pack(side="left", padx=(0, 10))
        self.chat_lbl = ttk.Label(r, text="Chat file (Kick only): none", style="Hint.TLabel")
        self.chat_lbl.pack(side="right")
        self.btn(r, "Choose chat file", self.pick_chat).pack(side="right", padx=10)

        s2 = self.section(top, "2   Find the moments", side="right")
        o = ttk.Frame(s2)
        o.pack(fill="x")
        self.pre_var, self.post_var, self.top_var = tk.StringVar(value="12"), tk.StringVar(value="8"), tk.StringVar(value="15")
        self.sens_var, self.q_var = tk.StringVar(value="Normal"), tk.StringVar(value="1080")
        for i, (lbl, var) in enumerate((("Start before (s)", self.pre_var), ("End after (s)", self.post_var), ("Max moments", self.top_var))):
            ttk.Label(o, text=lbl).grid(row=0, column=i * 2, sticky="w", pady=3)
            ttk.Entry(o, textvariable=var, width=5).grid(row=0, column=i * 2 + 1, padx=(6, 14), pady=3)
        ttk.Label(o, text="Sensitivity").grid(row=1, column=0, sticky="w", pady=3)
        ttk.Combobox(o, textvariable=self.sens_var, values=list(ca.SENSITIVITY), state="readonly", width=22).grid(row=1, column=1, columnspan=3, sticky="w", padx=8, pady=3)
        ttk.Label(o, text="Quality").grid(row=1, column=4, sticky="w", pady=3)
        ttk.Combobox(o, textvariable=self.q_var, values=["480", "720", "1080"], state="readonly", width=7).grid(row=1, column=5, padx=8, pady=3, sticky="w")
        self.btn(s2, "Find moments   (chat, subtitles or speech)", self.on_find, "accent").pack(anchor="w", pady=(10, 0))

        s3 = self.section(f, "3   Pick the moments to download", expand=True)
        self.tree = ttk.Treeview(s3, columns=("n", "start", "end", "score"), show="headings", height=4, selectmode="extended")
        for c, w, t in (("n", 40, "#"), ("start", 110, "Start"), ("end", 110, "End"), ("score", 90, "Strength")):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="center")
        self.tree.pack(fill="both", expand=True)
        bar = ttk.Frame(s3)
        bar.pack(fill="x", pady=(10, 0))
        self.btn(bar, "Download selected clips", self.on_download, "accent").pack(side="left")
        ttk.Label(bar, text="  The top 5 are preselected after a search. Ctrl-click to choose others.", style="Hint.TLabel").pack(side="left")

    def pick_chat(self):
        from tkinter import filedialog
        p = filedialog.askopenfilename(title="Choose an exported chat file",
                                       filetypes=[("Chat files", "*.json *.csv *.txt"), ("All files", "*.*")])
        if p:
            self.chat_var.set(p)
            self.chat_lbl.configure(text="Chat file: " + os.path.basename(p))

    def pick_media(self):
        from tkinter import filedialog
        p = filedialog.askopenfilename(
            title="Choose a podcast audio or video file",
            filetypes=[("Audio or video",
                        "*.mp3 *.m4a *.wav *.ogg *.opus *.flac *.aac *.wma *.mp4 *.mov *.mkv *.webm *.avi *.m4v"),
                       ("All files", "*.*")])
        if p:
            self.url_var.set(p)
            self.plat_var.set("Podcast")

    def on_find(self):
        info = ca.parse_link(self.url_var.get(), self.plat_var.get())
        if not info:
            return self.err("That link was not recognised. Paste a Twitch VOD, Kick VOD, YouTube, podcast or media link "
                            "(or choose the platform).")
        if ca.cc is None:
            return self.err("chat_clipper.py must be in the same folder as clip_studio.py")
        try:
            pre, post, top = int(self.pre_var.get()), int(self.post_var.get()), int(self.top_var.get())
        except ValueError:
            return self.err("Seconds and max moments must be whole numbers.")
        self.info, self.found = info, []
        self.busy(True)
        threading.Thread(target=self.find_worker, args=(info, pre, post, top, self.sens_var.get(), self.chat_var.get()), daemon=True).start()

    def find_worker(self, info, pre, post, top, sens, chat_file):
        try:
            clips, length, note = get_moments(info, pre, post, top, sens, chat_file, self.log)
            self.found = clips
            if note:
                self.log("NOTE: " + note)

            def fill():
                self.tree.delete(*self.tree.get_children())
                for i, c in enumerate(clips):
                    self.tree.insert("", "end", iid=str(i), values=(i + 1, ca.hms(c["start"]), ca.hms(c["end"]), f"{c['score']:.0f}"))
                self.tree.selection_set([str(i) for i in range(min(5, len(clips)))])
            self.q.put(fill)
            self.log(f"Found {len(clips)} moments in ~{ca.hms(length)} of source. The top 5 are preselected." if clips
                     else "No clear moments found. Try Sensitivity: More clips.")
        except Exception as e:
            self.log("ERROR: " + str(e))
        finally:
            self.busy(False)

    def on_download(self):
        picks = sorted(int(i) for i in self.tree.selection())
        if not picks or not self.found:
            return self.err("Find moments and select at least one first.")
        self.busy(True)
        threading.Thread(target=self.download_worker, args=(self.info, picks, self.q_var.get()), daemon=True).start()

    def download_worker(self, info, picks, quality):
        try:
            if not shutil.which("ffmpeg"):
                raise RuntimeError("ffmpeg not found. Install it with: winget install ffmpeg (then restart this app).")
            got = 0
            for n, i in enumerate(picks, 1):
                c = self.found[i]
                self.log(f"Clip {n}/{len(picks)}: {ca.hms(c['start'])} - {ca.hms(c['end'])}")
                try:
                    name, path = download_clip(info, c, quality, self.log)
                except RuntimeError as e:
                    self.log("   " + str(e) + ", skipping.")
                    continue
                got += 1
                self.q.put(lambda name=name, path=path, g=f"{info[0]}_{info[1]}": self.add_item(name, path, g))
            self.log(f"Downloaded {got} clip(s). Go to tab 2 to make them." if got else "Nothing was downloaded.")
            if got:
                self.q.put(lambda: self.nb.select(1))
        except Exception as e:
            self.log("ERROR: " + str(e))
        finally:
            self.busy(False)

    # ---- tab 2 ----
    def build_make(self, f):
        tk, ttk = self.tk, self.ttk
        colA = ttk.Frame(f)
        colA.pack(side="left", fill="y", anchor="n", padx=(0, 12))
        colB = ttk.Frame(f)
        colB.pack(side="left", fill="y", anchor="n", padx=(0, 12))
        right = ttk.Frame(f)
        right.pack(side="left", fill="both", expand=True, anchor="n")

        look = self.section(colA, "Look")
        self.layout_var = tk.StringVar(value=la.L_CAM_FULL)
        ttk.Combobox(look, textvariable=self.layout_var, values=[la.L_CAM_FULL, la.L_CAM_GAME, la.L_BLUR, la.L_CENTER, la.L_WIDE],
                     state="readonly", width=30).pack(anchor="w")
        self.auto_cam = tk.BooleanVar(value=True)
        ttk.Checkbutton(look, text="Find the facecam automatically", variable=self.auto_cam).pack(anchor="w", pady=(8, 2))
        cm = ttk.Frame(look)
        cm.pack(anchor="w")
        self.corner_var, self.camw_var, self.camh_var = tk.StringVar(value="bottom-right"), tk.StringVar(value="25"), tk.StringVar(value="25")
        ttk.Label(cm, text="Cam", style="Hint.TLabel").grid(row=0, column=0, padx=(0, 6))
        ttk.Combobox(cm, textvariable=self.corner_var, values=la.CORNERS, state="readonly", width=10).grid(row=0, column=1, padx=3)
        ttk.Entry(cm, textvariable=self.camw_var, width=3).grid(row=0, column=2, padx=3)
        ttk.Label(cm, text="x", style="Hint.TLabel").grid(row=0, column=3)
        ttk.Entry(cm, textvariable=self.camh_var, width=3).grid(row=0, column=4, padx=3)
        ttk.Label(cm, text="%", style="Hint.TLabel").grid(row=0, column=5)

        go = self.section(colA, "Make")
        self.btn(go, "Make all clips", self.on_make_all, "accent").pack(fill="x")
        g2 = ttk.Frame(go)
        g2.pack(fill="x", pady=(8, 0))
        self.btn(g2, "Preview", self.on_preview).pack(side="left", fill="x", expand=True)
        self.btn(g2, "Make this clip", self.on_make_one).pack(side="left", fill="x", expand=True, padx=(8, 0))

        caps = self.section(colB, "Captions")
        self.caps_on = tk.BooleanVar(value=True)
        ttk.Checkbutton(caps, text="Add auto captions (at the bottom)", variable=self.caps_on).pack(anchor="w")
        cp = ttk.Frame(caps)
        cp.pack(anchor="w", pady=(8, 0))
        self.lang_var, self.model_var = tk.StringVar(value="Auto-detect"), tk.StringVar(value="base")
        self.cper_var, self.cup_var = tk.StringVar(value="3"), tk.BooleanVar(value=True)
        ttk.Combobox(cp, textvariable=self.lang_var, values=list(cap.LANGS), state="readonly", width=17).grid(row=0, column=0, columnspan=2, sticky="w", pady=2)
        ttk.Combobox(cp, textvariable=self.model_var, values=["tiny", "base", "small"], state="readonly", width=7).grid(row=1, column=0, sticky="w", pady=2)
        ttk.Label(cp, text="Words at a time").grid(row=2, column=0, sticky="w", pady=2)
        ttk.Entry(cp, textvariable=self.cper_var, width=4).grid(row=2, column=1, sticky="w", padx=8, pady=2)
        ttk.Checkbutton(cp, text="UPPERCASE", variable=self.cup_var).grid(row=3, column=0, columnspan=2, sticky="w", pady=2)

        clips = self.section(right, "Your clips")
        lb = ttk.Frame(clips)
        lb.pack(fill="x")
        self.listbox = self.style_tk(tk.Listbox(lb, height=4, exportselection=False), "list")
        self.listbox.pack(side="left", fill="x", expand=True)
        sb = ttk.Scrollbar(lb, command=self.listbox.yview)
        sb.pack(side="left", fill="y")
        self.listbox.configure(yscrollcommand=sb.set)
        self.listbox.bind("<<ListboxSelect>>", self.on_select)
        lr = ttk.Frame(clips)
        lr.pack(fill="x", pady=(10, 0))
        self.btn(lr, "Add video file(s)...", self.add_files).pack(side="left")
        self.btn(lr, "Remove selected", self.remove_item, "danger").pack(side="left", padx=8)

        this = self.section(right, "This clip")
        r1 = ttk.Frame(this)
        r1.pack(fill="x")
        self.start_var, self.end_var = tk.StringVar(value="0"), tk.StringVar()
        ttk.Label(r1, text="Start (s)").pack(side="left")
        ttk.Entry(r1, textvariable=self.start_var, width=6).pack(side="left", padx=(6, 14))
        ttk.Label(r1, text="End (s, optional)").pack(side="left")
        ttk.Entry(r1, textvariable=self.end_var, width=6).pack(side="left", padx=6)
        ttk.Label(this, text="The facecam layout and captions are applied when you press Make.",
                  style="Hint.TLabel").pack(anchor="w", pady=(10, 0))

    def add_item(self, name, path, group=None):
        self.items.append(new_item(name, path, group))
        self.refresh_list()
        if self.cur is None:
            self.select(0)

    def add_files(self):
        from tkinter import filedialog
        ps = filedialog.askopenfilenames(title="Choose video file(s)", filetypes=[("Video", "*.mp4 *.mov *.mkv *.webm *.avi *.m4v"), ("All files", "*.*")])
        for p in ps:
            self.add_item(os.path.splitext(os.path.basename(p))[0], p, "file_" + p)

    def remove_item(self):
        if self.cur is None:
            return
        del self.items[self.cur]
        self.cur = None
        self.refresh_list()
        self.load_form()

    def refresh_list(self):
        keep = self.cur
        self.listbox.delete(0, "end")
        for i, it in enumerate(self.items, 1):
            self.listbox.insert("end", f"{i}. {it['name']}   [{it['status']}]")
        if keep is not None and keep < len(self.items):
            self.listbox.selection_set(keep)

    def select(self, idx):
        self.commit()
        self.cur = idx
        self.listbox.selection_clear(0, "end")
        self.listbox.selection_set(idx)
        self.load_form()

    def on_select(self, _e=None):
        sel = self.listbox.curselection()
        if sel and sel[0] != self.cur:
            self.commit()
            self.cur = sel[0]
            self.load_form()

    def load_form(self):
        it = self.items[self.cur] if self.cur is not None and self.cur < len(self.items) else None
        self.start_var.set(f"{it['start']:g}" if it else "0")
        self.end_var.set(f"{it['end']:g}" if it and it["end"] else "")

    def commit(self, strict=False):
        """Save the form into the current clip."""
        if self.cur is None or self.cur >= len(self.items):
            return True
        it = self.items[self.cur]
        try:
            it["start"] = float(self.start_var.get() or 0)
            it["end"] = float(self.end_var.get()) if self.end_var.get().strip() else 0.0
            if it["start"] < 0 or it["end"] < 0:
                raise ValueError
        except ValueError:
            if strict:
                self.err("Start and end must be numbers of seconds (the end can be left empty).")
            return False
        return True

    def settings(self):
        try:
            S = dict(
                layout=self.layout_var.get(), auto_cam=self.auto_cam.get(),
                manual_cam={"corner": self.corner_var.get(), "w": float(self.camw_var.get()), "h": float(self.camh_var.get())},
                caps_on=self.caps_on.get(), caps_model=self.model_var.get(),
                caps_lang=cap.LANGS[self.lang_var.get()], caps_pos="Bottom",
                caps_per=max(1, min(6, int(self.cper_var.get()))), caps_upper=self.cup_var.get())
            if not (5 <= S["manual_cam"]["w"] <= 60 and 5 <= S["manual_cam"]["h"] <= 60):
                raise ValueError
        except ValueError:
            self.err("Check the numbers: manual facecam size must be 5 to 60 (%) and words at a time a whole number.")
            return None
        return S

    def on_preview(self):
        if self.cur is None:
            return self.err("Add or select a clip first.")
        if not self.commit(True):
            return
        S = self.settings()
        if S:
            self.busy(True)
            threading.Thread(target=self.preview_worker, args=(dict(self.items[self.cur]), S), daemon=True).start()

    def preview_worker(self, item, S):
        try:
            png = render_preview(item, S, self.log, self.cache)
            self.q.put(lambda: self.show_png(png))
        except Exception as e:
            self.log("ERROR: " + str(e))
        finally:
            self.busy(False)

    def show_png(self, png):
        win = self.tk.Toplevel(self.root)
        win.title("Preview (the first moment of the clip)")
        win.configure(bg=PALETTE["bg"])
        img = self.tk.PhotoImage(file=png)
        n = max(1, math.ceil(max(img.height() / 700, img.width() / 900)))
        img = img.subsample(n, n)
        lbl = self.ttk.Label(win, image=img)
        lbl.image = img
        lbl.pack()

    def on_make_one(self):
        if self.cur is None:
            return self.err("Add or select a clip first.")
        self.start_make([self.cur])

    def on_make_all(self):
        if not self.items:
            return self.err("There are no clips yet. Use tab 1, or 'Add video file(s)...'.")
        self.start_make(list(range(len(self.items))))

    def start_make(self, idxs):
        if not self.commit(True):
            return
        S = self.settings()
        if not S:
            return
        self.busy(True)
        threading.Thread(target=self.make_worker, args=(idxs, S), daemon=True).start()

    def make_worker(self, idxs, S):
        try:
            for n, i in enumerate(idxs, 1):
                it = self.items[i]
                self.log(f"Making clip {n}/{len(idxs)}: {it['name']}")
                it["status"] = "working..."
                self.q.put(self.refresh_list)
                try:
                    it["final"] = make_one(it, S, self.log, self.cache)
                    it["status"] = "done"
                    self.log("   Saved: " + it["final"])
                except Exception as e:
                    it["status"] = "error"
                    self.log("   ERROR: " + str(e))
                self.q.put(self.refresh_list)
            bad = sum(1 for i in idxs if self.items[i]["status"] == "error")
            if bad:
                self.log(f"Finished, but {bad} clip(s) had errors. Read the red messages above.")
            else:
                self.log("All done. Finished videos are in: " + OUT_DIR + ". Tab 3 can post them (optional).")
        finally:
            self.busy(False)

    # ---- tab 3 ----
    def build_post(self, f):
        tk, ttk = self.tk, self.ttk
        ttk.Label(f, text="Posting is optional. You can also upload the finished videos yourself.", style="Hint.TLabel").pack(anchor="w", pady=(0, 8))
        top = ttk.Frame(f)
        top.pack(fill="x")
        acc = self.section(top, "Account", side="left")
        self.acct_lbl = ttk.Label(acc, text="YouTube: not linked")
        self.acct_lbl.pack(anchor="w", pady=(0, 8))
        ar = ttk.Frame(acc)
        ar.pack(anchor="w")
        self.link_btn = self.btn(ar, "Link YouTube...", self.on_link, "accent")
        self.link_btn.pack(side="left")
        self.unlink_btn = self.btn(ar, "Unlink", self.on_unlink, "danger")
        self.unlink_btn.pack(side="left", padx=8)
        self.btn(ar, "Help", self.show_help).pack(side="left")

        vids = self.section(top, "Finished videos", side="left", last=True)
        self.plist = self.style_tk(tk.Listbox(vids, height=3, exportselection=False), "list")
        self.plist.pack(fill="x")
        self.plist.bind("<<ListboxSelect>>", self.on_pselect)
        self.btn(vids, "Add a video...", self.add_finished).pack(anchor="w", pady=(8, 0))
        self.pfiles = []          # list of (path, item or None)
        self.pcur = None

        txt = self.section(f, "Title and caption")
        tr = ttk.Frame(txt)
        tr.pack(fill="x")
        ttk.Label(tr, text="Title").pack(side="left")
        self.title_var = tk.StringVar()
        ttk.Entry(tr, textvariable=self.title_var).pack(side="left", fill="x", expand=True, padx=10)
        self.count_lbl = ttk.Label(tr, text="0/100", style="Hint.TLabel")
        self.count_lbl.pack(side="left")
        self.title_var.trace_add("write", lambda *_: self.count_lbl.configure(text=f"{len(self.title_var.get())}/100"))
        ttk.Label(txt, text="Caption  (the text under the video, hashtags go here)").pack(anchor="w", pady=(10, 3))
        self.caption = self.style_tk(tk.Text(txt, height=3, wrap="word"))
        self.caption.pack(fill="x")
        self.shorts_var, self.synth_var, self.paid_var = tk.BooleanVar(value=True), tk.BooleanVar(value=False), tk.BooleanVar(value=False)
        self.priv_var = tk.StringVar(value="public")
        ck = ttk.Frame(txt)
        ck.pack(fill="x", pady=(10, 0))
        ttk.Checkbutton(ck, text="Add #Shorts", variable=self.shorts_var).pack(side="left", padx=(0, 22))
        ttk.Checkbutton(ck, text="Realistic AI-generated or altered content", variable=self.synth_var).pack(side="left", padx=(0, 22))
        ttk.Checkbutton(ck, text="Paid promotion", variable=self.paid_var).pack(side="left")
        pr = ttk.Frame(txt)
        pr.pack(fill="x", pady=(10, 0))
        ttk.Label(pr, text="Who can watch").pack(side="left")
        ttk.Combobox(pr, textvariable=self.priv_var, values=["public", "unlisted", "private"], state="readonly", width=10).pack(side="left", padx=10)
        self.post_btn = self.btn(pr, "Review and post", self.on_post, "accent")
        self.post_btn.pack(side="right")
        self.bar = ttk.Progressbar(f, maximum=100)
        self.bar.pack(fill="x", pady=(2, 0))

    def refresh_all(self):
        self.refresh_list()
        self.refresh_post()

    def refresh_post(self):
        # finished videos from tab 2 (keep any the user added by hand)
        keep = [(p, it) for p, it in self.pfiles if it is None and os.path.exists(p)]
        done = [(it["final"], it) for it in self.items if it["final"] and os.path.exists(it["final"])]
        self.pfiles = done + keep
        self.plist.delete(0, "end")
        for p, _ in self.pfiles:
            self.plist.insert("end", os.path.basename(p))
        try:
            d = pa.load_login()
        except Exception:
            d = None
        self.acct_lbl.configure(text=("YouTube: linked as " + (d.get("email") or "your Google account")) if d else "YouTube: not linked")
        self.link_btn.configure(state="disabled" if d else "normal")
        self.unlink_btn.configure(state="normal" if d else "disabled")

    def add_finished(self):
        from tkinter import filedialog
        p = filedialog.askopenfilename(title="Choose a video to post", filetypes=[("Video", "*.mp4 *.mov *.mkv *.webm *.avi *.m4v"), ("All files", "*.*")])
        if p:
            self.pfiles.append((p, None))
            self.plist.insert("end", os.path.basename(p))

    def commit_post(self):
        if self.pcur is None or self.pcur >= len(self.pfiles):
            return
        _, it = self.pfiles[self.pcur]
        if it is not None:
            it["title"] = self.title_var.get()
            it["caption"] = self.caption.get("1.0", "end").strip()

    def on_pselect(self, _e=None):
        sel = self.plist.curselection()
        if not sel:
            return
        self.commit_post()
        self.pcur = sel[0]
        p, it = self.pfiles[self.pcur]
        self.title_var.set((it["title"] if it else os.path.splitext(os.path.basename(p))[0])[:100])
        self.caption.delete("1.0", "end")
        if it:
            self.caption.insert("1.0", it["caption"])

    def show_help(self):
        from tkinter import messagebox
        messagebox.showinfo("Set up YouTube posting", (
            "One-time setup (about 5 minutes):\n\n"
            "1. Go to console.cloud.google.com and create a project.\n"
            "2. Search 'YouTube Data API v3' and press Enable.\n"
            "3. OAuth consent screen: choose External, fill in the names, and add your own Google email as a test user. "
            "Then press 'Publish app' so your sign-in does not expire every week.\n"
            "4. Credentials > Create credentials > OAuth client ID > type 'Desktop app'. Download the JSON file.\n"
            "5. Press 'Link YouTube...' here, choose that file, and sign in on Google's page.\n\n"
            "Your password is never seen by this app. The login is kept in Windows Credential Manager."))

    def on_link(self):
        from tkinter import filedialog
        p = filedialog.askopenfilename(title="Choose the client_secret JSON file from Google", filetypes=[("JSON", "*.json"), ("All files", "*.*")])
        if p:
            self.busy(True)
            threading.Thread(target=self.link_worker, args=(p,), daemon=True).start()

    def link_worker(self, path):
        try:
            self.log("Opening your browser. Sign in with the Google account that owns your YouTube channel...")
            email = pa.link_youtube(path)
            self.log("Linked" + (f" as {email}" if email else "") + ". You can delete the JSON file now.")
        except Exception as e:
            self.log("ERROR: " + str(e))
        finally:
            self.busy(False)

    def on_unlink(self):
        from tkinter import messagebox
        if messagebox.askyesno("Unlink", "Remove this account from the app and revoke its access at Google?"):
            self.busy(True)

            def w():
                try:
                    pa.unlink_youtube(self.log)
                    self.log("Unlinked.")
                except Exception as e:
                    self.log("ERROR: " + str(e))
                finally:
                    self.busy(False)
            threading.Thread(target=w, daemon=True).start()

    def on_post(self):
        from tkinter import messagebox
        self.commit_post()
        try:
            d = pa.load_login()
        except Exception:
            d = None
        if not d:
            return self.err("Link your YouTube account first (button at the top of this tab).")
        if self.pcur is None or self.pcur >= len(self.pfiles):
            return self.err("Choose a finished video from the list first.")
        path, _ = self.pfiles[self.pcur]
        title = self.title_var.get().strip()
        if not title or len(title) > 100:
            return self.err("Write a title of 1 to 100 characters.")
        body = pa.build_body(title, self.caption.get("1.0", "end"), self.shorts_var.get(), self.priv_var.get(), self.synth_var.get(), self.paid_var.get())
        summary = (f"Account:  {d.get('email') or 'your linked Google account'}\n"
                   f"Video:  {os.path.basename(path)}  ({os.path.getsize(path) / 1e6:.0f} MB)\n"
                   f"Title:  {body['snippet']['title']}\n"
                   f"Visible to:  {self.priv_var.get().upper()}\n"
                   f"AI content declared:  {'yes' if self.synth_var.get() else 'no'}     Paid promotion:  {'yes' if self.paid_var.get() else 'no'}\n\n"
                   f"Caption:\n{body['snippet']['description'] or '(none)'}\n\nPost this now?")
        if messagebox.askyesno("Check before posting", summary):
            self.bar.configure(value=0)
            self.busy(True)
            threading.Thread(target=self.post_worker, args=(path, body), daemon=True).start()

    def post_worker(self, path, body):
        from tkinter import messagebox
        try:
            self.log("Uploading... keep this window open.")
            vid = pa.post_to_youtube(path, body, lambda p: self.q.put(lambda: self.bar.configure(value=p)))
            url = f"https://www.youtube.com/watch?v={vid}"
            self.q.put(lambda: self.bar.configure(value=100))
            self.log("Done! Your video: " + url)
            self.q.put(lambda: webbrowser.open(url) if messagebox.askyesno("Posted", "Posted! Open it in your browser?") else None)
        except Exception as e:
            self.log("ERROR: " + pa.explain_error(e))
        finally:
            self.busy(False)


def main():
    try:  # crisp text on high-resolution Windows screens
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    import tkinter as tk
    from tkinter import messagebox
    root = tk.Tk()
    root.title("Clip Studio")
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    w, h = min(1240, sw - 30), min(860, sh - 80)
    root.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 3)}")
    root.minsize(min(1100, sw - 30), 560)
    if MISSING:
        messagebox.showerror("Clip Studio", "Some files are missing from this folder:\n\n" + MISSING +
                             "\n\nKeep clip_studio.py together with clip_app.py, chat_clipper.py, layout_app.py, "
                             "caption_app.py and post_app.py.")
        return
    old = check_versions()
    if old:
        messagebox.showerror("Clip Studio - update needed",
                             "These files in your folder are older than clip_studio.py:\n\n    " + "\n    ".join(old) +
                             "\n\nReplace them with the latest versions (download them again from the chat), "
                             "overwrite the old ones, and start Clip Studio again.")
        return
    Studio(root)
    root.mainloop()


if __name__ == "__main__":
    main()

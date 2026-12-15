#!/usr/bin/env python3
"""
Caption App - pick one or many videos, get TikTok-style captions burned in.

Big bold words, a few at a time, with the spoken word highlighted yellow.
Click the 9:16 preview to place the captions wherever you want them.
Works on vertical or wide videos. Runs on your PC (speech model: Whisper).

Setup:  pip install faster-whisper
        ffmpeg installed (winget install ffmpeg)
Run:    python caption_app.py
"""
import os
import queue
import shutil
import subprocess
import tempfile
import threading

NOFLASH = getattr(subprocess, "CREATE_NO_WINDOW", 0)
LANGS = {"Auto-detect": None, "English": "en", "Filipino / Tagalog": "tl", "Spanish": "es",
         "Portuguese": "pt", "French": "fr", "German": "de", "Japanese": "ja", "Korean": "ko"}
VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v")
_MODELS = {}


def probe_size(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height", "-of", "csv=p=0", path],
                       capture_output=True, text=True, creationflags=NOFLASH)
    w, h = r.stdout.strip().split(",")[:2]
    return int(w), int(h)


def load_audio(path):
    """Reads the audio with ffmpeg as 16 kHz mono samples.

    faster-whisper normally reads audio with PyAV, but PyAV 19 (September 2026) broke that
    ('open() got an unexpected keyword argument metadata_errors'). Doing it here avoids the problem.
    """
    import numpy as np
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
                       capture_output=True, creationflags=NOFLASH)
    if r.returncode != 0 and not r.stdout:
        err = r.stderr.decode("utf-8", "replace")
        if "does not contain any stream" in err or "matches no streams" in err:
            return np.zeros(0, dtype=np.float32)   # the video has no sound track
        raise RuntimeError("ffmpeg could not read the audio: " + err[-200:])
    return np.frombuffer(r.stdout, dtype=np.float32)


def transcribe(path, model_name, language, log):
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise RuntimeError("Captions need faster-whisper. Run:  pip install faster-whisper")
    if model_name not in _MODELS:
        log(f"Loading the '{model_name}' speech model (first time it downloads, then it is saved)...")
        _MODELS[model_name] = WhisperModel(model_name, device="cpu", compute_type="int8")
    audio = load_audio(path)
    if audio.size == 0:
        log("This video has no sound, so there is nothing to caption.")
        return []
    segments, info = _MODELS[model_name].transcribe(audio, language=language, word_timestamps=True, vad_filter=True)
    words = []
    for seg in segments:
        for w in seg.words or []:
            t = w.word.strip()
            if t:
                words.append((float(w.start), float(w.end), t))
    log(f"Heard {len(words)} words (language: {info.language}).")
    return words


def _ass_time(t):
    t = max(0.0, t)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def build_ass(words, W, H, position="Bottom", per=3, upper=True, y_pct=None):
    """Caption file sized to the video. Spoken word is yellow.

    y_pct: caption centre as a percentage from the top (4-96). When omitted,
    the old bottom placement is used.
    """
    custom_y = y_pct is not None
    if custom_y:
        try:
            pct = max(4.0, min(96.0, float(y_pct)))
        except (TypeError, ValueError):
            pct = 80.0
        fs = int(W * 0.078) if H > W else int(H * 0.06)
        mv = 0
        align = 5
        cap_y = pct / 100.0 * H
    elif H > W:   # vertical: sit above TikTok's bottom buttons
        fs = int(W * 0.078)
        mv = int(H * (0.17 if position == "Bottom" else 0.40))
        align = 2
    else:       # wide
        fs = int(H * 0.06)
        mv = int(H * (0.07 if position == "Bottom" else 0.40))
        align = 2
    ol = max(3, int(fs * 0.07))
    head = ("[Script Info]\nScriptType: v4.00+\nPlayResX: %d\nPlayResY: %d\nWrapStyle: 2\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding\n"
            "Style: Cap,Arial,%d,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,%d,2,%d,%d,%d,%d,1\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            % (W, H, fs, ol, align, int(W * 0.05), int(W * 0.05), mv))
    tag = ("{\\an5\\pos(%.0f,%.0f)}" % (W / 2.0, cap_y)) if custom_y else ""

    def clean(t):
        t = t.replace("{", "").replace("}", "").replace("\\", "")
        return t.upper() if upper else t

    chunks, cur = [], []
    for w in words:
        if cur and (len(cur) >= per or w[0] - cur[-1][1] > 0.7):
            chunks.append(cur)
            cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    lines = []
    for ch in chunks:
        for j, (st, en, _) in enumerate(ch):
            nxt = ch[j + 1][0] if j + 1 < len(ch) else en
            end = max(nxt if nxt - en < 0.4 else en, st + 0.05)
            text = " ".join(("{\\c&H0000FFFF&}" + clean(t) + "{\\c&H00FFFFFF&}") if k == j else clean(t)
                            for k, (_, _, t) in enumerate(ch))
            lines.append(f"Dialogue: 0,{_ass_time(st)},{_ass_time(end)},Cap,,0,0,0,,{tag}{text}")
    return head + "\n".join(lines) + "\n"


def position_picker(parent, tk, var, width=190, bg="#0e1016", accent="#ffd400",
                    text="#ffffff", muted="#7b8298"):
    """A clickable 9:16 preview. Sets var to the caption centre (% from the top)."""
    height = int(round(width * 16 / 9))
    cv = tk.Canvas(parent, width=width, height=height, bg=bg, highlightthickness=0,
                   cursor="hand2")

    def current():
        try:
            return max(4.0, min(96.0, float(var.get())))
        except (TypeError, ValueError):
            return 80.0

    def draw(*_):
        cv.delete("all")
        W, H = width, height
        cv.create_rectangle(0, 0, W, H, fill=bg, outline="")
        top, safe_bottom, ui_top = int(H * 0.08), int(H * 0.82), int(H * 0.86)
        cv.create_rectangle(8, top, W - 8, safe_bottom, outline="#2c3550", width=1)
        cv.create_text(W - 12, top + 10, text="SAFE", anchor="e", fill=muted, font=("Arial", 8, "bold"))
        for cy in (int(H * 0.48), int(H * 0.56), int(H * 0.64)):
            cv.create_oval(W - 35, cy - 9, W - 17, cy + 9, outline=muted, width=1)
        cv.create_rectangle(0, ui_top, W, H, fill="#151a28", outline="")
        cv.create_line(0, ui_top, W, ui_top, fill="#2c3550", dash=(3, 3))
        cv.create_text(W // 2, int(H * 0.93), text="TikTok buttons", fill=muted, font=("Arial", 8))
        pct = current()
        cy = max(22, min(H - 18, int(pct / 100.0 * H)))
        bh = max(26, int(H * 0.075))
        cv.create_rectangle(10, cy - bh // 2, W - 10, cy + bh // 2, fill="#000000",
                            outline=accent, width=2)
        sample = "BIG BOLD CAPTION" if W >= 170 else "CAPTION"
        fs = max(9, int(W * 0.062))
        cv.create_text(W // 2, cy, text=sample, fill=text, font=("Arial", fs, "bold"))
        cv.create_line(0, cy, W, cy, fill=accent, width=1)
        cv.create_text(W // 2, cy - bh // 2 - 10, text=f"{pct:.0f}%", fill=accent,
                       font=("Arial", 8, "bold"))
        cv.create_text(W // 2, H - 11, text="click to place", fill=muted, font=("Arial", 8))

    def click(e):
        pct = max(4.0, min(96.0, e.y * 100.0 / height))
        var.set(round(pct, 1))
        draw()

    cv.bind("<Button-1>", click)
    try:
        var.trace_add("write", lambda *_: draw())
    except AttributeError:
        pass
    draw()
    return cv


def burn_cmd(src, dst, ass_name):
    return ["ffmpeg", "-y", "-nostats", "-i", src, "-vf", "ass=" + ass_name,
            "-c:v", "libx264", "-preset", "fast", "-crf", "20",
            "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", dst]


def run(cmd, log, cwd=None):
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         errors="replace", creationflags=NOFLASH, cwd=cwd)
    err = ""
    for line in p.stdout:
        if "rror" in line or "No such filter" in line:
            err = line.strip()
            log("   " + err[:120])
    p.wait()
    return p.returncode


def caption_video(src, model, language, position, per, upper, log, y_pct=None):
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        raise RuntimeError("ffmpeg not found. Install it with: winget install ffmpeg (then restart this app).")
    log("Listening to the video...")
    words = transcribe(src, model, language, log)
    if not words:
        raise RuntimeError("No speech found in this video, so there is nothing to caption.")
    W, H = probe_size(src)
    tmp = tempfile.mkdtemp()
    try:
        with open(os.path.join(tmp, "cap.ass"), "w", encoding="utf-8") as f:
            f.write(build_ass(words, W, H, position, per, upper, y_pct))
        base, _ = os.path.splitext(src)
        dst = base + "_captioned.mp4"
        log("Adding captions to the video...")
        if run(burn_cmd(src, dst, "cap.ass"), log, cwd=tmp) != 0 or not os.path.exists(dst):
            raise RuntimeError("ffmpeg failed. If the message above says 'No such filter: ass', your ffmpeg has no "
                               "subtitle support. Reinstall it with: winget install ffmpeg")
        return dst
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    root = tk.Tk()
    root.title("Caption App - choose where the captions sit")
    root.geometry("760x960")
    q = queue.Queue()
    state = {"files": []}

    def pump():
        try:
            while True:
                m = q.get_nowait()
                if callable(m):
                    m()
                else:
                    box.configure(state="normal")
                    box.insert("end", m + "\n")
                    box.see("end")
                    box.configure(state="disabled")
        except queue.Empty:
            pass
        root.after(150, pump)

    def refresh_list():
        lb.delete(0, "end")
        for i, p in enumerate(state["files"], 1):
            lb.insert("end", f"{i}. {os.path.basename(p)}")
        count.configure(text=f"{len(state['files'])} video(s)")

    pad = {"padx": 10, "pady": 4}
    f = ttk.Frame(root)
    f.pack(fill="both", expand=True, padx=8, pady=8)

    ttk.Label(f, text="1. Add the video(s)", font=("", 11, "bold")).pack(anchor="w", **pad)
    lf = ttk.Frame(f)
    lf.pack(fill="x", **pad)
    lb = tk.Listbox(lf, height=6, selectmode="extended")
    sb = ttk.Scrollbar(lf, command=lb.yview)
    lb.configure(yscrollcommand=sb.set)
    lb.pack(side="left", fill="x", expand=True)
    sb.pack(side="left", fill="y")

    def add_files():
        ps = filedialog.askopenfilenames(title="Choose video(s)",
                                         filetypes=[("Video", "*.mp4 *.mov *.mkv *.webm *.avi *.m4v"), ("All files", "*.*")])
        have = {os.path.abspath(p) for p in state["files"]}
        for p in ps:
            if os.path.abspath(p) not in have:
                state["files"].append(p)
                have.add(os.path.abspath(p))
        refresh_list()

    def add_folder():
        d = filedialog.askdirectory(title="Choose a folder with videos")
        if not d:
            return
        have = {os.path.abspath(p) for p in state["files"]}
        for name in sorted(os.listdir(d)):
            p = os.path.join(d, name)
            if os.path.isfile(p) and name.lower().endswith(VIDEO_EXTS) and not name.lower().endswith("_captioned.mp4") \
                    and os.path.abspath(p) not in have:
                state["files"].append(p)
                have.add(os.path.abspath(p))
        refresh_list()

    def remove_sel():
        for i in sorted(lb.curselection(), reverse=True):
            del state["files"][i]
        refresh_list()

    def clear_all():
        state["files"].clear()
        refresh_list()

    row = ttk.Frame(f)
    row.pack(fill="x", **pad)
    add_btn = ttk.Button(row, text="Add videos...", command=add_files)
    add_btn.pack(side="left")
    folder_btn = ttk.Button(row, text="Add folder...", command=add_folder)
    folder_btn.pack(side="left", padx=6)
    rm_btn = ttk.Button(row, text="Remove selected", command=remove_sel)
    rm_btn.pack(side="left", padx=6)
    clear_btn = ttk.Button(row, text="Clear", command=clear_all)
    clear_btn.pack(side="left")
    count = ttk.Label(row, text="0 video(s)")
    count.pack(side="right")

    ttk.Label(f, text="2. Options", font=("", 11, "bold")).pack(anchor="w", **pad)
    o = ttk.Frame(f)
    o.pack(fill="x", **pad)
    model_var, lang_var = tk.StringVar(value="base"), tk.StringVar(value="Auto-detect")
    per_var, up_var = tk.StringVar(value="3"), tk.BooleanVar(value=True)
    pos_var = tk.DoubleVar(value=80.0)
    ttk.Label(o, text="Language").grid(row=0, column=0, sticky="w")
    ttk.Combobox(o, textvariable=lang_var, values=list(LANGS), state="readonly", width=18).grid(row=0, column=1, padx=6, pady=3)
    ttk.Label(o, text="Speech model").grid(row=0, column=2, sticky="w")
    ttk.Combobox(o, textvariable=model_var, values=["tiny", "base", "small"], state="readonly", width=8).grid(row=0, column=3, padx=6)
    ttk.Label(o, text="Words at a time").grid(row=1, column=0, sticky="w")
    ttk.Entry(o, textvariable=per_var, width=8).grid(row=1, column=1, padx=6)
    ttk.Checkbutton(o, text="UPPERCASE", variable=up_var).grid(row=1, column=2, sticky="w")

    pick = ttk.Frame(f)
    pick.pack(fill="x", **pad)
    position_picker(pick, tk, pos_var, width=160).pack(side="left")
    side = ttk.Frame(pick)
    side.pack(side="left", fill="x", expand=True, padx=(14, 0), anchor="n")
    ttk.Label(side, text="Where should the captions sit?", font=("", 10, "bold")).pack(anchor="w")
    ttk.Label(side, text="Click the preview. The yellow band becomes the caption centre. "
                         "Keep it above the bottom 15% so TikTok's buttons do not cover it.",
              wraplength=470, justify="left").pack(anchor="w", pady=(4, 0))
    pos_lbl = ttk.Label(side, text="", font=("", 10, "bold"), foreground="#c79b00")
    pos_lbl.pack(anchor="w", pady=(10, 0))

    def show_pos(*_):
        try:
            p = max(4.0, min(96.0, float(pos_var.get())))
        except (TypeError, ValueError):
            p = 80.0
        pos_lbl.configure(text=f"Captions at {p:.0f}% from the top")
    pos_var.trace_add("write", show_pos)
    show_pos()

    ttk.Label(f, text="The spoken word is highlighted yellow.").pack(anchor="w", **pad)

    btn = ttk.Button(f, text="Add captions to all videos")
    btn.pack(anchor="w", **pad)
    box = tk.Text(f, height=12, state="disabled", wrap="word")
    box.pack(fill="both", expand=True, **pad)

    def set_busy(b):
        for w in (add_btn, folder_btn, rm_btn, clear_btn, btn):
            w.configure(state="disabled" if b else "normal")

    def worker(files, model, lang, per, upper, y_pct):
        try:
            done = 0
            for n, src in enumerate(files, 1):
                try:
                    q.put(f"Video {n}/{len(files)}: {os.path.basename(src)}")
                    dst = caption_video(src, model, lang, "Bottom", per, upper, q.put, y_pct=y_pct)
                    q.put("   Saved: " + dst)
                    done += 1
                except Exception as e:
                    q.put("   ERROR: " + str(e))
            q.put(f"Done. {done} video(s) captioned." if done else "Nothing was captioned.")
        finally:
            q.put(lambda: set_busy(False))

    def go():
        if not state["files"]:
            messagebox.showerror("Caption App", "Add a video first.")
            return
        try:
            per = max(1, min(6, int(per_var.get())))
        except ValueError:
            messagebox.showerror("Caption App", "Words at a time must be a number from 1 to 6.")
            return
        try:
            y_pct = max(4.0, min(96.0, float(pos_var.get())))
        except (TypeError, ValueError):
            y_pct = 80.0
        set_busy(True)
        threading.Thread(target=worker, args=(list(state["files"]), model_var.get(), LANGS[lang_var.get()],
                                              per, up_var.get(), y_pct), daemon=True).start()

    btn.configure(command=go)
    q.put("Add videos, then press Add captions to all. Each new video is saved next to the original.")
    pump()
    root.mainloop()


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
Clip App - paste a Twitch or YouTube stream/VOD link, get the best moments.

It never downloads the full stream:
  1. Gets just the chat (small).
  2. Finds chat spikes (uses chat_clipper.py in the same folder).
  3. Audio-checks the strongest moments, skips muted/silent VOD parts, and
     downloads only the 30-60s around the good ones.
     You can also type a time (1:23:45 or 1:23:45-1:24:30) to grab a moment yourself.

Twitch needs TwitchDownloaderCLI.exe in this folder (already included).
YouTube needs yt-dlp and a stream that kept its chat replay.
Kick works too when you supply an exported chat file.

Run:     python clip_app.py

Setup:   pip install yt-dlp
         ffmpeg installed (winget install ffmpeg)
         TwitchDownloaderCLI.exe in this folder (Twitch only)

Next steps: python layout_app.py   (vertical Shorts/TikTok layout)
            python caption_app.py  (burned-in captions)
"""
import argparse
import csv
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
WORK = os.path.join(HERE, "work")
CLIPS = os.path.join(HERE, "clips")
SETTINGS = os.path.join(WORK, "clip_app_settings.json")

try:
    import chat_clipper as cc
except ImportError:
    cc = None

SENSITIVITY = {  # name: (z, min_ratio, min_reactions near the peak)
    "Fewer, stronger clips": (3.5, 2.5, 4),
    "Normal": (2.5, 2.0, 2),
    "More clips": (1.8, 1.5, 1),
}
PLATFORMS = ["Auto-detect", "Twitch", "Kick", "YouTube"]
MIN_GAP = 30          # seconds between two automatically picked moments
NOFLASH = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ---------- links ----------
def parse_link(text, platform="Auto-detect"):
    """Returns (platform, id, url) or None."""
    t = text.strip()
    plat = platform
    if plat == "Auto-detect":
        low = t.lower()
        if "twitch.tv" in low or re.fullmatch(r"\d{6,}", t):
            plat = "Twitch"
        elif "kick.com" in low:
            plat = "Kick"
        elif "youtube.com" in low or "youtu.be" in low:
            plat = "YouTube"
        else:
            return None
    if plat == "Twitch":
        m = re.search(r"twitch\.tv/videos/(\d+)", t) or re.fullmatch(r"(\d{6,})", t)
        if m:
            return plat, m.group(1), f"https://www.twitch.tv/videos/{m.group(1)}"
    elif plat == "YouTube":
        m = re.search(r"(?:v=|youtu\.be/|/live/|/shorts/)([A-Za-z0-9_-]{11})", t)
        if m:
            return plat, m.group(1), f"https://www.youtube.com/watch?v={m.group(1)}"
    elif plat == "Kick":
        m = re.search(r"kick\.com/[^/\s]+/videos/([A-Za-z0-9-]+)", t)
        if m:
            return plat, m.group(1)[:8], t.split("?")[0]
    return None


# ---------- chat files ----------
def _run_text(x):
    if "text" in x:
        return x["text"]
    sc = (x.get("emoji") or {}).get("shortcuts") or [""]
    return sc[0]


def parse_youtube_chat(path):
    """yt-dlp's live_chat JSON (one JSON object per line)."""
    out = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            r = obj.get("replayChatItemAction")
            if not r:
                continue
            try:
                t = int(r.get("videoOffsetTimeMsec") or obj.get("videoOffsetTimeMsec")) / 1000.0
            except (TypeError, ValueError):
                continue
            for act in r.get("actions", []):
                item = (act.get("addChatItemAction") or {}).get("item") or {}
                msg = item.get("liveChatTextMessageRenderer") or item.get("liveChatPaidMessageRenderer")
                if not msg:
                    continue
                runs = (msg.get("message") or {}).get("runs") or []
                body = "".join(_run_text(x) for x in runs)
                user = msg.get("authorExternalChannelId") or (msg.get("authorName") or {}).get("simpleText", "?")
                out.append((t, str(user), body.lower()))
    out.sort(key=lambda x: x[0])
    return out, {}


TIME_S = ["content_offset_seconds", "offset_seconds", "offsetSeconds", "video_offset_seconds",
          "videoOffsetSeconds", "timeInSeconds", "time_in_seconds", "offset", "seconds"]
TIME_MS = ["videoOffsetTimeMsec", "offset_ms", "offsetMs", "timestamp_ms", "time_ms", "timeMs", "video_offset_ms"]
TIME_ANY = ["timestamp", "time", "created_at", "createdAt", "date"]
USER_K = ["username", "user", "author", "sender", "display_name", "name", "nick", "commenter"]
TEXT_K = ["content", "message", "text", "body", "msg"]


def _scalar(v, subkeys):
    if isinstance(v, dict):
        for k in subkeys:
            if k in v and not isinstance(v[k], (dict, list)):
                return v[k]
        return None
    return v


def _to_time(v):
    """Returns (seconds, is_absolute) or None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        v = float(v)
        if v > 1e11:
            return v / 1000.0, True
        if v > 1e8:
            return v, True
        return v, False
    s = str(v).strip()
    try:
        return _to_time(float(s))
    except ValueError:
        pass
    m = re.fullmatch(r"(?:(\d+):)?(\d{1,2}):(\d{2}(?:\.\d+)?)", s)
    if m:
        return int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + float(m.group(3)), False
    try:
        from datetime import datetime
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp(), True
    except ValueError:
        return None


def parse_generic_chat(path):
    """Best-effort reader for chat exports (JSON, JSON lines or CSV) from other tools."""
    with open(path, "r", encoding="utf-8-sig") as f:
        raw = f.read()
    items = None
    if path.lower().endswith(".csv"):
        items = list(csv.DictReader(raw.splitlines()))
    else:
        try:
            data = json.loads(raw)
        except ValueError:
            data = []
            for line in raw.splitlines():
                try:
                    data.append(json.loads(line))
                except ValueError:
                    pass
        if isinstance(data, dict):
            for key in ("comments", "messages", "chat", "data", "items"):
                if isinstance(data.get(key), list):
                    items = data[key]
                    break
            if items is None:
                items = next((v for v in data.values() if isinstance(v, list) and v and isinstance(v[0], dict)), [])
        else:
            items = data
    rows, seen_keys = [], set()
    for d in items:
        if not isinstance(d, dict):
            continue
        seen_keys.update(d.keys())
        t = None
        for k in TIME_S:
            if k in d:
                t = _to_time(d[k])
                break
        if t is None:
            for k in TIME_MS:
                if k in d:
                    tt = _to_time(d[k])
                    t = (tt[0] / 1000.0, False) if tt else None
                    break
        if t is None:
            for k in TIME_ANY:
                if k in d:
                    t = _to_time(d[k])
                    break
        if t is None:
            continue
        user = "?"
        for k in USER_K:
            if k in d:
                u = _scalar(d[k], ["username", "name", "display_name", "slug", "id"])
                if u:
                    user = str(u)
                    break
        body = ""
        for k in TEXT_K:
            if k in d:
                b = _scalar(d[k], ["body", "text", "content"])
                if b is not None:
                    body = str(b)
                    break
        rows.append((t[0], t[1], user, body.lower()))
    if not rows:
        raise RuntimeError("Could not read this chat file. Fields found: "
                           + (", ".join(sorted(seen_keys)) or "none")
                           + ". Send me the first few lines and I will add support for it.")
    note = None
    if any(r[1] for r in rows):
        base = min(r[0] for r in rows if r[1])
        rows = [((r[0] - base) if r[1] else r[0], r[1], r[2], r[3]) for r in rows]
        note = ("This file has clock times, not video times, so clip times are counted from the first chat "
                "message and may be off by the gap between the stream starting and the first message.")
    out = sorted(((r[0], r[2], r[3]) for r in rows), key=lambda x: x[0])
    return out, {"note": note}


def load_chat(path, platform):
    if platform == "Twitch" and cc is not None:
        try:
            return cc.load_comments(path)
        except (KeyError, ValueError, TypeError):
            pass
    if platform == "YouTube" or path.lower().endswith(".live_chat.json"):
        out = parse_youtube_chat(path)
        if out[0]:
            return out
    return parse_generic_chat(path)


# ---------- core logic ----------
def find_cli():
    for name in ("TwitchDownloaderCLI.exe", "TwitchDownloaderCLI"):
        p = os.path.join(HERE, name)
        if os.path.exists(p):
            return p
    return shutil.which("TwitchDownloaderCLI")


def hms(sec):
    sec = max(0, int(sec))
    return f"{sec // 3600:02d}:{(sec % 3600) // 60:02d}:{sec % 60:02d}"


def parse_clock(text):
    """'95', '1:35', '0:01:35' -> seconds. Returns None if it is not a time."""
    t = str(text or "").strip().replace(",", ".")
    if not t:
        return None
    try:
        return float(t)
    except ValueError:
        pass
    m = re.fullmatch(r"(?:(\d+):)?(\d{1,2}):(\d{1,2}(?:\.\d+)?)", t)
    if m:
        return int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    m = re.fullmatch(r"(\d{1,2}):(\d{1,2}(?:\.\d+)?)", t)
    if m:
        return int(m.group(1)) * 60 + float(m.group(2))
    return None


def parse_range(text):
    """'1:23:45' -> (start, None); '1:23:45 - 1:24:30' -> (start, end)."""
    t = str(text or "").strip()
    if not t:
        return None
    for sep in (" - ", " – ", "-", " to ", ".."):
        if sep in t:
            a, b = t.split(sep, 1)
            start, end = parse_clock(a), parse_clock(b)
            if start is None or end is None or end <= start:
                return None
            return start, end
    start = parse_clock(t)
    return (start, None) if start is not None else None


def analyze(chat_path, platform, pre, post, sens, top):
    z, ratio, min_reactions = SENSITIVITY[sens]
    a = argparse.Namespace(
        bucket=10, baseline_buckets=18, z=z, min_score=6, min_ratio=ratio,
        reaction_weight=1.0, min_reactions=min_reactions, merge_gap=30,
        keywords=cc.DEFAULT_KEYWORDS)
    comments, meta = load_chat(chat_path, platform)
    if not comments:
        raise RuntimeError("Chat file has no messages.")
    v = meta.get("video") or {}
    if "start" in v and "end" in v:
        length = float(v["end"]) - float(v["start"])
    else:
        length = comments[-1][0] + 30
    spikes = sorted(cc.find_spikes(comments, a), key=lambda s: s["score"], reverse=True)[:top]
    clips = []
    for s in spikes:
        peak = s["peak_bucket"] * a.bucket
        start = max(0, peak - pre)
        end = min(length, peak + a.bucket + post)
        end = min(end, start + 60)
        clips.append({"start": start, "end": end, "score": s["score"],
                      "chatters": s["unique_chatters"], "t": peak})
    clips.sort(key=lambda c: c["start"])
    return clips, length, meta.get("note")


def clip_name(plat, vid, clip):
    return f"{plat.lower()}_{vid}_{hms(clip['start']).replace(':', '-')}"


def existing_starts(plat, vid, out_dir=CLIPS):
    """Start seconds of clips of this stream that are already downloaded."""
    pats = [re.compile(rf"^(?:{re.escape(plat.lower())}_{re.escape(vid)}|{re.escape(vid)})_(\d\d)-(\d\d)-(\d\d)\.mp4$")]
    out = set()
    if os.path.isdir(out_dir):
        for name in os.listdir(out_dir):
            for pat in pats:
                m = pat.match(name)
                if m:
                    h, mi, s = map(int, m.groups())
                    out.add(h * 3600 + mi * 60 + s)
    return out


def pick_best(clips, n, taken=(), min_gap=MIN_GAP):
    """The strongest n moments, spaced apart and not already downloaded."""
    chosen = []
    for c in sorted(clips, key=lambda c: -c["score"]):
        if any(abs(c["start"] - x["start"]) < min_gap for x in chosen):
            continue
        if any(abs(c["start"] - t) < min_gap for t in taken):
            continue
        chosen.append(c)
        if len(chosen) == n:
            break
    return sorted(chosen, key=lambda c: c["start"])


def load_settings():
    try:
        with open(SETTINGS, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(d):
    try:
        os.makedirs(WORK, exist_ok=True)
        with open(SETTINGS, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)
    except OSError:
        pass


def ask_close_action(parent, title="Close"):
    """Ask what to do with the pasted link when the window is closed.

    Returns "remove", "keep", or None (cancel the exit). Closing the dialog
    with its X (or Escape) also cancels, so a misclicked close cannot trap you.
    """
    import tkinter as tk
    from tkinter import ttk

    dlg = tk.Toplevel(parent)
    dlg.title(title)
    dlg.resizable(False, False)
    dlg.transient(parent)
    result = {"value": None}
    done = {"closed": False}

    def finish(value):
        if done["closed"]:
            return
        done["closed"] = True
        result["value"] = value
        try:
            dlg.grab_release()
        except tk.TclError:
            pass
        dlg.destroy()

    dlg.protocol("WM_DELETE_WINDOW", lambda: finish(None))
    body = ttk.Frame(dlg, padding=16)
    body.pack(fill="both", expand=True)
    ttk.Label(body, text="Remove the link before closing?",
              font=("", 11, "bold")).pack(anchor="w")
    ttk.Label(body, text="Click Cancel or close this window to keep working.").pack(
        anchor="w", pady=(6, 0))
    row = ttk.Frame(body)
    row.pack(fill="x", pady=(14, 0))
    ttk.Button(row, text="Remove link & close",
               command=lambda: finish("remove")).pack(side="left")
    ttk.Button(row, text="Keep link & close",
               command=lambda: finish("keep")).pack(side="left", padx=6)
    ttk.Button(row, text="Cancel", command=lambda: finish(None)).pack(side="right")
    dlg.bind("<Escape>", lambda e: finish(None))
    dlg.update_idletasks()
    try:
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        w, h = dlg.winfo_reqwidth(), dlg.winfo_reqheight()
        dlg.geometry(f"+{max(0, px + (pw - w) // 2)}+{max(0, py + (ph - h) // 2)}")
    except tk.TclError:
        pass
    dlg.grab_set()
    dlg.focus_force()
    dlg.wait_window()
    return result["value"]


def ytdlp_cmd(url, clip, out_stem, quality):
    return [sys.executable, "-m", "yt_dlp", url,
            "--download-sections", f"*{hms(clip['start'])}-{hms(clip['end'])}",
            "--force-keyframes-at-cuts",
            "-f", f"bv*[height<={quality}]+ba/b[height<={quality}]/b",
            "--merge-output-format", "mp4", "--no-playlist",
            "-o", out_stem + ".%(ext)s"]


def run(cmd, log, cwd=None):
    log("> " + " ".join(cmd[:4]) + " ...")
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, errors="replace", creationflags=NOFLASH, cwd=cwd)
    for line in p.stdout:
        line = line.strip()
        if line and ("rror" in line or line.startswith("[download]") or "frame=" in line):
            log("   " + line[:110])
    p.wait()
    return p.returncode


# ---------- audio check (skip muted VOD moments, centre the clip) ----------
def _probe_audio(url, clip, out_stem, log):
    """Download just the audio around one candidate. Returns (rc, path or None)."""
    cmd = [sys.executable, "-m", "yt_dlp", url,
           "--download-sections", f"*{hms(clip['start'])}-{hms(clip['end'])}",
           "-f", "ba/b", "--no-playlist", "--no-part", "--no-warnings",
           "-o", out_stem + ".%(ext)s"]
    rc = run(cmd, log)
    folder, base = os.path.split(out_stem)
    try:
        names = os.listdir(folder)
    except OSError:
        return rc, None
    for name in names:
        if name.startswith(base + ".") and not name.endswith(".part"):
            return rc, os.path.join(folder, name)
    return rc, None


def _audio_stats(path, pre):
    """Peak/median loudness of a short audio file, plus where the reaction is."""
    try:
        import numpy as np
    except ImportError:
        raise RuntimeError("numpy is missing. Install it with: pip install numpy")
    p = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-map", "0:a:0", "-ac", "1",
         "-ar", "8000", "-f", "f32le", "pipe:1"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=NOFLASH)
    if p.returncode != 0 or not p.stdout:
        return None
    data = np.frombuffer(p.stdout, dtype=np.float32)
    step = 4000  # 0.5 s at 8 kHz
    if data.size < step * 3:
        return None
    frames = data.size // step
    rms = np.sqrt(np.mean(data[:frames * step].reshape(frames, step).astype(np.float64) ** 2, axis=1))
    # Ignore the first/last bit: yt-dlp cuts often add a click at the section start.
    first, last = 2, max(2, frames - 1)
    core = rms[first:last]
    if core.size == 0:
        return None
    peak = float(np.max(core))
    median = float(np.median(core))
    peak_i = int(np.argmax(core)) + first
    # The chat spike should be around "pre" seconds into the clip. Check that window.
    w0 = min(max(first, int((pre - 3) / 0.5)), last - 1)
    w1 = min(last, max(w0 + 1, int((pre + 13) / 0.5)))
    win = rms[w0:w1]
    quiet = 10.0 ** (-42.0 / 20.0)
    strong = int(np.count_nonzero(win > quiet)) if win.size else 0
    # A single click at the edge is not a reaction: look for ~2 s of real sound.
    k = min(4, win.size) if win.size else 1
    smooth = np.convolve(win, np.ones(k) / k, mode="valid") if win.size >= k else win
    focus_i = int(np.argmax(smooth)) + w0 + k // 2 if smooth.size else peak_i
    focus = float(np.max(smooth)) if smooth.size else peak
    if peak <= 1e-7:
        return {"peak_db": -180.0, "focus_db": -180.0, "ratio": 1.0,
                "focus_sec": 0.0, "focus_strong": 0}
    return {
        "peak_db": 20.0 * float(np.log10(peak)),
        "focus_db": 20.0 * float(np.log10(max(focus, 1e-7))),
        "ratio": peak / max(median, 1e-7),
        "focus_sec": focus_i * 0.5,
        "focus_strong": strong,
    }


def verify_clips(info, clips, pre, video_len, log, progress=None):
    """Keep moments that actually have sound, and move each start to its loudest reaction."""
    plat, vid, url = info
    tmp = tempfile.mkdtemp(prefix="clipcheck_")
    live = []
    dead = 0
    try:
        for n, c in enumerate(clips, 1):
            if progress:
                progress(n, len(clips))
            log(f"Checking the audio at {hms(c['start'])} ({n}/{len(clips)})...")
            try:
                rc, path = _probe_audio(url, c, os.path.join(tmp, f"p{n}"), log)
                stats = _audio_stats(path, pre) if path else None
            except Exception as e:
                log(f"   could not check the audio ({e}); keeping the moment as it is.")
                live.append(dict(c))
                continue
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass
            if stats is None:
                log("   could not check the audio here; keeping the moment as it is.")
                live.append(dict(c))
                continue
            if stats["peak_db"] < -42.0 or stats["focus_db"] < -42.0 or stats["focus_strong"] < 3:
                log("   silent or muted on the VOD - skipped.")
                dead += 1
                continue
            dur = c["end"] - c["start"]
            loudest = c["start"] + stats["focus_sec"]
            start = max(0.0, loudest - pre)
            if video_len:
                start = min(start, max(0.0, video_len - dur))
            nc = dict(c)
            nc["start"] = int(round(start))
            nc["end"] = int(round(start + dur))
            nc["audio_ratio"] = round(stats["ratio"], 2)
            nc["audio_db"] = round(stats["focus_db"], 1)
            boost = 1.0 + 0.25 * min(2.0, max(0.0, stats["ratio"] - 1.0))
            nc["score"] = c["score"] * boost
            live.append(nc)
        if dead:
            log(f"Audio check found {dead} muted/flat moment(s) and skipped them.")
        return live
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------- GUI ----------
def main():
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog

    root = tk.Tk()
    root.title("Clip App - automatic clipper")
    root.geometry("860x900")
    q = queue.Queue()
    state = {"clips": [], "info": None, "saved": set(), "length": 0}
    saved_settings = load_settings()

    def log(msg):
        q.put(msg)

    def pump():
        try:
            while True:
                msg = q.get_nowait()
                if callable(msg):
                    msg()
                else:
                    logbox.configure(state="normal")
                    logbox.insert("end", msg + "\n")
                    logbox.see("end")
                    logbox.configure(state="disabled")
        except queue.Empty:
            pass
        root.after(150, pump)

    pad = {"padx": 10, "pady": 3}
    f = ttk.Frame(root)
    f.pack(fill="both", expand=True, padx=8, pady=6)

    ttk.Label(f, text="Step 1: Paste the Twitch or YouTube link", font=("", 11, "bold")).pack(anchor="w", **pad)
    url_var = tk.StringVar()
    ttk.Entry(f, textvariable=url_var).pack(fill="x", **pad)

    plat_row = ttk.Frame(f)
    plat_row.pack(fill="x", **pad)
    plat_var, chat_var = tk.StringVar(value="Auto-detect"), tk.StringVar()
    ttk.Label(plat_row, text="Platform").pack(side="left")
    ttk.Combobox(plat_row, textvariable=plat_var, values=PLATFORMS, state="readonly", width=12).pack(side="left", padx=6)
    chat_lbl = ttk.Label(plat_row, text="Chat file (needed for Kick): none")
    chat_lbl.pack(side="right")

    def pick_chat():
        p = filedialog.askopenfilename(title="Choose an exported chat file",
                                       filetypes=[("Chat files", "*.json *.csv *.txt"), ("All files", "*.*")])
        if p:
            chat_var.set(p)
            chat_lbl.configure(text="Chat file: " + os.path.basename(p))
    ttk.Button(plat_row, text="Choose chat file", command=pick_chat).pack(side="right", padx=6)

    opts = ttk.Frame(f)
    opts.pack(fill="x", **pad)
    pre_var = tk.StringVar(value=str(saved_settings.get("pre", 20)))
    post_var = tk.StringVar(value=str(saved_settings.get("post", 8)))
    top_var = tk.StringVar(value=str(saved_settings.get("top", 15)))
    best_var = tk.StringVar(value=str(saved_settings.get("best", 5)))
    sens_var = tk.StringVar(value=saved_settings.get("sens", "Normal"))
    q_var = tk.StringVar(value=str(saved_settings.get("quality", "1080")))
    ttk.Label(opts, text="Start before spike (s)").grid(row=0, column=0, sticky="w")
    ttk.Entry(opts, textvariable=pre_var, width=6).grid(row=0, column=1, padx=6)
    ttk.Label(opts, text="End after (s)").grid(row=0, column=2, sticky="w")
    ttk.Entry(opts, textvariable=post_var, width=6).grid(row=0, column=3, padx=6)
    ttk.Label(opts, text="Max moments").grid(row=0, column=4, sticky="w")
    ttk.Entry(opts, textvariable=top_var, width=6).grid(row=0, column=5, padx=6)
    ttk.Label(opts, text="Clips to download").grid(row=1, column=0, sticky="w", pady=4)
    ttk.Entry(opts, textvariable=best_var, width=6).grid(row=1, column=1, padx=6)
    ttk.Label(opts, text="Sensitivity").grid(row=1, column=2, sticky="w")
    ttk.Combobox(opts, textvariable=sens_var, values=list(SENSITIVITY), state="readonly", width=20).grid(
        row=1, column=3, padx=6, sticky="w")
    ttk.Label(opts, text="Quality").grid(row=1, column=4, sticky="w")
    ttk.Combobox(opts, textvariable=q_var, values=["480", "720", "1080"], state="readonly", width=6).grid(
        row=1, column=5, padx=6)

    find_btn = ttk.Button(f, text="Find moments (gets the chat only, no video)")
    find_btn.pack(anchor="w", **pad)
    auto_btn = ttk.Button(f, text="Download the best clips automatically", state="disabled")
    auto_btn.pack(anchor="w", **pad)

    manual_row = ttk.Frame(f)
    manual_row.pack(fill="x", **pad)
    ttk.Label(manual_row, text="Or download a moment by time").pack(side="left")
    manual_var = tk.StringVar()
    ttk.Entry(manual_row, textvariable=manual_var, width=20).pack(side="left", padx=6)
    ttk.Label(manual_row, text="Length (s)").pack(side="left")
    manual_len_var = tk.StringVar(value=str(saved_settings.get("manual_len", 40)))
    ttk.Entry(manual_row, textvariable=manual_len_var, width=5).pack(side="left", padx=4)
    manual_btn = ttk.Button(manual_row, text="Download this moment")
    manual_btn.pack(side="left", padx=6)

    ttk.Label(f, text="Step 2: All found moments (already downloaded ones are marked)",
              font=("", 11, "bold")).pack(anchor="w", **pad)
    cols = ("n", "start", "end", "len", "chatters", "score", "saved")
    tree = ttk.Treeview(f, columns=cols, show="headings", height=8, selectmode="extended")
    for c, w, t in (("n", 40, "#"), ("start", 95, "Start"), ("end", 95, "End"), ("len", 70, "Length"),
                    ("chatters", 80, "Chatters"), ("score", 80, "Strength"), ("saved", 60, "Saved?")):
        tree.heading(c, text=t)
        tree.column(c, width=w, anchor="center")
    tree.pack(fill="x", **pad)
    btn_row = ttk.Frame(f)
    btn_row.pack(anchor="w", **pad)
    dl_btn = ttk.Button(btn_row, text="Download selected", state="disabled")
    dl_btn.pack(side="left")
    open_btn = ttk.Button(btn_row, text="Open the clips folder")
    open_btn.pack(side="left", padx=8)

    logbox = tk.Text(f, height=10, state="disabled", wrap="word")
    logbox.pack(fill="both", expand=True, **pad)

    def set_busy(b):
        def _():
            find_btn.configure(state="disabled" if b else "normal")
            auto_btn.configure(state="disabled" if b or not state["clips"] else "normal")
            dl_btn.configure(state="disabled" if b or not state["clips"] else "normal")
            manual_btn.configure(state="disabled" if b else "normal")
            open_btn.configure(state="disabled" if b else "normal")
        q.put(_)

    def settings_now():
        try:
            s = {
                "pre": max(1, min(120, int(pre_var.get()))),
                "post": max(1, min(120, int(post_var.get()))),
                "top": max(1, min(100, int(top_var.get()))),
                "best": max(1, min(50, int(best_var.get()))),
                "sens": sens_var.get(),
                "quality": q_var.get(),
                "manual_len": max(5, min(180, int(manual_len_var.get()))),
            }
            save_settings(s)
            return s
        except ValueError:
            messagebox.showerror("Clip App", "Please use whole numbers for the seconds, moments, clip counts and length.")
            return None

    def fill_table():
        tree.delete(*tree.get_children())
        for i, c in enumerate(state["clips"]):
            saved = "yes" if any(abs(c["start"] - t) < 2 for t in state["saved"]) else ""
            tree.insert("", "end", iid=str(i),
                        values=(i + 1, hms(c["start"]), hms(c["end"]), hms(c["end"] - c["start"]),
                                c["chatters"], f"{c['score']:.0f}", saved))
        fresh = [str(i) for i, c in enumerate(state["clips"])
                 if not any(abs(c["start"] - t) < 2 for t in state["saved"])]
        tree.selection_set(fresh[:5])

    def find_worker(info, s, chat_file):
        plat, vid, url = info
        try:
            os.makedirs(WORK, exist_ok=True)
            if plat == "Twitch":
                chat = os.path.join(WORK, f"{vid}_chat.json")
                if not os.path.exists(chat):
                    cli = find_cli()
                    if not cli:
                        raise RuntimeError("TwitchDownloaderCLI not found. Put TwitchDownloaderCLI.exe in this folder.")
                    log("Downloading the chat only (no video)... this can take a few minutes for long streams.")
                    if run([cli, "chatdownload", "-u", vid, "-o", chat], log) != 0 or not os.path.exists(chat):
                        raise RuntimeError("Chat download failed. Check the link, or that the VOD still exists.")
                else:
                    log("Using the chat saved from last time.")
            elif plat == "YouTube":
                chat = os.path.join(WORK, f"yt_{vid}.live_chat.json")
                if not os.path.exists(chat):
                    log("Downloading the chat replay only (no video)...")
                    run([sys.executable, "-m", "yt_dlp", "--skip-download", "--write-subs", "--sub-langs", "live_chat",
                         "-o", os.path.join(WORK, f"yt_{vid}.%(ext)s"), url], log)
                    if not os.path.exists(chat):
                        raise RuntimeError("No chat replay found. This only works on YouTube live streams that kept their chat replay.")
                else:
                    log("Using the chat saved from last time.")
            else:  # Kick
                chat = chat_file
                if not chat or not os.path.exists(chat):
                    raise RuntimeError("For Kick, export the chat first (for example with the Streams Charts chat "
                                       "downloader), then press 'Choose chat file' and try again.")
            log("Looking for chat spikes...")
            clips, length, note = analyze(chat, plat, s["pre"], s["post"], s["sens"], s["top"])
            state["clips"] = clips
            state["length"] = length
            state["saved"] = existing_starts(plat, vid)
            if note:
                log("NOTE: " + note)
            q.put(fill_table)
            if clips:
                done = sum(1 for c in clips if any(abs(c["start"] - t) < 2 for t in state["saved"]))
                extra = f" {done} already downloaded." if done else ""
                log(f"Found {len(clips)} moments in ~{hms(length)} of stream.{extra} "
                    f"Press the big button to get the best {s['best']}.")
            else:
                log("No clear spikes found. Try Sensitivity: More clips.")
        except Exception as e:
            log("ERROR: " + str(e))
        finally:
            set_busy(False)

    def download_clips(info, clips, quality):
        plat, vid, url = info
        os.makedirs(CLIPS, exist_ok=True)
        made = 0
        for n, c in enumerate(clips, 1):
            name = clip_name(plat, vid, c)
            dst = os.path.join(CLIPS, name + ".mp4")
            log(f"Clip {n}/{len(clips)}: {hms(c['start'])} - {hms(c['end'])}")
            if os.path.exists(dst) and os.path.getsize(dst) > 5000:
                log("   already downloaded, skipping.")
                state["saved"].add(int(c["start"]))
                continue
            ok = False
            for attempt in (1, 2):
                rc = run(ytdlp_cmd(url, c, os.path.join(CLIPS, name), quality), log)
                if rc == 0 and os.path.exists(dst) and os.path.getsize(dst) > 5000:
                    ok = True
                    break
                if attempt == 1:
                    log("   download failed, retrying once...")
            if not ok:
                log("   could not download this moment, skipping.")
                continue
            state["saved"].add(int(c["start"]))
            made += 1
        return made

    def finish_downloads(made):
        q.put(fill_table)
        if made:
            log(f"Done. {made} clip(s) are in: {CLIPS}")
            log("Next step:  python layout_app.py   (auto facecam + 1080x1920 layout)")
        else:
            log("Nothing new was downloaded.")

    def auto_worker(info, s):
        plat, vid, _url = info
        try:
            if not shutil.which("ffmpeg"):
                raise RuntimeError("ffmpeg not found. Install it with: winget install ffmpeg (then restart this app).")
            taken = existing_starts(plat, vid)
            state["saved"] = taken
            pool = pick_best(state["clips"], min(len(state["clips"]), s["best"] + 4), taken)
            if not pool:
                log("Every strong moment is already downloaded.")
                return
            log(f"Checking the audio of {len(pool)} candidate moment(s) before downloading...")
            live = verify_clips(info, pool, s["pre"], state["length"], log)
            best = pick_best(live, s["best"], taken)
            if not best:
                log("The strongest moments had no usable audio (muted or silent on the VOD). "
                    "Try Sensitivity: More clips.")
                return
            finish_downloads(download_clips(info, best, s["quality"]))
        except Exception as e:
            log("ERROR: " + str(e))
        finally:
            set_busy(False)

    def sel_worker(info, picks, s):
        try:
            if not shutil.which("ffmpeg"):
                raise RuntimeError("ffmpeg not found. Install it with: winget install ffmpeg (then restart this app).")
            clips = [state["clips"][i] for i in picks]
            live = verify_clips(info, clips, s["pre"], state["length"], log)
            if not live:
                log("Every selected moment is silent or muted on the VOD. Nothing was downloaded.")
                return
            finish_downloads(download_clips(info, live, s["quality"]))
        except Exception as e:
            log("ERROR: " + str(e))
        finally:
            set_busy(False)

    def manual_worker(info, c, quality):
        plat, vid, url = info
        try:
            if not shutil.which("ffmpeg"):
                raise RuntimeError("ffmpeg not found. Install it with: winget install ffmpeg (then restart this app).")
            os.makedirs(CLIPS, exist_ok=True)
            name = clip_name(plat, vid, c)
            dst = os.path.join(CLIPS, name + ".mp4")
            log(f"Downloading {hms(c['start'])} - {hms(c['end'])}...")
            if os.path.exists(dst) and os.path.getsize(dst) > 5000:
                log("   already downloaded, skipping.")
            else:
                ok = False
                for attempt in (1, 2):
                    rc = run(ytdlp_cmd(url, c, os.path.join(CLIPS, name), quality), log)
                    if rc == 0 and os.path.exists(dst) and os.path.getsize(dst) > 5000:
                        ok = True
                        break
                    if attempt == 1:
                        log("   download failed, retrying once...")
                if not ok:
                    log("   could not download this moment.")
                    return
            state["saved"].add(int(c["start"]))
            q.put(fill_table)
            log("Done. The clip is in the clips folder.")
        except Exception as e:
            log("ERROR: " + str(e))
        finally:
            set_busy(False)

    def on_find():
        info = parse_link(url_var.get(), plat_var.get())
        if not info:
            messagebox.showerror("Clip App", "That link was not recognised. Paste a Twitch VOD, Kick VOD or YouTube link "
                                 "(or choose the platform).")
            return
        if cc is None:
            messagebox.showerror("Clip App", "chat_clipper.py must be in the same folder as clip_app.py")
            return
        s = settings_now()
        if s is None:
            return
        state.update(info=info, clips=[], saved=set())
        set_busy(True)
        threading.Thread(target=find_worker, args=(info, s, chat_var.get()), daemon=True).start()

    def on_auto():
        if not state["clips"]:
            messagebox.showinfo("Clip App", "Press Find moments first.")
            return
        s = settings_now()
        if s is None:
            return
        set_busy(True)
        threading.Thread(target=auto_worker, args=(state["info"], s), daemon=True).start()

    def on_dl():
        picks = sorted(int(i) for i in tree.selection())
        if not picks:
            messagebox.showinfo("Clip App", "Select at least one moment first.")
            return
        s = settings_now()
        if s is None:
            return
        set_busy(True)
        threading.Thread(target=sel_worker, args=(state["info"], picks, s), daemon=True).start()

    def on_manual():
        info = parse_link(url_var.get(), plat_var.get())
        if not info:
            messagebox.showerror("Clip App", "That link was not recognised. Paste a Twitch VOD, Kick VOD or YouTube link "
                                 "(or choose the platform).")
            return
        rng = parse_range(manual_var.get())
        if rng is None:
            messagebox.showerror("Clip App", "Type a time like 1:23:45, or a range like 1:23:45-1:24:30.")
            return
        start, end = rng
        if end is None:
            try:
                length = max(5, min(180, int(manual_len_var.get())))
            except ValueError:
                messagebox.showerror("Clip App", "The length must be a whole number of seconds.")
                return
            s = load_settings()
            s["manual_len"] = length
            save_settings(s)
            start = max(0.0, start - length / 2.0)
            end = start + length
        start, end = int(start), int(end)
        if end <= start:
            messagebox.showerror("Clip App", "That time is not valid.")
            return
        quality = q_var.get()
        if quality not in ("480", "720", "1080"):
            quality = "1080"
        state["info"] = info
        clip = {"start": start, "end": end, "score": 0, "chatters": 0}
        set_busy(True)
        threading.Thread(target=manual_worker, args=(info, clip, quality), daemon=True).start()

    def on_open():
        os.makedirs(CLIPS, exist_ok=True)
        if os.name == "nt":
            os.startfile(CLIPS)
        else:
            subprocess.Popen(["xdg-open", CLIPS])

    close_dialog = {"open": False}

    def on_close():
        if close_dialog["open"]:
            return
        if url_var.get().strip():
            close_dialog["open"] = True
            try:
                action = ask_close_action(root, "Clip App")
            finally:
                close_dialog["open"] = False
            if action is None:
                return
            if action == "remove":
                url_var.set("")
        root.destroy()

    find_btn.configure(command=on_find)
    auto_btn.configure(command=on_auto)
    dl_btn.configure(command=on_dl)
    manual_btn.configure(command=on_manual)
    open_btn.configure(command=on_open)
    root.protocol("WM_DELETE_WINDOW", on_close)
    log("Paste a link and press Find moments. Only the chat is downloaded at first.")
    log("Then press the automatic button and only the best moments are downloaded.")
    pump()
    root.mainloop()


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
Clip Studio Pro - the whole clipping workflow in one window.

  1. Get clips  - paste a Twitch, Kick or YouTube link. Only the chat is read,
                  then just the strongest short moments are downloaded.
  2. Vertical   - auto-finds the facecam and makes a 1080x1920 Short / TikTok,
                  with a preview of the result before you commit.
  3. Captions   - big captions burned in where you click on the 9:16 preview
                  (made vertical first if needed).
  4. Auto hook  - zoom into the reaction, add a bouncy arrow, a green ding and
                   a shutter-white cut into the full clip. Saved as <name>_hook.mp4.
  5. Effects    - at timestamps you type, add a ding with a green flash or a
                   camera shutter with a white flash, then render <name>_fx.mp4.
  6. Post       - link a YouTube account once and upload the finished video.

The project list is kept in work/clip_studio_pro.json, so you can close the app
and continue later. Raw clips live in clips/; finished videos sit next to them
as _vertical.mp4, _vertical_captioned.mp4, _hook.mp4 and _fx.mp4. The effect
sounds and settings are shared with effects_app.py (voices/SFX/ and
work/effects_settings.json).

Run:    python clip_studio_pro.py

Setup:  pip install yt-dlp "opencv-python-headless<5" faster-whisper
        ffmpeg installed (winget install ffmpeg)
        TwitchDownloaderCLI.exe in this folder (Twitch only)
        for posting: pip install google-api-python-client google-auth-oauthlib keyring
"""
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

MISSING = None
try:
    import caption_app as cap
    import clip_app as ca
    import effects_engine as fx
    import hook_engine as he
    import layout_app as la
    import post_app as pa
except ImportError as _e:
    MISSING = str(_e)

WORK = os.path.join(HERE, "work")
CLIPS = os.path.join(HERE, "clips")
PROJECT = os.path.join(WORK, "clip_studio_pro.json")


class PreviewCancelled(Exception):
    pass


def _stop_proc(proc):
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            proc.terminate()
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=3)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


# ---------- project list + pipeline (no window) ----------
def vertical_of(raw):
    return os.path.splitext(raw)[0] + "_vertical.mp4"


def captioned_of(raw):
    return os.path.splitext(vertical_of(raw))[0] + "_captioned.mp4"


def hook_of(raw):
    return os.path.splitext(raw)[0] + "_hook.mp4" if raw else ""


def peak_value(value):
    try:
        p = float(value)
    except (TypeError, ValueError):
        return None
    if p != p or p < 0:
        return None
    return round(p, 3)


def item_peak(it):
    p = peak_value(it.get("peak"))
    if p is None:
        p = peak_value(it.get("hook_peak"))
    return p


def clip_peak(c):
    """Seconds into the downloaded clip where the chat spike peaked."""
    try:
        if "t" not in c:
            return None
        return max(0.0, float(c["t"]) - float(c["start"]))
    except (KeyError, TypeError, ValueError):
        return None


def new_item(name, raw, group=None, peak=None):
    return {"name": name, "raw": raw, "group": group or raw,
            "added": time.strftime("%Y-%m-%d %H:%M"),
            "peak": peak_value(peak), "hook": "", "fx": "", "fx_events": []}


def load_project():
    try:
        with open(PROJECT, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    rows = data.get("items") if isinstance(data, dict) else data
    out = []
    for d in rows or []:
        if isinstance(d, dict) and d.get("raw"):
            evs = d.get("fx_events")
            out.append({"name": str(d.get("name") or os.path.basename(d["raw"])),
                        "raw": str(d["raw"]),
                        "group": str(d.get("group") or d["raw"]),
                        "added": str(d.get("added") or ""),
                        "peak": peak_value(d.get("peak", d.get("hook_peak"))),
                        "hook": str(d.get("hook") or ""),
                        "fx": str(d.get("fx") or ""),
                        "fx_events": fx.clean_events(evs if isinstance(evs, list) else [])})
    return out


def save_project(items):
    try:
        os.makedirs(WORK, exist_ok=True)
        with open(PROJECT, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f, indent=2)
    except OSError:
        pass


def fx_output_of(it):
    """The effects file recorded on the item, or the default <raw>_fx.mp4."""
    p = str(it.get("fx") or "").strip()
    if p:
        return p
    raw = it.get("raw") or ""
    return fx.default_dst(raw) if raw else ""


def hook_source_of(it):
    """The finished vertical input for a hook: captioned > vertical > raw."""
    raw = it.get("raw") or ""
    for p in (captioned_of(raw), vertical_of(raw), raw):
        if p and os.path.exists(p):
            return p
    return raw if raw else ""


def fx_source_of(it):
    """The clean input used when rendering effects: hook > captioned > vertical > raw."""
    raw = it.get("raw") or ""
    hook = hook_of(raw)
    for p in (hook, captioned_of(raw), vertical_of(raw), raw):
        if p and os.path.exists(p):
            return p
    return raw if raw else ""


def stage_of(it):
    raw = it.get("raw") or ""
    fxp = fx_output_of(it)
    if fxp and os.path.exists(fxp):
        return "Effects"
    if raw and os.path.exists(hook_of(raw)):
        return "Hook"
    if raw and os.path.exists(captioned_of(raw)):
        return "Captioned"
    if raw and os.path.exists(vertical_of(raw)):
        return "Vertical"
    if raw and os.path.exists(raw):
        return "Downloaded"
    return "Missing"


def best_of(it):
    raw = it.get("raw") or ""
    for p in (fx_output_of(it), hook_of(raw), captioned_of(raw), vertical_of(raw), raw):
        if p and os.path.exists(p):
            return p
    return None


def get_chat(plat, vid, url, chat_file, log):
    """Reads only the chat (never the video). Returns the path of a chat file."""
    os.makedirs(WORK, exist_ok=True)
    if plat == "Twitch":
        chat = os.path.join(WORK, f"{vid}_chat.json")
        if os.path.exists(chat):
            log("Using the chat saved from last time.")
            return chat
        cli = ca.find_cli()
        if not cli:
            raise RuntimeError("TwitchDownloaderCLI not found. Put TwitchDownloaderCLI.exe in this folder.")
        log("Downloading the chat only (no video)... this can take a few minutes for long streams.")
        if ca.run([cli, "chatdownload", "-u", vid, "-o", chat], log) != 0 or not os.path.exists(chat):
            raise RuntimeError("Chat download failed. Check the link, or that the VOD still exists.")
        return chat
    if plat == "YouTube":
        chat = os.path.join(WORK, f"yt_{vid}.live_chat.json")
        if os.path.exists(chat):
            log("Using the chat saved from last time.")
            return chat
        log("Downloading the chat replay only (no video)...")
        ca.run([sys.executable, "-m", "yt_dlp", "--skip-download", "--write-subs", "--sub-langs", "live_chat",
                "-o", os.path.join(WORK, f"yt_{vid}.%(ext)s"), url], log)
        if not os.path.exists(chat):
            raise RuntimeError("No chat replay found. This only works on videos that were live streams with chat replay.")
        return chat
    if not chat_file or not os.path.exists(chat_file):
        raise RuntimeError("For Kick, export the chat first, choose the chat file, then try again.")
    return chat_file


def download_one(info, clip, quality, log):
    """Downloads one short moment into clips/. Returns (name, path)."""
    plat, vid, url = info
    os.makedirs(CLIPS, exist_ok=True)
    name = ca.clip_name(plat, vid, clip)
    dst = os.path.join(CLIPS, name + ".mp4")
    if os.path.exists(dst) and os.path.getsize(dst) > 5000:
        log("   already downloaded: " + name + ".mp4")
        return name, dst
    for attempt in (1, 2):
        rc = ca.run(ca.ytdlp_cmd(url, clip, os.path.join(CLIPS, name), quality), log)
        if rc == 0 and os.path.exists(dst) and os.path.getsize(dst) > 5000:
            return name, dst
        if attempt == 1:
            log("   download failed, retrying once...")
    raise RuntimeError("could not download " + name)


def _find_file(stem):
    folder, base = os.path.split(stem)
    try:
        names = os.listdir(folder)
    except OSError:
        return None
    for name in names:
        if name.startswith(base + ".") and not name.endswith(".part"):
            path = os.path.join(folder, name)
            try:
                if os.path.getsize(path) > 5000:
                    return path
            except OSError:
                pass
    return None


def _cleanup_stem(stem):
    folder, base = os.path.split(stem)
    try:
        names = os.listdir(folder)
    except OSError:
        return
    for name in names:
        if name.startswith(base + "."):
            try:
                os.remove(os.path.join(folder, name))
            except OSError:
                pass


def _run_cancellable(cmd, log, cancel_event=None):
    if cancel_event is not None and cancel_event.is_set():
        raise PreviewCancelled()
    log("> " + " ".join(cmd[:4]) + " ...")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, errors="replace", creationflags=flags)
    try:
        for line in p.stdout:
            line = line.strip()
            if line and ("rror" in line or line.startswith("[download]") or "frame=" in line):
                log("   " + line[:110])
            if cancel_event is not None and cancel_event.is_set():
                _stop_proc(p)
                raise PreviewCancelled()
        p.wait()
        if cancel_event is not None and cancel_event.is_set():
            raise PreviewCancelled()
        return p.returncode
    finally:
        try:
            p.stdout.close()
        except Exception:
            pass
        if p.poll() is None:
            _stop_proc(p)


def _clip_start_from_name(name, prefix):
    if not name.lower().startswith(prefix.lower()):
        return None
    rest = name[len(prefix):]
    m = re.match(r"^(\d{2})-(\d{2})-(\d{2})", rest)
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))


def local_clip_source(info, clip, tolerance=10.0):
    plat, vid, _url = info
    prefix = f"{plat.lower()}_{vid}_"
    try:
        target = float(clip["start"])
    except (KeyError, TypeError, ValueError):
        return None, None
    try:
        names = os.listdir(CLIPS)
    except OSError:
        return None, None
    best = None
    for fname in names:
        if not fname.lower().endswith(".mp4") or fname.endswith(".part"):
            continue
        start = _clip_start_from_name(fname, prefix)
        if start is None:
            continue
        delta = abs(start - target)
        if delta > tolerance:
            continue
        path = os.path.join(CLIPS, fname)
        try:
            if os.path.getsize(path) <= 5000:
                continue
        except OSError:
            continue
        low = fname.lower()
        if "_vertical_captioned" in low or low.endswith("_fx.mp4"):
            kind = 2
        elif "_vertical" in low or "_captioned" in low:
            kind = 1
        else:
            kind = 0
        score = (delta, kind)
        if best is None or score < best[0]:
            best = (score, path, float(start))
    if best is None:
        return None, None
    return best[1], best[2]


def _still_from_local(source, source_start, target, width, height, log, tmp_dst, cancel_event=None):
    offset = max(0.0, float(target) - source_start)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-ss", f"{offset:.3f}", "-i", source, "-frames:v", "1",
           "-vf", f"scale={int(width)}:{int(height)}:force_original_aspect_ratio=decrease",
           "-f", "image2", tmp_dst]
    _run_cancellable(cmd, log, cancel_event)


def _still_from_stream(info, clip, target, width, height, log, tmp_dst, cancel_event=None):
    _plat, _vid, url = info
    if cancel_event is not None and cancel_event.is_set():
        raise PreviewCancelled()
    start = float(clip["start"])
    end = float(clip["end"])
    sec_start = int(max(start, min(float(target), end - 0.5)))
    sec_end = min(int(end), sec_start + 1)
    if sec_end <= sec_start:
        sec_end = sec_start + 1
    cmd_yt = [sys.executable, "-m", "yt_dlp", url,
              "--download-sections", f"*{ca.hms(sec_start)}-{ca.hms(sec_end)}",
              "--force-keyframes-at-cuts",
              "-f", "b[height<=480][ext=mp4]/b[height<=480]/b",
              "--no-playlist", "--no-warnings", "--no-progress", "--quiet",
              "-o", "-"]
    cmd_ff = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
              "-i", "pipe:0", "-frames:v", "1",
              "-vf", f"scale={int(width)}:{int(height)}:force_original_aspect_ratio=decrease",
              "-f", "image2", tmp_dst]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    yt = subprocess.Popen(cmd_yt, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=flags)
    try:
        ff = subprocess.Popen(cmd_ff, stdin=yt.stdout, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, creationflags=flags)
        try:
            yt.stdout.close()
            while ff.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    _stop_proc(yt)
                    _stop_proc(ff)
                    raise PreviewCancelled()
                time.sleep(0.1)
            try:
                yt.wait(timeout=4)
            except subprocess.TimeoutExpired:
                _stop_proc(yt)
            if cancel_event is not None and cancel_event.is_set():
                raise PreviewCancelled()
            if ff.returncode != 0:
                raise RuntimeError("could not fetch a picture frame")
        finally:
            if ff.poll() is None:
                _stop_proc(ff)
            if yt.poll() is None:
                _stop_proc(yt)
    finally:
        if yt.poll() is None:
            _stop_proc(yt)


def preview_one(info, clip, log, cancel_event=None):
    """Returns a small 360p video for previewing a moment (cached)."""
    plat, vid, url = info
    name = ca.clip_name(plat, vid, clip)
    downloaded = os.path.join(CLIPS, name + ".mp4")
    if os.path.exists(downloaded) and os.path.getsize(downloaded) > 5000:
        return downloaded
    folder = os.path.join(WORK, "previews")
    os.makedirs(folder, exist_ok=True)
    stem = os.path.join(folder, f"{name}_{int(clip['end'])}")
    cached = _find_file(stem)
    if cached:
        return cached
    if cancel_event is not None and cancel_event.is_set():
        raise PreviewCancelled()
    temp_stem = os.path.join(folder, f".tmp_{name}_{int(clip['end'])}_{time.time_ns()}")
    cmd = [sys.executable, "-m", "yt_dlp", url,
           "--download-sections", f"*{ca.hms(clip['start'])}-{ca.hms(clip['end'])}",
           "--force-keyframes-at-cuts",
           "-f", "b[height<=360][ext=mp4]/b[height<=360]/b",
           "--no-playlist", "--no-warnings", "--newline",
           "-o", temp_stem + ".%(ext)s"]
    try:
        _run_cancellable(cmd, log, cancel_event)
        if cancel_event is not None and cancel_event.is_set():
            raise PreviewCancelled()
        path = _find_file(temp_stem)
        if not path:
            raise RuntimeError("could not download a preview")
        ext = os.path.splitext(path)[1] or ".mp4"
        final = stem + ext
        if os.path.exists(final) and os.path.getsize(final) > 5000:
            try:
                os.remove(path)
            except OSError:
                pass
            return final
        os.replace(path, final)
        if cancel_event is not None and cancel_event.is_set():
            try:
                os.remove(final)
            except OSError:
                pass
            raise PreviewCancelled()
        return final
    finally:
        _cleanup_stem(temp_stem)


def preview_still(info, clip, log, width=260, height=462, cancel_event=None):
    """Returns a PNG, using a local clip first and otherwise one remote frame."""
    plat, vid, _url = info
    name = ca.clip_name(plat, vid, clip)
    folder = os.path.join(WORK, "previews")
    os.makedirs(folder, exist_ok=True)
    dst = os.path.join(folder, f"{name}_{int(clip['end'])}_still.png")
    if os.path.exists(dst) and os.path.getsize(dst) > 1000:
        return dst
    try:
        target = float(clip.get("t", (clip["start"] + clip["end"]) / 2.0))
    except (TypeError, ValueError):
        target = (clip["start"] + clip["end"]) / 2.0
    target = max(float(clip["start"]), min(float(clip["end"]), target))
    if cancel_event is not None and cancel_event.is_set():
        raise PreviewCancelled()
    fd, tmp_dst = tempfile.mkstemp(prefix=".still_", suffix=".png", dir=folder)
    os.close(fd)
    try:
        source, source_start = local_clip_source(info, clip)
        if source:
            _still_from_local(source, source_start, target, width, height, log, tmp_dst, cancel_event)
        else:
            _still_from_stream(info, clip, target, width, height, log, tmp_dst, cancel_event)
        if cancel_event is not None and cancel_event.is_set():
            raise PreviewCancelled()
        if not os.path.exists(tmp_dst) or os.path.getsize(tmp_dst) < 1000:
            raise RuntimeError("could not make a picture")
        os.replace(tmp_dst, dst)
        return dst
    finally:
        try:
            if os.path.exists(tmp_dst):
                os.remove(tmp_dst)
        except OSError:
            pass


def vertical_one(raw, layout, auto, manual, log, cache):
    """Makes (or reuses) the 1080x1920 version next to the raw clip."""
    dst = vertical_of(raw)
    if os.path.exists(dst) and os.path.getsize(dst) > 5000:
        log("   vertical already exists: " + os.path.basename(dst))
        return dst
    try:
        W, H = la.probe_size(raw)
    except (ValueError, OSError):
        raise RuntimeError("could not read " + os.path.basename(raw))
    if H > W:
        shutil.copyfile(raw, dst)
        log("   already vertical, copied as is.")
        return dst
    used, cam = layout, None
    if la.needs_cam(layout):
        if auto:
            if raw not in cache:
                log("   looking for the facecam...")
                cache[raw] = la.detect_cam(raw, log=log)
            box = cache[raw]
            if box:
                cam = dict(manual)
                cam["box"] = box
                log("   facecam found.")
            else:
                log("   no facecam found, using the blurred layout.")
        else:
            cam = dict(manual)
        if not cam:
            used = la.L_BLUR
    if la.run(la.vertical_cmd(raw, dst, used, cam), log) != 0 or not os.path.exists(dst):
        raise RuntimeError("ffmpeg failed while making the vertical video")
    log("   vertical saved: " + os.path.basename(dst))
    return dst


def caption_one(src, model, lang_label, per, upper, log, y_pct=None, overwrite=False):
    """Burns captions into src and returns the _captioned.mp4 path."""
    base = os.path.splitext(src)[0]
    dst = base + "_captioned.mp4"
    if os.path.exists(dst) and not overwrite:
        log("   captions already exist: " + os.path.basename(dst))
        return dst
    language = cap.LANGS.get(lang_label)
    return cap.caption_video(src, model, language, "Bottom", per, upper, log, y_pct=y_pct)


# ---------- look and feel ----------
FX_KINDS = {"Ding (green flash)": "ding", "Camera shutter (white flash)": "shutter"}
FX_BUILTIN = "Built-in (downloaded)"

PALETTE = dict(bg="#0b0e16", card="#141a2a", card2="#1c2438", border="#27314d", text="#e9ebf5", muted="#8d94ab",
               accent="#7c5cff", accent_hover="#9678ff", accent_soft="#b9a9ff", ok="#36d399", bad="#ff6b81",
               entry="#0f1420", term="#080a10")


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
    st.configure("TCheckbutton", background=P["card"], foreground=P["text"], indicatorcolor=P["entry"],
                 indicatorbackground=P["entry"], indicatorforeground="#ffffff", upperbordercolor=P["border"],
                 lowerbordercolor=P["border"], indicatormargin=(0, 0, 8, 0))
    st.map("TCheckbutton", indicatorcolor=[("selected", P["accent"]), ("!selected", P["entry"])],
           indicatorbackground=[("selected", P["accent"]), ("!selected", P["entry"])],
           upperbordercolor=[("selected", P["accent"])], lowerbordercolor=[("selected", P["accent"])],
           background=[("active", P["card"])], foreground=[("disabled", P["muted"])])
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
    """A page body that scrolls when the window is too short, so nothing is ever cut off."""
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


# ---------- the window ----------
class App:
    def __init__(self, root):
        import tkinter as tk
        from tkinter import ttk
        self.tk, self.ttk = tk, ttk
        self.root = root
        root.title("Clip Studio Pro")
        root.geometry("1180x880")
        root.minsize(1000, 700)
        self.F = apply_theme(root)
        self.q = queue.Queue()
        self.items = load_project()
        self.cache = {}
        self.busy = False
        self.found = []
        self.info = None
        self.length = 0
        self.saved = set()
        self.chat_path = ""
        self.page = "clips"
        self.prev_photo = None
        self.fx_durs = {}
        self.fx_current = None
        self.fx_photo = None
        self.fx_preview_png = ""
        self.last_fx_out = ""
        self.preview_token = 0
        self.preview_play_token = 0
        self.preview_key = None
        self.preview_path = ""
        self.preview_index = None
        self.preview_files = {}
        self.preview_loading = set()
        self.preview_still_files = {}
        self.preview_still_loading = set()
        self.preview_cancel = {}
        self.preview_still_photo = None
        self.preview_frames = queue.Queue(maxsize=1)
        self.preview_playing = False
        self.preview_sound_proc = None
        self.preview_w = 260
        self.preview_h = 462
        self.preview_photo = None
        self.build()
        self.root.bind_all("<MouseWheel>", self._wheel)
        self.root.bind_all("<Button-4>", lambda e: self._wheel(e, -1))
        self.root.bind_all("<Button-5>", lambda e: self._wheel(e, 1))
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.refresh_account()
        self.pump()
        self.refresh_all()
        self.log("Ready. Paste a Twitch, Kick or YouTube link and press 'Get the best clips'.")

    def on_close(self):
        if getattr(self, "_close_dialog_open", False):
            return
        if self.url_var.get().strip():
            self._close_dialog_open = True
            try:
                action = ca.ask_close_action(self.root, "Clip Studio Pro")
            finally:
                self._close_dialog_open = False
            if action is None:
                return
            if action == "remove":
                self.url_var.set("")
        self._cancel_preview_jobs()
        self._stop_sound_preview()
        self.root.destroy()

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
            messagebox.showinfo("Clip Studio Pro", "One job is already running. Wait for it to finish.")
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
        self.refresh_all()
        self.refresh_account()

    # ---- shell ----
    def build(self):
        tk, ttk = self.tk, self.ttk
        P = PALETTE
        shell = tk.Frame(self.root, bg=P["bg"])
        shell.pack(fill="both", expand=True)
        self._build_sidebar(shell)
        main = tk.Frame(shell, bg=P["bg"])
        main.pack(side="left", fill="both", expand=True)
        head = tk.Frame(main, bg=P["bg"])
        head.pack(fill="x", padx=20, pady=(16, 4))
        self.page_title = tk.Label(head, text="Get clips", bg=P["bg"], fg=P["text"],
                                   font=(self.F["fam"], 20, "bold"))
        self.page_title.pack(side="left")
        self.status = tk.Label(head, text="Ready", bg=P["bg"], fg=P["ok"],
                               font=(self.F["fam"], 10, "bold"))
        self.status.pack(side="right")
        self.progress = ttk.Progressbar(head, mode="determinate", maximum=100, length=210)
        self.progress.pack(side="right", padx=(0, 14))
        holder = ttk.Frame(main, style="Bg.TFrame")
        holder.pack(fill="both", expand=True, padx=14, pady=(4, 0))
        holder.rowconfigure(0, weight=1)
        holder.columnconfigure(0, weight=1)
        self.pages = {}
        for key, fn in (("clips", self.build_clips), ("vertical", self.build_vertical),
                        ("captions", self.build_captions), ("hook", self.build_hook),
                        ("fx", self.build_fx), ("post", self.build_post)):
            page = ScrollPage(holder, tk, ttk, P["bg"])
            page.outer.grid(row=0, column=0, sticky="nsew")
            fn(page.body)
            self.pages[key] = page
        self._build_log(main)
        self.show("clips")

    def _build_sidebar(self, shell):
        tk = self.tk
        P = PALETTE
        side = tk.Frame(shell, bg=P["bg"], width=230)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        brand = tk.Frame(side, bg=P["bg"])
        brand.pack(fill="x", padx=18, pady=(20, 18))
        tk.Label(brand, text="CLIP STUDIO", bg=P["bg"], fg=P["text"],
                 font=(self.F["fam"], 16, "bold")).pack(anchor="w")
        tk.Label(brand, text="PRO", bg=P["bg"], fg=P["accent"],
                 font=(self.F["fam"], 11, "bold")).pack(anchor="w")
        tk.Frame(side, bg=P["border"], height=1).pack(fill="x", padx=14, pady=(0, 10))
        self.nav_buttons = {}
        for key, num, label in (("clips", "1", "Get clips"), ("vertical", "2", "Vertical 9:16"),
                                ("captions", "3", "Captions"), ("hook", "4", "Auto hook"),
                                ("fx", "5", "Effects"), ("post", "6", "Post to YouTube")):
            b = tk.Button(side, text=f"  {num}    {label}", anchor="w", relief="flat", bd=0,
                          bg=P["bg"], fg=P["muted"], activebackground=P["card"],
                          activeforeground=P["text"], font=(self.F["fam"], 11),
                          padx=10, pady=11, cursor="hand2", command=lambda k=key: self.show(k))
            b.pack(fill="x", padx=10, pady=1)
            self.nav_buttons[key] = b
        tk.Frame(side, bg=P["border"], height=1).pack(fill="x", padx=14, pady=14)
        tk.Button(side, text="Open the clips folder", anchor="w", relief="flat", bd=0,
                  bg=P["bg"], fg=P["muted"], activebackground=P["card"], activeforeground=P["text"],
                  font=(self.F["fam"], 9), padx=10, pady=6, cursor="hand2",
                  command=self.open_clips).pack(fill="x", padx=10)
        tk.Label(side, text="Everything runs locally.\nThe chat is read first, then\nonly the best moments are downloaded.",
                 bg=P["bg"], fg=P["muted"], justify="left", font=(self.F["fam"], 8)).pack(
            side="bottom", anchor="w", padx=18, pady=14)

    def _build_log(self, main):
        tk = self.tk
        P = PALETTE
        wrap = tk.Frame(main, bg=P["bg"])
        wrap.pack(fill="x", padx=20, pady=(6, 14))
        tk.Label(wrap, text="ACTIVITY", bg=P["bg"], fg=P["muted"],
                 font=(self.F["fam"], 8, "bold")).pack(anchor="w")
        box = tk.Frame(wrap, bg=P["term"])
        box.pack(fill="x", pady=(4, 0))
        self.logbox = tk.Text(box, height=7, bg=P["term"], fg=P["text"], insertbackground=P["text"],
                              relief="flat", bd=0, wrap="word", font=(self.F["mono"], 9), padx=10, pady=8)
        sb = self.ttk.Scrollbar(box, orient="vertical", command=self.logbox.yview)
        self.logbox.configure(yscrollcommand=sb.set)
        self.logbox.pack(side="left", fill="x", expand=True)
        sb.pack(side="right", fill="y")
        self.logbox.configure(state="disabled")

    def show(self, key):
        P = PALETTE
        self.page = key
        self.pages[key].outer.tkraise()
        titles = {"clips": "Get clips", "vertical": "Vertical 9:16",
                  "captions": "Captions", "hook": "Auto hook", "fx": "Effects",
                  "post": "Post to YouTube"}
        self.page_title.configure(text=titles[key])
        for k, b in self.nav_buttons.items():
            active = k == key
            b.configure(bg=P["card"] if active else P["bg"],
                        fg=P["accent_soft"] if active else P["muted"])

    def open_clips(self):
        os.makedirs(CLIPS, exist_ok=True)
        if os.name == "nt":
            os.startfile(CLIPS)
        else:
            subprocess.Popen(["xdg-open", CLIPS])

    def _wheel(self, event, direction=None):
        if isinstance(event.widget, (self.tk.Listbox, self.tk.Text, self.ttk.Treeview)):
            return
        steps = direction if direction is not None else (-1 if event.delta > 0 else 1)
        self.pages[self.page].scroll(steps * 2)

    # ---- project list ----
    def refresh_all(self):
        self._fill_project_tree(self.make_tree)
        self._fill_project_tree(self.caps_tree)
        self._fill_project_tree(self.post_tree)
        if hasattr(self, "hook_tree"):
            self._fill_hook_tree()
        self._fill_fx_tree()
        self._fill_moments()

    def _fill_project_tree(self, tree):
        sel = set(tree.selection())
        tree.delete(*tree.get_children())
        for i, it in enumerate(self.items):
            tree.insert("", "end", iid=str(i), values=(it["name"], stage_of(it)))
        keep = [s for s in sel if tree.exists(s)]
        if keep:
            tree.selection_set(keep)
        self.counts.configure(text=f"{len(self.items)} video(s) in the project")

    def _fill_moments(self):
        tree = self.moments_tree
        tree.delete(*tree.get_children())
        for i, c in enumerate(self.found):
            saved = "yes" if any(abs(c["start"] - t) < 2 for t in self.saved) else ""
            tree.insert("", "end", iid=str(i),
                        values=(i + 1, f"{ca.hms(c['start'])} - {ca.hms(c['end'])}",
                                c["chatters"], f"{c['score']:.0f}", saved))
        fresh = [str(i) for i, c in enumerate(self.found)
                 if not any(abs(c["start"] - t) < 2 for t in self.saved)]
        tree.selection_set(fresh[:5])

    # ---- preview of a found moment ----
    def _cancel_preview_jobs(self):
        for ev in list(self.preview_cancel.values()):
            ev.set()
        self.preview_cancel.clear()
        self.preview_loading.clear()
        self.preview_still_loading.clear()

    def _stop_sound_preview(self):
        proc = getattr(self, "preview_sound_proc", None)
        self.preview_sound_proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
        except Exception:
            pass

    def _preview_message(self, text):
        if not hasattr(self, "preview_canvas"):
            return
        cv = self.preview_canvas
        cv.delete("all")
        cv.create_rectangle(0, 0, self.preview_w, self.preview_h, fill="#0e1016", outline="")
        cv.create_text(self.preview_w // 2, self.preview_h // 2, text=text,
                       fill=PALETTE["muted"], font=(self.F["fam"], 10),
                       width=self.preview_w - 28, justify="center")

    def on_moment_click(self, event):
        row = self.moments_tree.identify_row(event.y)
        if not row:
            return
        try:
            idx = int(row)
        except ValueError:
            return
        self._preview_moment(idx)

    def preview_selected(self):
        sel = self.moments_tree.selection()
        if sel:
            try:
                self._preview_moment(int(sel[0]))
            except ValueError:
                pass

    def _preview_moment(self, idx):
        if not (0 <= idx < len(self.found)):
            return
        if not self.info:
            self.preview_status.configure(text="Find moments from a link first.")
            return
        c = self.found[idx]
        self._cancel_preview_jobs()
        self._stop_sound_preview()
        self.preview_index = idx
        self.preview_token += 1
        self.preview_play_token += 1
        self.preview_playing = False
        self.preview_path = ""
        self.preview_replay_btn.configure(state="disabled")
        self.preview_sound_btn.configure(state="disabled")
        key = (self.info[1], int(c["start"]), int(c["end"]))
        self.preview_key = key
        if self.preview_mode_var.get() == "Picture":
            self.preview_status.configure(text=f"Picture {ca.hms(c['start'])} - {ca.hms(c['end'])}")
            self._preview_message("Fetching picture...")
            cached = self.preview_still_files.get(key)
            if cached and os.path.exists(cached):
                self._preview_still_ready(key, cached, c)
                return
            if key in self.preview_still_loading:
                return
            self.preview_still_loading.add(key)
            ev = threading.Event()
            self.preview_cancel[key] = ev
            threading.Thread(target=self._preview_still_worker,
                             args=(self.info, c, key, self.preview_token, ev), daemon=True).start()
            return
        self.preview_status.configure(text=f"Preview {ca.hms(c['start'])} - {ca.hms(c['end'])}")
        self._preview_message("Loading preview...")
        cached = self.preview_files.get(key)
        if cached and os.path.exists(cached):
            self._preview_ready(key, cached, c)
            return
        if key in self.preview_loading:
            return
        self.preview_loading.add(key)
        ev = threading.Event()
        self.preview_cancel[key] = ev
        threading.Thread(target=self._preview_download_worker,
                         args=(self.info, c, key, self.preview_token, ev), daemon=True).start()

    def _preview_mode_changed(self):
        self._cancel_preview_jobs()
        self._stop_sound_preview()
        if self.preview_mode_var.get() == "Picture":
            self.preview_replay_btn.configure(state="disabled")
            self.preview_sound_btn.configure(state="disabled")
        if self.preview_index is None or not (0 <= self.preview_index < len(self.found)):
            self._preview_message("Click a moment to see a picture"
                                  if self.preview_mode_var.get() == "Picture"
                                  else "Click a moment to preview it")
            return
        self._preview_moment(self.preview_index)

    def _preview_still_worker(self, info, c, key, token, cancel_event):
        try:
            path = preview_still(info, c, self.log, self.preview_w, self.preview_h, cancel_event)
        except PreviewCancelled:
            pass
        except Exception as e:
            self.q.put(lambda msg=str(e), k=key: self._preview_still_failed(k, msg))
        else:
            self.preview_still_files[key] = path
            self.q.put(lambda: self._preview_still_ready(key, path, c))
        finally:
            if self.preview_cancel.get(key) is cancel_event:
                self.preview_cancel.pop(key, None)
                self.preview_still_loading.discard(key)

    def _preview_still_failed(self, key, msg):
        if key != self.preview_key or self.preview_mode_var.get() != "Picture":
            return
        self.preview_status.configure(text="Picture failed: " + msg[:110])
        self._preview_message("Could not fetch a picture.\nTry Video, or download the moment.")

    def _preview_still_ready(self, key, path, c):
        if key != self.preview_key or self.preview_mode_var.get() != "Picture":
            return
        try:
            photo = self.tk.PhotoImage(file=path)
        except Exception as e:
            self._preview_still_failed(key, str(e))
            return
        self.preview_still_photo = photo
        self.preview_canvas.delete("all")
        self.preview_canvas.create_image(self.preview_w // 2, self.preview_h // 2, image=photo)
        self.preview_status.configure(text=f"Picture {ca.hms(c['start'])} - {ca.hms(c['end'])}. "
                                           "Switch Preview to Video to watch.")

    def _preview_download_worker(self, info, c, key, token, cancel_event):
        try:
            path = preview_one(info, c, self.log, cancel_event)
        except PreviewCancelled:
            pass
        except Exception as e:
            self.q.put(lambda msg=str(e), k=key: self._preview_failed(k, msg))
        else:
            self.preview_files[key] = path
            self.q.put(lambda: self._preview_ready(key, path, c))
        finally:
            if self.preview_cancel.get(key) is cancel_event:
                self.preview_cancel.pop(key, None)
                self.preview_loading.discard(key)

    def _preview_failed(self, key, msg):
        if key != self.preview_key or self.preview_mode_var.get() != "Video":
            return
        self.preview_status.configure(text="Preview failed: " + msg[:120])
        self._preview_message("Preview could not be downloaded.\nYou can still download the moment.")

    def _preview_ready(self, key, path, c):
        if key != self.preview_key or self.preview_mode_var.get() != "Video":
            return
        self.preview_path = path
        self.preview_status.configure(text=f"Preview {ca.hms(c['start'])} - {ca.hms(c['end'])}. Silent.")
        self.preview_replay_btn.configure(state="normal")
        self.preview_sound_btn.configure(state="normal")
        self._start_playback(path)

    def _start_playback(self, path):
        if not path or not os.path.exists(path):
            return
        self.preview_play_token += 1
        play = self.preview_play_token
        self.preview_playing = True
        try:
            while True:
                self.preview_frames.get_nowait()
        except queue.Empty:
            pass
        threading.Thread(target=self._preview_frames_worker, args=(path, play), daemon=True).start()
        self.root.after(20, lambda: self._preview_tick(play))

    def _preview_frames_worker(self, path, play):
        cap = None
        try:
            import cv2
            cap = cv2.VideoCapture(path)
            if not cap.isOpened():
                self.q.put(lambda p=play: self._preview_play_error(p, "OpenCV could not open the preview."))
                return
            fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
            if not (1.0 <= fps <= 240.0):
                fps = 30.0
            step = max(1, int(round(fps / 15.0)))
            next_t = time.time()
            n = 0
            while play == self.preview_play_token:
                ok, frame = cap.read()
                if not ok:
                    break
                if n % step == 0:
                    h, w = frame.shape[:2]
                    if w <= 0 or h <= 0:
                        break
                    scale = min(self.preview_w / float(w), self.preview_h / float(h))
                    nw, nh = max(2, int(w * scale)), max(2, int(h * scale))
                    small = cv2.resize(frame, (nw, nh), interpolation=cv2.INTER_AREA)
                    ok2, buf = cv2.imencode(".png", small)
                    if ok2:
                        if play != self.preview_play_token:
                            break
                        data = buf.tobytes()
                        try:
                            self.preview_frames.put_nowait(data)
                        except queue.Full:
                            try:
                                self.preview_frames.get_nowait()
                            except queue.Empty:
                                pass
                            try:
                                self.preview_frames.put_nowait(data)
                            except queue.Full:
                                pass
                    next_t += 1.0 / 15.0
                    delay = next_t - time.time()
                    if delay > 0:
                        time.sleep(delay)
                n += 1
        except Exception as e:
            self.q.put(lambda p=play, msg=str(e): self._preview_play_error(p, msg))
        finally:
            if cap is not None:
                cap.release()
            self.q.put(lambda p=play: self._preview_finished(p))

    def _preview_tick(self, play):
        if play != self.preview_play_token:
            return
        try:
            data = self.preview_frames.get_nowait()
        except queue.Empty:
            data = None
        if data:
            try:
                photo = self.tk.PhotoImage(data=data)
            except Exception:
                photo = None
            if photo is not None:
                self.preview_photo = photo
                self.preview_canvas.delete("all")
                self.preview_canvas.create_image(self.preview_w // 2, self.preview_h // 2,
                                                 image=photo)
        if play == self.preview_play_token and self.preview_playing:
            self.root.after(30, lambda: self._preview_tick(play))

    def _preview_finished(self, play):
        if play != self.preview_play_token:
            return
        self.root.after(140, lambda: self._preview_set_done(play))

    def _preview_set_done(self, play):
        if play != self.preview_play_token:
            return
        self.preview_playing = False
        self.preview_status.configure(text="Preview finished. Click Replay, or download this moment.")

    def _preview_play_error(self, play, msg):
        if play != self.preview_play_token:
            return
        self.preview_playing = False
        self.preview_status.configure(text="Preview failed: " + msg[:110])

    def replay_preview(self):
        if self.preview_path and os.path.exists(self.preview_path):
            self._stop_sound_preview()
            self._start_playback(self.preview_path)

    def preview_sound(self):
        if not self.preview_path or not os.path.exists(self.preview_path):
            return
        self._stop_sound_preview()
        ffplay = shutil.which("ffplay")
        if ffplay:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self.preview_sound_proc = subprocess.Popen(
                [ffplay, "-autoexit", "-nodisp", "-loglevel", "quiet", self.preview_path],
                creationflags=flags)
        elif os.name == "nt":
            os.startfile(self.preview_path)
        else:
            subprocess.Popen(["xdg-open", self.preview_path])

    def download_previewed(self):
        from tkinter import messagebox
        if self.preview_index is None or not (0 <= self.preview_index < len(self.found)):
            messagebox.showinfo("Clip Studio Pro", "Click a moment to preview it first.")
            return
        self.moments_tree.selection_set(str(self.preview_index))
        self.on_download_sel()

    def _sel_item(self, tree):
        sel = tree.selection()
        if not sel:
            return None
        try:
            i = int(sel[0])
        except ValueError:
            return None
        return self.items[i] if 0 <= i < len(self.items) else None

    def _sel_items(self, tree):
        out = []
        for i in tree.selection():
            try:
                n = int(i)
            except ValueError:
                continue
            if 0 <= n < len(self.items):
                out.append(self.items[n])
        return out

    def _add_item(self, it):
        for x in self.items:
            if os.path.normcase(x["raw"]) == os.path.normcase(it["raw"]):
                return
        self.items.append(it)
        save_project(self.items)
        self.refresh_all()

    def on_add_files(self, _tree=None):
        from tkinter import filedialog
        ps = filedialog.askopenfilenames(title="Choose video file(s)",
                                         filetypes=[("Video", "*.mp4 *.mov *.mkv *.webm *.avi *.m4v"),
                                                    ("All files", "*.*")])
        added = 0
        for p in ps:
            low = os.path.basename(p).lower()
            if low.endswith(("_vertical.mp4", "_vertical.mov", "_captioned.mp4", "_hook.mp4", "_fx.mp4")):
                continue
            before = len(self.items)
            self._add_item(new_item(os.path.splitext(os.path.basename(p))[0], os.path.abspath(p)))
            added += len(self.items) - before
        if ps:
            self.log(f"Added {added} video(s) to the project list.")

    def on_remove(self, tree):
        from tkinter import messagebox
        items = self._sel_items(tree)
        if not items:
            messagebox.showinfo("Clip Studio Pro", "Select something in the list first.")
            return
        keep = [x for x in self.items if x not in items]
        self.items = keep
        save_project(self.items)
        self.refresh_all()
        self.log("Removed from the list. The files on disk were not touched.")

    # ---- options shared by the pages ----
    def clip_options(self):
        from tkinter import messagebox
        try:
            o = {"pre": max(1, min(120, int(self.pre_var.get()))),
                 "post": max(1, min(120, int(self.post_var.get()))),
                 "top": max(1, min(100, int(self.top_var.get()))),
                 "best": max(1, min(50, int(self.best_var.get()))),
                 "sens": self.sens_var.get(),
                 "quality": self.quality_var.get(),
                 "auto_finish": bool(self.auto_finish_var.get()),
                 "auto_hook": bool(getattr(self, "auto_hook_var", None).get())
                 if getattr(self, "auto_hook_var", None) is not None else True,
                 "hook": self.hook_options()}
        except ValueError:
            messagebox.showerror("Clip Studio Pro", "Use whole numbers for the seconds, moments and clip counts.")
            return None
        if o["sens"] not in ca.SENSITIVITY:
            o["sens"] = "Normal"
        if o["quality"] not in ("480", "720", "1080"):
            o["quality"] = "1080"
        try:
            manual_len = max(5, min(180, int(self.manual_len_var.get())))
        except (AttributeError, ValueError):
            manual_len = 40
        ca.save_settings({**{k: o[k] for k in ("pre", "post", "top", "best", "sens", "quality")},
                          "manual_len": manual_len, "auto_finish": o["auto_finish"],
                          "auto_hook": o["auto_hook"]})
        return o

    def hook_options(self):
        try:
            duration = max(1.0, min(4.0, float(self.hook_dur_var.get())))
        except (AttributeError, TypeError, ValueError):
            duration = he.DEFAULTS["duration"]
        return {"duration": round(duration, 2),
                "arrow": bool(getattr(self, "hook_arrow_var", None).get())
                if getattr(self, "hook_arrow_var", None) is not None else True,
                "facecam": bool(getattr(self, "hook_face_var", None).get())
                if getattr(self, "hook_face_var", None) is not None else True,
                "intro_volume": he.DEFAULTS["intro_volume"],
                "zoom": he.DEFAULTS["zoom"]}

    def look_options(self):
        from tkinter import messagebox
        layout = self.layout_var.get()
        if layout not in la.LAYOUTS:
            layout = la.L_CAM_FULL
        try:
            mw, mh = float(self.camw_var.get()), float(self.camh_var.get())
            if not (5 <= mw <= 60 and 5 <= mh <= 60):
                raise ValueError
        except ValueError:
            messagebox.showerror("Clip Studio Pro",
                                 "Manual facecam width and height must be numbers between 5 and 60.")
            return None
        return {"layout": layout, "auto": bool(self.auto_var.get()),
                "manual": {"corner": self.corner_var.get(), "w": mw, "h": mh}}

    def caption_options(self):
        lang = self.lang_var.get()
        if lang not in cap.LANGS:
            lang = "Auto-detect"
        try:
            per = int(self.per_var.get())
        except ValueError:
            per = 3
        model = self.model_var.get()
        if model not in ("tiny", "base", "small", "medium", "large-v3"):
            model = "base"
        try:
            y_pct = max(4.0, min(96.0, float(self.caption_y_var.get())))
        except (AttributeError, TypeError, ValueError):
            y_pct = 80.0
        saved = ca.load_settings()
        saved["caption_y"] = y_pct
        ca.save_settings(saved)
        return {"lang": lang, "model": model, "per": max(1, min(7, per)),
                "upper": bool(self.upper_var.get()), "y": y_pct}

    def all_options(self):
        o = self.clip_options()
        if o is None:
            return None
        o["chat_file"] = self.chat_path
        if o["auto_finish"]:
            look = self.look_options()
            if look is None:
                return None
            o.update(look)
            o.update(self.caption_options())
        return o

    # ---- page 1: Get clips ----
    def build_clips(self, page):
        tk, ttk = self.tk, self.ttk
        P = PALETTE

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 10))
        ttk.Label(card, text="Paste a stream or VOD link", style="Head.TLabel").pack(anchor="w")
        self.url_var = tk.StringVar()
        ttk.Entry(card, textvariable=self.url_var).pack(fill="x", pady=(8, 6))
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x")
        ttk.Label(row, text="Platform", style="Card.TLabel").pack(side="left")
        self.plat_var = tk.StringVar(value="Auto-detect")
        ttk.Combobox(row, textvariable=self.plat_var, values=ca.PLATFORMS, state="readonly",
                     width=13).pack(side="left", padx=(6, 16))
        ttk.Label(row, text="Quality", style="Card.TLabel").pack(side="left")
        self.quality_var = tk.StringVar(value="1080")
        ttk.Combobox(row, textvariable=self.quality_var, values=["480", "720", "1080"],
                     state="readonly", width=7).pack(side="left", padx=6)
        self.chat_lbl = ttk.Label(row, text="Kick chat file: none", style="Card.Hint.TLabel")
        self.chat_lbl.pack(side="right")
        ttk.Button(row, text="Choose chat file", command=self.on_pick_chat).pack(side="right", padx=6)

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 10))
        ttk.Label(card, text="How strong and how many", style="Head.TLabel").grid(
            row=0, column=0, columnspan=6, sticky="w", pady=(0, 6))
        saved = ca.load_settings()
        self.pre_var = tk.StringVar(value=str(saved.get("pre", 20)))
        self.post_var = tk.StringVar(value=str(saved.get("post", 8)))
        self.top_var = tk.StringVar(value=str(saved.get("top", 15)))
        self.best_var = tk.StringVar(value=str(saved.get("best", 5)))
        self.sens_var = tk.StringVar(value=saved.get("sens", "Normal"))
        self.quality_var.set(str(saved.get("quality", "1080")))
        ttk.Label(card, text="Starts before the spike (s)", style="Card.TLabel").grid(row=1, column=0, sticky="w")
        ttk.Entry(card, textvariable=self.pre_var, width=6).grid(row=1, column=1, padx=(6, 16))
        ttk.Label(card, text="Ends after (s)", style="Card.TLabel").grid(row=1, column=2, sticky="w")
        ttk.Entry(card, textvariable=self.post_var, width=6).grid(row=1, column=3, padx=(6, 16))
        ttk.Label(card, text="Max moments", style="Card.TLabel").grid(row=1, column=4, sticky="w")
        ttk.Entry(card, textvariable=self.top_var, width=6).grid(row=1, column=5, padx=(6, 0))
        ttk.Label(card, text="Clips to download", style="Card.TLabel").grid(row=2, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(card, textvariable=self.best_var, width=6).grid(row=2, column=1, padx=(6, 16), pady=(8, 0))
        ttk.Label(card, text="Sensitivity", style="Card.TLabel").grid(row=2, column=2, sticky="w", pady=(8, 0))
        ttk.Combobox(card, textvariable=self.sens_var, values=list(ca.SENSITIVITY), state="readonly",
                     width=20).grid(row=2, column=3, columnspan=3, sticky="w", padx=(6, 0), pady=(8, 0))

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 10))
        ttk.Button(card, text="Get the best clips", style="Accent.TButton",
                   command=self.on_oneclick).pack(anchor="w")
        self.auto_finish_var = tk.BooleanVar(value=bool(saved.get("auto_finish", True)))
        ttk.Checkbutton(card, text="After downloading, also make them vertical + captioned automatically",
                        variable=self.auto_finish_var).pack(anchor="w", pady=(10, 0))
        self.auto_hook_var = tk.BooleanVar(value=bool(saved.get("auto_hook", True)))
        ttk.Checkbutton(card, text="Add the viral hook (reaction zoom + arrow + ding) after the captions",
                        variable=self.auto_hook_var).pack(anchor="w", pady=(4, 0))
        ttk.Label(card, text="Only the chat is read first. The strongest short moments are audio-checked, then downloaded.",
                  style="Card.Hint.TLabel").pack(anchor="w", pady=(4, 0))
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x", pady=(10, 0))
        ttk.Button(row, text="Find moments only", command=self.on_find).pack(side="left")
        ttk.Button(row, text="Download selected", command=self.on_download_sel).pack(side="left", padx=6)
        ttk.Button(row, text="Add video files...", command=self.on_add_files).pack(side="left", padx=6)
        ttk.Button(row, text="Open the clips folder", command=self.open_clips).pack(side="left", padx=6)

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 10))
        ttk.Label(card, text="Download a moment you spotted yourself", style="Head.TLabel").grid(
            row=0, column=0, columnspan=5, sticky="w")
        self.manual_var = tk.StringVar()
        self.manual_len_var = tk.StringVar(value=str(saved.get("manual_len", 40)))
        ttk.Label(card, text="Time (1:23:45 or 1:23:45-1:24:30)", style="Card.TLabel").grid(
            row=1, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(card, textvariable=self.manual_var, width=26).grid(
            row=1, column=1, sticky="w", padx=(6, 16), pady=(8, 0))
        ttk.Label(card, text="Length if one time (s)", style="Card.TLabel").grid(
            row=1, column=2, sticky="w", pady=(8, 0))
        ttk.Entry(card, textvariable=self.manual_len_var, width=6).grid(
            row=1, column=3, sticky="w", padx=(6, 0), pady=(8, 0))
        ttk.Button(card, text="Download this moment", command=self.on_manual).grid(
            row=1, column=4, sticky="w", padx=(16, 0), pady=(8, 0))
        ttk.Label(card, text="Uses the link above. A range is downloaded exactly; a single time is centred. "
                             "Auto-finish applies if it is ticked above.",
                  style="Card.Hint.TLabel").grid(row=2, column=0, columnspan=5, sticky="w", pady=(6, 0))

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="both", expand=True)
        head = ttk.Frame(card, style="Card.TFrame")
        head.pack(fill="x")
        ttk.Label(head, text="Found moments", style="Head.TLabel").pack(side="left")
        ttk.Label(head, text="Click one for a picture or video preview.",
                  style="Card.Hint.TLabel").pack(side="right")
        body = ttk.Frame(card, style="Card.TFrame")
        body.pack(fill="both", expand=True, pady=(8, 0))
        left = ttk.Frame(body, style="Card.TFrame")
        left.pack(side="left", fill="both", expand=True)
        cols = ("n", "when", "chatters", "score", "saved")
        self.moments_tree = ttk.Treeview(left, columns=cols, show="headings", height=10, selectmode="extended")
        for c, w, t in (("n", 44, "#"), ("when", 210, "Timestamp"),
                        ("chatters", 90, "Chatters"), ("score", 90, "Strength"), ("saved", 70, "Saved?")):
            self.moments_tree.heading(c, text=t)
            self.moments_tree.column(c, width=w, anchor="center")
        self.moments_tree.pack(fill="both", expand=True)
        self.moments_tree.bind("<ButtonRelease-1>", self.on_moment_click)
        self.moments_tree.bind("<Return>", lambda e: self.preview_selected())

        side = ttk.Frame(body, style="Card.TFrame")
        side.pack(side="left", fill="y", padx=(14, 0))
        mode = ttk.Frame(side, style="Card.TFrame")
        mode.pack(fill="x", pady=(0, 6))
        ttk.Label(mode, text="Preview", style="Card.TLabel").pack(side="left")
        self.preview_mode_var = tk.StringVar(value="Picture")
        mode_box = ttk.Combobox(mode, textvariable=self.preview_mode_var, values=["Picture", "Video"],
                                state="readonly", width=9)
        mode_box.pack(side="left", padx=(6, 0))
        mode_box.bind("<<ComboboxSelected>>", lambda e: self._preview_mode_changed())
        self.preview_canvas = tk.Canvas(side, width=self.preview_w, height=self.preview_h,
                                        bg="#0e1016", highlightthickness=1,
                                        highlightbackground=P["border"])
        self.preview_canvas.pack()
        self._preview_message("Click a moment to see a picture")
        prow = ttk.Frame(side, style="Card.TFrame")
        prow.pack(fill="x", pady=(8, 0))
        self.preview_replay_btn = ttk.Button(prow, text="Replay", command=self.replay_preview,
                                             state="disabled")
        self.preview_replay_btn.pack(side="left")
        self.preview_sound_btn = ttk.Button(prow, text="Play with sound", command=self.preview_sound,
                                            state="disabled")
        self.preview_sound_btn.pack(side="left", padx=6)
        ttk.Button(side, text="Download this moment", command=self.download_previewed).pack(
            fill="x", pady=(6, 0))
        self.preview_status = ttk.Label(side, text="Click a moment for a picture. Video mode plays silently.",
                                        style="Card.Hint.TLabel", wraplength=self.preview_w, justify="left")
        self.preview_status.pack(anchor="w", pady=(6, 0))

    def on_pick_chat(self):
        from tkinter import filedialog
        p = filedialog.askopenfilename(title="Choose an exported chat file",
                                       filetypes=[("Chat files", "*.json *.csv *.txt"), ("All files", "*.*")])
        if p:
            self.chat_path = p
            self.chat_lbl.configure(text="Kick chat file: " + os.path.basename(p))

    def on_manual(self):
        from tkinter import messagebox
        info = ca.parse_link(self.url_var.get(), self.plat_var.get())
        if not info:
            messagebox.showerror("Clip Studio Pro",
                                 "That link was not recognised. Paste a Twitch VOD, Kick VOD or YouTube link.")
            return
        rng = ca.parse_range(self.manual_var.get())
        if rng is None:
            messagebox.showerror("Clip Studio Pro",
                                 "Type a time like 1:23:45, or a range like 1:23:45-1:24:30.")
            return
        start, end = rng
        if end is None:
            try:
                length = max(5, min(180, int(self.manual_len_var.get())))
            except ValueError:
                messagebox.showerror("Clip Studio Pro", "The length must be a whole number of seconds.")
                return
            start = max(0.0, start - length / 2.0)
            end = start + length
        start, end = int(start), int(end)
        if end <= start:
            messagebox.showerror("Clip Studio Pro", "That time is not valid.")
            return
        o = self.all_options()
        if o is None:
            return
        self.info = info
        clip = {"start": start, "end": end, "score": 0, "chatters": 0}
        self.job(f"Downloading the moment at {ca.hms(start)}...",
                 lambda log: self._manual_worker(info, clip, o, log))

    def _manual_worker(self, info, c, o, log):
        plat, vid, _url = info
        log(f"Downloading {ca.hms(c['start'])} - {ca.hms(c['end'])}...")
        name, path = download_one(info, c, o["quality"], log)
        item = new_item(name, path, group=f"{plat}_{vid}", peak=clip_peak(c))
        self.q.put(lambda it=item: self._add_item(it))
        self.prog(35)
        if o["auto_finish"]:
            try:
                src = vertical_one(path, o["layout"], o["auto"], o["manual"], log, self.cache)
            except Exception as e:
                log("   vertical failed: " + str(e))
                src = None
            self.prog(60)
            if src:
                try:
                    caption_one(src, o["model"], o["lang"], o["per"], o["upper"], log, y_pct=o.get("y"))
                except Exception as e:
                    log("   captions failed: " + str(e))
            self.prog(80)
            if o.get("auto_hook") and src:
                try:
                    base = captioned_of(path) if os.path.exists(captioned_of(path)) else src
                    dst = he.hook_one(path, base, o.get("hook"), log, box=self.cache.get(path),
                                      peak=item.get("peak"))
                    item["hook"] = dst
                    self.q.put(lambda: save_project(self.items))
                except Exception as e:
                    log("   hook failed: " + str(e))
        self.prog(100)
        log("Done! The moment is in the project list.")

    def on_oneclick(self):
        from tkinter import messagebox
        info = ca.parse_link(self.url_var.get(), self.plat_var.get())
        if not info:
            messagebox.showerror("Clip Studio Pro",
                                 "That link was not recognised. Paste a Twitch VOD, Kick VOD or YouTube link.")
            return
        o = self.all_options()
        if o is None:
            return
        self.info = info
        self.found, self.saved = [], set()
        self._fill_moments()
        self.job("Finding the best moments...", lambda log: self._oneclick_worker(info, o, log))

    def _oneclick_worker(self, info, o, log):
        plat, vid, url = info
        chat = get_chat(plat, vid, url, o["chat_file"], log)
        clips, length, note = ca.analyze(chat, plat, o["pre"], o["post"], o["sens"], o["top"])
        if note:
            log("NOTE: " + note)
        taken = ca.existing_starts(plat, vid)
        self.q.put(lambda: self._set_found(clips, taken, length))
        if not clips:
            log("No clear spikes found. Try Sensitivity: More clips.")
            return
        pool_n = min(len(clips), max(o["best"] + 4, o["best"]))
        pool = ca.pick_best(clips, pool_n, taken)
        if not pool:
            log("Every strong moment is already downloaded. The moments list is still there.")
            return
        log(f"Checking {len(pool)} candidate moment(s) for muted/silent audio first...")
        live = ca.verify_clips(
            info, pool, o["pre"], length, log,
            progress=lambda n, t: self.prog(min(45, n * 45 // max(1, t))))
        best = ca.pick_best(live, o["best"], taken)
        if not best:
            log("The strongest moments had no usable audio (muted or silent on the VOD). "
                "Try Sensitivity: More clips, or download selected moments below.")
            return
        steps = len(best) * ((4 if o.get("auto_hook") else 3) if o["auto_finish"] else 1)
        done = 0
        for n, c in enumerate(best, 1):
            log(f"Clip {n}/{len(best)}: {ca.hms(c['start'])} - {ca.hms(c['end'])}")
            name, path = download_one(info, c, o["quality"], log)
            item = new_item(name, path, group=f"{plat}_{vid}", peak=clip_peak(c))
            self.q.put(lambda it=item: self._add_item(it))
            done += 1
            self.prog(45 + done * 55 // steps)
            if o["auto_finish"]:
                try:
                    src = vertical_one(path, o["layout"], o["auto"], o["manual"], log, self.cache)
                except Exception as e:
                    log("   vertical failed: " + str(e))
                    src = None
                done += 1
                self.prog(45 + done * 55 // steps)
                if src:
                    try:
                        caption_one(src, o["model"], o["lang"], o["per"], o["upper"], log, y_pct=o.get("y"))
                    except Exception as e:
                        log("   captions failed: " + str(e))
                done += 1
                self.prog(45 + done * 55 // steps)
                if o.get("auto_hook") and src:
                    try:
                        base = captioned_of(path) if os.path.exists(captioned_of(path)) else src
                        dst = he.hook_one(path, base, o.get("hook"), log, box=self.cache.get(path),
                                          peak=item.get("peak"))
                        item["hook"] = dst
                        self.q.put(lambda: save_project(self.items))
                    except Exception as e:
                        log("   hook failed: " + str(e))
                    done += 1
                    self.prog(45 + done * 55 // steps)
        self.prog(100)
        log("Done! Raw clips are in clips/; finished videos sit next to them as _vertical(_captioned)(_hook).mp4.")

    def _set_found(self, clips, taken, length=None):
        self._cancel_preview_jobs()
        self._stop_sound_preview()
        self.preview_token += 1
        self.preview_play_token += 1
        self.preview_playing = False
        self.preview_index = None
        self.preview_key = None
        self.preview_path = ""
        if hasattr(self, "preview_canvas"):
            self.preview_replay_btn.configure(state="disabled")
            self.preview_sound_btn.configure(state="disabled")
            self._preview_message("Click a moment to see a picture"
                                  if getattr(self, "preview_mode_var", None) is None
                                  or self.preview_mode_var.get() == "Picture"
                                  else "Click a moment to preview it")
        self.found = sorted(clips, key=lambda c: (float(c.get("start", 0)), float(c.get("end", 0))))
        self.saved = taken
        if length:
            self.length = length
        self._fill_moments()
        if clips:
            extra = sum(1 for c in clips if any(abs(c["start"] - t) < 2 for t in taken))
            tail = f" {extra} already downloaded." if extra else ""
            self.log(f"Found {len(clips)} moment(s).{tail}")

    def on_find(self):
        from tkinter import messagebox
        info = ca.parse_link(self.url_var.get(), self.plat_var.get())
        if not info:
            messagebox.showerror("Clip Studio Pro",
                                 "That link was not recognised. Paste a Twitch VOD, Kick VOD or YouTube link.")
            return
        o = self.clip_options()
        if o is None:
            return
        o["chat_file"] = self.chat_path
        self.info = info
        self.job("Finding moments...", lambda log: self._find_worker(info, o, log))

    def _find_worker(self, info, o, log):
        plat, vid, url = info
        chat = get_chat(plat, vid, url, o["chat_file"], log)
        clips, length, note = ca.analyze(chat, plat, o["pre"], o["post"], o["sens"], o["top"])
        if note:
            log("NOTE: " + note)
        taken = ca.existing_starts(plat, vid)
        self.q.put(lambda: self._set_found(clips, taken, length))
        log(f"Stream length ~{ca.hms(length)}. Select moments, then press Download selected.")

    def on_download_sel(self):
        from tkinter import messagebox
        if not self.info:
            messagebox.showinfo("Clip Studio Pro", "Find moments first.")
            return
        picks = sorted(int(i) for i in self.moments_tree.selection())
        if not picks:
            messagebox.showinfo("Clip Studio Pro", "Select at least one moment first.")
            return
        o = self.all_options()
        if o is None:
            return
        clips = [self.found[i] for i in picks]
        self.job("Downloading...", lambda log: self._download_sel_worker(self.info, clips, o, log))

    def _download_sel_worker(self, info, clips, o, log):
        live = ca.verify_clips(
            info, clips, o["pre"], self.length, log,
            progress=lambda n, t: self.prog(min(40, n * 40 // max(1, t))))
        if not live:
            log("Every selected moment is silent or muted on the VOD. Nothing was downloaded.")
            return
        steps = len(live) * ((4 if o.get("auto_hook") else 3) if o["auto_finish"] else 1)
        done = 0
        for n, c in enumerate(live, 1):
            log(f"Clip {n}/{len(live)}: {ca.hms(c['start'])} - {ca.hms(c['end'])}")
            name, path = download_one(info, c, o["quality"], log)
            item = new_item(name, path, group=f"{info[0]}_{info[1]}", peak=clip_peak(c))
            self.q.put(lambda it=item: self._add_item(it))
            done += 1
            self.prog(40 + done * 60 // steps)
            if o["auto_finish"]:
                try:
                    src = vertical_one(path, o["layout"], o["auto"], o["manual"], log, self.cache)
                except Exception as e:
                    log("   vertical failed: " + str(e))
                    src = None
                done += 1
                self.prog(40 + done * 60 // steps)
                if src:
                    try:
                        caption_one(src, o["model"], o["lang"], o["per"], o["upper"], log, y_pct=o.get("y"))
                    except Exception as e:
                        log("   captions failed: " + str(e))
                done += 1
                self.prog(40 + done * 60 // steps)
                if o.get("auto_hook") and src:
                    try:
                        base = captioned_of(path) if os.path.exists(captioned_of(path)) else src
                        dst = he.hook_one(path, base, o.get("hook"), log, box=self.cache.get(path),
                                          peak=item.get("peak"))
                        item["hook"] = dst
                        self.q.put(lambda: save_project(self.items))
                    except Exception as e:
                        log("   hook failed: " + str(e))
                    done += 1
                    self.prog(40 + done * 60 // steps)
        self.prog(100)
        log("Downloads finished.")


    # ---- page 2: Vertical 9:16 ----
    def build_vertical(self, page):
        tk, ttk = self.tk, self.ttk
        F, P = self.F, PALETTE

        row = ttk.Frame(page, style="Bg.TFrame")
        row.pack(fill="both", expand=True)
        left = ttk.Frame(row, style="Bg.TFrame")
        left.pack(side="left", fill="both", expand=True)
        right = ttk.Frame(row, style="Bg.TFrame", width=302)
        right.pack(side="left", fill="y", padx=(10, 0))
        right.pack_propagate(False)

        card = ttk.Frame(left, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 10))
        ttk.Label(card, text="The look", style="Head.TLabel").pack(anchor="w")
        self.layout_var = tk.StringVar(value=la.L_CAM_FULL)
        ttk.Combobox(card, textvariable=self.layout_var, values=la.LAYOUTS,
                     state="readonly").pack(fill="x", pady=(8, 6))
        self.auto_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(card, text="Find the facecam automatically (otherwise use the manual box)",
                        variable=self.auto_var).pack(anchor="w")
        mrow = ttk.Frame(card, style="Card.TFrame")
        mrow.pack(fill="x", pady=(8, 0))
        self.corner_var = tk.StringVar(value="bottom-right")
        self.camw_var = tk.StringVar(value="25")
        self.camh_var = tk.StringVar(value="25")
        ttk.Label(mrow, text="Manual facecam", style="Card.TLabel").pack(side="left")
        ttk.Combobox(mrow, textvariable=self.corner_var, values=la.CORNERS, state="readonly",
                     width=12).pack(side="left", padx=6)
        ttk.Label(mrow, text="width %", style="Card.TLabel").pack(side="left")
        ttk.Entry(mrow, textvariable=self.camw_var, width=5).pack(side="left", padx=6)
        ttk.Label(mrow, text="height %", style="Card.TLabel").pack(side="left")
        ttk.Entry(mrow, textvariable=self.camh_var, width=5).pack(side="left", padx=6)

        card = ttk.Frame(left, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 10))
        ttk.Label(card, text="Make them", style="Head.TLabel").pack(anchor="w")
        arow = ttk.Frame(card, style="Card.TFrame")
        arow.pack(fill="x", pady=(8, 0))
        ttk.Button(arow, text="Preview selected", command=self.on_preview).pack(side="left")
        ttk.Button(arow, text="Make vertical (selected)", style="Accent.TButton",
                   command=lambda: self.on_make_vertical(False)).pack(side="left", padx=8)
        ttk.Button(arow, text="Make vertical (all)", command=lambda: self.on_make_vertical(True)).pack(side="left")
        ttk.Label(card, text="The vertical video is saved next to the raw clip as <name>_vertical.mp4.",
                  style="Card.Hint.TLabel").pack(anchor="w", pady=(6, 0))

        card = ttk.Frame(left, style="Card.TFrame", padding=14)
        card.pack(fill="both", expand=True)
        head = ttk.Frame(card, style="Card.TFrame")
        head.pack(fill="x")
        ttk.Label(head, text="Project videos", style="Head.TLabel").pack(side="left")
        self.counts = ttk.Label(head, text="0 video(s)", style="Card.Hint.TLabel")
        self.counts.pack(side="right")
        self.make_tree = ttk.Treeview(card, columns=("name", "status"), show="headings",
                                      selectmode="extended", height=9)
        self.make_tree.heading("name", text="Video")
        self.make_tree.heading("status", text="Stage")
        self.make_tree.column("name", width=400)
        self.make_tree.column("status", width=110, anchor="center")
        self.make_tree.pack(fill="both", expand=True, pady=(8, 6))
        ttk.Button(card, text="Remove from the project list",
                   command=lambda: self.on_remove(self.make_tree)).pack(anchor="w")

        card = ttk.Frame(right, style="Card.TFrame", padding=14)
        card.pack(fill="x")
        ttk.Label(card, text="Preview", style="Head.TLabel").pack(anchor="w")
        frame = tk.Frame(card, bg=P["entry"], width=270, height=480)
        frame.pack(pady=(8, 8))
        frame.pack_propagate(False)
        self.prev_img = tk.Label(frame, bg=P["entry"], fg=P["muted"], text="Select a video and press Preview",
                                 font=(F["fam"], 9), justify="center")
        self.prev_img.pack(fill="both", expand=True)
        self.prev_note = tk.Label(card, text="The preview shows one frame of the finished vertical look.",
                                  bg=P["card"], fg=P["muted"], wraplength=264, justify="left",
                                  font=(F["fam"], 8))
        self.prev_note.pack(anchor="w")
        hint = ttk.Label(card, text="Tip: no facecam? The blurred layout fills the frame nicely.",
                         style="Card.Hint.TLabel", wraplength=264)
        hint.pack(anchor="w", pady=(8, 0))

    def on_make_vertical(self, every):
        from tkinter import messagebox
        look = self.look_options()
        if look is None:
            return
        if every:
            targets = [it for it in self.items if stage_of(it) == "Downloaded"]
        else:
            targets = [it for it in self._sel_items(self.make_tree) if stage_of(it) == "Downloaded"]
        if not targets:
            messagebox.showinfo("Clip Studio Pro",
                                "Nothing to do. Select a downloaded video, or use 'Make vertical (all)'.")
            return
        self.job("Making vertical videos...", lambda log: self._vertical_worker(targets, look, log))

    def _vertical_worker(self, targets, look, log):
        for n, it in enumerate(targets, 1):
            log(f"Video {n}/{len(targets)}: {it['name']}")
            try:
                vertical_one(it["raw"], look["layout"], look["auto"], look["manual"], log, self.cache)
            except Exception as e:
                log("   ERROR: " + str(e))
            self.prog(n * 100 // len(targets))

    def on_preview(self):
        from tkinter import messagebox
        it = self._sel_item(self.make_tree)
        if not it:
            messagebox.showinfo("Clip Studio Pro", "Select a video in the project list first.")
            return
        look = self.look_options()
        if look is None:
            return
        raw = it["raw"]
        if not os.path.exists(raw):
            messagebox.showerror("Clip Studio Pro", "That file is missing: " + raw)
            return
        self.job("Making a preview...", lambda log: self._preview_worker(it["name"], raw, look, log))

    def _preview_worker(self, name, raw, look, log):
        tmp = tempfile.mkdtemp()
        try:
            out = os.path.join(tmp, "preview.mp4")
            W, H = la.probe_size(raw)
            if H > W:
                shutil.copyfile(raw, out)
                note = "This video is already vertical."
            else:
                used, cam, box = look["layout"], None, None
                if la.needs_cam(used):
                    if look["auto"]:
                        log("Looking for the facecam...")
                        box = la.detect_cam(raw, log=log)
                        if box:
                            cam = dict(look["manual"])
                            cam["box"] = box
                    else:
                        cam = dict(look["manual"])
                    if not cam:
                        used = la.L_BLUR
                cmd = la.vertical_cmd(raw, out, used, cam)
                j = cmd.index("-i") + 2
                cmd[j:j] = ["-t", "1.5"]
                if la.run(cmd, log) != 0 or not os.path.exists(out):
                    raise RuntimeError("ffmpeg could not make the preview.")
                if box:
                    note = (f"Facecam: {box[2] * 100:.0f}% wide at {box[0] * 100:.0f}% across, "
                            f"{box[1] * 100:.0f}% down.")
                elif used == la.L_BLUR:
                    note = "No facecam found, so the blurred layout is used."
                else:
                    note = "Layout: " + used
            png = os.path.join(tempfile.gettempdir(), "clip_studio_pro_preview.png")
            if os.path.exists(png):
                os.remove(png)
            if la.run(["ffmpeg", "-y", "-nostats", "-ss", "0.5", "-i", out, "-frames:v", "1", png], log) != 0 \
                    or not os.path.exists(png):
                raise RuntimeError("Could not save the preview frame.")
            self.q.put(lambda: self._show_preview(name, png, note))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _show_preview(self, name, png, note):
        try:
            img = self.tk.PhotoImage(file=png)
        except Exception as e:
            self.log("Could not show the preview: " + str(e))
            return
        k = max(1, -(-img.width() // 270), -(-img.height() // 480))
        if k > 1:
            img = img.subsample(k)
        self.prev_photo = img
        self.prev_img.configure(image=img, text="")
        self.prev_note.configure(text=name + "\n" + note)


    # ---- page 3: Captions ----
    def build_captions(self, page):
        ttk = self.ttk
        F, P = self.F, PALETTE
        tk = self.tk
        saved = ca.load_settings()

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 10))
        ttk.Label(card, text="Caption style", style="Head.TLabel").pack(anchor="w")
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x", pady=(8, 0))
        ttk.Label(row, text="Language", style="Card.TLabel").pack(side="left")
        self.lang_var = tk.StringVar(value="Auto-detect")
        ttk.Combobox(row, textvariable=self.lang_var, values=list(cap.LANGS), state="readonly",
                     width=18).pack(side="left", padx=(6, 16))
        ttk.Label(row, text="Model", style="Card.TLabel").pack(side="left")
        self.model_var = tk.StringVar(value="base")
        ttk.Combobox(row, textvariable=self.model_var, values=["tiny", "base", "small", "medium", "large-v3"],
                     state="readonly", width=9).pack(side="left", padx=(6, 16))
        ttk.Label(row, text="Words at a time", style="Card.TLabel").pack(side="left")
        self.per_var = tk.StringVar(value="3")
        ttk.Combobox(row, textvariable=self.per_var, values=["1", "2", "3", "4", "5"],
                     state="readonly", width=4).pack(side="left", padx=(6, 16))
        self.upper_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(row, text="UPPERCASE", variable=self.upper_var).pack(side="left")

        self.caption_y_var = tk.DoubleVar(value=float(saved.get("caption_y", 80.0)))
        pick = ttk.Frame(card, style="Card.TFrame")
        pick.pack(fill="x", pady=(12, 0))
        cap.position_picker(pick, tk, self.caption_y_var, width=178).pack(side="left")
        side = ttk.Frame(pick, style="Card.TFrame")
        side.pack(side="left", fill="x", expand=True, padx=(16, 0), anchor="n")
        ttk.Label(side, text="Where should the captions sit?", style="Head.TLabel").pack(anchor="w")
        ttk.Label(side, text="Click the preview. The yellow band becomes the caption centre. "
                             "Keep it above the bottom 15% so TikTok's buttons do not cover it.",
                  style="Card.Hint.TLabel", wraplength=500, justify="left").pack(anchor="w", pady=(6, 0))
        self.caption_y_lbl = ttk.Label(side, text="", style="Card.TLabel")
        self.caption_y_lbl.pack(anchor="w", pady=(12, 0))

        def show_cap_pos(*_):
            try:
                p = max(4.0, min(96.0, float(self.caption_y_var.get())))
            except (TypeError, ValueError):
                p = 80.0
            self.caption_y_lbl.configure(text=f"Caption centre: {p:.0f}% from the top")
        self.caption_y_var.trace_add("write", show_cap_pos)
        show_cap_pos()
        ttk.Label(card, text="Videos are made vertical first if needed.",
                  style="Card.Hint.TLabel").pack(anchor="w", pady=(10, 0))

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 10))
        ttk.Button(card, text="Caption selected", style="Accent.TButton",
                   command=lambda: self.on_caption(False)).pack(side="left")
        ttk.Button(card, text="Caption all", command=lambda: self.on_caption(True)).pack(side="left", padx=8)
        self.caption_overwrite_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(card, text="Re-caption existing videos (overwrite)",
                        variable=self.caption_overwrite_var).pack(side="left", padx=(8, 0))
        ttk.Label(card, text="Saved as <name>_vertical_captioned.mp4.",
                  style="Card.Hint.TLabel").pack(side="right")

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="both", expand=True)
        ttk.Label(card, text="Project videos", style="Head.TLabel").pack(anchor="w")
        self.caps_tree = ttk.Treeview(card, columns=("name", "status"), show="headings",
                                      selectmode="extended", height=10)
        self.caps_tree.heading("name", text="Video")
        self.caps_tree.heading("status", text="Stage")
        self.caps_tree.column("name", width=400)
        self.caps_tree.column("status", width=110, anchor="center")
        self.caps_tree.pack(fill="both", expand=True, pady=(8, 0))

    def on_caption(self, every):
        from tkinter import messagebox
        look = self.look_options()
        if look is None:
            return
        caps = self.caption_options()
        if every:
            targets = list(self.items)
        else:
            targets = self._sel_items(self.caps_tree)
        if not targets:
            messagebox.showinfo("Clip Studio Pro", "Select a video in the project list first.")
            return
        overwrite = bool(self.caption_overwrite_var.get())
        self.job("Adding captions...", lambda log: self._caption_worker(targets, look, caps, overwrite, log))

    def _caption_worker(self, targets, look, caps, overwrite, log):
        made = 0
        for n, it in enumerate(targets, 1):
            log(f"Video {n}/{len(targets)}: {it['name']}")
            raw = it["raw"]
            if not os.path.exists(raw):
                log("   file missing, skipping.")
                continue
            try:
                if os.path.exists(captioned_of(raw)) and not overwrite:
                    log("   already captioned.")
                    made += 1
                else:
                    src = vertical_of(raw) if os.path.exists(vertical_of(raw)) else None
                    if src is None:
                        log("   making it vertical first...")
                        src = vertical_one(raw, look["layout"], look["auto"], look["manual"], log, self.cache)
                    caption_one(src, caps["model"], caps["lang"], caps["per"], caps["upper"], log,
                                y_pct=caps["y"], overwrite=overwrite)
                    made += 1
            except Exception as e:
                log("   ERROR: " + str(e))
            self.prog(n * 100 // len(targets))
        log(f"Done. {made} video(s) have captions.")

    # ---- page 4: Auto hook ----
    def build_hook(self, page):
        tk, ttk = self.tk, self.ttk
        F, P = self.F, PALETTE
        saved = ca.load_settings()

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 10))
        ttk.Label(card, text="The first two seconds do the work", style="Head.TLabel").pack(anchor="w")
        ttk.Label(card, text="Zoom into the streamer's reaction, point an arrow at it, hit a green ding, "
                             "then cut into the full clip with a camera shutter and a white flash.",
                  style="Card.Hint.TLabel", wraplength=760, justify="left").pack(anchor="w", pady=(4, 0))
        if not hasattr(self, "auto_hook_var"):
            self.auto_hook_var = tk.BooleanVar(value=bool(saved.get("auto_hook", True)))
        ttk.Checkbutton(card, text="Add the hook after captions automatically (one-click downloads)",
                        variable=self.auto_hook_var).pack(anchor="w", pady=(10, 6))
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x")
        self.hook_dur_var = tk.StringVar(value=str(saved.get("hook_duration", he.DEFAULTS["duration"])))
        self.hook_arrow_var = tk.BooleanVar(value=bool(saved.get("hook_arrow", True)))
        self.hook_face_var = tk.BooleanVar(value=bool(saved.get("hook_facecam", True)))
        ttk.Label(row, text="Hook length (s)", style="Card.TLabel").pack(side="left")
        ttk.Entry(row, textvariable=self.hook_dur_var, width=6).pack(side="left", padx=(6, 16))
        ttk.Checkbutton(row, text="Bouncy arrow", variable=self.hook_arrow_var).pack(side="left", padx=(0, 14))
        ttk.Checkbutton(row, text="Auto facecam zoom", variable=self.hook_face_var).pack(side="left")

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 10))
        head = ttk.Frame(card, style="Card.TFrame")
        head.pack(fill="x")
        ttk.Label(head, text="Hook one or all videos", style="Head.TLabel").pack(side="left")
        self.hook_overwrite_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(head, text="Rebuild existing hooks", variable=self.hook_overwrite_var).pack(side="right")
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x", pady=(8, 0))
        ttk.Label(row, text="Reaction peak (s into the clip, blank = middle)", style="Card.TLabel").pack(side="left")
        self.hook_peak_var = tk.StringVar()
        ttk.Entry(row, textvariable=self.hook_peak_var, width=10).pack(side="left", padx=(6, 16))
        ttk.Button(row, text="Preview hook", command=self.on_hook_preview).pack(side="left")
        ttk.Button(row, text="Add hook selected", style="Accent.TButton",
                   command=lambda: self.on_hook_apply(False)).pack(side="left", padx=8)
        ttk.Button(row, text="Add hook to all", command=lambda: self.on_hook_apply(True)).pack(side="left")
        ttk.Button(row, text="Open result", command=self.on_hook_open).pack(side="right")
        ttk.Label(card, text="The hook uses the captioned version when it exists, otherwise the vertical "
                             "version; if only the raw clip exists it is made vertical first. Saved as <name>_hook.mp4.",
                  style="Card.Hint.TLabel", wraplength=760, justify="left").pack(anchor="w", pady=(8, 0))

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="both", expand=True)
        body = ttk.Frame(card, style="Card.TFrame")
        body.pack(fill="both", expand=True)
        left = ttk.Frame(body, style="Card.TFrame")
        left.pack(side="left", fill="both", expand=True)
        ttk.Label(left, text="Project videos", style="Head.TLabel").pack(anchor="w")
        self.hook_tree = ttk.Treeview(left, columns=("name", "stage", "hook"), show="headings",
                                      selectmode="browse", height=10)
        for c, w, t, a in (("name", 390, "Video", "w"), ("stage", 110, "Stage", "center"),
                           ("hook", 100, "Hook", "center")):
            self.hook_tree.heading(c, text=t)
            self.hook_tree.column(c, width=w, anchor=a)
        self.hook_tree.pack(fill="both", expand=True, pady=(8, 0))
        self.hook_tree.bind("<<TreeviewSelect>>", lambda e: self._hook_selected())

        side = ttk.Frame(body, style="Card.TFrame")
        side.pack(side="left", fill="y", padx=(14, 0))
        ttk.Label(side, text="Preview", style="Head.TLabel").pack(anchor="w")
        frame = tk.Frame(side, bg=P["entry"], width=270, height=480)
        frame.pack(pady=(8, 0))
        frame.pack_propagate(False)
        self.hook_img = tk.Label(frame, bg=P["entry"], fg=P["muted"],
                                 text="Select a video, then\npress Preview hook.",
                                 font=(F["fam"], 9), justify="center")
        self.hook_img.pack(fill="both", expand=True)
        self.hook_note = ttk.Label(side, text="Preview shows the hook reaction frame.",
                                   style="Card.Hint.TLabel", wraplength=264, justify="left")
        self.hook_note.pack(anchor="w", pady=(6, 0))

    def _fill_hook_tree(self):
        tree = self.hook_tree
        sel = set(tree.selection())
        tree.delete(*tree.get_children())
        for i, it in enumerate(self.items):
            h = hook_of(it.get("raw") or "")
            tree.insert("", "end", iid=str(i),
                        values=(it["name"], stage_of(it),
                                "ready" if h and os.path.exists(h) else ""))
        keep = [s for s in sel if tree.exists(s)]
        if keep:
            tree.selection_set(keep)
        elif self.items and not tree.selection():
            tree.selection_set("0")
        self._hook_selected()

    def _hook_item(self):
        sel = self.hook_tree.selection()
        if not sel:
            return None
        try:
            i = int(sel[0])
        except ValueError:
            return None
        return self.items[i] if 0 <= i < len(self.items) else None

    def _hook_selected(self):
        it = self._hook_item()
        if not it:
            self.hook_peak_var.set("")
            self.hook_note.configure(text="Preview shows the hook reaction frame.")
            return
        p = item_peak(it)
        self.hook_peak_var.set("" if p is None else f"{p:.2f}")
        h = hook_of(it.get("raw") or "")
        if h and os.path.exists(h):
            self.hook_note.configure(text=f"Hook ready: {os.path.basename(h)}")
        else:
            self.hook_note.configure(text="No hook yet. Preview it, then add it.")

    def _hook_peak(self, it=None):
        text = self.hook_peak_var.get().strip()
        if not text:
            return item_peak(it) if it else None
        t = fx.parse_time(text)
        if t is None:
            raise ValueError("Type the reaction peak as 12.5, 0:12.5 or 00:01:02.5, or leave it blank.")
        return t

    def _save_hook_settings(self, opts):
        saved = ca.load_settings()
        saved["auto_hook"] = bool(self.auto_hook_var.get())
        saved["hook_duration"] = opts["duration"]
        saved["hook_arrow"] = bool(opts["arrow"])
        saved["hook_facecam"] = bool(opts["facecam"])
        ca.save_settings(saved)

    def on_hook_preview(self):
        from tkinter import messagebox
        it = self._hook_item()
        if not it:
            messagebox.showinfo("Clip Studio Pro", "Select a video in the project list first.")
            return
        raw = it.get("raw") or ""
        if not os.path.exists(raw):
            messagebox.showerror("Clip Studio Pro", "That file is missing:\n" + raw)
            return
        try:
            peak = self._hook_peak(it)
        except ValueError as e:
            messagebox.showerror("Clip Studio Pro", str(e))
            return
        opts = self.hook_options()
        self.job("Making a hook preview...", lambda log: self._hook_preview_worker(raw, peak, opts, log))

    def _hook_preview_worker(self, raw, peak, opts, log):
        tmp = tempfile.mkdtemp(prefix="clip_studio_hook_preview_", dir=WORK)
        try:
            intro = os.path.join(tmp, "intro.mp4")
            png = os.path.join(WORK, "hook_preview.png")
            if os.path.exists(png):
                os.remove(png)
            he.build_hook_intro(raw, intro, opts, log, box=self.cache.get(raw), peak=peak)
            if la.run(["ffmpeg", "-y", "-nostats", "-ss", "0.5", "-i", intro,
                       "-frames:v", "1", png], log) != 0 or not os.path.exists(png):
                raise RuntimeError("Could not save the hook preview frame.")
            self.q.put(lambda: self._show_hook_preview(png, os.path.basename(raw)))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _show_hook_preview(self, png, name):
        try:
            img = self.tk.PhotoImage(file=png)
        except Exception as e:
            self.log("Could not show the hook preview: " + str(e))
            return
        k = max(1, -(-img.width() // 270), -(-img.height() // 480))
        if k > 1:
            img = img.subsample(k)
        self.hook_photo = img
        self.hook_img.configure(image=img, text="")
        self.hook_note.configure(text="Hook preview for " + name + " (the arrow bounces in the video).")

    def on_hook_apply(self, every):
        from tkinter import messagebox
        if every:
            targets = list(self.items)
        else:
            it = self._hook_item()
            targets = [it] if it else []
        targets = [it for it in targets if it and os.path.exists(it.get("raw") or "")]
        if not targets:
            messagebox.showinfo("Clip Studio Pro", "Select a video with its raw clip on disk first.")
            return
        if not every:
            try:
                p = self._hook_peak(targets[0])
            except ValueError as e:
                messagebox.showerror("Clip Studio Pro", str(e))
                return
            targets[0]["peak"] = peak_value(p)
        look = self.look_options()
        if look is None:
            return
        opts = self.hook_options()
        self._save_hook_settings(opts)
        overwrite = bool(self.hook_overwrite_var.get())
        self.job(f"Adding hooks to {len(targets)} video(s)...",
                 lambda log: self._hook_worker(targets, look, opts, overwrite, log))

    def _hook_worker(self, targets, look, opts, overwrite, log):
        made = []
        for n, it in enumerate(targets, 1):
            log(f"Video {n}/{len(targets)}: {it['name']}")
            raw = it["raw"]
            try:
                src = hook_source_of(it)
                if not src or not os.path.exists(src):
                    raise RuntimeError("the source file is missing")
                if src != captioned_of(raw) and src != vertical_of(raw):
                    log("   making it vertical first...")
                    src = vertical_one(raw, look["layout"], look["auto"], look["manual"], log, self.cache)
                dst = he.hook_one(raw, src, opts, log, box=self.cache.get(raw),
                                  peak=item_peak(it), overwrite=overwrite)
                it["hook"] = dst
                made.append(dst)
            except Exception as e:
                log("   ERROR: " + str(e))
            self.prog(n * 100 // len(targets))
        self.q.put(lambda: self._after_hook(made))

    def _after_hook(self, made):
        save_project(self.items)
        self.refresh_all()
        if made:
            self.log(f"Done. {len(made)} hook(s) ready. Last: {os.path.basename(made[-1])}")
        else:
            self.log("No hooks were made.")

    def on_hook_open(self):
        from tkinter import messagebox
        it = self._hook_item()
        path = ""
        if it:
            path = str(it.get("hook") or "") or hook_of(it.get("raw") or "")
        if path and os.path.exists(path):
            if os.name == "nt":
                os.startfile(path)
            else:
                self.log("Result: " + path)
        else:
            messagebox.showinfo("Clip Studio Pro", "No hook yet. Press Add hook first.")


    # ---- page 5: Effects ----
    def build_fx(self, page):
        tk, ttk = self.tk, self.ttk
        F, P = self.F, PALETTE

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 10))
        head = ttk.Frame(card, style="Card.TFrame")
        head.pack(fill="x")
        ttk.Label(head, text="Project videos", style="Head.TLabel").pack(side="left")
        self.fx_count = ttk.Label(head, text="0 video(s)", style="Card.Hint.TLabel")
        self.fx_count.pack(side="right")
        self.fx_tree = ttk.Treeview(card, columns=("name", "stage", "events"), show="headings",
                                    selectmode="browse", height=7)
        self.fx_tree.heading("name", text="Video")
        self.fx_tree.heading("stage", text="Stage")
        self.fx_tree.heading("events", text="Effects")
        self.fx_tree.column("name", width=380)
        self.fx_tree.column("stage", width=110, anchor="center")
        self.fx_tree.column("events", width=110, anchor="center")
        self.fx_tree.pack(fill="x", pady=(8, 0))
        self.fx_tree.bind("<<TreeviewSelect>>", lambda e: self._fx_selected())
        ttk.Label(card, text="Effects use the hook (or captioned/vertical) version as the base, so do this last. "
                             "Event times are yours to choose; the one-click pipeline cannot place them.",
                  style="Card.Hint.TLabel").pack(anchor="w", pady=(6, 0))

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 10))
        head = ttk.Frame(card, style="Card.TFrame")
        head.pack(fill="x")
        ttk.Label(head, text="Add an effect at a timestamp", style="Head.TLabel").pack(side="left")
        self.fx_video_lbl = ttk.Label(head, text="No video selected", style="Card.TLabel",
                                      font=(F["fam"], 11, "bold"))
        self.fx_video_lbl.pack(side="right")
        self.fx_info_lbl = ttk.Label(card, text="Pick a video above.", style="Card.Hint.TLabel")
        self.fx_info_lbl.pack(anchor="w", pady=(2, 0))
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x", pady=(8, 0))
        ttk.Label(row, text="Time", style="Card.TLabel").pack(side="left")
        self.fx_time_var = tk.StringVar()
        ttk.Entry(row, textvariable=self.fx_time_var, width=12).pack(side="left", padx=(6, 14))
        self.fx_kind_var = tk.StringVar(value="Ding (green flash)")
        ttk.Combobox(row, textvariable=self.fx_kind_var, values=list(FX_KINDS), state="readonly",
                     width=28).pack(side="left")
        ttk.Button(row, text="Add event", style="Accent.TButton", command=self.on_fx_add).pack(side="left", padx=8)
        ttk.Label(card, text="Use 12.5, 0:12.5 or 00:01:02.5. Events are saved with the project.",
                  style="Card.Hint.TLabel").pack(anchor="w", pady=(6, 0))
        self.fx_events_tree = ttk.Treeview(card, columns=("n", "time", "effect"), show="headings",
                                           height=6, selectmode="extended")
        for c, w, t, a in (("n", 44, "#", "center"), ("time", 120, "Time", "center"),
                           ("effect", 260, "Effect", "w")):
            self.fx_events_tree.heading(c, text=t)
            self.fx_events_tree.column(c, width=w, anchor=a)
        self.fx_events_tree.pack(fill="x", pady=(8, 6))
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x")
        ttk.Button(row, text="Remove selected", command=self.on_fx_remove).pack(side="left")
        ttk.Button(row, text="Clear events", command=self.on_fx_clear).pack(side="left", padx=6)
        self.fx_ev_count = ttk.Label(row, text="0 event(s)", style="Card.Hint.TLabel")
        self.fx_ev_count.pack(side="right")

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 10))
        ttk.Label(card, text="Preview and render", style="Head.TLabel").pack(anchor="w")
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x", pady=(8, 6))
        ttk.Button(row, text="Preview selected event", command=self.on_fx_preview).pack(side="left")
        ttk.Button(row, text="Apply to selected", style="Accent.TButton",
                   command=lambda: self.on_fx_apply(False)).pack(side="left", padx=8)
        ttk.Button(row, text="Apply all with events", command=lambda: self.on_fx_apply(True)).pack(side="left")
        ttk.Button(row, text="Open result", command=self.on_fx_open).pack(side="right")
        self.fx_img = tk.Label(card, bg=P["entry"], fg=P["muted"],
                               text="Preview shows the actual flash frame at the chosen moment.",
                               font=(F["fam"], 9), justify="center")
        self.fx_img.pack(pady=8)
        self.fx_note = ttk.Label(card, text="", style="Card.Hint.TLabel", wraplength=690, justify="left")
        self.fx_note.pack(anchor="w")
        ttk.Label(card, text="Saved as <name>_fx.mp4 next to the raw clip. Applying again replaces that file. "
                             "Recommended order: vertical -> captions -> hook -> effects -> post.",
                  style="Card.Hint.TLabel", wraplength=690).pack(anchor="w", pady=(8, 0))

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="x")
        ttk.Label(card, text="Effect settings", style="Head.TLabel").grid(row=0, column=0, columnspan=4, sticky="w")
        opts = fx.load_opts()
        self.fx_sound_map = self._fx_sound_map(opts)
        self.fx_fd_var = tk.StringVar(value=str(opts["ding"]["flash_ms"]))
        self.fx_fs_var = tk.StringVar(value=str(opts["shutter"]["flash_ms"]))
        self.fx_vd_var = tk.StringVar(value=str(opts["ding"]["volume"]))
        self.fx_vs_var = tk.StringVar(value=str(opts["shutter"]["volume"]))
        self.fx_ad_var = tk.StringVar(value=str(opts["ding"]["alpha"]))
        self.fx_as_var = tk.StringVar(value=str(opts["shutter"]["alpha"]))
        self.fx_ding_snd_var = tk.StringVar(value=self._fx_label_for(opts["ding"]["file"]))
        self.fx_shutter_snd_var = tk.StringVar(value=self._fx_label_for(opts["shutter"]["file"]))
        ttk.Label(card, text="Ding flash (ms)", style="Card.TLabel").grid(row=1, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(card, textvariable=self.fx_fd_var, width=8).grid(row=1, column=1, sticky="w",
                                                                   padx=(6, 18), pady=(8, 0))
        ttk.Label(card, text="Shutter flash (ms)", style="Card.TLabel").grid(row=1, column=2, sticky="w", pady=(8, 0))
        ttk.Entry(card, textvariable=self.fx_fs_var, width=8).grid(row=1, column=3, sticky="w",
                                                                   padx=(6, 0), pady=(8, 0))
        ttk.Label(card, text="Ding volume", style="Card.TLabel").grid(row=2, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(card, textvariable=self.fx_vd_var, width=8).grid(row=2, column=1, sticky="w",
                                                                   padx=(6, 18), pady=(6, 0))
        ttk.Label(card, text="Shutter volume", style="Card.TLabel").grid(row=2, column=2, sticky="w", pady=(6, 0))
        ttk.Entry(card, textvariable=self.fx_vs_var, width=8).grid(row=2, column=3, sticky="w",
                                                                   padx=(6, 0), pady=(6, 0))
        ttk.Label(card, text="Green opacity (0-1)", style="Card.TLabel").grid(row=3, column=0, sticky="w",
                                                                             pady=(6, 0))
        ttk.Entry(card, textvariable=self.fx_ad_var, width=8).grid(row=3, column=1, sticky="w",
                                                                   padx=(6, 18), pady=(6, 0))
        ttk.Label(card, text="White opacity (0-1)", style="Card.TLabel").grid(row=3, column=2, sticky="w",
                                                                             pady=(6, 0))
        ttk.Entry(card, textvariable=self.fx_as_var, width=8).grid(row=3, column=3, sticky="w",
                                                                   padx=(6, 0), pady=(6, 0))
        ttk.Label(card, text="Ding sound", style="Card.TLabel").grid(row=4, column=0, sticky="w", pady=(8, 0))
        ttk.Combobox(card, textvariable=self.fx_ding_snd_var, values=list(self.fx_sound_map),
                     state="readonly", width=24).grid(row=4, column=1, columnspan=2, sticky="w",
                                                      padx=(6, 0), pady=(8, 0))
        ttk.Label(card, text="Shutter sound", style="Card.TLabel").grid(row=5, column=0, sticky="w", pady=(6, 0))
        ttk.Combobox(card, textvariable=self.fx_shutter_snd_var, values=list(self.fx_sound_map),
                     state="readonly", width=24).grid(row=5, column=1, columnspan=2, sticky="w",
                                                      padx=(6, 0), pady=(6, 0))
        row = ttk.Frame(card, style="Card.TFrame")
        row.grid(row=6, column=0, columnspan=4, sticky="w", pady=(10, 0))
        ttk.Button(row, text="Reset defaults", command=self.on_fx_reset).pack(side="left")
        ttk.Label(row, text="Sounds are CC0 downloads (no attribution needed). Shared with effects_app.py.",
                  style="Card.Hint.TLabel").pack(side="left", padx=10)

    def _fx_sound_map(self, opts):
        out = {FX_BUILTIN: ""}
        try:
            for name in sorted(os.listdir(fx.SFX_DIR)):
                if name.lower().endswith((".wav", ".mp3", ".ogg", ".m4a", ".aiff", ".aif", ".flac")):
                    out[name] = os.path.join(fx.SFX_DIR, name)
        except OSError:
            pass
        for kind in ("ding", "shutter"):
            p = str((opts.get(kind) or {}).get("file") or "")
            if p and os.path.exists(p) and os.path.basename(p) not in out:
                out["Custom: " + os.path.basename(p)] = p
        return out

    def _fx_label_for(self, path):
        if not path:
            return FX_BUILTIN
        for label, p in self.fx_sound_map.items():
            if p and os.path.normcase(os.path.abspath(p)) == os.path.normcase(os.path.abspath(path)):
                return label
        return "Custom: " + os.path.basename(path)

    def _fx_duration(self, path):
        k = os.path.normcase(os.path.abspath(path))
        if k not in self.fx_durs:
            self.fx_durs[k] = fx.probe_duration(path) if os.path.exists(path) else 0.0
        return self.fx_durs[k]

    def _fx_item(self):
        sel = self.fx_tree.selection()
        if not sel:
            return None
        try:
            i = int(sel[0])
        except ValueError:
            return None
        return self.items[i] if 0 <= i < len(self.items) else None

    def _fill_fx_tree(self):
        tree = self.fx_tree
        sel = set(tree.selection())
        tree.delete(*tree.get_children())
        for i, it in enumerate(self.items):
            evs = fx.clean_events(it.get("fx_events") or [])
            tree.insert("", "end", iid=str(i),
                        values=(it["name"], stage_of(it), f"{len(evs)} event(s)" if evs else ""))
        keep = [s for s in sel if tree.exists(s)]
        if keep:
            tree.selection_set(keep)
        elif self.items and not tree.selection():
            tree.selection_set("0")
        self.fx_count.configure(text=f"{len(self.items)} video(s)")
        self._fx_selected()

    def _fx_selected(self):
        it = self._fx_item()
        if not it:
            self.fx_current = None
            self.fx_video_lbl.configure(text="No video selected")
            self.fx_info_lbl.configure(text="Pick a video above.")
            self._fx_clear_preview()
            self._fx_fill_events(None)
            return
        changed = it.get("raw") != self.fx_current
        self.fx_current = it.get("raw")
        if changed:
            self._fx_clear_preview()
        src = fx_source_of(it)
        self.fx_video_lbl.configure(text=it["name"])
        if src and os.path.exists(src):
            dur = self._fx_duration(src)
            span = fx.fmt_time(dur) if dur else "unknown"
            self.fx_info_lbl.configure(text=f"{span}   ·   {os.path.basename(src)}")
        else:
            self.fx_info_lbl.configure(text="File is missing: " + (it.get("raw") or ""))
        self._fx_fill_events(it)

    def _fx_fill_events(self, it, select=None):
        tree = self.fx_events_tree
        tree.delete(*tree.get_children())
        evs = fx.clean_events(it.get("fx_events") or []) if it else []
        for i, ev in enumerate(evs):
            tree.insert("", "end", iid=str(i),
                        values=(i + 1, fx.fmt_time(ev["t"]),
                                "Ding" if ev["kind"] == "ding" else "Camera shutter"))
        if evs:
            i = 0 if select is None else max(0, min(int(select), len(evs) - 1))
            tree.selection_set(str(i))
        self.fx_ev_count.configure(text=f"{len(evs)} event(s)")

    def on_fx_add(self):
        from tkinter import messagebox
        it = self._fx_item()
        if not it:
            messagebox.showinfo("Clip Studio Pro", "Select a video in the project list first.")
            return
        src = fx_source_of(it)
        if not src or not os.path.exists(src):
            messagebox.showerror("Clip Studio Pro", "That file is missing:\n" + (it.get("raw") or ""))
            return
        t = fx.parse_time(self.fx_time_var.get())
        if t is None:
            messagebox.showerror("Clip Studio Pro", "Type the timestamp as 12.5, 0:12.5 or 00:01:02.5.")
            return
        dur = self._fx_duration(src)
        if dur and t >= dur - 0.02:
            messagebox.showerror("Clip Studio Pro",
                                 f"That time is past the end of the video ({fx.fmt_time(dur)}).")
            return
        kind = FX_KINDS.get(self.fx_kind_var.get(), "ding")
        events = fx.clean_events(list(it.get("fx_events") or []) + [{"t": t, "kind": kind}], dur or None)
        it["fx_events"] = events
        save_project(self.items)
        idx = next((i for i, e in enumerate(events) if abs(e["t"] - t) < 0.005 and e["kind"] == kind), 0)
        self._fill_fx_tree()
        self._fx_fill_events(it, select=idx)
        self.log(f"Added {kind} at {fx.fmt_time(t)} to {it['name']}.")

    def on_fx_remove(self):
        it = self._fx_item()
        if not it:
            return
        picks = {int(i) for i in self.fx_events_tree.selection()}
        if not picks:
            self.log("Select an event in the table first.")
            return
        events = [e for i, e in enumerate(it.get("fx_events") or []) if i not in picks]
        it["fx_events"] = fx.clean_events(events)
        save_project(self.items)
        self._fill_fx_tree()
        self.log(f"Removed {len(picks)} event(s) from {it['name']}.")

    def on_fx_clear(self):
        from tkinter import messagebox
        it = self._fx_item()
        if not it or not fx.clean_events(it.get("fx_events") or []):
            return
        if not messagebox.askyesno("Clip Studio Pro", "Remove every effect event from this video?"):
            return
        it["fx_events"] = []
        save_project(self.items)
        self._fill_fx_tree()
        self.log("Cleared the effect events for " + it["name"] + ".")

    def _fx_opts(self):
        opts = fx.load_opts()
        opts["ding"]["flash_ms"] = self._num(self.fx_fd_var.get(), opts["ding"]["flash_ms"])
        opts["shutter"]["flash_ms"] = self._num(self.fx_fs_var.get(), opts["shutter"]["flash_ms"])
        opts["ding"]["volume"] = self._num(self.fx_vd_var.get(), opts["ding"]["volume"])
        opts["shutter"]["volume"] = self._num(self.fx_vs_var.get(), opts["shutter"]["volume"])
        opts["ding"]["alpha"] = self._num(self.fx_ad_var.get(), opts["ding"]["alpha"])
        opts["shutter"]["alpha"] = self._num(self.fx_as_var.get(), opts["shutter"]["alpha"])
        opts["ding"]["file"] = self.fx_sound_map.get(self.fx_ding_snd_var.get(), "")
        opts["shutter"]["file"] = self.fx_sound_map.get(self.fx_shutter_snd_var.get(), "")
        return fx.save_opts(opts)

    @staticmethod
    def _num(text, fallback):
        try:
            return float(str(text).strip())
        except ValueError:
            return fallback

    def on_fx_reset(self):
        o = fx.normalize_opts(fx.DEFAULTS)
        self.fx_fd_var.set(str(o["ding"]["flash_ms"]))
        self.fx_fs_var.set(str(o["shutter"]["flash_ms"]))
        self.fx_vd_var.set(str(o["ding"]["volume"]))
        self.fx_vs_var.set(str(o["shutter"]["volume"]))
        self.fx_ad_var.set(str(o["ding"]["alpha"]))
        self.fx_as_var.set(str(o["shutter"]["alpha"]))
        self.fx_ding_snd_var.set(FX_BUILTIN)
        self.fx_shutter_snd_var.set(FX_BUILTIN)
        self._fx_opts()
        self.log("Effect settings reset to the defaults.")

    def _fx_clear_preview(self):
        self.fx_img.configure(image="", text="Preview shows the actual flash frame at the chosen moment.")
        self.fx_photo = None
        self.fx_note.configure(text="")

    def on_fx_preview(self):
        from tkinter import messagebox
        it = self._fx_item()
        if not it:
            messagebox.showinfo("Clip Studio Pro", "Select a video in the project list first.")
            return
        evs = fx.clean_events(it.get("fx_events") or [])
        if not evs:
            messagebox.showinfo("Clip Studio Pro", "Add an event first.")
            return
        src = fx_source_of(it)
        if not src or not os.path.exists(src):
            messagebox.showerror("Clip Studio Pro", "That file is missing:\n" + (it.get("raw") or ""))
            return
        sel = self.fx_events_tree.selection()
        i = int(sel[0]) if sel else 0
        ev = evs[max(0, min(i, len(evs) - 1))]
        opts = self._fx_opts()
        name = it["name"]
        self.job("Making an effects preview...", lambda log: self._fx_preview_worker(src, name, ev, opts, log))

    def _fx_preview_worker(self, src, name, ev, opts, log):
        png = os.path.join(tempfile.gettempdir(), "clip_studio_pro_fx_" + str(int(time.time() * 1000)) + ".png")
        out = fx.preview_frame(src, ev["t"], ev["kind"], opts, out_png=png, log=log)
        self.q.put(lambda: self._show_fx_preview(out, name, ev))

    def _show_fx_preview(self, png, name, ev):
        try:
            img = self.tk.PhotoImage(file=png)
        except Exception as e:
            self.log("Could not show the preview: " + str(e))
            return
        k = max(1, -(-img.width() // 320), -(-img.height() // 480))
        if k > 1:
            img = img.subsample(k)
        self.fx_photo = img
        self.fx_img.configure(image=img, text="")
        label = "Ding" if ev["kind"] == "ding" else "Camera shutter"
        self.fx_note.configure(text=f"{label} at {fx.fmt_time(ev['t'])} in {name} — "
                                    "this is a frame from the middle of the flash.")
        if self.fx_preview_png and self.fx_preview_png != png and os.path.exists(self.fx_preview_png):
            try:
                os.remove(self.fx_preview_png)
            except OSError:
                pass
        self.fx_preview_png = png

    def on_fx_apply(self, every):
        from tkinter import messagebox
        if every:
            items = list(self.items)
        else:
            it = self._fx_item()
            items = [it] if it else []
        pairs = [(it, fx.clean_events(it.get("fx_events") or [])) for it in items]
        pairs = [(it, evs) for it, evs in pairs if evs]
        if not pairs:
            messagebox.showinfo("Clip Studio Pro",
                                "No events yet. Add a timestamp and effect first."
                                if every else "Select a video that already has events first.")
            return
        opts = self._fx_opts()
        self.job(f"Applying effects to {len(pairs)} video(s)...",
                 lambda log: self._fx_worker(pairs, opts, log))

    def _fx_worker(self, pairs, opts, log):
        made = []
        for n, (it, events) in enumerate(pairs, 1):
            log(f"Video {n}/{len(pairs)}: {it['name']}")
            src = fx_source_of(it)
            if not src or not os.path.exists(src):
                log("   file missing, skipping.")
            else:
                try:
                    dst = fx.default_dst(it["raw"])
                    fx.apply(src, dst, events, opts, log)
                    it["fx"] = dst
                    made.append(dst)
                except Exception as e:
                    log("   ERROR: " + str(e))
            self.prog(n * 100 // len(pairs))
        self.q.put(lambda: self._after_fx(made))

    def _after_fx(self, made):
        if made:
            save_project(self.items)
            self.last_fx_out = made[-1]
            self.log(f"Done. {len(made)} video(s) now have effects. Last: {os.path.basename(made[-1])}")
        else:
            self.log("Nothing was rendered.")

    def on_fx_open(self):
        from tkinter import messagebox
        path = self.last_fx_out
        if not path or not os.path.exists(path):
            it = self._fx_item()
            path = fx_output_of(it) if it else ""
        if path and os.path.exists(path):
            if os.name == "nt":
                os.startfile(path)
            else:
                self.log("Result: " + path)
        else:
            messagebox.showinfo("Clip Studio Pro", "No rendered video yet. Press Apply first.")


    # ---- page 5: Post to YouTube ----
    def build_post(self, page):
        ttk = self.ttk
        F, P = self.F, PALETTE
        tk = self.tk

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 10))
        ttk.Label(card, text="YouTube account", style="Head.TLabel").pack(anchor="w")
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x", pady=(8, 0))
        self.acct_lbl = ttk.Label(row, text="Checking...", style="Card.TLabel")
        self.acct_lbl.pack(side="left")
        ttk.Button(row, text="Link YouTube", command=self.on_link).pack(side="right")
        ttk.Button(row, text="Unlink", command=self.on_unlink).pack(side="right", padx=6)
        ttk.Label(card, text="Choose your Google OAuth 'Desktop app' JSON file when linking. "
                             "The login is kept in Windows Credential Manager.",
                  style="Card.Hint.TLabel").pack(anchor="w", pady=(8, 0))

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="both", expand=True, pady=(0, 10))
        ttk.Label(card, text="Choose the video to post", style="Head.TLabel").pack(anchor="w")
        self.post_tree = ttk.Treeview(card, columns=("name", "status"), show="headings",
                                      selectmode="browse", height=6)
        self.post_tree.heading("name", text="Video")
        self.post_tree.heading("status", text="Stage")
        self.post_tree.column("name", width=400)
        self.post_tree.column("status", width=110, anchor="center")
        self.post_tree.pack(fill="both", expand=True, pady=(8, 0))
        self.post_tree.bind("<<TreeviewSelect>>", lambda e: self._post_selected())

        card = ttk.Frame(page, style="Card.TFrame", padding=14)
        card.pack(fill="x")
        form = ttk.Frame(card, style="Card.TFrame")
        form.pack(fill="x")
        ttk.Label(form, text="Title", style="Card.TLabel").grid(row=0, column=0, sticky="w")
        self.title_var = tk.StringVar()
        ttk.Entry(form, textvariable=self.title_var).grid(row=0, column=1, columnspan=3,
                                                         sticky="ew", padx=(8, 0), pady=3)
        ttk.Label(form, text="Caption", style="Card.TLabel").grid(row=1, column=0, sticky="nw", pady=3)
        self.caption_txt = tk.Text(form, height=3, bg=P["entry"], fg=P["text"], insertbackground=P["text"],
                                   relief="flat", bd=0, wrap="word", font=(F["base"][0], 9))
        self.caption_txt.grid(row=1, column=1, columnspan=3, sticky="ew", padx=(8, 0), pady=3)
        form.columnconfigure(1, weight=1)
        form.columnconfigure(2, weight=1)
        ttk.Label(form, text="Privacy", style="Card.TLabel").grid(row=2, column=0, sticky="w", pady=(6, 0))
        self.privacy_var = tk.StringVar(value="public")
        ttk.Combobox(form, textvariable=self.privacy_var, values=["public", "unlisted", "private"],
                     state="readonly", width=10).grid(row=2, column=1, sticky="w", padx=(8, 0), pady=(6, 0))
        self.shorts_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(form, text="Add #Shorts", variable=self.shorts_var).grid(
            row=2, column=2, sticky="w", pady=(6, 0))
        flags = ttk.Frame(form, style="Card.TFrame")
        flags.grid(row=3, column=0, columnspan=4, sticky="w", pady=(6, 0))
        self.synthetic_var = tk.BooleanVar(value=False)
        self.paid_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(flags, text="Contains AI-generated content",
                        variable=self.synthetic_var).pack(side="left")
        ttk.Checkbutton(flags, text="Paid product placement",
                        variable=self.paid_var).pack(side="left", padx=12)
        ttk.Button(form, text="Post selected video", style="Accent.TButton",
                   command=self.on_post).grid(row=4, column=0, columnspan=2, sticky="w", pady=(10, 0))
        ttk.Label(form, text="Posting needs:  pip install google-api-python-client google-auth-oauthlib keyring",
                  style="Card.Hint.TLabel").grid(row=4, column=1, columnspan=3, sticky="w",
                                                 padx=(8, 0), pady=(10, 0))

    def refresh_account(self):
        try:
            data = pa.load_login()
        except Exception as e:
            self.acct_lbl.configure(text="Posting setup missing: " + str(e))
            return
        if data:
            self.acct_lbl.configure(text="Linked: " + (data.get("email") or "YouTube account"))
        else:
            self.acct_lbl.configure(text="Not linked yet.")

    def on_link(self):
        from tkinter import filedialog, messagebox
        p = filedialog.askopenfilename(title="Choose your Google OAuth client JSON",
                                       filetypes=[("JSON", "*.json"), ("All files", "*.*")])
        if not p:
            return
        if not hasattr(pa, "link_youtube"):
            messagebox.showerror("Clip Studio Pro", "post_app.py is outdated. Use the latest helper files.")
            return
        self.job("Waiting for Google sign-in...", lambda log: self._link_worker(p, log))

    def _link_worker(self, path, log):
        email = pa.link_youtube(path)
        log("Linked " + (email or "YouTube account") + ".")

    def on_unlink(self):
        self.job("Unlinking...", lambda log: pa.unlink_youtube(log))

    def _post_selected(self):
        it = self._sel_item(self.post_tree)
        if not it:
            return
        self.title_var.set(it["name"])
        self.caption_txt.delete("1.0", "end")

    def on_post(self):
        from tkinter import messagebox
        it = self._sel_item(self.post_tree)
        if not it:
            messagebox.showinfo("Clip Studio Pro", "Select a video in the list first.")
            return
        path = best_of(it)
        if not path:
            messagebox.showerror("Clip Studio Pro", "No finished file was found for this video.")
            return
        title = self.title_var.get().strip() or it["name"]
        caption = self.caption_txt.get("1.0", "end").strip()
        body = pa.build_body(title, caption, self.shorts_var.get(), self.privacy_var.get(),
                             self.synthetic_var.get(), self.paid_var.get())
        self.job("Uploading to YouTube...", lambda log: self._post_worker(path, body, log))

    def _post_worker(self, path, body, log):
        log("Uploading " + os.path.basename(path) + "...")

        def progress(p):
            self.q.put(lambda: self._set_progress(p))
        try:
            vid = pa.post_to_youtube(path, body, progress)
        except ImportError as e:
            raise RuntimeError("Posting needs Google's libraries:  pip install google-api-python-client "
                               "google-auth-oauthlib keyring  (" + str(e) + ")")
        log("Posted! https://youtube.com/shorts/" + vid)


def main():
    import tkinter as tk
    from tkinter import messagebox
    root = tk.Tk()
    if MISSING:
        root.withdraw()
        messagebox.showerror("Clip Studio Pro",
                             "clip_studio_pro.py must stay in the same folder as clip_app.py, layout_app.py, "
                             "caption_app.py, effects_engine.py, hook_engine.py and post_app.py.\n\nMissing: " + MISSING)
        return
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()




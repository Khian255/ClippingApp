#!/usr/bin/env python3
"""
Sound effects + colored flashes for clips, shared by effects_app.py and Clip Studio Pro.

An event is {"t": seconds, "kind": "ding" | "shutter"}:
  ding    -> a short bell chime plus a full-frame green flash
  shutter -> a camera shutter click plus a full-frame white flash

The two bundled sounds are downloaded once from slapalert.com (CC0 1.0, no
attribution required) into voices/SFX/. If the download fails, a click/tone is
generated with ffmpeg so the tools still work offline. Custom sound files can be
used by setting "file" in work/effects_settings.json.

Output naming: <source name>_fx.mp4 next to the source.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(HERE, "work")
SFX_DIR = os.path.join(HERE, "voices", "SFX")
OPTS_FILE = os.path.join(WORK, "effects_settings.json")
EVENTS_FILE = os.path.join(WORK, "effects_events.json")
CREDITS_FILE = os.path.join(SFX_DIR, "CREDITS.txt")

VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v")

COLORS = {"ding": "0x00E676", "shutter": "0xFFFFFF"}

SFX = {
    "ding": {
        "file": "ding_chime.wav",
        "url": "https://slapalert.com/assets/sounds/ding.3ca767b4.wav",
        "label": "Ding (clean bell note)",
        "credit": "Ding - https://slapalert.com/sounds/ding - recording \"bell ding 1.wav\" by 5ro4 on Freesound - CC0 1.0",
    },
    "shutter": {
        "file": "camera_shutter.wav",
        "url": "https://slapalert.com/assets/sounds/camera-shutter.43e9ff3b.wav",
        "label": "Camera shutter (click + ticks)",
        "credit": "Camera shutter - https://slapalert.com/sounds/camera-shutter - CC0 1.0",
    },
}

DEFAULTS = {
    "ding": {"flash_ms": 150, "alpha": 0.55, "volume": 0.9, "trim": 1.5, "fade": 0.25, "file": ""},
    "shutter": {"flash_ms": 120, "alpha": 0.85, "volume": 1.25, "trim": 0.7, "fade": 0.15, "file": ""},
}


# ---------- small helpers ----------
def run(cmd, log=print):
    """Runs a command, logs the tail of its output on failure, returns the code."""
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                           encoding="utf-8", errors="replace")
    except FileNotFoundError:
        raise RuntimeError("ffmpeg was not found. Install it with:  winget install ffmpeg")
    if p.returncode != 0:
        tail = "\n".join((p.stdout or "").strip().splitlines()[-6:])
        if tail:
            log(tail)
    return p.returncode


def probe_duration(path):
    """Length in seconds, or 0.0 when it cannot be read."""
    for args in (["-show_entries", "format=duration", "-of", "default=nw=1:nk=1"],
                 ["-select_streams", "v:0", "-show_entries", "stream=duration", "-of", "default=nw=1:nk=1"]):
        try:
            p = subprocess.run(["ffprobe", "-v", "error"] + args + [path], stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, text=True, timeout=60)
            line = (p.stdout or "").strip().splitlines()
            if line:
                val = float(line[0])
                if val > 0:
                    return val
        except (OSError, ValueError, IndexError):
            pass
    return 0.0


def has_audio_stream(path):
    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                            "-of", "csv=p=0", path], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           text=True, timeout=60)
        return bool((p.stdout or "").strip())
    except OSError:
        return False


def parse_time(text):
    """Accepts 12.5, 0:12.5, 00:00:12.5. Returns seconds or None."""
    text = (text or "").strip().replace(",", ".")
    if not text:
        return None
    try:
        parts = text.split(":")
        if len(parts) == 1:
            return max(0.0, float(parts[0]))
        if len(parts) == 2:
            return max(0.0, int(parts[0]) * 60 + float(parts[1]))
        if len(parts) == 3:
            return max(0.0, int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2]))
    except ValueError:
        return None
    return None


def fmt_time(t):
    t = max(0.0, float(t))
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t % 60
    if h:
        return f"{h}:{m:02d}:{s:05.2f}"
    return f"{m}:{s:05.2f}"


def clean_events(events, duration=None):
    """Keeps only valid events, sorted by time. Events past the end are dropped."""
    out = []
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        try:
            t = float(ev.get("t"))
        except (TypeError, ValueError):
            continue
        kind = str(ev.get("kind") or "").lower()
        if kind not in COLORS or t != t or t < 0:
            continue
        if duration and t >= duration - 0.02:
            continue
        out.append({"t": round(t, 3), "kind": kind})
    out.sort(key=lambda e: e["t"])
    return out


def default_dst(src):
    return os.path.splitext(os.path.abspath(src))[0] + "_fx.mp4"


def _clamp(v, lo, hi):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return lo
    return max(lo, min(hi, v))


def _merge(base, got):
    out = {}
    for k, v in base.items():
        if isinstance(v, dict):
            out[k] = _merge(v, got.get(k) if isinstance(got, dict) else None)
        else:
            out[k] = got.get(k, v) if isinstance(got, dict) else v
    return out


def normalize_opts(opts=None):
    merged = _merge(DEFAULTS, opts if isinstance(opts, dict) else {})
    for kind in ("ding", "shutter"):
        d = merged[kind]
        d["flash_ms"] = int(_clamp(d.get("flash_ms"), 60, 1000))
        d["alpha"] = round(_clamp(d.get("alpha"), 0.05, 1.0), 3)
        d["volume"] = round(_clamp(d.get("volume"), 0.0, 6.0), 3)
        d["trim"] = round(_clamp(d.get("trim"), 0.2, 12.0), 3)
        d["fade"] = round(min(_clamp(d.get("fade"), 0.0, 5.0), d["trim"]), 3)
        d["file"] = str(d.get("file") or "")
    return merged


def load_opts():
    try:
        with open(OPTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    return normalize_opts(data)


def save_opts(opts):
    opts = normalize_opts(opts)
    try:
        os.makedirs(WORK, exist_ok=True)
        with open(OPTS_FILE, "w", encoding="utf-8") as f:
            json.dump(opts, f, indent=2)
    except OSError:
        pass
    return opts


# ---------- sounds ----------
def _download(url, path):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (ClipStudio Effects)"})
    tmp = path + ".download"
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f)
        if os.path.getsize(tmp) < 1000:
            raise RuntimeError("the downloaded file is too small")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _fallback(kind, path):
    """Offline fallback so the tools always have a usable sound."""
    if kind == "ding":
        old = os.path.join(SFX_DIR, "ding.mp3")
        if os.path.exists(old):
            run(["ffmpeg", "-y", "-hide_banner", "-nostats", "-i", old, "-ar", "48000", "-ac", "2", path])
        else:
            run(["ffmpeg", "-y", "-hide_banner", "-nostats", "-f", "lavfi",
                 "-i", "sine=frequency=1318:duration=0.8",
                 "-af", "afade=t=out:st=0.15:d=0.65,volume=0.5", "-ar", "48000", "-ac", "2", path])
    else:
        run(["ffmpeg", "-y", "-hide_banner", "-nostats", "-f", "lavfi",
             "-i", "anoisesrc=color=white:duration=0.18:amplitude=0.6",
             "-af", "highpass=f=1000,lowpass=f=7000,afade=t=in:st=0:d=0.004,"
                    "afade=t=out:st=0.1:d=0.08,volume=2",
             "-ar", "48000", "-ac", "2", path])


def ensure_sfx(log=print):
    """Downloads the bundled CC0 sounds once. Never raises: falls back to generated ones."""
    os.makedirs(SFX_DIR, exist_ok=True)
    credits = []
    for kind, info in SFX.items():
        path = os.path.join(SFX_DIR, info["file"])
        if os.path.exists(path) and os.path.getsize(path) > 1000 and probe_duration(path) > 0.05:
            continue
        try:
            _download(info["url"], path)
            if probe_duration(path) <= 0.05:
                raise RuntimeError("the downloaded file was not readable")
            log(f"Downloaded the {kind} sound: {info['label']} (CC0, no attribution needed).")
            credits.append(info["credit"])
        except Exception as e:
            log(f"Could not download the {kind} sound ({e}). Making one instead.")
            try:
                _fallback(kind, path)
            except Exception as e2:
                log(f"Could not make the {kind} sound either: {e2}")
    if credits:
        try:
            with open(CREDITS_FILE, "w", encoding="utf-8") as f:
                f.write("Sound effects (CC0 1.0, public domain, no attribution required):\n\n")
                f.write("\n".join(credits) + "\n")
        except OSError:
            pass


def sfx_paths(opts=None):
    """The actual sound file per kind, respecting custom paths in the options."""
    opts = normalize_opts(opts)
    out = {}
    for kind, info in SFX.items():
        custom = opts[kind].get("file") or ""
        if custom and os.path.exists(custom):
            out[kind] = os.path.abspath(custom)
            continue
        default = os.path.join(SFX_DIR, info["file"])
        out[kind] = default if os.path.exists(default) and os.path.getsize(default) > 500 else None
    return out


# ---------- event storage (used by effects_app.py) ----------
def key_for(path):
    return os.path.normcase(os.path.abspath(path))


def load_events_db():
    try:
        with open(EVENTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for k, v in data.items():
        if isinstance(k, str) and isinstance(v, list):
            evs = clean_events(v)
            if evs:
                out[k] = evs
    return out


def save_events_db(db):
    try:
        os.makedirs(WORK, exist_ok=True)
        tmp = EVENTS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(db, f, indent=2)
        os.replace(tmp, EVENTS_FILE)
    except OSError:
        pass


def events_for(db, path):
    return [dict(e) for e in (db.get(key_for(path)) or [])]


def set_events_for(db, path, events):
    evs = clean_events(events)
    if evs:
        db[key_for(path)] = evs
    else:
        db.pop(key_for(path), None)
    return evs


# ---------- ffmpeg graph ----------
def build_filter(events, duration, has_audio, opts):
    parts = []
    flashes = []
    for ev in events:
        kind = ev["kind"]
        o = opts[kind]
        s = max(0.0, min(float(ev["t"]), duration))
        e = min(duration, s + o["flash_ms"] / 1000.0)
        if e - s < 0.02:
            continue
        flashes.append(f"drawbox=x=0:y=0:w=iw:h=ih:color={COLORS[kind]}@{o['alpha']:.2f}:t=fill:"
                       f"enable='between(t,{s:.3f},{e:.3f})'")
    vchain = ",".join(flashes) if flashes else "null"
    parts.append(f"[0:v]{vchain}[vout]")

    if has_audio:
        parts.append("[0:a]aformat=sample_rates=48000:channel_layouts=stereo[base]")
    else:
        parts.append(f"anullsrc=channel_layout=stereo:sample_rate=48000,atrim=0:{duration:.3f}[base]")

    mix = ["[base]"]
    idx = 0
    for kind, in_index in (("ding", 1), ("shutter", 2)):
        evs = [e for e in events if e["kind"] == kind]
        if not evs:
            continue
        src = f"[{in_index}:a]aformat=sample_rates=48000:channel_layouts=stereo"
        if len(evs) > 1:
            labels = "".join(f"[{kind}{i}]" for i in range(len(evs)))
            parts.append(f"{src},asplit={len(evs)}{labels}")
        else:
            parts.append(f"{src}[{kind}0]")
        o = opts[kind]
        trim, fade = o["trim"], min(o["fade"], o["trim"])
        for i, ev in enumerate(evs):
            ms = max(0, int(round(float(ev["t"]) * 1000)))
            label = f"s{idx}"
            parts.append(f"[{kind}{i}]atrim=0:{trim:.3f},"
                         f"afade=t=out:st={max(0.0, trim - fade):.3f}:d={fade:.3f},"
                         f"volume={o['volume']:.3f},adelay=delays={ms}:all=1[{label}]")
            mix.append(f"[{label}]")
            idx += 1
    parts.append("".join(mix) + f"amix=inputs={len(mix)}:duration=first:normalize=0,"
                                f"alimiter=limit=0.95[aout]")
    return ";".join(parts)


def apply(src, dst=None, events=None, opts=None, log=print):
    """Renders the events into <src>_fx.mp4 (or dst) and returns the path."""
    src = os.path.abspath(src)
    if not os.path.exists(src):
        raise RuntimeError("File not found: " + src)
    duration = probe_duration(src)
    if duration <= 0:
        raise RuntimeError("Could not read the length of " + os.path.basename(src))
    opts = normalize_opts(opts or load_opts())
    events = clean_events(events or [], duration)
    if not events:
        raise RuntimeError("No effect events are set (or they are all past the end of the video).")
    ensure_sfx(log)
    paths = sfx_paths(opts)
    kinds = {e["kind"] for e in events}
    for kind in kinds:
        if not paths.get(kind):
            raise RuntimeError(f"The {kind} sound is missing. Check voices/SFX/ or the sound setting.")
    in1 = paths.get("ding") or paths.get("shutter")
    in2 = paths.get("shutter") or paths.get("ding")
    if not in1:
        raise RuntimeError("The sound files are missing. Check voices/SFX/.")
    dst = os.path.abspath(dst or default_dst(src))
    graph = build_filter(events, duration, has_audio_stream(src), opts)
    tmp = dst + ".part.mp4"
    cmd = ["ffmpeg", "-y", "-hide_banner", "-nostats",
           "-i", src, "-i", in1, "-i", in2,
           "-filter_complex", graph,
           "-map", "[vout]", "-map", "[aout]",
           "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
           "-movflags", "+faststart", "-t", f"{duration:.3f}", tmp]
    try:
        if run(cmd, log) != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) < 5000:
            raise RuntimeError("ffmpeg could not render the effects.")
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    log("Saved with effects: " + os.path.basename(dst))
    return dst


def preview_frame(src, t, kind, opts=None, out_png=None, log=print):
    """Saves one PNG of what the frame looks like in the middle of the flash."""
    src = os.path.abspath(src)
    if kind not in COLORS:
        raise RuntimeError("Unknown effect: " + str(kind))
    opts = normalize_opts(opts or load_opts())
    o = opts[kind]
    duration = probe_duration(src)
    mid = max(0.0, float(t) + o["flash_ms"] / 2000.0)
    if duration > 0:
        mid = min(mid, max(0.0, duration - 0.05))
    if not out_png:
        out_png = os.path.join(tempfile.gettempdir(),
                               "clip_sfx_preview_" + str(int(time.time() * 1000)) + ".png")
    vf = (f"drawbox=x=0:y=0:w=iw:h=ih:color={COLORS[kind]}@{o['alpha']:.2f}:t=fill,"
          f"scale=260:-2")
    cmd = ["ffmpeg", "-y", "-hide_banner", "-nostats", "-ss", f"{mid:.3f}", "-i", src,
           "-vf", vf, "-frames:v", "1", out_png]
    if run(cmd, log) != 0 or not os.path.exists(out_png):
        raise RuntimeError("Could not make the preview frame.")
    return out_png


if __name__ == "__main__":
    opts = load_opts()
    ensure_sfx(print)
    print(json.dumps(sfx_paths(opts), indent=2))

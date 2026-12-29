#!/usr/bin/env python3
"""
Clip App - paste a Twitch, Kick or YouTube stream/VOD, podcast or media link, get the best moments.

It never downloads the full stream:
  1. Gets just the chat (small) when a chat replay exists; otherwise reads
     subtitles or transcribes the speech for regular YouTube videos and podcasts.
  2. Finds the strongest moments (chat_clipper.py for chat).
  3. Audio-checks the strongest moments, skips muted/silent VOD parts, and
     downloads only the 30-60s around the good ones.
     You can also type a time (1:23:45 or 1:23:45-1:24:30) to grab a moment yourself.

Twitch needs TwitchDownloaderCLI.exe in this folder (already included).
Kick works too when you supply an exported chat file.
Podcasts can be local audio/video files, direct media URLs or RSS/Atom feeds.
YouTube videos with chat replay use the chat; regular videos and YouTube-hosted
podcasts use subtitles or local faster-whisper transcription.

Run:     python clip_app.py

Setup:   python -m pip install -r requirements.txt
         Node.js 22+ and the bgutil PO-token provider for YouTube (see README)
         ffmpeg installed (winget install ffmpeg)
         TwitchDownloaderCLI.exe in this folder (Twitch only)

Next steps: python layout_app.py   (vertical Shorts/TikTok layout)
            python caption_app.py  (burned-in captions)
"""
import argparse
import csv
import hashlib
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
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import parse_qs, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
WORK = os.path.join(HERE, "work")
CLIPS = os.path.join(HERE, "clips")
SETTINGS = os.path.join(WORK, "clip_app_settings.json")

try:
    import chat_clipper as cc
except ImportError:
    cc = None
import moment_ranker

SENSITIVITY = {  # name: (z, min_ratio, min_reactions near the peak)
    "Fewer, stronger clips": (3.5, 2.5, 4),
    "Normal": (2.5, 2.0, 2),
    "More clips": (1.8, 1.5, 1),
}
PLATFORMS = ["Auto-detect", "Twitch", "Kick", "YouTube", "Podcast"]
PODCAST_EXTENSIONS = (".mp3", ".m4a", ".wav", ".ogg", ".opus", ".flac", ".aac", ".wma",
                      ".aiff", ".aif", ".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".ts")
MIN_GAP = 30          # seconds between two automatically picked moments
CHAT_PART_SECONDS = 1800  # long VOD chats are fetched in pieces; one huge request can stall
CHAT_WORKERS = 3
NOFLASH = getattr(subprocess, "CREATE_NO_WINDOW", 0)
RANK_POOL_EXTRA = 8
RANK_POOL_MAX = 32
LEGACY_SETTINGS = ("ai_rerank", "ai_model")


class Cancelled(Exception):
    """Raised when the user cancels an active job."""
    pass


# ---------- links ----------
def youtube_id(text):
    """The 11-character video id from a YouTube URL or a bare video id."""
    t = str(text or "").strip()
    if not t:
        return None
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", t):
        return t
    raw = t if "://" in t else "https://" + t
    try:
        u = urlsplit(raw)
        host = (u.hostname or "").lower()
        parts = [p for p in u.path.split("/") if p]
        if host == "youtu.be" or host.endswith(".youtu.be"):
            if parts and re.fullmatch(r"[A-Za-z0-9_-]{11}", parts[0]):
                return parts[0]
        elif (host == "youtube.com" or host.endswith(".youtube.com")
              or host == "youtube-nocookie.com" or host.endswith(".youtube-nocookie.com")):
            if (len(parts) >= 2 and parts[0] in ("live", "shorts", "embed", "v", "watch")
                    and re.fullmatch(r"[A-Za-z0-9_-]{11}", parts[1])):
                return parts[1]
            for key, vals in parse_qs(u.query).items():
                if key.lower() != "v":
                    continue
                for val in vals:
                    if re.fullmatch(r"[A-Za-z0-9_-]{11}", val):
                        return val
    except ValueError:
        pass
    m = re.search(r"(?:[?&]v=|youtu\.be/|/live/|/shorts/|/embed/|/v/)([A-Za-z0-9_-]{11})", t)
    return m.group(1) if m else None


def _podcast_source(text, explicit=False):
    raw = str(text or "").strip().strip('"').strip()
    if not raw:
        return None
    path = os.path.abspath(os.path.expanduser(raw))
    if os.path.isfile(path):
        ext = os.path.splitext(path)[1].lower()
        if explicit or ext in PODCAST_EXTENSIONS:
            return path
        return None
    if not re.match(r"^https?://", raw, re.I):
        return None
    path_part = urlsplit(raw).path.lower()
    ext = os.path.splitext(path_part)[1]
    low = raw.lower()
    feedish = (ext in (".xml", ".rss") or "/feed" in path_part or "feeds." in low
               or "podcast" in low)
    if explicit or ext in PODCAST_EXTENSIONS or feedish:
        return raw
    return None


def podcast_id(source):
    raw = str(source or "").strip().strip('"')
    if re.match(r"^https?://", raw, re.I):
        name = os.path.basename(urlsplit(raw).path.rstrip("/"))
    else:
        name = os.path.basename(raw.replace("\\", "/").rstrip("/"))
    base = os.path.splitext(name)[0]
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", base).strip("_")[:30] or "audio"
    digest = hashlib.sha1(os.path.normcase(raw).encode("utf-8", "replace")).hexdigest()[:8]
    return f"{slug}_{digest}"


def parse_link(text, platform="Auto-detect"):
    """Returns (platform, id, url) or None."""
    t = text.strip()
    plat = platform
    if plat == "Podcast":
        src = _podcast_source(t, explicit=True)
        if src:
            return plat, podcast_id(src), src
        return None
    if plat == "Auto-detect":
        raw = t.strip().strip('"')
        if os.path.isfile(os.path.abspath(os.path.expanduser(raw))):
            src = _podcast_source(raw)
            if src:
                return "Podcast", podcast_id(src), src
        low = t.lower()
        if "twitch.tv" in low or re.fullmatch(r"\d{6,}", t):
            plat = "Twitch"
        elif "kick.com" in low:
            plat = "Kick"
        elif "youtube.com" in low or "youtu.be" in low or "youtube-nocookie.com" in low:
            plat = "YouTube"
        else:
            src = _podcast_source(t)
            if src:
                return "Podcast", podcast_id(src), src
            return None
    if plat == "Twitch":
        m = re.search(r"twitch\.tv/videos/(\d+)", t) or re.fullmatch(r"(\d{6,})", t)
        if m:
            return plat, m.group(1), f"https://www.twitch.tv/videos/{m.group(1)}"
    elif plat == "YouTube":
        vid = youtube_id(t)
        if vid:
            return plat, vid, f"https://www.youtube.com/watch?v={vid}"
    elif plat == "Kick":
        m = re.search(r"kick\.com/[^/\s]+/videos/([A-Za-z0-9-]+)", t)
        if m:
            return plat, m.group(1)[:8], t.split("?")[0]
    elif plat == "Podcast":
        src = _podcast_source(t, explicit=True)
        if src:
            return plat, podcast_id(src), src
    return None


def speech_moments(info, pre, post, top, sens, log, model="base", lang="Auto-detect",
                   pool_top=None, auto_timing=False, auto_target=30.0):
    """Find moments from the video/podcast speech instead of live chat."""
    import speech_clipper as sp
    opts = {"pre": pre, "post": post, "top": top, "sens": sens,
            "model": model, "lang": lang}
    if pool_top is not None:
        opts["pool_top"] = pool_top
    if auto_timing:
        opts["auto_timing"] = True
        opts["auto_target"] = float(auto_target)
    return sp.moments_for(info, opts, log)


def download_moment(info, clip, dst, quality, log, stem=None):
    """Download/cut one moment into dst. Returns the command exit code."""
    if info[0] == "Podcast":
        import speech_clipper as sp
        try:
            sp.cut_clip(info, clip, dst, quality, log)
            return 0 if os.path.exists(dst) and os.path.getsize(dst) > 5000 else 1
        except Exception as e:
            log("   " + str(e))
            return 1
    return run(ytdlp_cmd(info[2], clip, stem or os.path.splitext(dst)[0], quality), log)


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


# ---------- Twitch chat download (in pieces so long VODs don't stall) ----------
def _twitch_chat_ok(path):
    """True only for a complete TwitchDownloader chat JSON, not a 0-byte leftover."""
    try:
        if not path or not os.path.isfile(path) or os.path.getsize(path) < 2:
            return False
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return (isinstance(data, dict) and isinstance(data.get("video"), dict)
                and isinstance(data.get("comments"), list))
    except (OSError, ValueError, TypeError):
        return False


def _twitch_chat_length(cli, vid):
    """Ask TwitchDownloader (or yt-dlp) for the VOD length in seconds."""
    out = ""
    try:
        p = subprocess.run(
            [cli, "info", "-u", vid, "-f", "Raw", "--banner", "false", "--log-level", "Error"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            encoding="utf-8", errors="replace", creationflags=NOFLASH, timeout=90)
        out = p.stdout or ""
    except Exception:
        pass
    m = re.search(r'"lengthSeconds"\s*:\s*(\d+(?:\.\d+)?)', out)
    if not m:
        try:
            p = subprocess.run(
                ytdlp_base("--skip-download", "--print", "duration",
                           f"https://www.twitch.tv/videos/{vid}"),
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                encoding="utf-8", errors="replace", creationflags=NOFLASH, timeout=90)
            lines = [x.strip() for x in (p.stdout or "").splitlines() if x.strip()]
            if lines:
                m = re.fullmatch(r"(\d+(?:\.\d+)?)", lines[-1])
        except Exception:
            pass
    if not m:
        raise RuntimeError("Could not read the VOD length for the chat download. "
                           "Check the link, or that the VOD still exists.")
    return max(1, int(float(m.group(1))))


def _twitch_comment_key(c):
    if c.get("_id"):
        return ("id", str(c["_id"]))
    return ("row", str(c.get("content_offset_seconds")), str(c.get("created_at")),
            str((c.get("commenter") or {}).get("name")),
            str((c.get("message") or {}).get("body")))


def _merge_twitch_chat(parts, dst, total_length):
    meta = None
    comments = []
    seen = set()
    for path in parts:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if meta is None:
            meta = data
        for c in data.get("comments") or []:
            key = _twitch_comment_key(c)
            if key not in seen:
                seen.add(key)
                comments.append(c)
    if not isinstance(meta, dict) or not comments:
        raise RuntimeError("Twitch returned no chat messages for this VOD.")
    comments.sort(key=lambda c: float(c.get("content_offset_seconds") or 0))
    meta["comments"] = comments
    v = dict(meta.get("video") or {})
    v["start"] = 0
    v["end"] = total_length
    v["length"] = total_length
    meta["video"] = v
    tmp = dst + ".merge.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, dst)
    return len(comments)


def download_twitch_chat(cli, vid, dst, log, cancel_event=None):
    """Fetch a VOD chat in 30-minute pieces, resumably, then merge it."""
    length = _twitch_chat_length(cli, vid)
    parts_dir = os.path.join(WORK, f"{vid}_chat_parts")
    os.makedirs(parts_dir, exist_ok=True)
    n = max(1, (length + CHAT_PART_SECONDS - 1) // CHAT_PART_SECONDS)
    jobs = []
    for i in range(n):
        start = i * CHAT_PART_SECONDS
        end = min(length, start + CHAT_PART_SECONDS)
        part = os.path.join(parts_dir, f"part_{i:04d}_{start}_{end}.json")
        jobs.append((i, start, end, part))
    cancel = cancel_event or threading.Event()
    log(f"Chat is {hms(length)} long; fetching it in {n} piece(s).")

    def fetch_one(job):
        i, start, end, part = job
        if _twitch_chat_ok(part):
            return True
        tmpdir = os.path.join(parts_dir, f"tmp_{i:04d}")
        os.makedirs(tmpdir, exist_ok=True)
        last = "no output"
        for attempt in range(1, 4):
            if cancel.is_set():
                raise Cancelled()
            try:
                if os.path.exists(part):
                    os.remove(part)
            except OSError:
                pass
            cmd = [cli, "chatdownload", "-u", vid, "-o", part,
                   "-b", hms(start), "-e", hms(end),
                   "--collision", "Overwrite", "--banner", "false",
                   "--log-level", "Error", "-t", "2", "--temp-path", tmpdir]
            rc = run(cmd, log, cancel_event=cancel)
            if rc == 0 and _twitch_chat_ok(part):
                return False
            if cancel.is_set():
                raise Cancelled()
            last = f"exit {rc}"
            if attempt < 3:
                time.sleep(2 * attempt)
        raise RuntimeError(f"Chat download failed for {hms(start)}-{hms(end)} ({last}). "
                           "Check the link, or that the VOD still exists.")

    done = reused = 0
    with ThreadPoolExecutor(max_workers=min(CHAT_WORKERS, n)) as ex:
        futs = {ex.submit(fetch_one, job): job for job in jobs}
        try:
            for fut in as_completed(futs):
                if fut.result():
                    reused += 1
                done += 1
                extra = f" ({reused} reused)" if reused else ""
                log(f"Chat pieces: {done}/{n} done{extra}")
        except BaseException:
            cancel.set()
            for fut in futs:
                fut.cancel()
            raise
    log("Merging chat pieces...")
    count = _merge_twitch_chat([j[3] for j in jobs], dst, length)
    shutil.rmtree(parts_dir, ignore_errors=True)
    log(f"Chat ready: {count:,} messages.")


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


def rank_pool_size(top):
    """How many heuristic candidates local scoring may choose from."""
    top = max(1, int(top))
    return max(top, min(RANK_POOL_MAX, top + RANK_POOL_EXTRA))


def _heuristic_strength(clip):
    try:
        return float(clip.get("score", 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def moment_strength(clip):
    """Display/ranking strength: local combined score when present, else the usual score."""
    value = clip.get("rank_score")
    if value is None:
        return _heuristic_strength(clip)
    try:
        return float(value)
    except (TypeError, ValueError):
        return _heuristic_strength(clip)


def heuristic_moments(clips, top=None):
    """Heuristic ordering/trim used if the local ranker cannot run."""
    ordered = sorted((dict(c) for c in clips or []),
                     key=lambda c: (-_heuristic_strength(c), float(c.get("start", 0)),
                                    float(c.get("end", 0))))
    if top is not None:
        ordered = ordered[:max(0, int(top))]
    return sorted(ordered, key=lambda c: (float(c.get("start", 0)), float(c.get("end", 0))))


def log_ranking(clips, log, heading="Local scoring"):
    """Log the strongest current moments and a short local reason for each."""
    if not clips or log is None:
        return
    bits = []
    for c in sorted(clips, key=lambda c: (-moment_strength(c),
                                          float(c.get("start", 0))))[:3]:
        reason = str(c.get("rank_reason") or "no reason").rstrip(".")
        if len(reason) > 90:
            reason = reason[:87].rstrip() + "..."
        bits.append(f"{hms(c['start'])} ({moment_strength(c):.0f}: {reason})")
    if bits:
        log(f"{heading} top pick(s): " + "; ".join(bits))


def rank_moments(clips, top=None, log=None, cancel_event=None):
    """Cheap initial local scoring from chat/speech signals before any audio check."""
    original = list(clips or [])
    if not original:
        return []
    try:
        ranked = moment_ranker.rank_candidates(original, top=top, log=log,
                                               cancel_event=cancel_event)
    except moment_ranker.RankCancelled as exc:
        raise Cancelled() from exc
    except Exception as exc:
        if cancel_event is not None and cancel_event.is_set():
            raise Cancelled() from exc
        if log is not None:
            msg = (str(exc) or exc.__class__.__name__).strip().rstrip(".!?")
            log(f"Local scoring failed ({msg}); using the usual scores.")
        return heuristic_moments(original, top)
    log_ranking(ranked, log)
    return ranked


def analyze(chat_path, platform, pre, post, sens, top, pool_top=None):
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
    wanted = max(int(top), int(pool_top or top))
    spikes = sorted(cc.find_spikes(comments, a), key=lambda s: s["score"], reverse=True)[:wanted]
    clips = []
    for s in spikes:
        peak = s["peak_bucket"] * a.bucket
        start = max(0, peak - pre)
        end = min(length, peak + a.bucket + post)
        end = min(end, start + 60)
        clips.append({"start": start, "end": end, "score": s["score"],
                      "chatters": s["unique_chatters"], "t": peak,
                      "group_start": s.get("group_start"), "group_end": s.get("group_end")})
    clips.sort(key=lambda c: c["start"])
    return clips, length, meta.get("note")


def clip_name(plat, vid, clip):
    return f"{plat.lower()}_{vid}_{hms(clip['start']).replace(':', '-')}"


def existing_starts(plat, vid, out_dir=CLIPS):
    """Start seconds of clips of this stream that are already downloaded."""
    pats = [re.compile(rf"^(?:{re.escape(plat.lower())}_{re.escape(vid)}|{re.escape(vid)})_(\d\d)-(\d\d)-(\d\d)(?:_(?:vertical|vertical_captioned|hook|fx))?\.mp4$")]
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
    for c in sorted(clips, key=lambda c: (-moment_strength(c), -_heuristic_strength(c),
                                          float(c.get("start", 0)), float(c.get("end", 0)))):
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
        if isinstance(d, dict):
            for key in LEGACY_SETTINGS:
                d.pop(key, None)
            return d
        return {}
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


def _has_ejs():
    try:
        import importlib.util
        return importlib.util.find_spec("yt_dlp_ejs") is not None
    except (ImportError, ValueError):
        return False


def ytdlp_base(*args):
    """yt-dlp command with the JS runtime, EJS solver, and PO-token fetch that YouTube needs."""
    js = ["--extractor-args", "youtube:fetch_pot=always"]
    if not shutil.which("deno"):
        for name, exe in (("node", "node"), ("bun", "bun"), ("quickjs", "qjs")):
            if shutil.which(exe):
                js.extend(("--js-runtimes", name))
                break
    if not _has_ejs():
        js.extend(("--remote-components", "ejs:github"))
    return [sys.executable, "-m", "yt_dlp", *js, *args]


def ytdlp_cmd(url, clip, out_stem, quality):
    return ytdlp_base(url,
            "--download-sections", f"*{hms(clip['start'])}-{hms(clip['end'])}",
            "--force-keyframes-at-cuts",
            "-f", f"bv*[height<={quality}]+ba/b[height<={quality}]/b",
            "--merge-output-format", "mp4", "--no-playlist",
            "-o", out_stem + ".%(ext)s")


def _stop_process(p):
    if p is None:
        return
    try:
        if p.poll() is not None:
            return
    except Exception:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=NOFLASH)
        else:
            p.terminate()
    except Exception:
        try:
            p.terminate()
        except Exception:
            pass
    try:
        p.wait(timeout=3)
    except Exception:
        try:
            p.kill()
        except Exception:
            pass


def run(cmd, log, cwd=None, cancel_event=None):
    if cancel_event is not None and cancel_event.is_set():
        raise Cancelled()
    log("> " + " ".join(cmd[:4]) + " ...")
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, errors="replace", creationflags=NOFLASH, cwd=cwd)
    lines = queue.Queue()
    def _reader():
        try:
            for raw in iter(p.stdout.readline, ""):
                lines.put(raw)
        except Exception:
            pass
        finally:
            lines.put(None)
    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                _stop_process(p)
                raise Cancelled()
            try:
                raw = lines.get(timeout=0.1)
            except queue.Empty:
                continue
            if raw is None:
                break
            line = raw.strip()
            if line and (line.startswith(("WARNING:", "ERROR:")) or "rror" in line
                         or line.startswith("[download]") or "frame=" in line):
                log("   " + line[:240])
        p.wait()
        if cancel_event is not None and cancel_event.is_set():
            raise Cancelled()
        return p.returncode
    finally:
        if p.poll() is None:
            _stop_process(p)
        try:
            p.stdout.close()
        except Exception:
            pass
        reader.join(timeout=1.0)


# ---------- audio check (skip muted VOD moments, centre the clip) ----------
def _probe_audio(url, clip, out_stem, log, cancel_event=None):
    """Download just the audio around one candidate. Returns (rc, path or None)."""
    cmd = ytdlp_base(url,
           "--download-sections", f"*{hms(clip['start'])}-{hms(clip['end'])}",
           "-f", "ba/b", "--no-playlist", "--no-part", "--no-warnings",
           "-o", out_stem + ".%(ext)s")
    rc = run(cmd, log, cancel_event=cancel_event)
    folder, base = os.path.split(out_stem)
    try:
        names = os.listdir(folder)
    except OSError:
        return rc, None
    for name in names:
        if name.startswith(base + ".") and not name.endswith(".part"):
            return rc, os.path.join(folder, name)
    return rc, None


def verify_clips(info, clips, pre, video_len, log, progress=None, auto_timing=False, cancel_event=None):
    """Keep moments that actually have sound, move each start to its loudest reaction, and rescore."""
    plat, vid, url = info
    tmp = tempfile.mkdtemp(prefix="clipcheck_")
    live = []
    audio_features = []
    dead = 0
    try:
        for n, c in enumerate(clips, 1):
            if cancel_event is not None and cancel_event.is_set():
                raise Cancelled()
            if progress:
                progress(n, len(clips))
            log(f"Checking the audio at {hms(c['start'])} ({n}/{len(clips)})...")
            pth = path = None
            analysis = None
            try:
                if plat == "Podcast":
                    import speech_clipper as sp
                    rc, pth = sp.probe_audio_clip(info, c, os.path.join(tmp, f"p{n}"), log,
                                                  cancel_event=cancel_event)
                    if pth:
                        analysis = moment_ranker.analyze_audio(
                            pth, pre=pre, log=log, cancel_event=cancel_event)
                else:
                    rc, path = _probe_audio(url, c, os.path.join(tmp, f"p{n}"), log,
                                            cancel_event=cancel_event)
                    if path:
                        analysis = moment_ranker.analyze_audio(
                            path, pre=pre, log=log, cancel_event=cancel_event)
            except moment_ranker.RankCancelled as exc:
                raise Cancelled() from exc
            except Cancelled:
                raise
            except Exception as e:
                log(f"   could not check the audio ({e}); keeping the moment as it is.")
                live.append(dict(c))
                audio_features.append(None)
                continue
            finally:
                probe = pth if plat == "Podcast" else path
                if probe:
                    try:
                        os.remove(probe)
                    except OSError:
                        pass
            stats = analysis["stats"] if analysis else None
            if stats is None:
                log("   could not check the audio here; keeping the moment as it is.")
                live.append(dict(c))
                audio_features.append(None)
                continue
            if stats["peak_db"] < -42.0 or stats["focus_db"] < -42.0 or stats["focus_strong"] < 3:
                log("   silent or muted on the VOD - skipped.")
                dead += 1
                continue
            dur = c["end"] - c["start"]
            nc = dict(c)
            if not auto_timing:
                loudest = c["start"] + stats["focus_sec"]
                start = max(0.0, loudest - pre)
                if video_len:
                    start = min(start, max(0.0, video_len - dur))
                nc["start"] = int(round(start))
                nc["end"] = int(round(start + dur))
            nc["audio_ratio"] = round(stats["ratio"], 2)
            nc["audio_db"] = round(stats["focus_db"], 1)
            boost = 1.0 + 0.25 * min(2.0, max(0.0, stats["ratio"] - 1.0))
            nc["score"] = c["score"] * boost
            live.append(nc)
            audio_features.append(analysis["features"])
        if dead:
            log(f"Audio check found {dead} muted/flat moment(s) and skipped them.")
        if live:
            try:
                scored = moment_ranker.rank_with_audio(live, audio_features, log=log,
                                                       cancel_event=cancel_event)
            except moment_ranker.RankCancelled as exc:
                raise Cancelled() from exc
            except Exception as exc:
                if cancel_event is not None and cancel_event.is_set():
                    raise Cancelled() from exc
                msg = (str(exc) or exc.__class__.__name__).strip().rstrip(".")
                log(f"Local audio scoring failed ({msg}); using the current audio checks.")
            else:
                live = scored
                log_ranking(live, log, "Audio scoring")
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

    def pick_media():
        p = filedialog.askopenfilename(
            title="Choose a podcast audio or video file",
            filetypes=[("Audio or video",
                        "*.mp3 *.m4a *.wav *.ogg *.opus *.flac *.aac *.wma *.mp4 *.mov *.mkv *.webm *.avi *.m4v"),
                       ("All files", "*.*")])
        if p:
            url_var.set(p)
            plat_var.set("Podcast")
    ttk.Button(plat_row, text="Choose chat file", command=pick_chat).pack(side="right", padx=6)
    ttk.Button(plat_row, text="Choose audio/video...", command=pick_media).pack(side="right", padx=6)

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
            saved = load_settings()
            saved.update(s)
            save_settings(saved)
            return s
        except ValueError:
            messagebox.showerror("Clip App", "Please use whole numbers for the seconds, moments, clip counts and length.")
            return None

    def fill_table():
        tree.heading("chatters", text="Signals" if state["clips"] and
                     any(c.get("source") == "speech" for c in state["clips"]) else "Chatters")
        tree.delete(*tree.get_children())
        for i, c in enumerate(state["clips"]):
            saved = "yes" if any(abs(c["start"] - t) < 2 for t in state["saved"]) else ""
            tree.insert("", "end", iid=str(i),
                        values=(i + 1, hms(c["start"]), hms(c["end"]), hms(c["end"] - c["start"]),
                                c.get("signals", c.get("chatters", "")),
                                f"{moment_strength(c):.0f}", saved))
        fresh = [str(i) for i, c in enumerate(state["clips"])
                 if not any(abs(c["start"] - t) < 2 for t in state["saved"])]
        tree.selection_set(fresh[:5])

    def find_worker(info, s, chat_file):
        plat, vid, url = info
        try:
            os.makedirs(WORK, exist_ok=True)
            pool_top = rank_pool_size(s["top"])
            if plat == "Podcast":
                log("Reading the podcast speech to find moments...")
                clips, length, note = speech_moments(info, s["pre"], s["post"], s["top"], s["sens"], log,
                                                     pool_top=pool_top)
            else:
                if plat == "Twitch":
                    chat = os.path.join(WORK, f"{vid}_chat.json")
                    if not _twitch_chat_ok(chat):
                        cli = find_cli()
                        if not cli:
                            raise RuntimeError("TwitchDownloaderCLI not found. Put TwitchDownloaderCLI.exe in this folder.")
                        if os.path.exists(chat):
                            try:
                                os.remove(chat)
                            except OSError:
                                pass
                        log("Downloading the chat only (no video)... long streams are fetched in pieces and resumed if restarted.")
                        download_twitch_chat(cli, vid, chat, log)
                        if not _twitch_chat_ok(chat):
                            raise RuntimeError("Chat download failed. Check the link, or that the VOD still exists.")
                    else:
                        log("Using the chat saved from last time.")
                elif plat == "YouTube":
                    chat = os.path.join(WORK, f"yt_{vid}.live_chat.json")
                    if not os.path.exists(chat):
                        log("Downloading the chat replay only (no video)...")
                        run(ytdlp_base("--skip-download", "--write-subs", "--sub-langs", "live_chat",
                            "-o", os.path.join(WORK, f"yt_{vid}.%(ext)s"), url), log)
                    else:
                        log("Using the chat saved from last time.")
                else:  # Kick
                    chat = chat_file
                    if not chat or not os.path.exists(chat):
                        raise RuntimeError("For Kick, export the chat first (for example with the Streams Charts chat "
                                           "downloader), then press 'Choose chat file' and try again.")
                if plat == "YouTube" and not os.path.exists(chat):
                    log("No live-chat replay found. Reading the video speech and subtitles instead...")
                    clips, length, note = speech_moments(info, s["pre"], s["post"], s["top"], s["sens"], log,
                                                         pool_top=pool_top)
                else:
                    try:
                        log("Looking for chat spikes...")
                        clips, length, note = analyze(chat, plat, s["pre"], s["post"], s["sens"], s["top"],
                                                      pool_top=pool_top)
                    except Exception as e:
                        if plat != "YouTube":
                            raise
                        log(f"Could not use the chat replay ({e}); reading the video speech instead...")
                        clips, length, note = speech_moments(info, s["pre"], s["post"], s["top"], s["sens"], log,
                                                             pool_top=pool_top)
            clips = rank_moments(clips, top=s["top"], log=log)
            state["clips"] = clips
            state["length"] = length
            state["saved"] = existing_starts(plat, vid)
            if note:
                log("NOTE: " + note)
            q.put(fill_table)
            if clips:
                done = sum(1 for c in clips if any(abs(c["start"] - t) < 2 for t in state["saved"]))
                extra = f" {done} already downloaded." if done else ""
                log(f"Found {len(clips)} moments in ~{hms(length)} of source.{extra} "
                    f"Press the big button to get the best {s['best']}.")
            else:
                log("No clear moments found. Try Sensitivity: More clips.")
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
                rc = download_moment(info, c, dst, quality, log, stem=os.path.join(CLIPS, name))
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
                    rc = download_moment(info, c, dst, quality, log, stem=os.path.join(CLIPS, name))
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
            messagebox.showerror("Clip App", "That link was not recognised. Paste a Twitch VOD, Kick VOD, YouTube, "
                                 "podcast or media link (or choose the platform).")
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
            messagebox.showerror("Clip App", "That link was not recognised. Paste a Twitch VOD, Kick VOD, YouTube, "
                                 "podcast or media link (or choose the platform).")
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

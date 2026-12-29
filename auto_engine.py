#!/usr/bin/env python3
"""
auto_engine.py - the "brains" behind Clip Studio's Auto tab (no window in here).

  * per-streamer settings and permission memory
  * finds where the action starts in a clip (so you don't pick a start time)
  * asks Claude Haiku to draft a title and caption (your own Anthropic key, kept in secure storage)
  * spreads posts across the week
  * skips duplicate moments, retries downloads and updates yt-dlp when Twitch/Kick/YouTube break it
"""
import collections
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(HERE, "work")
PROFILES = os.path.join(WORK, "profiles.json")

try:
    import clip_app as ca
except ImportError:
    ca = None

AI_MODEL = "claude-haiku-5-5"
AI_BASE = "https://api.anthropic.com"
AI_SERVICE, AI_ACCOUNT = "ClipStudioAI", "anthropic_api_key"
SECURE_BACKENDS = ("WinVault", "Windows", "macOS", "SecretService", "KWallet", "kwallet")
NOFLASH = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class AIError(RuntimeError):
    pass


# ---------- secure key storage (same rules as the other apps) ----------
def _keyring():
    try:
        import keyring
    except ImportError:
        raise RuntimeError("Needs the keyring package. Run:  pip install keyring")
    kr = keyring.get_keyring()
    names = [type(b).__module__ + "." + type(b).__name__ for b in getattr(kr, "backends", [kr])]
    names.append(type(kr).__module__ + "." + type(kr).__name__)
    if not any(any(ok in n for ok in SECURE_BACKENDS) for n in names):
        raise RuntimeError("No secure password storage was found on this computer, so I will not save your key.")
    return keyring


def save_ai_key(key):
    _keyring().set_password(AI_SERVICE, AI_ACCOUNT, key.strip())


def load_ai_key():
    try:
        return _keyring().get_password(AI_SERVICE, AI_ACCOUNT)
    except RuntimeError:
        return None


def delete_ai_key():
    try:
        _keyring().delete_password(AI_SERVICE, AI_ACCOUNT)
    except Exception:
        pass


# ---------- per-streamer profiles ----------
def profile_key(plat, streamer):
    return f"{plat.lower()}:{streamer.strip().lower()}"


def load_profiles(path=PROFILES):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_profiles(profiles, path=PROFILES):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(profiles, f, indent=2)
    os.replace(tmp, path)


def streamer_from(plat, url, chat_path=None):
    """The streamer's name, or None when it can't be found."""
    if plat == "Kick":
        m = re.search(r"kick\.com/([^/\s?]+)", url)
        return m.group(1) if m else None
    if plat == "Twitch" and chat_path and os.path.exists(chat_path):
        try:
            with open(chat_path, "r", encoding="utf-8", errors="ignore") as f:
                head = f.read(60000)
            m = re.search(r'"streamer"\s*:\s*\{[^}]*?"name"\s*:\s*"([^"]+)"', head)
            return m.group(1) if m else None
        except OSError:
            return None
    return None


def youtube_channel(url):
    """Channel name via yt-dlp (needs internet). None if it can't be read."""
    try:
        args = ["--skip-download", "--no-playlist", "--print", "%(channel)s", url]
        cmd = ca.ytdlp_base(*args) if ca is not None else [sys.executable, "-m", "yt_dlp", *args]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60,
                           creationflags=NOFLASH)
        lines = [l.strip() for l in r.stdout.splitlines() if l.strip()]
        return lines[-1] if r.returncode == 0 and lines and lines[-1] != "NA" else None
    except Exception:
        return None


# ---------- finding where the action starts ----------
def auto_start(audio, sr=16000, lead=3.0, min_keep=8.0):
    """Seconds to cut from the front of a clip: the point where the sound picks up, minus a short lead-in."""
    import numpy as np
    n = len(audio)
    dur = n / sr
    if dur <= min_keep:
        return 0.0
    hop = int(sr * 0.25)
    k = n // hop
    if k < 8:
        return 0.0
    rms = np.sqrt(np.mean(np.asarray(audio[:k * hop], dtype=np.float64).reshape(k, hop) ** 2, axis=1))
    sm = np.convolve(rms, np.ones(4) / 4, mode="same")      # one second of smoothing
    peak = float(sm.max())
    if peak < 1e-4:
        return 0.0
    first = int(np.argmax(sm >= 0.3 * peak))
    start = max(0.0, first * 0.25 - lead)
    if dur - start < min_keep:
        start = max(0.0, dur - min_keep)
    return round(start, 2)


# ---------- moments ----------
def existing_starts(raw_dir, plat, vid):
    """Start times (seconds) of clips of this stream that are already downloaded."""
    out = []
    pat = re.compile(rf"^{re.escape(plat.lower())}_{re.escape(vid)}_(\d\d)-(\d\d)-(\d\d)\.mp4$")
    if os.path.isdir(raw_dir):
        for name in os.listdir(raw_dir):
            m = pat.match(name)
            if m:
                h, mi, s = map(int, m.groups())
                out.append(h * 3600 + mi * 60 + s)
    return out


def pick_moments(clips, n, min_gap=30, taken=()):
    """Strongest n moments that are not close to each other or to ones already downloaded."""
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


def chat_context(comments, t0, t1, topn=8):
    """What chat was typing during a moment: message count and the most repeated lines."""
    msgs = [re.sub(r"\s+", " ", b.strip().lower())[:60] for (t, _u, b) in comments if t0 <= t <= t1 and b.strip()]
    top = [f"{m} (x{n})" if n > 1 else m for m, n in collections.Counter(msgs).most_common(topn)]
    return {"messages": len(msgs), "top": top}


# ---------- schedule ----------
def plan_schedule(n, per_week, hour, minute, now=None):
    """n posting times, spread evenly over the week starting tomorrow (local time)."""
    per_week = max(1, min(14, int(per_week)))
    now = now or dt.datetime.now().astimezone()
    out = []
    for i in range(n):
        week, k = divmod(i, per_week)
        day = week * 7 + (k * 7) // per_week + 1
        out.append((now + dt.timedelta(days=day)).replace(hour=hour, minute=minute, second=0, microsecond=0))
    return out


def rfc3339_utc(d):
    return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_hhmm(text):
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", text or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ValueError("Use a time like 18:00")
    return int(m.group(1)), int(m.group(2))


# ---------- yt-dlp upkeep ----------
def update_ytdlp(log):
    log("Updating yt-dlp (Twitch, Kick and YouTube change often)...")
    r = subprocess.run([sys.executable, "-m", "pip", "install", "-U", "yt-dlp[default]"], capture_output=True, text=True,
                       creationflags=NOFLASH)
    log("yt-dlp updated." if r.returncode == 0 else "Could not update yt-dlp: " + r.stderr[-150:])
    return r.returncode == 0


# ---------- AI text ----------
SYSTEM = ("You write the on-screen text for short vertical clips cut from live streams (YouTube Shorts and TikTok). "
          "Use only facts that appear in the transcript or chat lines you are given. Never invent names, scores or events. "
          "Answer with one JSON object and nothing else.")


def build_prompt(transcript, chat, streamer):
    t = (transcript or "").strip()[:1500] or "(no speech)"
    lines = "\n".join("- " + l for l in (chat or {}).get("top", [])) or "- (no chat lines)"
    n = (chat or {}).get("messages", 0)
    return (f"Streamer: {streamer or 'unknown'}\n\nWhat was said in the clip (may be imperfect):\n{t}\n\n"
            f"What chat was typing during the moment ({n} messages; most repeated shown):\n{lines}\n\n"
            "Write:\n"
            "- \"title\": at most 60 characters, clear and curious, no false claims, no hashtags.\n"
            "- \"caption\": one short sentence followed by 2 or 3 relevant hashtags.\n"
            "\nReturn exactly this JSON shape: {\"title\": \"...\", \"caption\": \"...\"}")


def _clean(s, limit):
    s = re.sub(r"<[^>]*>", "", str(s or ""))
    s = re.sub(r"\s+", " ", s).replace("<", "").replace(">", "").strip().strip('"')
    return s[:limit].rstrip()


def parse_ai_json(text):
    m = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not m:
        raise AIError("The AI answer was not usable. Try again.")
    try:
        d = json.loads(m.group(0))
    except ValueError:
        raise AIError("The AI answer was not usable. Try again.")
    title = _clean(d.get("title"), 70)
    if not title:
        raise AIError("The AI answer was missing a title. Try again.")
    return {"title": title, "caption": _clean(d.get("caption"), 400)}


def _explain(code, body):
    low = (body or "").lower()
    if "credit balance" in low or "billing" in low:
        return "Your Anthropic credit balance is too low. Add credit at console.anthropic.com, then try again."
    if code in (401, 403):
        return "Anthropic did not accept the API key. Press 'Set Anthropic key' and paste it again."
    if code == 429:
        return "Too many requests to Anthropic at once. Wait a minute and try again."
    if code in (500, 502, 503, 529):
        return "Anthropic is busy right now. Try again in a minute."
    try:
        msg = json.loads(body).get("error", {}).get("message")
    except Exception:
        msg = None
    return f"Anthropic error {code}: {(msg or body or '')[:200]}"


def ai_suggest(transcript, chat, streamer, api_key, base=AI_BASE, model=AI_MODEL, wait=2.0):
    """Title and caption drafted by Claude Haiku."""
    payload = json.dumps({"model": model, "max_tokens": 600, "system": SYSTEM,
                          "messages": [{"role": "user", "content": build_prompt(transcript, chat, streamer)}]}).encode()
    headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
    for attempt in (1, 2):
        try:
            req = urllib.request.Request(base + "/v1/messages", data=payload, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.loads(r.read())
            break
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            if attempt == 1 and e.code in (429, 500, 502, 503, 529):
                time.sleep(wait)
                continue
            raise AIError(_explain(e.code, body))
        except urllib.error.URLError as e:
            raise AIError("Could not reach Anthropic. Check your internet. (" + str(e.reason)[:60] + ")")
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    return parse_ai_json(text)

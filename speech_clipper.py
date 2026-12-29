#!/usr/bin/env python3
"""Speech-based moment finding for regular YouTube videos and podcasts."""
import hashlib
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import tempfile
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

import hook_text as ht

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(HERE, "work")
NOFLASH = getattr(subprocess, "CREATE_NO_WINDOW", 0)
WINDOW = 10.0
MIN_GAP = 30.0
AUDIO_EXTS = (".mp3", ".m4a", ".wav", ".ogg", ".opus", ".flac", ".aac", ".wma", ".aiff", ".aif")
VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".ts")
MEDIA_EXTS = AUDIO_EXTS + VIDEO_EXTS
SUBTITLE_EXTS = (".vtt", ".srt")

HOOK_PHRASES = {
    "here's why": 2.4, "here is why": 2.4, "the reason": 2.0, "the truth": 2.2,
    "turns out": 2.1, "what if": 1.9, "let me tell you": 1.8, "to be honest": 1.5,
    "in fact": 1.4, "the point is": 1.7, "the problem is": 1.8, "i promise": 1.5,
    "no way": 2.4, "oh my god": 2.4, "what the": 1.8, "the secret": 2.5,
    "you won't believe": 3.0, "you will not believe": 3.0, "believe it or not": 2.0,
    "i can't believe": 2.2, "i cannot believe": 2.2, "check this out": 1.6,
    "listen to this": 1.6, "watch this": 1.5, "guess what": 1.8,
    "дело в том": 1.8, "оказывается": 2.0, "на самом деле": 1.6,
    "представь себе": 1.8, "представьте себе": 1.8, "не может быть": 2.4,
    "вот в чем дело": 1.8, "самое главное": 1.5, "честно говоря": 1.3,
}
HOOK_WORDS = {
    "secret": 2.2, "secrets": 2.2, "truth": 1.4, "actually": 1.0, "imagine": 1.4,
    "never": 0.9, "always": 0.7, "everybody": 0.9, "nobody": 1.1, "everyone": 0.8,
    "crazy": 1.9, "insane": 2.1, "unbelievable": 2.4, "incredible": 1.7,
    "amazing": 1.4, "shocking": 1.8, "shocked": 1.7, "surprising": 1.5,
    "worst": 1.6, "best": 0.9, "mistake": 1.6, "problem": 0.9, "reason": 0.8,
    "discovered": 1.7, "learned": 0.8, "realize": 1.0, "realized": 1.0,
    "changed": 1.1, "stop": 0.8, "wait": 0.9, "listen": 0.8, "remember": 0.7,
    "million": 1.3, "billion": 1.8, "thousand": 0.7, "money": 0.8, "free": 0.7,
    "love": 0.8, "hate": 1.1, "fear": 1.0, "scared": 1.3, "danger": 1.3,
    "dangerous": 1.4, "warning": 1.1, "impossible": 1.4, "possible": 0.5,
    "funny": 1.1, "laugh": 1.3, "laughing": 1.3, "laughter": 1.8,
    "lol": 1.8, "lmao": 2.1, "lmfao": 2.1, "haha": 1.8, "hahaha": 1.8,
    "damn": 1.0, "shit": 1.1, "fuck": 1.2, "fucking": 1.2, "holy": 1.4,
    "wow": 1.5, "whoa": 1.5, "ouch": 1.2, "yikes": 1.4, "finally": 0.8,
    "huge": 1.0, "massive": 1.1, "tiny": 0.6, "weird": 1.0, "strange": 1.0,
    "simple": 0.5, "trick": 1.2, "hack": 1.1, "warning": 1.1,
    "секрет": 2.0, "правда": 1.2, "представь": 1.4, "представьте": 1.4,
    "никогда": 0.9, "всегда": 0.7, "безумно": 1.8, "сумасшедший": 1.8,
    "невероятно": 2.1, "удивительно": 1.5, "страшно": 1.2, "опасно": 1.3,
    "ошибка": 1.4, "проблема": 0.9, "причина": 0.8, "деньги": 0.8,
    "миллион": 1.3, "миллиард": 1.8, "смешно": 1.3, "смех": 1.3,
    "хаха": 1.7, "хахаха": 1.7, "лол": 1.7, "стоп": 0.8, "подожди": 0.9,
    "слушай": 0.8, "запомни": 0.7, "внезапно": 1.5, "оказывается": 1.7,
}
DIRECT_WORDS = {"you", "your", "youre", "youve", "youd", "youll", "тебя", "тебе", "ты", "вас", "вам", "вы"}
LAUGH_RE = re.compile(r"\b(?:h[ae]h[ae]+h?|l[oa]+l+|lmao|lmfao|rofl)\b", re.I)
NUMBER_RE = re.compile(r"\b\d[\d,.]*\b|\b\d+(?:\.\d+)?%")
WORD_RE = re.compile(r"[a-zа-яё]+(?:'[a-zа-яё]+)?|\d[\d,.]*%?", re.I)
TIMING_RE = re.compile(r"^\s*((?:\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{1,3})\s*-->\s*((?:\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{1,3})")
TAG_RE = re.compile(r"<[^>]+>")
SPEECH_FLOOR = {"Fewer, stronger clips": 6.0, "Normal": 4.0, "More clips": 2.2}
SPEECH_MIN_CUES = {"Fewer, stronger clips": 2, "Normal": 1, "More clips": 1}


def _ca():
    import clip_app
    return clip_app


def _work():
    os.makedirs(WORK, exist_ok=True)
    return WORK


def _safe_id(text, prefix="podcast"):
    raw = str(text or "").strip().strip('"')
    if "://" in raw:
        path = urllib.parse.urlsplit(raw).path
    else:
        path = raw
    base = os.path.splitext(os.path.basename(path.replace("\\", "/").rstrip("/")))[0]
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", base).strip("_")[:30] or "audio"
    key = os.path.normcase(raw)
    digest = hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()[:8]
    return f"{prefix}_{slug}_{digest}"


def media_kind(text):
    raw = str(text or "").strip().strip('"')
    if os.path.isfile(os.path.expanduser(raw)):
        ext = os.path.splitext(raw)[1].lower()
        if ext in MEDIA_EXTS:
            return "Podcast"
        return None
    if re.match(r"^https?://", raw, re.I):
        path = urllib.parse.urlsplit(raw).path.lower()
        ext = os.path.splitext(path)[1]
        if ext in MEDIA_EXTS:
            return "Podcast"
        low = raw.lower()
        if ext in (".xml", ".rss") or "podcast" in low or "/feed" in path or "feeds." in low:
            return "Podcast"
    return None


def _find_media_stem(stem):
    folder, base = os.path.split(stem)
    try:
        names = os.listdir(folder)
    except OSError:
        return None
    for name in sorted(names):
        if not name.startswith(base + ".") or name.endswith((".part", ".ytdl", ".json", ".vtt", ".srt")):
            continue
        if os.path.splitext(name)[1].lower() not in MEDIA_EXTS:
            continue
        path = os.path.join(folder, name)
        try:
            if os.path.getsize(path) > 1000:
                return path
        except OSError:
            pass
    return None


def _run_quiet(cmd, timeout=120):
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                           errors="replace", timeout=timeout, creationflags=NOFLASH)
        return r.returncode, r.stdout or ""
    except (OSError, subprocess.SubprocessError) as e:
        return 1, str(e)


def _atomic_json(path, data):
    _work()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def _load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _sub_time(value):
    value = value.replace(",", ".")
    parts = value.split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return float(parts[0])


def parse_subtitle_text(text):
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    segments = []
    i = 0
    while i < len(lines):
        m = TIMING_RE.match(lines[i])
        if not m:
            i += 1
            continue
        start, end = _sub_time(m.group(1)), _sub_time(m.group(2))
        i += 1
        body = []
        while i < len(lines) and lines[i].strip() and not TIMING_RE.match(lines[i]):
            raw = lines[i].strip()
            if raw and not raw.startswith(("NOTE", "STYLE", "REGION")):
                clean = TAG_RE.sub("", raw)
                clean = (clean.replace("&nbsp;", " ").replace("&amp;", "&")
                         .replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
                         .replace("&#39;", "'"))
                clean = re.sub(r"\s+", " ", clean).strip()
                if clean:
                    body.append(clean)
            i += 1
        text_line = " ".join(body).strip()
        if text_line and end > start:
            if not segments or text_line.lower() != segments[-1][2].lower():
                segments.append([round(start, 2), round(end, 2), text_line])
        while i < len(lines) and not lines[i].strip():
            i += 1
    return segments


def load_subtitle_file(path):
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
            return parse_subtitle_text(f.read())
    except OSError:
        return []


def _segments_from_words(words):
    segments, cur = [], []
    for item in words:
        try:
            st, en, text = float(item[0]), float(item[1]), str(item[2]).strip()
        except (TypeError, ValueError, IndexError):
            continue
        if not text:
            continue
        if cur and (st - cur[-1][1] > 0.8 or en - cur[0][0] > 6.0 or len(cur) >= 16):
            text_line = " ".join(w[2] for w in cur).strip()
            segments.append([round(cur[0][0], 2), round(cur[-1][1], 2), text_line])
            cur = []
        cur.append((st, en, text))
    if cur:
        segments.append([round(cur[0][0], 2), round(cur[-1][1], 2), " ".join(w[2] for w in cur).strip()])
    return segments


def _language_code(label):
    try:
        import caption_app as cap
        return cap.LANGS.get(label)
    except Exception:
        return None


def _transcribe(path, model, lang_label, log):
    import caption_app as cap
    log(f"Transcribing speech locally with Whisper ({model})...")
    words = cap.transcribe(path, model, _language_code(lang_label), log)
    if not words:
        return []
    return _segments_from_words(words)


def _audio_profile(path, bucket=WINDOW):
    try:
        import numpy as np
    except ImportError:
        return []
    rate = 8000
    step = rate // 2
    frame_bytes = step * 4
    cmd = ["ffmpeg", "-v", "error", "-i", path, "-vn", "-map", "0:a:0", "-ac", "1",
           "-ar", str(rate), "-f", "f32le", "pipe:1"]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                creationflags=NOFLASH)
    except OSError:
        return []
    rms = []
    tail = b""
    try:
        while True:
            chunk = proc.stdout.read(frame_bytes * 64)
            if not chunk:
                break
            data = tail + chunk
            count = len(data) // frame_bytes
            if count:
                block = np.frombuffer(data[:count * frame_bytes], dtype=np.float32).reshape(count, step)
                vals = np.sqrt(np.mean(block.astype(np.float64) ** 2, axis=1))
                rms.extend(float(v) for v in vals)
                tail = data[count * frame_bytes:]
            else:
                tail = data
    finally:
        try:
            proc.stdout.close()
        except OSError:
            pass
        if proc.poll() is None:
            proc.terminate()
    if proc.wait() != 0 or not rms:
        return []
    per_bucket = max(1, int(round(bucket / 0.5)))
    out = []
    for i in range(0, len(rms), per_bucket):
        vals = np.asarray(rms[i:i + per_bucket], dtype=np.float64)
        if vals.size == 0:
            out.append(-120.0)
            continue
        level = float(np.percentile(vals, 85))
        db = 20.0 * math.log10(max(level, 1e-7))
        out.append(round(db, 2))
    return out


def _youtube_meta(vid, url, log):
    cache = os.path.join(_work(), f"yt_{vid}.meta.json")
    data = _load_json(cache)
    if data and "language" in data:
        return data
    cmd = _ca().ytdlp_base("--skip-download", "--no-playlist", "--no-warnings",
                           "--print", "%(language)s\t%(duration)s\t%(title)s", url)
    rc, out = _run_quiet(cmd, timeout=90)
    language, duration, title = "", 0.0, ""
    if rc == 0 and out.strip():
        line = out.strip().splitlines()[-1]
        parts = line.split("\t")
        if parts:
            raw_lang = parts[0].strip()
            language = "" if raw_lang in ("NA", "None") else raw_lang
        if len(parts) > 1:
            try:
                duration = float(parts[1])
            except ValueError:
                duration = 0.0
        if len(parts) > 2:
            title = parts[2].strip()
    data = {"language": language, "duration": duration, "title": title}
    if language or duration:
        _atomic_json(cache, data)
    return data


def _youtube_subtitles(info, meta, log):
    ca = _ca()
    _plat, vid, url = info
    raw = (meta.get("language") or "").strip()
    base = raw.split("-")[0] if raw else "en"
    if not base or base.lower() in ("na", "none"):
        base = "en"
    langs = [base]
    if raw and raw.lower() != base.lower():
        langs.append(raw)
    tmp = tempfile.mkdtemp(prefix="subs_", dir=_work())
    try:
        log("Looking for subtitles on the video...")
        cmd = ca.ytdlp_base("--skip-download", "--write-subs", "--write-auto-subs",
                            "--sub-langs", ",".join(dict.fromkeys(langs)),
                            "--sub-format", "vtt/best", "--no-playlist", "--no-warnings",
                            "-o", os.path.join(tmp, "s.%(ext)s"), url)
        rc, out = _run_quiet(cmd, timeout=120)
        files = [os.path.join(tmp, n) for n in sorted(os.listdir(tmp))
                 if n.lower().endswith(SUBTITLE_EXTS)]
        for path in files:
            segs = load_subtitle_file(path)
            if segs:
                return segs
        if rc != 0:
            err = next((ln.strip() for ln in reversed(out.splitlines()) if "ERROR" in ln or "error" in ln), "")
            if err:
                log("   subtitles unavailable: " + err[:180])
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _youtube_audio(vid, url, log):
    ca = _ca()
    stem = os.path.join(_work(), f"yt_{vid}.audio")
    existing = _find_media_stem(stem)
    if existing:
        return existing
    log("No usable subtitles found. Downloading the audio for local transcription...")
    cmd = ca.ytdlp_base(url, "-f", "ba/b", "--no-playlist", "--no-warnings", "--no-part",
                       "-o", stem + ".%(ext)s")
    rc = ca.run(cmd, log)
    path = _find_media_stem(stem)
    if rc != 0 or not path:
        raise RuntimeError("Could not download audio from this YouTube video. "
                           "If the log reports HTTP 403, make sure the BgUtils PO-token provider is installed (see README), "
                           "then wait a few minutes and retry if YouTube is temporarily throttling this network.")
    return path


def _youtube_transcript(info, log, model, lang_label):
    _plat, vid, url = info
    cache_path = os.path.join(_work(), f"yt_{vid}.transcript.json")
    cached = _load_json(cache_path)
    if cached and cached.get("segments"):
        log(f"Using the saved transcript ({cached.get('source', 'speech')}).")
        return cached
    meta = _youtube_meta(vid, url, log)
    segs = _youtube_subtitles(info, meta, log)
    source = "subtitles"
    audio_path = None
    if not segs:
        source = "whisper"
        audio_path = _youtube_audio(vid, url, log)
        segs = _transcribe(audio_path, model, lang_label, log)
    if not segs:
        raise RuntimeError("No speech was found in this video.")
    duration = float(meta.get("duration") or 0.0)
    if duration <= 0:
        duration = float(segs[-1][1]) + 1.0
    audio_db = _audio_profile(audio_path) if audio_path else []
    data = {"segments": segs, "duration": duration, "source": source,
            "language": meta.get("language") or "", "audio_db": audio_db}
    _atomic_json(cache_path, data)
    if audio_path:
        try:
            os.remove(audio_path)
        except OSError:
            pass
    log(f"Read {len(segs)} transcript segments using {source}.")
    return data


def _feed_url_from_bytes(raw, base_url, log):
    text = raw.decode("utf-8", "replace")
    if not re.search(r"<(?:rss|feed)\b", text[:4096], re.I):
        return None
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None

    def local(tag):
        return tag.rsplit("}", 1)[-1].lower()

    entries = [node for node in root.iter() if local(node.tag) in ("item", "entry")]
    for entry in entries:
        media = None
        for node in entry.iter():
            tag = local(node.tag)
            if tag == "enclosure":
                url = node.attrib.get("url")
                typ = (node.attrib.get("type") or "").lower()
                if url and (not typ or typ.startswith(("audio", "video"))):
                    media = url
                    break
            if tag == "link":
                rel = (node.attrib.get("rel") or "").lower()
                href = node.attrib.get("href")
                typ = (node.attrib.get("type") or "").lower()
                if href and rel == "enclosure" and (not typ or typ.startswith(("audio", "video"))):
                    media = href
                    break
        if media:
            title = ""
            for node in entry.iter():
                if local(node.tag) in ("title", "name") and node.text:
                    title = re.sub(r"\s+", " ", node.text).strip()
                    break
            log("Podcast feed episode: " + (title[:90] if title else media))
            return urllib.parse.urljoin(base_url, media)
    return None


def resolve_media_url(source, log):
    text = str(source or "").strip().strip('"')
    path = os.path.abspath(os.path.expanduser(text))
    if os.path.isfile(path):
        return path
    if not re.match(r"^https?://", text, re.I):
        raise RuntimeError("That podcast file was not found: " + text)
    parsed = urllib.parse.urlsplit(text)
    ext = os.path.splitext(parsed.path.lower())[1]
    if ext in MEDIA_EXTS:
        return text
    try:
        req = urllib.request.Request(text, headers={"User-Agent": "ClipStudio/1.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read(16 * 1024 * 1024)
        if re.search(r"<(?:rss|feed)\b", raw[:4096].decode("utf-8", "replace"), re.I):
            resolved = _feed_url_from_bytes(raw, text, log)
            if resolved:
                log("Resolved the podcast feed to its latest episode.")
                return resolved
    except Exception as e:
        log("   could not read the podcast feed: " + str(e)[:140])
    return text


def media_source(info, log):
    plat, vid, source = info
    resolved = resolve_media_url(source, log)
    if os.path.isfile(resolved):
        return os.path.abspath(resolved), resolved
    ca = _ca()
    key = hashlib.sha1(resolved.encode("utf-8", "replace")).hexdigest()[:12]
    stem = os.path.join(_work(), f"pod_{key}.source")
    existing = _find_media_stem(stem)
    if existing:
        return existing, resolved
    log("Downloading the podcast episode...")
    cmd = ca.ytdlp_base(resolved, "-f", "bv*[height<=1080]+ba/b[height<=1080]/b",
                       "--merge-output-format", "mp4", "--no-playlist", "--no-warnings",
                       "--no-part", "-o", stem + ".%(ext)s")
    rc = ca.run(cmd, log)
    path = _find_media_stem(stem)
    if rc != 0 or not path:
        raise RuntimeError("Could not download the podcast episode from that URL.")
    return path, resolved


def probe_media(path):
    cmd = ["ffprobe", "-v", "error", "-show_entries",
           "format=duration:stream=codec_type:stream_disposition=attached_pic", "-of", "json", path]
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                           creationflags=NOFLASH)
        data = json.loads(r.stdout or "{}")
    except (OSError, ValueError):
        data = {}
    try:
        duration = float((data.get("format") or {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    has_video, has_audio = False, False
    for st in data.get("streams") or []:
        typ = st.get("codec_type")
        if typ == "audio":
            has_audio = True
        elif typ == "video":
            disp = st.get("disposition") or {}
            if not disp.get("attached_pic"):
                has_video = True
    return {"duration": duration, "has_video": has_video, "has_audio": has_audio}


def _file_fingerprint(path):
    try:
        st = os.stat(path)
        return f"{os.path.abspath(path)}|{st.st_size}|{st.st_mtime_ns}"
    except OSError:
        return os.path.abspath(path)


def _sidecar_subtitle(path):
    stem, ext = os.path.splitext(path)
    for cand in (stem + ".vtt", stem + ".srt", path + ".vtt", path + ".srt"):
        if os.path.isfile(cand):
            segs = load_subtitle_file(cand)
            if segs:
                return segs
    return None


def _podcast_transcript(info, log, model, lang_label):
    _plat, vid, _source = info
    source_path, resolved = media_source(info, log)
    fingerprint = _file_fingerprint(source_path)
    cache_path = os.path.join(_work(), f"pod_{vid}.transcript.json")
    cached = _load_json(cache_path)
    if cached and cached.get("segments") and cached.get("fingerprint") == fingerprint:
        log(f"Using the saved podcast transcript ({cached.get('source', 'speech')}).")
        return cached
    meta = probe_media(source_path)
    segs = _sidecar_subtitle(source_path)
    source = "subtitles"
    if not segs:
        source = "whisper"
        segs = _transcribe(source_path, model, lang_label, log)
    if not segs:
        raise RuntimeError("No speech was recognised in this podcast.")
    duration = float(meta.get("duration") or 0.0) or float(segs[-1][1]) + 1.0
    audio_db = _audio_profile(source_path) if meta.get("has_audio") else []
    data = {"segments": segs, "duration": duration, "source": source, "fingerprint": fingerprint,
            "resolved": resolved, "audio_db": audio_db, "media": meta}
    _atomic_json(cache_path, data)
    log(f"Read {len(segs)} transcript segments using {source}.")
    return data


def get_transcript(info, log, model="base", lang_label="Auto-detect"):
    plat = info[0]
    if plat == "YouTube":
        return _youtube_transcript(info, log, model, lang_label)
    if plat == "Podcast":
        return _podcast_transcript(info, log, model, lang_label)
    raise RuntimeError("Speech moment finding is not available for " + str(plat) + ".")


def _signal_details(text):
    low = " " + re.sub(r"\s+", " ", str(text or "").lower()) + " "
    score, cues = 0.0, 0
    for phrase, weight in HOOK_PHRASES.items():
        if phrase in low:
            score += weight
            cues += 1
    tokens = [re.sub(r"[^a-zа-яё0-9']", "", t.lower()) for t in WORD_RE.findall(low)]
    tokens = [t for t in tokens if t]
    seen = set()
    for tok in tokens:
        if tok in seen:
            continue
        seen.add(tok)
        if tok in HOOK_WORDS:
            score += HOOK_WORDS[tok]
            cues += 1
    laughs = LAUGH_RE.findall(low)
    if laughs:
        score += min(2.4, 1.7 + 0.3 * (len(laughs) - 1))
        cues += 1
    if NUMBER_RE.search(low):
        score += 0.7
        cues += 1
    bangs = low.count("!")
    if bangs:
        score += min(1.4, 0.7 * bangs)
    questions = low.count("?")
    if questions:
        score += min(1.2, 0.7 * questions)
        cues += 1
    if any(tok in DIRECT_WORDS for tok in tokens):
        score += 0.7
        cues += 1
    if tokens:
        score += min(1.2, len(tokens) / 12.0)
    return score, cues


def _audio_bonus(profile, index):
    if not profile or index >= len(profile):
        return 0.0, 0
    values = [v for v in profile if v > -55.0]
    if len(values) < 4:
        return 0.0, 0
    level = profile[index]
    if level <= -48.0:
        return 0.0, 0
    median = statistics.median(values)
    louder = max(0.0, min(2.0, (level - median) / 5.0))
    prev = [profile[j] for j in range(max(0, index - 6), index) if profile[j] > -55.0]
    base = statistics.median(prev) if prev else median
    jump = max(0.0, min(2.0, (level - base) / 4.0))
    bonus = 0.45 * louder + 0.75 * jump
    return bonus, 1 if bonus >= 0.6 else 0


def _speech_units(segments):
    """Groups subtitle/Whisper lines into sentence-like units."""
    rows = []
    for item in segments or []:
        try:
            st, en, text = float(item[0]), float(item[1]), str(item[2]).strip()
        except (TypeError, ValueError, IndexError):
            continue
        if en > st and text:
            rows.append((st, en, text))
    units, cur = [], None
    for st, en, text in sorted(rows):
        if cur is None:
            cur = [st, en, text]
            continue
        gap = st - cur[1]
        if gap <= 0.9 and not ht._sentence_end(cur[2]) and len(cur[2]) + len(text) <= 220:
            cur[1] = en
            cur[2] = cur[2] + " " + text
        else:
            units.append(tuple(cur))
            cur = [st, en, text]
    if cur is not None:
        units.append(tuple(cur))
    return units


def _auto_clip_bounds(units, peak, length, target=30.0, min_len=12.0, max_len=45.0):
    """Snaps a detected peak to complete spoken sentences around it."""
    if not units:
        return None
    target = max(6.0, min(90.0, float(target)))
    min_len = max(4.0, min(target * 0.55, float(min_len)))
    max_len = max(target, min(120.0, float(max_len)))
    peak = max(0.0, min(float(length), float(peak)))
    idx = None
    for i, (st, en, _text) in enumerate(units):
        if st <= peak <= en:
            idx = i
            break
    if idx is None:
        idx = min(range(len(units)), key=lambda i: min(abs(units[i][0] - peak),
                                                        abs(units[i][1] - peak)))
    start_i = idx
    while start_i > 0:
        prev_st, _prev_en, _t = units[start_i - 1]
        if peak - prev_st > 8.0:
            break
        if units[idx][1] - prev_st > max_len:
            break
        start_i -= 1
    end_i = idx
    while end_i + 1 < len(units):
        nxt = units[end_i + 1]
        if nxt[0] - units[end_i][1] > 0.9:
            break
        if nxt[1] - units[start_i][0] > target * 1.2:
            break
        end_i += 1
        if units[end_i][1] - units[start_i][0] >= target * 0.8 and ht._sentence_end(units[end_i][2]):
            break
    if units[end_i][1] - units[start_i][0] < min_len:
        while end_i + 1 < len(units) and units[end_i + 1][1] - units[start_i][0] <= max_len:
            if units[end_i + 1][0] - units[end_i][1] > 1.5:
                break
            end_i += 1
            if units[end_i][1] - units[start_i][0] >= min_len:
                break
    if units[end_i][1] - units[start_i][0] < min_len:
        while start_i > 0 and units[end_i][1] - units[start_i - 1][0] <= max_len:
            if units[start_i][0] - units[start_i - 1][1] > 1.5:
                break
            start_i -= 1
            if units[end_i][1] - units[start_i][0] >= min_len:
                break
    while end_i > idx and units[end_i][1] - units[start_i][0] > max_len:
        end_i -= 1
    while start_i < idx and units[end_i][1] - units[start_i][0] > max_len:
        start_i += 1
    start = max(0.0, units[start_i][0] - 0.20)
    end = min(float(length), units[end_i][1] + 0.30)
    if end - start > max_len:
        if start <= 0.0:
            end = min(float(length), max_len + start)
        else:
            start = max(0.0, end - max_len)
    if end - start < min_len:
        if end >= float(length) - 0.01:
            start = max(0.0, end - min_len)
        else:
            end = min(float(length), start + min_len)
    if end - start < 2.0:
        return None
    return int(round(start)), int(round(end)), units[start_i][0], units[end_i][1]


def moments_from_transcript(transcript, pre, post, sens, top, auto_timing=False, target=30.0,
                            pool_top=None):
    segments = transcript.get("segments") or []
    if not segments:
        raise RuntimeError("The transcript is empty.")
    audio_db = transcript.get("audio_db") or []
    length = float(transcript.get("duration") or 0.0)
    if length <= 0:
        length = float(segments[-1][1]) + 1.0
    units = _speech_units(segments)
    bucket_count = max(1, int(math.ceil(length / WINDOW)))
    buckets = [[] for _ in range(bucket_count)]
    for item in segments:
        try:
            st, en, text = float(item[0]), float(item[1]), str(item[2])
        except (TypeError, ValueError, IndexError):
            continue
        if en <= st or not text.strip():
            continue
        idx = max(0, min(bucket_count - 1, int(st // WINDOW)))
        buckets[idx].append((st, en, text.strip()))
    candidates = []
    for idx, items in enumerate(buckets):
        if not items:
            continue
        text = " ".join(t for _s, _e, t in items)
        raw, cues = _signal_details(text)
        best_score, peak = -1.0, idx * WINDOW
        for st, _en, t in items:
            seg_score, _seg_cues = _signal_details(t)
            if seg_score > best_score:
                best_score = seg_score
                peak = st
        if best_score < 0:
            best_score = 0.0
        bonus, audio_cue = _audio_bonus(audio_db, idx)
        score = raw + bonus
        cues += audio_cue
        if score <= 0 or cues <= 0:
            continue
        candidates.append({"bucket": idx, "peak": float(peak), "score": score, "cues": cues})
    if not candidates:
        raise RuntimeError("Found speech, but no clear standout moments. Try Sensitivity: More clips.")
    max_score = max(c["score"] for c in candidates)
    floor = SPEECH_FLOOR.get(sens, 4.0)
    min_cues = SPEECH_MIN_CUES.get(sens, 1)
    shortlist = [c for c in candidates if c["score"] >= floor and c["cues"] >= min_cues]
    if not shortlist:
        shortlist = [c for c in candidates if c["cues"] >= 1 and c["score"] >= max(0.6, max_score * 0.45)]
    if not shortlist:
        shortlist = sorted(candidates, key=lambda c: -c["score"])[:1]
    pool = sorted(shortlist, key=lambda c: (-c["score"], c["peak"]))
    limit = max(int(top), int(pool_top or top))
    chosen = []
    for cand in pool:
        if any(abs(cand["peak"] - other["peak"]) < MIN_GAP for other in chosen):
            continue
        chosen.append(cand)
        if len(chosen) >= limit:
            break
    if not chosen and pool:
        chosen = [pool[0]]
    total = float(pre) + WINDOW + float(post)
    clips = []
    for cand in chosen:
        peak = cand["peak"]
        if auto_timing:
            bounds = _auto_clip_bounds(units, peak, length, target=target)
            if bounds:
                start, end = float(bounds[0]), float(bounds[1])
            else:
                start = max(0.0, peak - pre)
                end = min(length, peak + WINDOW + post)
        else:
            start = max(0.0, peak - pre)
            end = min(length, peak + WINDOW + post)
            if length >= total and end - start < total:
                if start <= 0.0:
                    end = min(length, total)
                else:
                    start = max(0.0, length - total)
                    end = length
        if end - start < 2.0:
            continue
        clip_text = " ".join(u[2] for u in units if u[1] > start + 0.05 and u[0] < end - 0.05)
        if not clip_text:
            clip_text = " ".join(str(s[2]) for s in segments
                                 if float(s[1]) > start and float(s[0]) < end)
        frac = max(0.0, min(1.0, (peak - start) / max(0.1, end - start)))
        words = [w for w in re.findall(r"\w+(?:['’]\w+)*", clip_text) if any(ch.isalpha() for ch in w)]
        clips.append({
            "start": int(round(start)), "end": int(round(end)),
            "score": round(cand["score"], 2), "chatters": cand["cues"],
            "signals": cand["cues"], "t": round(peak, 2), "source": "speech",
            "transcript": transcript.get("source", "speech"),
            "timing": "auto" if auto_timing else "manual",
            "text": clip_text[:1400],
            "speech_rate": round(len(words) / max(0.1, end - start), 2),
            "hook_text": ht.best_hook(clip_text, frac) or ht.fallback(),
        })
    clips.sort(key=lambda c: c["start"])
    return clips, length


def moments_for(info, options, log):
    model = options.get("model") or "base"
    lang_label = options.get("lang") or "Auto-detect"
    transcript = get_transcript(info, log, model, lang_label)
    auto = bool(options.get("auto_timing", False))
    clips, length = moments_from_transcript(
        transcript,
        max(1, int(options.get("pre", 20))),
        max(1, int(options.get("post", 8))),
        options.get("sens", "Normal"),
        max(1, int(options.get("top", 15))),
        auto_timing=auto,
        target=float(options.get("auto_target", 30.0)),
        pool_top=options.get("pool_top"),
    )
    note = "Moments were found from the speech track using automatic boundaries." if auto \
        else "Moments were found from the speech track."
    return clips, length, note


def probe_audio_clip(info, clip, out_stem, log, cancel_event=None):
    ca = _ca()
    if cancel_event is not None and cancel_event.is_set():
        raise ca.Cancelled()
    source_path, _resolved = media_source(info, log)
    os.makedirs(os.path.dirname(out_stem), exist_ok=True)
    dst = out_stem + ".wav"
    start = max(0.0, float(clip["start"]))
    dur = max(0.2, float(clip["end"]) - start)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{start:.3f}",
           "-t", f"{dur:.3f}", "-i", source_path, "-vn", "-map", "0:a:0", "-ac", "1",
           "-ar", "8000", "-c:a", "pcm_s16le", dst]
    rc = ca.run(cmd, log, cancel_event=cancel_event)
    if cancel_event is not None and cancel_event.is_set():
        raise ca.Cancelled()
    if rc != 0 or not os.path.exists(dst) or os.path.getsize(dst) < 200:
        return rc or 1, None
    return 0, dst


def _cover_filter(width, height, duration):
    image = (f"color=c=0x0b0e16:s={int(width)}x{int(height)}:r=30:d={max(0.5, duration):.3f}[bg];"
             f"[0:a]showwaves=s={int(width)}x{max(160, int(height * 0.20))}:mode=cline:"
             f"colors=0x7c5cff|0x36d399:rate=30:scale=sqrt[wave];"
             f"[bg][wave]overlay=(W-w)/2:H*0.30[v]")
    return image


def cut_clip(info, clip, dst, quality, log, preview_size=None, cancel_event=None):
    ca = _ca()
    if cancel_event is not None and cancel_event.is_set():
        raise ca.Cancelled()
    source_path, _resolved = media_source(info, log)
    meta = probe_media(source_path)
    start = max(0.0, float(clip["start"]))
    dur = max(0.2, float(clip["end"]) - start)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    temp_out = dst + ".part.mp4"
    flags = ["-y", "-nostats", "-loglevel", "error"]
    if meta.get("has_video"):
        q = 360 if preview_size else int(str(quality).replace("p", "").strip() or 1080)
        vf = f"scale=-2:min(ih\\,{q})"
        cmd = ["ffmpeg", *flags, "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", source_path,
               "-vf", vf, "-c:v", "libx264", "-preset", "veryfast" if preview_size else "fast",
               "-crf", "24" if preview_size else "20", "-c:a", "aac", "-b:a", "160k",
               "-movflags", "+faststart", temp_out]
    else:
        if preview_size:
            width, height = int(preview_size[0]), int(preview_size[1])
        else:
            width, height = 1080, 1920
        graph = _cover_filter(width, height, dur)
        cmd = ["ffmpeg", *flags, "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", source_path,
               "-filter_complex", graph, "-map", "[v]", "-map", "0:a:0", "-t", f"{dur:.3f}",
               "-c:v", "libx264", "-preset", "veryfast" if preview_size else "fast",
               "-crf", "24" if preview_size else "20", "-pix_fmt", "yuv420p",
               "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", temp_out]
    try:
        rc = ca.run(cmd, log, cancel_event=cancel_event)
    except Exception:
        try:
            if os.path.exists(temp_out):
                os.remove(temp_out)
        except OSError:
            pass
        raise
    if rc != 0 or not os.path.exists(temp_out) or os.path.getsize(temp_out) < 1000:
        try:
            if os.path.exists(temp_out):
                os.remove(temp_out)
        except OSError:
            pass
        raise RuntimeError("could not cut this podcast moment")
    os.replace(temp_out, dst)
    return dst


def still_for(info, target, width, height, tmp_dst, log, cancel_event=None):
    ca = _ca()
    if cancel_event is not None and cancel_event.is_set():
        raise ca.Cancelled()
    source_path, _resolved = media_source(info, log)
    meta = probe_media(source_path)
    if meta.get("has_video"):
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{max(0.0, float(target)):.3f}",
               "-i", source_path, "-frames:v", "1",
               "-vf", f"scale={int(width)}:{int(height)}:force_original_aspect_ratio=decrease",
               "-f", "image2", tmp_dst]
    else:
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
               f"color=c=0x0b0e16:s={int(width)}x{int(height)}:d=1", "-frames:v", "1",
               "-f", "image2", tmp_dst]
    rc = ca.run(cmd, log, cancel_event=cancel_event)
    if cancel_event is not None and cancel_event.is_set():
        raise ca.Cancelled()
    if rc != 0 or not os.path.exists(tmp_dst):
        raise RuntimeError("could not make a picture")
    return tmp_dst

#!/usr/bin/env python3
"""Picks a short retention hook from speech and builds the ASS overlay."""
import os
import re
import shutil
import subprocess
import tempfile

NOFLASH = getattr(subprocess, "CREATE_NO_WINDOW", 0)

SENTENCE_END = re.compile(r'[.!?…]["\')\]]*$')
SENTENCE_SPLIT = re.compile(r'(?<=[.!?…])\s+')
TOKEN_RE = re.compile(r"[A-Za-z0-9А-Яа-яЁёÄÖÜäöüß']+")
POWER = {
    "secret": 2.2, "truth": 1.8, "never": 1.1, "nobody": 1.3, "everyone": 1.0,
    "crazy": 1.7, "insane": 2.0, "unbelievable": 2.3, "incredible": 1.7,
    "shocking": 1.8, "worst": 1.5, "best": 1.0, "mistake": 1.5, "problem": 1.0,
    "discovered": 1.6, "changed": 1.1, "impossible": 1.4, "danger": 1.3,
    "warning": 1.1, "money": 1.0, "million": 1.3, "billion": 1.7, "free": 0.8,
    "wait": 0.8, "listen": 0.8, "watch": 0.8, "stop": 0.8, "actually": 0.9,
    "but": 0.6, "because": 0.5, "finally": 0.8, "huge": 1.0, "massive": 1.1,
    "weird": 1.0, "hack": 1.0, "trick": 1.1, "simple": 0.6, "right": 0.5,
}
DIRECT = {"you", "your", "youre", "youve", "youd", "youll", "yourself"}
STOP = {"a", "an", "the", "and", "or", "but", "so", "to", "of", "in", "on",
        "at", "for", "with", "from", "that", "this", "it", "is", "are", "was",
        "were", "be", "been", "being", "i", "we", "they", "he", "she", "my",
        "our", "their", "his", "her", "me", "us", "them", "as", "by", "if",
        "then", "than", "just", "really", "very", "can", "could", "would",
        "should", "will", "do", "does", "did", "have", "has", "had"}
FILLER_START = re.compile(
    r"^(?:(?:and|so|but|well|look|okay|ok|yeah|right|like|um+|uh+|erm+|"
    r"you know|i mean|honestly|basically|actually)\b[\s,]+)+", re.I)


def _clean(text):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    text = re.sub(r"^[-–—•]\s*", "", text)
    return text


def _before_fillers(text):
    prev = None
    out = _clean(text)
    while out != prev:
        prev = out
        out = FILLER_START.sub("", out).strip()
    return out


def _tokens(text):
    return [t.lower() for t in TOKEN_RE.findall(text)]


def _sentence_end(text):
    return bool(SENTENCE_END.search(_clean(text)))


def _score_sentence(text, peak_frac=None):
    clean = _before_fillers(text)
    low = " " + clean.lower() + " "
    toks = _tokens(clean)
    if not toks:
        return -9.0
    score = 0.0
    n = len(toks)
    if 5 <= n <= 14:
        score += 2.2
    elif n < 4:
        score -= 1.2
    else:
        score -= 0.7
    if clean.endswith("?"):
        score += 1.9
    elif clean.endswith("!"):
        score += 1.2
    if re.search(r"\d", clean):
        score += 1.0
    for w in set(toks):
        score += POWER.get(w, 0.0)
        if w in DIRECT:
            score += 0.7
    if " you " in low or low.startswith(" you "):
        score += 0.5
    if any(w in toks for w in ("secret", "truth", "nobody", "never", "change",
                               "changed", "stop", "wait", "listen")):
        score += 0.8
    if peak_frac is not None:
        score -= 0.8 * min(1.0, abs(peak_frac - 0.42) * 2.0)
    if n > 18:
        score -= 1.5
    return score


def _fit_words(text, limit=11):
    toks = _clean(text).split()
    if len(toks) <= limit:
        return " ".join(toks)
    while toks and toks[-1].lower().strip(".,!?;:") in STOP:
        toks.pop()
    cut = toks[:limit]
    while cut and cut[-1].lower().strip(".,!?;:") in STOP:
        cut.pop()
    out = " ".join(cut).strip(" ,;:-")
    return (out + "…") if out else ""


def best_hook(text, peak_fraction=None):
    """Choose the strongest retention line from a transcript excerpt."""
    text = _clean(text)
    if not text:
        return ""
    pieces = []
    for part in SENTENCE_SPLIT.split(text):
        part = _before_fillers(part)
        if part:
            pieces.append(part)
    if len(pieces) <= 1:
        parts = re.split(r"(?<=[,;:])\s+", text)
        if len(parts) > 1:
            pieces = [_before_fillers(p) for p in parts if _clean(p)]
    if not pieces:
        return ""
    ranked = sorted(
        ((_score_sentence(p, peak_fraction), i, p) for i, p in enumerate(pieces)),
        key=lambda x: (-x[0], x[1]))
    score, _idx, chosen = ranked[0]
    chosen = _before_fillers(chosen).strip(' ,;:-')
    chosen = _fit_words(chosen, 11)
    if not chosen:
        return "WAIT FOR IT..."
    chosen = chosen[0].upper() + chosen[1:]
    if len(chosen.split()) < 2:
        return "WAIT FOR IT..."
    return chosen[:120]


def _group_words(words):
    segs, cur = [], []
    for item in words or []:
        try:
            st, en, text = float(item[0]), float(item[1]), str(item[2]).strip()
        except (TypeError, ValueError, IndexError):
            continue
        if not text:
            continue
        if cur and (st - cur[-1][1] > 0.8 or en - cur[0][0] > 6.0 or len(cur) >= 16):
            segs.append([cur[0][0], cur[-1][1], " ".join(w[2] for w in cur)])
            cur = []
        cur.append((st, en, text))
    if cur:
        segs.append([cur[0][0], cur[-1][1], " ".join(w[2] for w in cur)])
    return segs


def from_segments(segments, peak=None, start=0.0, end=None):
    rows = []
    for item in segments or []:
        try:
            st, en, text = float(item[0]), float(item[1]), str(item[2]).strip()
        except (TypeError, ValueError, IndexError):
            continue
        if not text:
            continue
        if end is not None and st >= end + 1.0:
            continue
        if en < start - 1.0:
            continue
        rows.append((st, en, text))
    if not rows:
        return ""
    if peak is not None:
        p = float(peak)
        near = [r for r in rows if p - 4.0 <= r[0] <= p + 8.0]
        if near:
            rows = near
    joined = " ".join(r[2] for r in rows)
    peak_frac = None
    if peak is not None and rows:
        span = max(0.1, rows[-1][1] - rows[0][0])
        peak_frac = max(0.0, min(1.0, (float(peak) - rows[0][0]) / span))
    return best_hook(joined, peak_frac)


def _lang_code(lang):
    try:
        import caption_app as cap
        if isinstance(lang, str):
            return cap.LANGS.get(lang) if lang in cap.LANGS else (lang if len(lang) <= 5 else None)
    except Exception:
        pass
    return None


def from_video(path, model="base", lang="Auto-detect", log=print, start=0.0, duration=14.0):
    """Transcribes a short window and picks a hook text; never raises."""
    tmp = tempfile.mkdtemp(prefix="hook_text_")
    try:
        wav = os.path.join(tmp, "audio.wav")
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
               "-ss", f"{max(0.0, float(start)):.3f}", "-t", f"{max(1.0, float(duration)):.3f}",
               "-i", path, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav]
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=NOFLASH)
        if r.returncode != 0 or not os.path.exists(wav) or os.path.getsize(wav) < 500:
            return ""
        import caption_app as cap
        words = cap.transcribe(wav, model or "base", _lang_code(lang), log)
        segs = _group_words(words)
        text = from_segments(segs)
        if text:
            log("   auto hook text: " + text)
        return text
    except Exception as e:
        if log:
            log("   auto hook text unavailable: " + str(e))
        return ""
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def fallback(text=""):
    return best_hook(text) or "WAIT FOR IT..."


def _ass_time(t):
    t = max(0.0, float(t))
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def _escape_ass(text):
    return text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")


def wrap_hook(text, width=22, max_lines=2):
    text = re.sub(r"\s+", " ", _clean(text)).strip().upper()
    if not text:
        return []
    lines, cur = [], []
    for word in text.split():
        trial = " ".join(cur + [word])
        if cur and len(trial) > width:
            lines.append(" ".join(cur))
            cur = [word]
            if len(lines) >= max_lines:
                break
        else:
            cur.append(word)
    if len(lines) < max_lines and cur:
        lines.append(" ".join(cur))
    if len(lines) == max_lines and len(" ".join(lines).split()) < len(text.split()):
        last = lines[-1].rstrip(".,;:-")
        if len(last) >= width - 1:
            last = last[:width - 1].rstrip() + "…"
        lines[-1] = last
    return lines[:max_lines]


def build_ass(text, length, width=1080, height=1920, start=0.12, end=None):
    lines = wrap_hook(text)
    if not lines:
        return ""
    length = max(0.5, float(length))
    end = length - 0.10 if end is None else float(end)
    start = max(0.0, min(float(start), max(0.0, end - 0.35)))
    dialogue = r"\N".join(_escape_ass(line) for line in lines)
    style = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: %d\nPlayResY: %d\n"
        "WrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, "
        "ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
        "MarginR, MarginV, Encoding\n"
        "Style: Hook,Arial Black,82,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,"
        "-1,0,0,0,100,100,2,0,1,7,3,8,36,36,108,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
        "Effect, Text\n"
        "Dialogue: 0,%s,%s,Hook,,0,0,0,,{\\fad(100,140)\\fscx86\\fscy86\\t(0,140,\\fscx100\\fscy100)}%s\n"
    ) % (int(width), int(height), _ass_time(start), _ass_time(end), dialogue)
    return style

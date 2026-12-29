#!/usr/bin/env python3
"""
chat_clipper.py - find clip-worthy moments from a TwitchDownloader chat JSON.

How it works:
  1. Splits chat into fixed buckets (default 10s).
  2. Scores each bucket: real unique chatters + a bonus for reaction words/emotes.
     Number/link spam (e.g. chess rating guesses) is ignored so it cannot fake a spike.
  3. Compares each bucket to a rolling baseline (mean/std of the previous N buckets),
     and requires a few real reaction messages near the peak.
  4. Merges neighboring hot buckets, keeps the peak.
  5. Starts each clip BEFORE the peak (chat reacts late) and ends shortly after.
  6. Writes clips.csv and cut_clips.sh (ffmpeg commands).

Usage:
  python chat_clipper.py chat.json
  python chat_clipper.py chat.json --video stream.mp4 --vertical
  python chat_clipper.py chat.json --video stream.mp4 --pre 25 --post 10 --top 20

Then:  bash clips/cut_clips.sh
No third-party packages needed (Python 3.8+). ffmpeg is needed only to cut clips.
"""
import argparse
import csv
import json
import os
import re
import shlex
import statistics
from collections import defaultdict

DEFAULT_KEYWORDS = [
    "kekw", "kek", "lul", "lulw", "lmao", "lmfao", "omegalul", "pog", "pogchamp", "poggers",
    "clip it", "clip that", "no way", "wtf", "omg", "holy", "lol", "icant",
    "monkas", "pepega", "sadge", "w ", "gg", "insane", "crazy", "bruh", "f",
    "xdd", "xd", "son", "stare",
]

URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.I)
NUM_ONLY_RE = re.compile(r"[\d\W_]+")
NAME_NUM_RE = re.compile(r"[a-z0-9_]{1,30}\s+\d{1,4}")
REPEAT_RE = re.compile(r"^(?:f+|w+|l+|xd+|lol+|lo+l+|lmf?ao+|kekw+|[\?!.]+|\)+)$")


def _is_spam(body):
    """Guess/number spam (chess ratings, scores, links) that fakes a chat spike."""
    b = (body or "").strip()
    if not b:
        return True
    low = b.lower()
    if URL_RE.search(low):
        return True
    if NUM_ONLY_RE.fullmatch(b) and any(ch.isdigit() for ch in b):
        return True
    if NAME_NUM_RE.fullmatch(low):
        return True
    if re.search(r"\brating\b", low) and re.search(r"\d", low):
        return True
    if re.fullmatch(r"\d+v\d+", low):
        return False
    digits = sum(ch.isdigit() for ch in b)
    if digits >= 2:
        letters = sum(ch.isalpha() for ch in b)
        if digits >= max(2, letters * 1.5):
            return True
        if len(low.split()) <= 4 and re.search(r"\b\d{3,5}\b", low) and "%" not in low:
            return True
    return False


def _is_reaction(body, word_keys, phrase_keys):
    """True for emote/reaction words, including repeated letters like ffff or lolol."""
    b = (body or "").strip()
    if not b:
        return False
    tokens = set(re.findall(r"[a-z0-9']+", b))
    if tokens & word_keys:
        return True
    if any(p in b for p in phrase_keys):
        return True
    return bool(REPEAT_RE.fullmatch(b))


def load_comments(path):
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    comments = data["comments"] if isinstance(data, dict) else data
    out = []
    for c in comments:
        try:
            t = float(c["content_offset_seconds"])
        except (KeyError, TypeError, ValueError):
            continue
        commenter = c.get("commenter") or {}
        user = commenter.get("name") or commenter.get("display_name") or c.get("_id", "?")
        body = (c.get("message") or {}).get("body", "") or ""
        out.append((t, str(user), body.lower()))
    out.sort(key=lambda x: x[0])
    return out, data if isinstance(data, dict) else {}


def find_spikes(comments, a):
    size = a.bucket
    keywords = [k.lower().strip() for k in a.keywords if k and k.strip()]
    word_keys = {k for k in keywords if " " not in k}
    phrase_keys = [k for k in keywords if " " in k]
    chatters = defaultdict(set)
    reactions = defaultdict(int)
    msgs = defaultdict(int)
    spam = defaultdict(int)
    n = 0
    ignored = 0
    for t, user, body in comments:
        if t < 0:
            continue
        b = int(t // size)
        msgs[b] += 1
        n = max(n, b + 1)
        reaction = _is_reaction(body, word_keys, phrase_keys)
        if not reaction and _is_spam(body):
            spam[b] += 1
            ignored += 1
            continue
        chatters[b].add(user)
        if reaction:
            reactions[b] += 1

    scores = [len(chatters[i]) + a.reaction_weight * reactions[i] for i in range(n)]

    min_reactions = getattr(a, "min_reactions", 0)
    hot = []
    for i in range(n):
        history = scores[max(0, i - a.baseline_buckets):i]
        if len(history) < 3:  # not enough baseline yet
            continue
        mean = statistics.fmean(history)
        std = max(statistics.pstdev(history), 1.0)  # floor avoids divide-by-tiny
        z = (scores[i] - mean) / std
        reaction_near = sum(reactions[j] for j in range(max(0, i - 1), min(n, i + 2)))
        if (z >= a.z and scores[i] >= a.min_score and scores[i] >= a.min_ratio * mean
                and reaction_near >= min_reactions):
            hot.append((i, scores[i], z, reaction_near))

    # merge neighboring hot buckets, keep the strongest as the peak
    groups, cur = [], []
    for item in hot:
        if cur and (item[0] - cur[-1][0]) * size > a.merge_gap:
            groups.append(cur)
            cur = []
        cur.append(item)
    if cur:
        groups.append(cur)

    spikes = []
    for g in groups:
        peak = max(g, key=lambda x: x[1])
        spikes.append({
            "peak_bucket": peak[0],
            "score": peak[1],
            "z": peak[2],
            "unique_chatters": len(chatters[peak[0]]),
            "messages": msgs[peak[0]],
            "reactions": peak[3],
            "spam": spam[peak[0]],
            "ignored": ignored,
            "group_start": g[0][0] * size,
            "group_end": (g[-1][0] + 1) * size,
        })
    return spikes


def fmt(sec):
    sec = max(0, int(sec))
    return f"{sec // 3600:02d}:{(sec % 3600) // 60:02d}:{sec % 60:02d}"


def main():
    p = argparse.ArgumentParser(description="Find clip moments from Twitch chat spikes.")
    p.add_argument("chat_json", help="chat JSON exported by TwitchDownloader")
    p.add_argument("--video", help="video file, used to build ffmpeg commands")
    p.add_argument("--out", default="clips", help="output folder (default: clips)")
    p.add_argument("--bucket", type=int, default=10, help="bucket size in seconds")
    p.add_argument("--baseline-buckets", type=int, default=18,
                   help="how many previous buckets form the baseline (18 x 10s = 3 min)")
    p.add_argument("--z", type=float, default=2.5, help="std devs above baseline to flag")
    p.add_argument("--min-score", type=float, default=6, help="ignore spikes weaker than this")
    p.add_argument("--min-ratio", type=float, default=2.0,
                   help="spike must be at least this many times the baseline average")
    p.add_argument("--reaction-weight", type=float, default=0.5,
                   help="bonus per message with a reaction word/emote")
    p.add_argument("--min-reactions", type=int, default=0,
                   help="require this many reaction messages near the peak")
    p.add_argument("--merge-gap", type=int, default=30,
                   help="merge hot buckets closer than this many seconds")
    p.add_argument("--pre", type=int, default=20, help="seconds BEFORE the spike to start")
    p.add_argument("--post", type=int, default=8, help="seconds after the spike bucket to end")
    p.add_argument("--max-len", type=int, default=60, help="cap clip length in seconds")
    p.add_argument("--top", type=int, default=15, help="keep only the N strongest spikes")
    p.add_argument("--keywords", nargs="*", default=DEFAULT_KEYWORDS,
                   help="reaction words (replaces the default list)")
    p.add_argument("--vertical", action="store_true",
                   help="crop to 9:16 (center crop) and scale to 1080x1920")
    a = p.parse_args()

    comments, meta = load_comments(a.chat_json)
    if not comments:
        raise SystemExit("No comments found. Is this a TwitchDownloader chat JSON?")

    video_len = None
    v = meta.get("video") or {}
    try:
        if v.get("length"):
            video_len = float(v["length"])
    except (TypeError, ValueError):
        pass
    if not video_len and "end" in v and "start" in v:
        video_len = float(v["end"]) - float(v["start"])
    if not video_len:
        video_len = comments[-1][0] + 30

    spikes = find_spikes(comments, a)
    spikes.sort(key=lambda s: s["score"], reverse=True)
    spikes = spikes[: a.top]

    clips = []
    for s in spikes:
        peak_start = s["peak_bucket"] * a.bucket
        start = max(0, peak_start - a.pre)
        end = min(video_len, peak_start + a.bucket + a.post)
        if end - start > a.max_len:
            end = start + a.max_len
        clips.append({**s, "start": start, "end": end})
    clips.sort(key=lambda c: c["start"])  # chronological, numbered for easy review

    os.makedirs(a.out, exist_ok=True)

    csv_path = os.path.join(a.out, "clips.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["clip", "start", "end", "peak_time", "score", "z", "unique_chatters", "messages"])
        for i, c in enumerate(clips, 1):
            w.writerow([i, fmt(c["start"]), fmt(c["end"]), fmt(c["peak_bucket"] * a.bucket),
                        round(c["score"], 1), round(c["z"], 1), c["unique_chatters"], c["messages"]])

    print(f"{len(comments)} messages, ~{fmt(video_len)} of chat, {len(clips)} clips found\n")
    print(f"{'#':>3}  {'start':>8}  {'end':>8}  {'score':>6}  {'z':>5}  chatters")
    for i, c in enumerate(clips, 1):
        print(f"{i:>3}  {fmt(c['start'])}  {fmt(c['end'])}  {c['score']:>6.1f}  {c['z']:>5.1f}  {c['unique_chatters']}")
    ignored = max((c.get("ignored", 0) for c in spikes), default=0)
    if ignored:
        print(f"\nIgnored {ignored} number/link spam messages while scoring.")

    if a.video:
        sh_path = os.path.join(a.out, "cut_clips.sh")
        vf = ["-vf", "crop=ih*9/16:ih,scale=1080:1920"] if a.vertical else []
        with open(sh_path, "w", encoding="utf-8") as f:
            f.write("#!/usr/bin/env bash\nset -e\n")
            for i, c in enumerate(clips, 1):
                out_file = os.path.join(a.out, f"clip_{i:02d}_{fmt(c['start']).replace(':', '-')}.mp4")
                cmd = ["ffmpeg", "-y", "-ss", str(int(c["start"])), "-i", a.video,
                       "-t", str(int(c["end"] - c["start"])), *vf,
                       "-c:v", "libx264", "-preset", "fast", "-crf", "20",
                       "-c:a", "aac", "-b:a", "160k", out_file]
                f.write(" ".join(shlex.quote(x) for x in cmd) + "\n")
        os.chmod(sh_path, 0o755)
        print(f"\nWrote {csv_path} and {sh_path}\nRun:  bash {sh_path}")
    else:
        print(f"\nWrote {csv_path}. Add --video <file> to get ffmpeg cut commands.")


if __name__ == "__main__":
    main()

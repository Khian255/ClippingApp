#!/usr/bin/env python3
"""Local, candidate-centric moment scoring.

Adapted from FluidCut local's fluidcut/signals.py (commit
d49737da085d72f93231f75f95e02be59d9cf659), Copyright (c) 2026 Cyphen
Innovations Private Limited, under the MIT License. See
licenses/fluidcut-local-LICENSE.txt for the full notice.

The original module scores a whole media file. This adaptation scores a
shortlist of candidate windows, so remote streams still need only chat,
subtitles/transcript, and short audio probes. YAMNet is optional and is
downloaded once into work/models; if it or onnxruntime is unavailable, the
remaining local signals are used.
"""
from __future__ import annotations

import hashlib
import math
import os
import subprocess
import urllib.request
from pathlib import Path

import numpy as np

BIN = 0.5
SR = 16000
STEP = int(SR * BIN)
CHUNK_SECONDS = 120
MODEL_URL = (
    "https://huggingface.co/zeropointnine/yamnet-onnx/resolve/"
    "ac2ca3bd45d12ec1f19f1144205ea529b4e9dedf/yamnet.onnx"
)
MODEL_SHA256 = "1510041dce24a2e9e84ec546807ac408ae496da6d1ed41bc3ccba649623f8e19"
MODEL_FILENAME = "yamnet-ac2ca3bd.onnx"
NOFLASH = getattr(subprocess, "CREATE_NO_WINDOW", 0)

REACTIONS = {
    "laughter": (13, 15, 16, 17, 18),
    "shout": (6, 7, 8, 9, 11),
    "gasp": (39,),
    "cheer": (61, 62),
}
WEIGHTS = {"base": 1.0, "reaction": 1.0, "loudness": 0.5, "speech_rate": 0.25}
FLOORS = {"base": 2.0, "reaction": 0.05, "loudness": 1.5, "speech_rate": 1.0}

_SESSION = None
_SESSION_PATH = None
_SESSION_INPUT = "waveform"
_SESSION_OUTPUT = "output_0"
_DISABLED = False
_WARNED = set()


class RankCancelled(Exception):
    """Raised when the caller cancels local signal scoring."""


def reset_runtime_state():
    """Forget the loaded model and warnings (used by tests)."""
    global _SESSION, _SESSION_PATH, _SESSION_INPUT, _SESSION_OUTPUT, _DISABLED
    _SESSION = None
    _SESSION_PATH = None
    _SESSION_INPUT = "waveform"
    _SESSION_OUTPUT = "output_0"
    _DISABLED = False
    _WARNED.clear()


def _check_cancel(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise RankCancelled()


def _num(value, default=0.0):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(default)
    return number if math.isfinite(number) else float(default)


def _rate(value):
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _base_score(clip):
    return _num(clip.get("rank_base", clip.get("score", 0.0)))


def _positive_z(values, floor):
    values = list(values)
    out = np.zeros(len(values), dtype=np.float64)
    if not values:
        return out
    arr = np.array(
        [np.nan if value is None or not math.isfinite(float(value)) else float(value)
         for value in values],
        dtype=np.float64,
    )
    present = np.isfinite(arr)
    if not np.any(present):
        return out
    work = arr[present]
    median = float(np.median(work))
    spread = max(1.4826 * float(np.median(np.abs(work - median))), float(floor))
    out[present] = np.clip((work - median) / spread, 0.0, 6.0)
    return out


def _display_score(total_z):
    return round(min(100.0, max(1.0, 50.0 + 6.0 * float(total_z))), 1)


def _why(evidence, clip):
    parts = []
    reaction = evidence.get("reaction")
    if reaction and reaction.get("z", 0.0) >= 1.5:
        parts.append(
            f"{reaction['kind']} detected (YAMNet {reaction['prob']:.2f}, "
            f"{reaction['z']:.1f} sigma)"
        )
    base = evidence.get("base")
    if base and base.get("z", 0.0) >= 1.5:
        if clip.get("source") == "speech":
            parts.append(f"strong speech hook cues (score {base['score']:g})")
        else:
            parts.append(f"strong chat spike (score {base['score']:g})")
    loudness = evidence.get("loudness")
    if loudness and loudness.get("z", 0.0) >= 1.5:
        parts.append(f"audio {loudness['rise_db']:.0f} dB above its median")
    speech_rate = evidence.get("speech_rate")
    if speech_rate and speech_rate.get("z", 0.0) >= 1.5 \
            and speech_rate.get("words_per_s", 0.0) >= 3.0:
        parts.append(f"fast talking ({speech_rate['words_per_s']:.1f} words/s)")
    if not parts:
        return "Best remaining mix of local chat, speech and audio signals."
    text = "; ".join(parts)
    return text[0].upper() + text[1:] + "."


def _score_pool(candidates, audio_features=None):
    clips = [dict(c) for c in candidates or []]
    if not clips:
        return []
    count = len(clips)
    base_values = [_base_score(c) for c in clips]
    base_z = _positive_z(base_values, FLOORS["base"])
    total = WEIGHTS["base"] * base_z
    evidence = [{"base": {"score": round(base_values[i], 2),
                          "z": round(float(base_z[i]), 2)}} for i in range(count)]

    rates = [_rate(c.get("speech_rate")) for c in clips]
    if any(value is not None for value in rates):
        rate_z = _positive_z(rates, FLOORS["speech_rate"])
        total = total + WEIGHTS["speech_rate"] * rate_z
        for i, rate in enumerate(rates):
            if rate is not None:
                evidence[i]["speech_rate"] = {
                    "words_per_s": round(rate, 2),
                    "z": round(float(rate_z[i]), 2),
                }

    if audio_features is not None:
        features = list(audio_features)
        if len(features) < count:
            features.extend([None] * (count - len(features)))
        features = features[:count]
        reactions = [feat.get("reaction_prob") if feat else None for feat in features]
        if any(value is not None for value in reactions):
            reaction_z = _positive_z(reactions, FLOORS["reaction"])
            total = total + WEIGHTS["reaction"] * reaction_z
            for i, feat in enumerate(features):
                if not feat or feat.get("reaction_prob") is None:
                    continue
                evidence[i]["reaction"] = {
                    "kind": feat.get("reaction_kind") or "reaction",
                    "prob": round(_num(feat.get("reaction_prob")), 3),
                    "time": round(_num(feat.get("reaction_time")), 2),
                    "z": round(float(reaction_z[i]), 2),
                }
        loudness = [feat.get("loudness_db") if feat else None for feat in features]
        if any(value is not None for value in loudness):
            loudness_z = _positive_z(loudness, FLOORS["loudness"])
            total = total + WEIGHTS["loudness"] * loudness_z
            for i, feat in enumerate(features):
                if not feat or feat.get("loudness_db") is None:
                    continue
                evidence[i]["loudness"] = {
                    "db": round(_num(feat.get("loudness_db")), 2),
                    "rise_db": round(_num(feat.get("loudness_rise_db")), 2),
                    "z": round(float(loudness_z[i]), 2),
                }

    total = np.asarray(total, dtype=np.float64)
    for i, clip in enumerate(clips):
        nc = dict(clip)
        nc["rank_base"] = round(base_values[i], 2)
        nc["rank_score"] = _display_score(total[i])
        nc["rank_evidence"] = evidence[i]
        nc["rank_reason"] = _why(evidence[i], nc)
        clips[i] = nc
    return clips


def _chronological(clips):
    return sorted(clips, key=lambda c: (_num(c.get("start", 0.0)), _num(c.get("end", 0.0))))


def rank_candidates(candidates, top=None, log=None, cancel_event=None):
    """Initial scoring from chat/speech signals without touching audio."""
    _check_cancel(cancel_event)
    clips = _score_pool(candidates)
    if not clips:
        return []
    if top is not None:
        clips.sort(key=lambda c: (-c["rank_score"], -_base_score(c),
                                  _num(c.get("start", 0.0)), _num(c.get("end", 0.0))))
        clips = clips[:max(0, int(top))]
    return _chronological(clips)


def rank_with_audio(candidates, audio_features, log=None, cancel_event=None):
    """Rescore verified candidates using their local audio features."""
    _check_cancel(cancel_event)
    clips = _score_pool(candidates, audio_features)
    return _chronological(clips)


def model_cache_dir():
    raw = os.environ.get("CLIPPER_MODEL_DIR")
    folder = Path(raw).expanduser() if raw else Path(__file__).resolve().parent / "work" / "models"
    return folder


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1 << 20)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _warn_once(key, log, message):
    if key in _WARNED:
        return
    _WARNED.add(key)
    if log is not None:
        log(message)


def _ensure_model(log=None, cancel_event=None):
    global _DISABLED
    if _DISABLED:
        return None
    _check_cancel(cancel_event)
    folder = model_cache_dir()
    path = folder / MODEL_FILENAME
    if path.exists():
        try:
            if _sha256_file(path) == MODEL_SHA256:
                return path
        except OSError:
            pass
        if log is not None:
            log("The cached local audio reaction model failed its checksum; downloading it again.")
        try:
            path.unlink()
        except OSError:
            pass
    _check_cancel(cancel_event)
    if log is not None:
        log("Preparing the local audio reaction model (YAMNet, 16 MB, one-time download)...")
    tmp = path.with_name(path.name + ".part")
    digest = hashlib.sha256()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(MODEL_URL, timeout=60) as response, open(tmp, "wb") as handle:
            while True:
                _check_cancel(cancel_event)
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                digest.update(chunk)
                handle.write(chunk)
        if digest.hexdigest() != MODEL_SHA256:
            try:
                tmp.unlink()
            except OSError:
                pass
            _DISABLED = True
            _warn_once("model-unavailable", log,
                       "The audio reaction model failed its checksum; using loudness, chat, and speech signals.")
            return None
        tmp.replace(path)
    except RankCancelled:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    except Exception as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        _DISABLED = True
        detail = str(getattr(exc, "reason", "") or exc).strip()
        _warn_once("model-unavailable", log,
                   "Could not download the local audio reaction model"
                   + (f" ({detail})" if detail else "")
                   + "; using loudness, chat, and speech signals.")
        return None
    if log is not None:
        log("Local audio reaction model ready.")
    return path


def _get_session(log=None, cancel_event=None):
    global _SESSION, _SESSION_PATH, _SESSION_INPUT, _SESSION_OUTPUT, _DISABLED
    if _DISABLED:
        return None
    try:
        import onnxruntime as ort
    except Exception:
        _DISABLED = True
        _warn_once("no-onnxruntime", log,
                   "onnxruntime is not installed; using loudness, chat, and speech signals "
                   "without sound-event detection.")
        return None
    path = _ensure_model(log, cancel_event)
    if path is None:
        return None
    key = str(path)
    if _SESSION is not None and _SESSION_PATH == key:
        return _SESSION
    try:
        session = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
        _SESSION_INPUT = session.get_inputs()[0].name
        _SESSION_OUTPUT = session.get_outputs()[0].name
        _SESSION_PATH = key
        _SESSION = (session, _SESSION_INPUT, _SESSION_OUTPUT)
        return _SESSION
    except Exception as exc:
        _DISABLED = True
        _warn_once("session-failed", log,
                   f"Could not load the local audio reaction model ({str(exc).strip() or 'unknown error'}); "
                   "using loudness, chat, and speech signals.")
        return None


def decode_pcm(path):
    """Decode any ffmpeg-readable audio file to mono 16 kHz float32 PCM."""
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-map", "0:a:0",
           "-ac", "1", "-ar", str(SR), "-f", "f32le", "pipe:1"]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              creationflags=NOFLASH)
    except (OSError, ValueError):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    return np.frombuffer(proc.stdout, dtype=np.float32).copy()


def predict_reactions(pcm, log=None, cancel_event=None):
    """Return per-kind reaction probabilities per 0.5 s bin, or None."""
    global _DISABLED, _SESSION
    _check_cancel(cancel_event)
    if pcm is None or len(pcm) < SR:
        return None
    loaded = _get_session(log, cancel_event)
    if loaded is None:
        return None
    session, input_name, output_name = loaded
    bins = len(pcm) // STEP
    out = {name: np.zeros(bins, dtype=np.float32) for name in REACTIONS}
    step = SR * CHUNK_SECONDS
    try:
        for start in range(0, len(pcm), step):
            _check_cancel(cancel_event)
            chunk = np.asarray(pcm[start:start + step], dtype=np.float32)
            if len(chunk) < SR:
                break
            scores = session.run([output_name], {input_name: chunk})[0]
            scores = np.asarray(scores, dtype=np.float32)
            if scores.ndim != 2 or scores.shape[0] == 0:
                raise ValueError("unexpected model output shape")
            centers = start / SR + 0.48 + 0.48 * np.arange(scores.shape[0])
            idx = np.clip((centers / BIN).astype(int), 0, max(0, bins - 1))
            for kind, classes in REACTIONS.items():
                usable = [c for c in classes if c < scores.shape[1]]
                if not usable:
                    continue
                values = scores[:, usable].max(axis=1)
                np.maximum.at(out[kind], idx, values)
    except RankCancelled:
        raise
    except Exception as exc:
        _DISABLED = True
        _SESSION = None
        _warn_once("predict-failed", log,
                   f"Local audio reaction scoring failed ({str(exc).strip() or 'unknown error'}); "
                   "using loudness, chat, and speech signals.")
        return None
    return out


def _loudness_bins(pcm):
    frames = len(pcm) // STEP
    if frames < 3:
        return None
    blocks = np.asarray(pcm[:frames * STEP], dtype=np.float64).reshape(frames, STEP)
    rms = np.sqrt(np.mean(blocks * blocks, axis=1))
    return rms


def stats_from_pcm(pcm, pre=20.0):
    """Existing loudness/focus measurements used to reject silent moments."""
    if pcm is None:
        return None
    rms = _loudness_bins(pcm)
    if rms is None:
        return None
    frames = len(rms)
    first, last = 2, max(2, frames - 1)
    core = rms[first:last]
    if core.size == 0:
        return None
    peak = float(np.max(core))
    median = float(np.median(core))
    peak_i = int(np.argmax(core)) + first
    pre = _num(pre, 20.0)
    w0 = min(max(first, int((pre - 3) / BIN)), last - 1)
    w1 = min(last, max(w0 + 1, int((pre + 13) / BIN)))
    win = rms[w0:w1]
    quiet = 10.0 ** (-42.0 / 20.0)
    strong = int(np.count_nonzero(win > quiet)) if win.size else 0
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
        "focus_sec": focus_i * BIN,
        "focus_strong": strong,
    }


def features_from_pcm(pcm, stats, log=None, cancel_event=None):
    """Extract ranking features from PCM, using YAMNet when it is available."""
    rms = _loudness_bins(pcm)
    if rms is None or stats is None:
        return None
    frames = len(rms)
    first, last = 2, max(2, frames - 1)
    core = rms[first:last]
    median_db = 20.0 * float(np.log10(max(float(np.median(core)), 1e-7))) if core.size else -180.0
    peak_db = float(stats["peak_db"])
    features = {
        "loudness_db": round(peak_db, 2),
        "loudness_rise_db": round(peak_db - median_db, 2),
        "reaction_kind": None,
        "reaction_prob": None,
        "reaction_time": None,
    }
    reactions = predict_reactions(pcm, log=log, cancel_event=cancel_event)
    if not reactions:
        return features
    start, end = first, last
    if end <= start:
        start, end = 0, frames
    best_kind, best_prob, best_bin = None, -1.0, 0
    for kind, values in reactions.items():
        segment = values[start:end]
        if segment.size == 0:
            continue
        index = int(np.argmax(segment))
        prob = float(segment[index])
        if prob > best_prob:
            best_kind, best_prob, best_bin = kind, prob, start + index
    if best_kind is not None:
        features["reaction_kind"] = best_kind
        features["reaction_prob"] = round(max(0.0, best_prob), 4)
        features["reaction_time"] = round(best_bin * BIN, 2)
    return features


def analyze_audio(path, pre=20.0, log=None, cancel_event=None):
    """Decode one candidate and return {'stats': ..., 'features': ...} or None."""
    _check_cancel(cancel_event)
    pcm = decode_pcm(path)
    _check_cancel(cancel_event)
    if pcm is None:
        return None
    stats = stats_from_pcm(pcm, pre=pre)
    if stats is None:
        return None
    features = features_from_pcm(pcm, stats, log=log, cancel_event=cancel_event)
    if features is None:
        return None
    return {"stats": stats, "features": features}

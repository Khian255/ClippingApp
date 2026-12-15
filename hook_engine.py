#!/usr/bin/env python3
"""
Hook Engine - build a short viral intro from a clip's reaction.

The hook is a zoomed facecam teaser with a bouncing arrow, a green ding flash,
and a white camera-flash transition into the full vertical clip. It reuses the
facecam detector in layout_app.py and the ding/shutter sounds in effects_engine.py.

Output naming: <source name>_hook.mp4 next to the source.
"""
import math
import os
import shutil
import subprocess
import tempfile
import time

import effects_engine as fx
import layout_app as la

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(HERE, "work")
ARROW = os.path.join(HERE, "assets", "hook_arrow.png")

OUT_W, OUT_H = 1080, 1920
DEFAULTS = {
    "duration": 1.8,
    "zoom": 1.35,
    "arrow": True,
    "intro_volume": 0.45,
    "facecam": True,
}


def _clamp(value, lo, hi):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return lo
    return max(lo, min(hi, value))


def normalize_opts(opts=None):
    src = opts if isinstance(opts, dict) else {}
    return {
        "duration": round(_clamp(src.get("duration", DEFAULTS["duration"]), 1.0, 4.0), 2),
        "zoom": round(_clamp(src.get("zoom", DEFAULTS["zoom"]), 1.0, 2.0), 2),
        "arrow": bool(src.get("arrow", DEFAULTS["arrow"])),
        "intro_volume": round(_clamp(src.get("intro_volume", DEFAULTS["intro_volume"]), 0.0, 1.0), 2),
        "facecam": bool(src.get("facecam", DEFAULTS["facecam"])),
    }


def hook_of(raw):
    return os.path.splitext(raw)[0] + "_hook.mp4"


def _even(value):
    return max(2, int(float(value) / 2.0) * 2)


def _offset(value):
    return max(0, int(float(value) / 2.0) * 2)


def _reaction_box(width, height, box):
    """Return a 9:16 crop around the detected facecam, or a centre reaction crop."""
    if box:
        bx, by, bw, bh = (float(v) for v in box)
        face_w, face_h = bw * width, bh * height
        cx, cy = (bx + bw / 2.0) * width, (by + bh / 2.0) * height
        ch = max(face_h * 2.3, height * 0.55)
        cw = max(ch * 9.0 / 16.0, face_w * 1.35)
        ch = cw * 16.0 / 9.0
        if ch > height:
            ch, cw = height, height * 9.0 / 16.0
        if cw > width:
            cw, ch = width, width * 16.0 / 9.0
        if ch > height:
            ch = height
            cw = min(cw, ch * 9.0 / 16.0)
        x = max(0.0, min(width - cw, cx - cw / 2.0))
        y = max(0.0, min(height - ch, cy - ch / 2.0))
        if bx < 0.05:
            x = 0.0
        elif bx + bw > 0.95:
            x = width - cw
        if by < 0.05:
            y = 0.0
        elif by + bh > 0.95:
            y = height - ch
        return _even(cw), _even(ch), _offset(x), _offset(y)
    if width >= height:
        ch = height
        cw = ch * 9.0 / 16.0
    else:
        cw = width
        ch = height
    return _even(cw), _even(ch), _offset((width - cw) / 2.0), _offset((height - ch) / 2.0)


def _hook_window(duration, peak, hook_duration):
    """Start/duration of the peek at the reaction, kept inside the source."""
    total = max(0.0, float(duration))
    if total <= 0:
        return 0.0, 0.0
    length = min(float(hook_duration), total)
    try:
        peak = float(peak)
    except (TypeError, ValueError):
        peak = total / 2.0
    peak = max(0.0, min(total, peak))
    end = min(total, peak + 0.35)
    start = max(0.0, end - length)
    if start + length > total:
        start = max(0.0, total - length)
    return start, min(length, total - start)


def _probe_duration(path):
    return fx.probe_duration(path)


def _run(cmd, log):
    return la.run(cmd, log)


def _make_intro(raw, dst, opts, log, box=None, peak=None):
    """Builds the zoomed/arrow hook video and returns its actual duration."""
    W, H, total = la.probe(raw)
    if W <= 0 or H <= 0 or total <= 0:
        raise RuntimeError("could not read " + os.path.basename(raw))
    if box is None and opts["facecam"]:
        log("   looking for the reaction facecam...")
        box = la.detect_cam(raw, log=log)
    if box:
        log("   using the facecam box for the hook.")
    else:
        log("   no facecam box, using a centre reaction crop.")
    start, length = _hook_window(total, peak, opts["duration"])
    if length < 0.35:
        raise RuntimeError("that clip is too short for a hook")
    cw, ch, cx, cy = _reaction_box(W, H, box)
    graph = (
        f"[0:v]crop={cw}:{ch}:{cx}:{cy},"
        f"scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=increase,"
        f"crop={OUT_W}:{OUT_H},setsar=1[base]"
    )
    cmd = ["ffmpeg", "-y", "-hide_banner", "-nostats",
           "-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", raw]
    if opts["arrow"] and os.path.exists(ARROW):
        ax, ay = OUT_W - 270 - 42, 105
        if box:
            bx, by, bw, bh = (float(v) for v in box)
            face_fraction = 0.38 if bx < 0.05 else (0.62 if bx + bw > 0.95 else 0.50)
            face_cx = ((bx + bw * face_fraction) * W - cx) / cw * OUT_W
            face_top = (by * H - cy) / ch * OUT_H
            face_h = bh * H / ch * OUT_H
            ax = max(22, min(OUT_W - 270 - 22, face_cx - 60))
            ay = max(22, min(OUT_H - 270 - 22, face_top + face_h * 0.25 - 243))
        cmd += ["-loop", "1", "-framerate", "30", "-i", ARROW]
        graph += (
            f";[1:v]scale=270:270,format=rgba,colorchannelmixer=aa=0.94[arrow];"
            f"[base][arrow]overlay="
            f"x='{ax}+7*sin(2*PI*t*2)':y='{ay}+9*sin(2*PI*t*2)':"
            f"enable='between(t,0.08,{max(0.1, length - 0.08):.3f})':"
            f"eval=frame:shortest=1[v]"
        )
    else:
        graph += ";[base]null[v]"
    has_audio = fx.has_audio_stream(raw)
    if has_audio:
        graph += f";[0:a]volume={opts['intro_volume']:.3f}[a]"
    cmd += ["-filter_complex", graph, "-map", "[v]"]
    if has_audio:
        cmd += ["-map", "[a]"]
    cmd += ["-r", "30", "-t", f"{length:.3f}",
            "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p"]
    if has_audio:
        cmd += ["-c:a", "aac", "-b:a", "160k", "-ar", "48000"]
    cmd += [dst]
    log(f"> ffmpeg hook intro ({length:.1f}s, {cw}x{ch} crop) ...")
    if _run(cmd, log) != 0 or not os.path.exists(dst) or os.path.getsize(dst) < 5000:
        raise RuntimeError("ffmpeg could not make the hook intro")
    return length


def build_hook_intro(raw, dst, opts=None, log=print, box=None, peak=None):
    """Public helper for the Hook page preview."""
    opts = normalize_opts(opts)
    return _make_intro(raw, dst, opts, log, box=box, peak=peak)


def _add_effects(src, dst, length, opts, log):
    events = [
        {"t": 0.05, "kind": "ding"},
        {"t": max(0.12, length - 0.18), "kind": "shutter"},
    ]
    fx.apply(src, dst, events, fx.load_opts(), log)


def _concat(hook, main, dst, main_duration, log):
    has_main_audio = fx.has_audio_stream(main)
    graph = (
        "[0:v]fps=30,scale=1080:1920,setsar=1[v0];"
        "[1:v]fps=30,scale=1080:1920,setsar=1[v1];"
        "[0:a]aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo[a0];"
    )
    if has_main_audio:
        graph += "[1:a]aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo[a1];"
    else:
        graph += (
            f"anullsrc=channel_layout=stereo:sample_rate=48000,"
            f"atrim=0:{main_duration:.3f}[a1];"
        )
    graph += "[v0][a0][v1][a1]concat=n=2:v=1:a=1[v][a]"
    cmd = ["ffmpeg", "-y", "-hide_banner", "-nostats",
           "-i", hook, "-i", main, "-filter_complex", graph,
           "-map", "[v]", "-map", "[a]",
           "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
           "-movflags", "+faststart", dst]
    log("> ffmpeg joining the hook to the full clip ...")
    if _run(cmd, log) != 0 or not os.path.exists(dst) or os.path.getsize(dst) < 5000:
        raise RuntimeError("ffmpeg could not join the hook and the clip")


def hook_one(raw, main, opts=None, log=print, box=None, peak=None, overwrite=False):
    """Adds the hook in front of main and returns <raw>_hook.mp4."""
    opts = normalize_opts(opts)
    raw = os.path.abspath(raw)
    main = os.path.abspath(main)
    if not os.path.exists(raw):
        raise RuntimeError("File not found: " + raw)
    if not os.path.exists(main):
        raise RuntimeError("File not found: " + main)
    dst = hook_of(raw)
    if os.path.exists(dst) and os.path.getsize(dst) > 5000 and not overwrite:
        log("   hook already exists: " + os.path.basename(dst))
        return dst
    main_duration = _probe_duration(main)
    if main_duration <= 0:
        raise RuntimeError("could not read the length of " + os.path.basename(main))
    os.makedirs(WORK, exist_ok=True)
    temp = tempfile.mkdtemp(prefix="clip_studio_hook_", dir=WORK)
    tmp_dst = dst + ".part.mp4"
    try:
        intro = os.path.join(temp, "intro.mp4")
        with_fx = os.path.join(temp, "intro_fx.mp4")
        joined = os.path.join(temp, "joined.mp4")
        length = _make_intro(raw, intro, opts, log, box=box, peak=peak)
        _add_effects(intro, with_fx, length, opts, log)
        _concat(with_fx, main, joined, main_duration, log)
        if not os.path.exists(joined) or os.path.getsize(joined) < 5000:
            raise RuntimeError("the joined hook is empty")
        os.replace(joined, tmp_dst)
        os.replace(tmp_dst, dst)
        log("   hook saved: " + os.path.basename(dst))
        return dst
    finally:
        if os.path.exists(tmp_dst):
            try:
                os.remove(tmp_dst)
            except OSError:
                pass
        shutil.rmtree(temp, ignore_errors=True)

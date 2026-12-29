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

import numpy as np

import effects_engine as fx
import hook_text as ht
import layout_app as la

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(HERE, "work")
ARROW = os.path.join(HERE, "assets", "hook_arrow.png")
ARROW_SIZE = 270
ARROW_TIP_X = 83.0 / 512.0
ARROW_TIP_Y = 421.0 / 512.0
PEAK_CACHE = {}

OUT_W, OUT_H = 1080, 1920
DEFAULTS = {
    "duration": 1.8,
    "zoom": 1.35,
    "arrow": True,
    "intro_volume": 0.45,
    "facecam": True,
    "cold_open": False,
    "text": "",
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
        "cold_open": bool(src.get("cold_open", DEFAULTS["cold_open"])),
        "text": str(src.get("text") or "").strip()[:140],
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


def _run(cmd, log, cwd=None):
    return la.run(cmd, log, cwd=cwd)


def _audio_activity(raw, fps):
    rate = 8000
    step = max(1, rate // fps)
    frame_bytes = step * 4
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-i", raw, "-map", "0:a:0?",
           "-ac", "1", "-ar", str(rate), "-f", "f32le", "pipe:1"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    scores, tail = [], b""
    try:
        while True:
            chunk = proc.stdout.read(frame_bytes * 128)
            if not chunk:
                break
            data = tail + chunk
            count = len(data) // frame_bytes
            if count:
                block = np.frombuffer(data[:count * frame_bytes], dtype=np.float32).reshape(count, step)
                rms = np.sqrt(np.mean(block * block, axis=1))
                scores.extend(float(v) for v in rms)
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
    ok = proc.wait() == 0
    return scores if ok and scores else None


def _motion_activity(raw, fps):
    width, height = 160, 90
    frame_bytes = width * height
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-i", raw, "-an",
           "-vf", f"fps={fps},scale={width}:{height}:flags=fast_bilinear",
           "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    scores, prev = [], None
    try:
        while True:
            buf = proc.stdout.read(frame_bytes)
            if len(buf) < frame_bytes:
                break
            frame = np.frombuffer(buf, dtype=np.uint8)
            if prev is None:
                scores.append(0.0)
            else:
                scores.append(float(np.mean(np.abs(frame.astype(np.int16) - prev.astype(np.int16)))))
            prev = frame
    finally:
        try:
            proc.stdout.close()
        except OSError:
            pass
        if proc.poll() is None:
            proc.terminate()
    ok = proc.wait() == 0
    return scores if ok and scores else None


def _normalize_curve(values):
    arr = np.asarray(values, dtype=np.float32)
    if arr.size < 4:
        return None
    lo = float(np.percentile(arr, 20.0))
    hi = float(np.percentile(arr, 95.0))
    if hi - lo < 1e-7:
        lo, hi = float(arr.min()), float(arr.max())
    if hi - lo < 1e-7:
        return None
    return np.clip((arr - lo) / (hi - lo), 0.0, 1.0)


def find_peak(raw, duration=None, log=print):
    """Returns the strongest audio/motion moment in seconds, or None."""
    raw = os.path.abspath(raw)
    try:
        st = os.stat(raw)
        key = (os.path.normcase(raw), st.st_size, st.st_mtime_ns)
    except OSError:
        return None
    if key in PEAK_CACHE:
        return PEAK_CACHE[key]
    try:
        if not duration or duration <= 0:
            duration = la.probe(raw)[2]
        if not duration or duration <= 0:
            PEAK_CACHE[key] = None
            return None
        fps = 4
        log("   auto peak: listening for the loudest reaction...")
        audio = _normalize_curve(_audio_activity(raw, fps) or [])
        motion = _normalize_curve(_motion_activity(raw, fps) or [])
        curves = [(c, w) for c, w in ((audio, 0.7), (motion, 0.3)) if c is not None]
        if not curves:
            PEAK_CACHE[key] = None
            log("   auto peak: no clear audio or motion change.")
            return None
        count = min(len(c) for c, _w in curves)
        if count < fps * 2:
            PEAK_CACHE[key] = None
            return None
        total_w = sum(w for _c, w in curves)
        score = sum(c[:count] * w for c, w in curves) / total_w
        window = max(1, int(round(fps)))
        smooth = np.convolve(score, np.ones(window) / window, mode="same")
        lo = min(count - 1, int(round(0.8 * fps)))
        hi = max(lo + 1, count - int(round(0.35 * fps)))
        index = lo + int(np.argmax(smooth[lo:hi]))
        peak = round((index + 0.5) / fps, 3)
        PEAK_CACHE[key] = peak
        if len(PEAK_CACHE) > 64:
            PEAK_CACHE.pop(next(iter(PEAK_CACHE)))
        log(f"   auto peak: {peak:.1f}s into the clip.")
        return peak
    except Exception as e:
        PEAK_CACHE[key] = None
        log("   auto peak skipped: " + str(e))
        return None


def _render_intro(raw, dst, opts, log, box, width, height, start, length):
    """Renders one zoomed, arrow-overlaid intro window."""
    W, H = width, height
    if box:
        log("   using the facecam box for the hook.")
    else:
        log("   no facecam box, using a centre reaction crop.")
    cw, ch, cx, cy = _reaction_box(W, H, box)
    text = str(opts.get("text") or "").strip()
    ass_name = ""
    if text:
        ass_path = os.path.join(os.path.dirname(dst), "hook_text.ass")
        try:
            with open(ass_path, "w", encoding="utf-8") as f:
                f.write(ht.build_ass(text, length, OUT_W, OUT_H))
            ass_name = os.path.basename(ass_path)
            log("   hook text: " + text)
        except Exception as e:
            log("   could not write hook text: " + str(e))
            ass_name = ""
    graph = (
        f"[0:v]crop={cw}:{ch}:{cx}:{cy},"
        f"scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=increase,"
        f"crop={OUT_W}:{OUT_H},setsar=1[base]"
    )
    cmd = ["ffmpeg", "-y", "-hide_banner", "-nostats",
           "-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", raw]
    if opts["arrow"] and os.path.exists(ARROW):
        if box:
            bx, by, bw, bh = (float(v) for v in box)
            target_x = ((bx + bw * 0.5) * W - cx) / cw * OUT_W
            target_y = ((by + bh * 0.45) * H - cy) / ch * OUT_H
        else:
            target_x, target_y = OUT_W * 0.5, OUT_H * 0.42
        ax = target_x - ARROW_SIZE * ARROW_TIP_X
        ay = target_y - ARROW_SIZE * ARROW_TIP_Y
        ax = max(12, min(OUT_W - ARROW_SIZE - 12, ax))
        ay = max(12, min(OUT_H - ARROW_SIZE - 12, ay))
        cmd += ["-loop", "1", "-framerate", "30", "-i", ARROW]
        graph += (
            f";[1:v]scale={ARROW_SIZE}:{ARROW_SIZE},format=rgba,colorchannelmixer=aa=0.94[arrow];"
            f"[base][arrow]overlay="
            f"x='{ax:.1f}+7*sin(2*PI*t*2)':y='{ay:.1f}+9*sin(2*PI*t*2)':"
            f"enable='between(t,0.08,{max(0.1, length - 0.08):.3f})':"
            f"eval=frame:shortest=1[vbase]"
        )
    else:
        graph += ";[base]null[vbase]"
    if ass_name:
        graph += f";[vbase]ass={ass_name}[v]"
    else:
        graph += ";[vbase]null[v]"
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
    out_dir = os.path.dirname(os.path.abspath(dst))
    if _run(cmd, log, cwd=out_dir) != 0 or not os.path.exists(dst) or os.path.getsize(dst) < 5000:
        raise RuntimeError("ffmpeg could not make the hook intro")


def _make_intro(raw, dst, opts, log, box=None, peak=None):
    """Builds the zoomed/arrow hook video and returns its actual duration."""
    W, H, total = la.probe(raw)
    if W <= 0 or H <= 0 or total <= 0:
        raise RuntimeError("could not read " + os.path.basename(raw))
    if box is None and opts["facecam"]:
        log("   looking for the reaction facecam...")
        box = la.detect_cam(raw, log=log)
    if peak is None:
        peak = find_peak(raw, total, log)
    start, length = _hook_window(total, peak, opts["duration"])
    if length < 0.35:
        raise RuntimeError("that clip is too short for a hook")
    _render_intro(raw, dst, opts, log, box, W, H, start, length)
    return length


def _make_cold_intro(raw, dst, opts, log, box=None):
    """Builds an intro from the actual start, for a cold open with no replay."""
    W, H, total = la.probe(raw)
    if W <= 0 or H <= 0 or total <= 0:
        raise RuntimeError("could not read " + os.path.basename(raw))
    if box is None and opts["facecam"]:
        log("   looking for the reaction facecam...")
        box = la.detect_cam(raw, log=log)
    length = min(opts["duration"], total)
    if length < 0.35:
        raise RuntimeError("that clip is too short for a hook")
    log(f"   cold-open intro: {length:.1f}s from the start.")
    _render_intro(raw, dst, opts, log, box, W, H, 0.0, length)
    return length


def build_hook_intro(raw, dst, opts=None, log=print, box=None, peak=None):
    """Public helper for the Hook page preview."""
    opts = normalize_opts(opts)
    if opts["cold_open"]:
        return _make_cold_intro(raw, dst, opts, log, box=box)
    return _make_intro(raw, dst, opts, log, box=box, peak=peak)


def _add_effects(src, dst, length, opts, log):
    events = [
        {"t": 0.05, "kind": "ding"},
        {"t": max(0.12, length - 0.18), "kind": "shutter"},
    ]
    fx.apply(src, dst, events, fx.load_opts(), log)


def _concat(hook, main, dst, main_duration, log, main_skip=0.0):
    has_main_audio = fx.has_audio_stream(main)
    main_skip = max(0.0, min(main_skip, max(0.0, main_duration - 0.10)))
    trim = f"trim=start={main_skip:.3f},setpts=PTS-STARTPTS," if main_skip > 0 else "setpts=PTS-STARTPTS,"
    atrim = f"atrim=start={main_skip:.3f},asetpts=PTS-STARTPTS," if main_skip > 0 else "asetpts=PTS-STARTPTS,"
    tail = max(0.0, main_duration - main_skip)
    graph = (
        "[0:v]fps=30,scale=1080:1920,setsar=1[v0];"
        f"[1:v]{trim}fps=30,scale=1080:1920,setsar=1[v1];"
        "[0:a]aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo[a0];"
    )
    if has_main_audio:
        graph += f"[1:a]{atrim}aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo[a1];"
    else:
        graph += (
            f"anullsrc=channel_layout=stereo:sample_rate=48000,"
            f"atrim=0:{tail:.3f}[a1];"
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
        if opts["cold_open"]:
            length = _make_cold_intro(raw, intro, opts, log, box=box)
            main_skip = length
        else:
            length = _make_intro(raw, intro, opts, log, box=box, peak=peak)
            main_skip = 0.0
        _add_effects(intro, with_fx, length, opts, log)
        _concat(with_fx, main, joined, main_duration, log, main_skip=main_skip)
        if not os.path.exists(joined) or os.path.getsize(joined) < 5000:
            raise RuntimeError("the joined hook is empty")
        shutil.copyfile(joined, tmp_dst)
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

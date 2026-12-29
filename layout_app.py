#!/usr/bin/env python3
"""
Layout App - turn wide stream clips into vertical 1080x1920 (Shorts / TikTok).

It finds the streamer's facecam automatically (YuNet face detector, runs on CPU),
puts it on top and keeps a larger square gameplay crop underneath on a soft
blurred background. Clips without a facecam get the blurred-background layout
instead.

Run:    python layout_app.py

Setup:  pip install "opencv-python-headless<5"
        ffmpeg installed (winget install ffmpeg)
        assets/models/face_detection_yunet_2023mar.onnx   (face detector model)
"""
import os
import queue
import shutil
import subprocess
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
MODEL = os.path.join(HERE, "assets", "models", "face_detection_yunet_2023mar.onnx")
NOFLASH = getattr(subprocess, "CREATE_NO_WINDOW", 0)
OUT_W, OUT_H = 1080, 1920
CAM_H = 720
BOT_H = OUT_H - CAM_H

L_WIDE = "Keep original (wide)"
L_CAM_FULL = "Facecam on top + 1:1 game below"
L_CAM_GAME = "Facecam on top + game below (cropped)"
L_BLUR = "Blurred full frame"
L_CENTER = "Center crop"
LAYOUTS = [L_CAM_FULL, L_CAM_GAME, L_BLUR, L_CENTER, L_WIDE]
CORNERS = ["bottom-right", "bottom-left", "top-right", "top-left"]
VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v")


def needs_cam(layout):
    return layout in (L_CAM_FULL, L_CAM_GAME)


def probe_size(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height", "-of", "csv=p=0", path],
                       capture_output=True, text=True, creationflags=NOFLASH)
    w, h = r.stdout.strip().split(",")[:2]
    return int(w), int(h)


def probe(path):
    """Returns (width, height, duration_seconds)."""
    W, H = probe_size(path)
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                       capture_output=True, text=True, creationflags=NOFLASH)
    try:
        dur = float(r.stdout.strip())
    except ValueError:
        dur = 0.0
    return W, H, dur


def detect_cam(video_path, samples=14, log=print):
    """Look for the streamer's facecam. Returns (x, y, w, h) as fractions of the frame, or None."""
    try:
        import cv2
    except ImportError:
        log('Auto facecam needs OpenCV. Run:  pip install "opencv-python-headless<5"   (using the blurred layout)')
        return None
    if not os.path.exists(MODEL):
        log("Face detection model is missing: assets/models/face_detection_yunet_2023mar.onnx   (using the blurred layout)")
        return None
    cap = cv2.VideoCapture(video_path)
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    if total <= 0:
        cap.release()
        return None
    det = cv2.FaceDetectorYN.create(MODEL, "", (320, 320), 0.6, 0.3, 50)
    hits = []
    for k in range(samples):
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(total * (k + 0.5) / samples))
        ok, frame = cap.read()
        if not ok:
            continue
        h0, w0 = frame.shape[:2]
        scale = min(1.0, 640.0 / w0)
        small = cv2.resize(frame, (max(2, int(w0 * scale) // 2 * 2), max(2, int(h0 * scale) // 2 * 2)))
        det.setInputSize((small.shape[1], small.shape[0]))
        _n, faces = det.detect(small)
        if faces is None:
            continue
        for f in faces:
            x, y, w, h = (float(v) for v in f[:4])
            if w < 0.035 * small.shape[1] or h < 0.035 * small.shape[0]:
                continue
            hits.append((x / small.shape[1], y / small.shape[0], w / small.shape[1], h / small.shape[0]))
    cap.release()
    if len(hits) < 3:
        return None
    # group detections into people who stay in about the same place
    clusters = []
    for hit in hits:
        cx, cy = hit[0] + hit[2] / 2, hit[1] + hit[3] / 2
        for c in clusters:
            if abs(c["cx"] - cx) < 0.16 and abs(c["cy"] - cy) < 0.20:
                c["hits"].append(hit)
                c["cx"] = sum(h[0] + h[2] / 2 for h in c["hits"]) / len(c["hits"])
                c["cy"] = sum(h[1] + h[3] / 2 for h in c["hits"]) / len(c["hits"])
                break
        else:
            clusters.append({"cx": cx, "cy": cy, "hits": [hit]})
    need = max(3, samples // 4)
    good = [c for c in clusters if len(c["hits"]) >= need]
    if not good:  # a very steady face still counts, even if it is not near an edge
        good = [c for c in clusters if len(c["hits"]) >= max(3, samples // 2)]
    if not good:
        return None

    def score(c):
        near_edge = c["cx"] < 0.38 or c["cx"] > 0.62 or c["cy"] < 0.38 or c["cy"] > 0.62
        med_w = sorted(h[2] for h in c["hits"])[len(c["hits"]) // 2]
        return (near_edge, len(c["hits"]), med_w)

    best = max(good, key=score)
    fw = sorted(h[2] for h in best["hits"])[len(best["hits"]) // 2]
    if fw >= 0.10 and 0.28 <= best["cx"] <= 0.72 and 0.15 <= best["cy"] <= 0.90:
        log("The whole frame looks like the webcam (big centered face), so the blurred layout will be used.")
        return None
    bw = min(0.55, max(0.22, fw * 4.2))
    aspect = 16 / 9
    try:
        W, H = probe_size(video_path)
        if W > 0 and H > 0:
            aspect = W / H
    except (ValueError, OSError, subprocess.SubprocessError):
        pass
    bh = min(0.52, max(0.20, bw * aspect * 9 / 16))
    bx = min(max(0.0, best["cx"] - bw / 2), 1 - bw)
    by = min(max(0.0, best["cy"] - bh / 2), 1 - bh)
    if bx < 0.05:
        bx = 0.0
    elif bx + bw > 0.95:
        bx = 1 - bw
    if by < 0.05:
        by = 0.0
    elif by + bh > 0.95:
        by = 1 - bh
    log(f"Facecam found ({bw * 100:.0f}% wide at {bx * 100:.0f}% across, {by * 100:.0f}% down).")
    return (round(bx, 4), round(by, 4), round(bw, 4), round(bh, 4))


def _cam_box(cam):
    """Returns the facecam rectangle as (x, y, w, h) fractions of the frame."""
    if cam.get("box"):
        fx, fy, fw, fh = (float(v) for v in cam["box"])
    else:
        fw = float(cam.get("w", 25)) / 100.0
        fh = float(cam.get("h", 25)) / 100.0
        corner = cam.get("corner", "bottom-right")
        fx = 0.0 if "left" in corner else 1.0 - fw
        fy = 0.0 if "top" in corner else 1.0 - fh
    fx = min(max(fx, 0.0), 1.0)
    fy = min(max(fy, 0.0), 1.0)
    fw = min(max(fw, 0.0), 1.0 - fx)
    fh = min(max(fh, 0.0), 1.0 - fy)
    return fx, fy, fw, fh


def _cam_crop(cam):
    """Returns (ffmpeg crop filter, width fraction, height fraction)."""
    fx, fy, fw, fh = _cam_box(cam)
    return (f"crop=trunc(iw*{fw:.4f}/2)*2:trunc(ih*{fh:.4f}/2)*2:"
            f"trunc(iw*{fx:.4f}/2)*2:trunc(ih*{fy:.4f}/2)*2"), fw, fh


def _square_game_crop(cam, W, H):
    """Crop the largest square gameplay area that stays clear of the facecam."""
    max_side = min(W, H) - min(W, H) % 2
    if max_side < 2:
        return "crop=2:2:0:0"
    fx, fy, fw, fh = _cam_box(cam)
    pad = max(6, int(round(max_side * 0.015)))
    left = max(0, int(round(fx * W)) - pad)
    top = max(0, int(round(fy * H)) - pad)
    right = min(W, int(round((fx + fw) * W)) + pad)
    bottom = min(H, int(round((fy + fh) * H)) + pad)
    center_x, center_y = W / 2.0, H / 2.0

    def overlaps(x, y, side):
        ox = min(x + side, right) - max(x, left)
        oy = min(y + side, bottom) - max(y, top)
        return max(0, ox) * max(0, oy)

    min_side = max(2, int(max_side * 0.45))
    for side in range(max_side, min_side - 1, -2):
        xs = {0, W - side, (W - side) // 2, left - side, right}
        ys = {0, H - side, (H - side) // 2, top - side, bottom}
        best = None
        for x in xs:
            x = max(0, min(W - side, x))
            for y in ys:
                y = max(0, min(H - side, y))
                if overlaps(x, y, side):
                    continue
                dist = (x + side / 2.0 - center_x) ** 2 + (y + side / 2.0 - center_y) ** 2
                if best is None or dist < best[0]:
                    best = (dist, x, y)
        if best:
            return f"crop={side}:{side}:{best[1]}:{best[2]}"

    side = max(2, int(max_side * 0.45) // 2 * 2)
    x = max(0, (W - side) // 2)
    y = max(0, (H - side) // 2)
    return f"crop={side}:{side}:{x}:{y}"


def vertical_cmd(src, dst, layout, cam=None):
    """ffmpeg command turning a wide clip into a 1080x1920 layout."""
    W, H = probe_size(src)
    if layout == L_WIDE:
        return ["ffmpeg", "-y", "-nostats", "-i", src, "-vf", "setsar=1",
                "-c:v", "libx264", "-preset", "fast", "-crf", "20",
                "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", dst]
    if layout == L_CENTER:
        return ["ffmpeg", "-y", "-nostats", "-i", src,
                "-vf", "crop=ih*9/16:ih,scale=1080:1920,setsar=1",
                "-c:v", "libx264", "-preset", "fast", "-crf", "20",
                "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", dst]
    if layout == L_BLUR or not cam:
        f = ("[0:v]split[a][b];"
             "[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
             "boxblur=40:5,eq=brightness=-0.06[bg];"
             "[b]scale=1080:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1")
    else:
        crop, fw, fh = _cam_crop(cam)
        cam_aspect = (fw * W) / (fh * H) if fw and fh else 16 / 9
        cam_h = int(round(1080 / cam_aspect / 2) * 2)
        cam_h = max(300, min(cam_h, 800))
        rest = OUT_H - cam_h
        if layout == L_CAM_GAME:
            f = (f"[0:v]split[a][b];"
                 f"[a]{crop},scale=1080:{cam_h}:force_original_aspect_ratio=increase,crop=1080:{cam_h}[cam];"
                 f"[b]crop=trunc(ih*1080/{rest}/2)*2:ih,scale=1080:{rest}[game];"
                 f"[cam][game]vstack,setsar=1")
        else:  # facecam on top, 1:1 gameplay below, blur fills the rest (caption space)
            game_crop = _square_game_crop(cam, W, H)
            f = (f"[0:v]split=3[s][a][b];"
                 f"[s]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
                 f"boxblur=40:5,eq=brightness=-0.06[bg];"
                 f"[a]{crop},scale=1080:{cam_h}:force_original_aspect_ratio=increase,crop=1080:{cam_h}[cam];"
                 f"[bg][cam]overlay=0:0[t];"
                 f"[b]{game_crop},scale=1080:1080[game];"
                 f"[t][game]overlay=(W-w)/2:{cam_h}+({rest}-h)/2,setsar=1")
    return ["ffmpeg", "-y", "-nostats", "-i", src, "-filter_complex", f,
            "-c:v", "libx264", "-preset", "fast", "-crf", "20",
            "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", dst]


def run(cmd, log, cwd=None):
    log("> " + " ".join(cmd[:4]) + " ...")
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, errors="replace", creationflags=NOFLASH, cwd=cwd)
    for line in p.stdout:
        line = line.strip()
        if line and ("rror" in line or line.startswith("[download]") or "frame=" in line):
            log("   " + line[:110])
    p.wait()
    return p.returncode


def eager_done(src):
    """True for files this app already made (so a batch never re-renders its own output)."""
    low = os.path.basename(src).lower()
    return low.endswith(("_vertical.mp4", "_vertical.mov", "_captioned.mp4", "_hook.mp4", "_fx.mp4"))


# ---------- GUI ----------
def main():
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog

    root = tk.Tk()
    root.title("Layout App - make Shorts / TikTok videos")
    root.geometry("780x860")
    q = queue.Queue()
    state = {"files": []}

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

    def set_busy(b):
        def _():
            for b_ in (add_btn, folder_btn, rm_btn, clear_btn, make_btn, open_btn):
                b_.configure(state="disabled" if b else "normal")
            status.configure(text="Working..." if b else "Ready")
        q.put(_)

    def refresh_list():
        listbox.delete(0, "end")
        for i, p in enumerate(state["files"], 1):
            listbox.insert("end", f"{i}. {os.path.basename(p)}")
        count.configure(text=f"{len(state['files'])} video(s)")

    pad = {"padx": 10, "pady": 3}
    f = ttk.Frame(root)
    f.pack(fill="both", expand=True, padx=8, pady=6)

    ttk.Label(f, text="1. Add the clips (from the Clip App)", font=("", 11, "bold")).pack(anchor="w", **pad)
    lf = ttk.Frame(f)
    lf.pack(fill="x", **pad)
    listbox = tk.Listbox(lf, height=6, selectmode="extended")
    sb = ttk.Scrollbar(lf, command=listbox.yview)
    listbox.configure(yscrollcommand=sb.set)
    listbox.pack(side="left", fill="x", expand=True)
    sb.pack(side="left", fill="y")

    def add_files():
        ps = filedialog.askopenfilenames(title="Choose video clip(s)",
                                         filetypes=[("Video", "*.mp4 *.mov *.mkv *.webm *.avi *.m4v"), ("All files", "*.*")])
        have = {os.path.abspath(p) for p in state["files"]}
        for p in ps:
            if os.path.abspath(p) not in have and not eager_done(p):
                state["files"].append(p)
                have.add(os.path.abspath(p))
        refresh_list()

    def add_folder():
        d = filedialog.askdirectory(title="Choose the folder with your clips")
        if not d:
            return
        have = {os.path.abspath(p) for p in state["files"]}
        for name in sorted(os.listdir(d)):
            p = os.path.join(d, name)
            if os.path.isfile(p) and name.lower().endswith(VIDEO_EXTS) and not eager_done(p) \
                    and os.path.abspath(p) not in have:
                state["files"].append(p)
                have.add(os.path.abspath(p))
        refresh_list()

    def remove_sel():
        for i in sorted(listbox.curselection(), reverse=True):
            del state["files"][i]
        refresh_list()

    def clear_all():
        state["files"].clear()
        refresh_list()

    row = ttk.Frame(f)
    row.pack(fill="x", **pad)
    add_btn = ttk.Button(row, text="Add videos...", command=add_files)
    add_btn.pack(side="left")
    folder_btn = ttk.Button(row, text="Add folder...", command=add_folder)
    folder_btn.pack(side="left", padx=6)
    rm_btn = ttk.Button(row, text="Remove selected", command=remove_sel)
    rm_btn.pack(side="left", padx=6)
    clear_btn = ttk.Button(row, text="Clear", command=clear_all)
    clear_btn.pack(side="left")
    count = ttk.Label(row, text="0 video(s)")
    count.pack(side="right")

    ttk.Label(f, text="2. Pick the look", font=("", 11, "bold")).pack(anchor="w", **pad)
    opts = ttk.Frame(f)
    opts.pack(fill="x", **pad)
    layout_var = tk.StringVar(value=L_CAM_FULL)
    auto_var = tk.BooleanVar(value=True)
    corner_var, camw_var, camh_var = tk.StringVar(value="bottom-right"), tk.StringVar(value="25"), tk.StringVar(value="25")
    ttk.Label(opts, text="Layout").grid(row=0, column=0, sticky="w")
    ttk.Combobox(opts, textvariable=layout_var, values=LAYOUTS, state="readonly", width=40).grid(
        row=0, column=1, columnspan=5, sticky="w", padx=6, pady=3)
    ttk.Checkbutton(opts, text="Find the facecam automatically", variable=auto_var).grid(
        row=1, column=0, columnspan=6, sticky="w", pady=3)
    ttk.Label(opts, text="Manual facecam").grid(row=2, column=0, sticky="w")
    ttk.Combobox(opts, textvariable=corner_var, values=CORNERS, state="readonly", width=12).grid(
        row=2, column=1, sticky="w", padx=6)
    ttk.Label(opts, text="width %").grid(row=2, column=2, sticky="w")
    ttk.Entry(opts, textvariable=camw_var, width=6).grid(row=2, column=3, padx=6)
    ttk.Label(opts, text="height %").grid(row=2, column=4, sticky="w")
    ttk.Entry(opts, textvariable=camh_var, width=6).grid(row=2, column=5, padx=6)
    ttk.Label(f, text="The finished videos are saved next to the originals with _vertical added to the name.",
              foreground="#666").pack(anchor="w", **pad)

    ttk.Label(f, text="3. Make them", font=("", 11, "bold")).pack(anchor="w", **pad)
    make_btn = ttk.Button(f, text="Make vertical videos")
    make_btn.pack(anchor="w", **pad)
    open_btn = ttk.Button(f, text="Open the clips folder")
    open_btn.pack(anchor="w", **pad)
    status = ttk.Label(f, text="Ready")
    status.pack(anchor="w", **pad)

    logbox = tk.Text(f, height=12, state="disabled", wrap="word")
    logbox.pack(fill="both", expand=True, **pad)

    def manual_cam():
        try:
            w, h = float(camw_var.get()), float(camh_var.get())
            if not (5 <= w <= 60 and 5 <= h <= 60):
                raise ValueError
        except ValueError:
            messagebox.showerror("Layout App", "Facecam width and height must be numbers between 5 and 60 (percent of the screen).")
            return None
        return {"corner": corner_var.get(), "w": w, "h": h}

    def worker(files, layout, auto, manual):
        try:
            if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
                raise RuntimeError("ffmpeg not found. Install it with: winget install ffmpeg (then restart this app).")
            made = 0
            for n, src in enumerate(files, 1):
                try:
                    log(f"Video {n}/{len(files)}: {os.path.basename(src)}")
                    dst = os.path.splitext(src)[0] + "_vertical.mp4"
                    W, H = probe_size(src)
                    if H > W:
                        shutil.copyfile(src, dst)
                        log("   already vertical, copied as is.")
                        made += 1
                        continue
                    used, cam = layout, None
                    if needs_cam(layout):
                        if auto:
                            cam = detect_cam(src, log=log)
                            if not cam:
                                log("   using the blurred layout instead.")
                        else:
                            cam = dict(manual)
                        if not cam:
                            used = L_BLUR
                    if run(vertical_cmd(src, dst, used, cam), log) != 0 or not os.path.exists(dst):
                        log("   ffmpeg failed, skipping this one.")
                        continue
                    log("   saved: " + dst)
                    made += 1
                except Exception as e:
                    log("   ERROR: " + str(e))
            log(f"Done. {made} video(s) ready." if made else "Nothing was made.")
        except Exception as e:
            log("ERROR: " + str(e))
        finally:
            set_busy(False)

    def on_make():
        if not state["files"]:
            messagebox.showinfo("Layout App", "Add at least one video first.")
            return
        manual = manual_cam()
        if manual is None:
            return
        set_busy(True)
        threading.Thread(target=worker, args=(list(state["files"]), layout_var.get(), auto_var.get(), manual),
                         daemon=True).start()

    def on_open():
        folder = os.path.dirname(state["files"][0]) if state["files"] else HERE
        if os.name == "nt":
            os.startfile(folder)
        else:
            subprocess.Popen(["xdg-open", folder])

    make_btn.configure(command=on_make)
    open_btn.configure(command=on_open)
    log("Add clips, pick a layout, press Make vertical videos.")
    pump()
    root.mainloop()


if __name__ == "__main__":
    main()

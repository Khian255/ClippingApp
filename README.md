# ClippingApp

**Beta** — turn long Twitch, Kick, or YouTube streams into ready-to-post vertical clips.

ClippingApp reads a stream's chat, finds the moments people reacted to, checks that the audio is actually usable, downloads only those short sections, and finishes them as 1080×1920 videos with facecam framing, burned-in captions, a viral hook, and optional sound effects.

The main app is a Windows desktop GUI built with Python and Tkinter. Everything runs locally; no API keys are required for the core workflow.

## Quick start

```powershell
git clone https://github.com/Khian255/ClippingApp.git
cd ClippingApp
python -m pip install -r requirements.txt
winget install ffmpeg
python clip_studio_pro.py
```

`TwitchDownloaderCLI.exe` is included for Twitch chat downloads. If it is ever missing, download it from the [TwitchDownloader releases](https://github.com/lay295/TwitchDownloader/releases) and put `TwitchDownloaderCLI.exe` next to `clip_studio_pro.py`.

## Requirements

- Windows 10 or 11 (the workflow is Windows-first)
- Python 3.10–3.12
- `ffmpeg` and `ffprobe` on `PATH`
- Free disk space for clips, Whisper models, and renders
- GPU is not required; captioning uses CPU by default

Optional for YouTube uploads:

- A Google OAuth **Desktop app** client JSON
- `google-api-python-client`, `google-auth-oauthlib`, and `keyring` (included in `requirements.txt`)

## What it does

- **Chat-driven moment finding** — detects spikes in Twitch/Kick/YouTube chat instead of scanning the whole video.
- **Audio verification** — skips muted or silent sections and moves clips onto the audible reaction.
- **Automatic downloads** — fetches only the selected 30–60 second moments.
- **Vertical layout** — finds the streamer's facecam and renders a 1080×1920 Short/TikTok/Reel with a blurred background fallback.
- **Captions** — word-by-word captions with the spoken word highlighted, placed where you click on a preview.
- **Auto hook** — a short reaction teaser with a bouncing arrow, green ding flash, and camera-shutter white-flash transition into the full clip.
- **Sound effects** — add a ding/green flash or shutter/white flash at exact timestamps.
- **YouTube posting** — link an account once and upload with your own title and description.

## The six-page workflow

Run `python clip_studio_pro.py` and work left to right.

| Page | What it does |
| --- | --- |
| **1. Get clips** | Paste a Twitch, Kick, or YouTube link. The app reads the chat, audio-checks the strongest moments, downloads them, and can optionally make them vertical, captioned, and hooked automatically. |
| **2. Vertical 9:16** | Preview and render 1080×1920 layouts. Facecam detection is automatic; use manual placement or the blurred layout when needed. |
| **3. Captions** | Click the phone preview to choose caption placement, then transcribe and burn in captions. It makes a video vertical first if required. |
| **4. Auto hook** | Preview or add the reaction teaser. Set a reaction peak in seconds, or leave it blank to use the chat peak/middle. |
| **5. Effects** | Add ding or camera-shutter events at timestamps and render them into the video. |
| **6. Post** | Link a YouTube account and upload the finished file. |

The project list is saved in `work/clip_studio_pro.json`, so you can close the app and continue later.

## Output files

Raw clips and finished stages live together in `clips/`:

```text
clips/
  stream_00-12-34.mp4                     raw download
  stream_00-12-34_vertical.mp4            vertical 1080x1920
  stream_00-12-34_vertical_captioned.mp4  vertical + captions
  stream_00-12-34_hook.mp4                hook + full clip
  stream_00-12-34_fx.mp4                  final sound effects render
```

Recommended order:

```text
vertical -> captions -> hook -> effects -> post
```

Posting prefers `_fx.mp4`, then `_hook.mp4`, then the captioned or vertical version.

## Standalone tools

The bundled apps share the same `clips/`, `work/`, and `voices/SFX/` folders:

| File | Purpose |
| --- | --- |
| `clip_studio_pro.py` | Recommended all-in-one app with the six-page workflow |
| `clip_app.py` | Moment finder and downloader only |
| `layout_app.py` | Vertical 9:16 renderer |
| `caption_app.py` | Caption renderer |
| `effects_app.py` | Standalone ding/shutter editor |
| `post_app.py` | Standalone YouTube uploader |
| `clip_studio.py` | Older all-in-one app |
| `chat_clipper.py` | Command-line chat analysis and `ffmpeg` cut-list generator |

## Project layout

```text
.
├── clip_studio_pro.py          main app
├── clip_app.py                 downloader
├── layout_app.py               vertical renderer
├── caption_app.py              Whisper captions
├── effects_app.py              SFX editor
├── effects_engine.py           shared SFX renderer
├── hook_engine.py              reaction hook renderer
├── post_app.py                 YouTube uploader
├── auto_engine.py              experimental automation helpers
├── clip_studio.py              older combined app
├── chat_clipper.py             CLI analysis
├── assets/
│   ├── hook_arrow.png
│   └── models/                 YuNet face detector + license
├── voices/
│   └── SFX/                    CC0 ding/shutter sounds
├── clips/                      generated clips (ignored by git)
├── work/                       settings, chat cache, previews (ignored by git)
└── TwitchDownloaderCLI.exe     Twitch download helper (MIT)
```

`clips/`, `work/`, `voiceovers/`, and `studio_output/` are runtime folders and are excluded from the repository.

## Notes and limitations

- This is a **beta**. Expect rough edges and breaking changes.
- The first caption run downloads a Whisper model and may take a while.
- YouTube moment detection requires a stream that kept its chat replay.
- Kick chat must be exported first; the app can then use that chat file.
- Facecam detection is best-effort. The blurred layout is the fallback, and manual placement is available.
- Google posting is optional and uses your own OAuth client. The refresh token is stored in Windows Credential Manager via `keyring`, never in this repository.
- Download and republish only content you own or have permission to use. Respect Twitch, Kick, YouTube, and music-rights rules.

## Troubleshooting

**`ffmpeg` is missing**

```powershell
winget install ffmpeg
```

Restart the app after installing.

**Twitch chat download fails**

Make sure `TwitchDownloaderCLI.exe` is in the same folder as `clip_studio_pro.py`. The VOD must still exist and be accessible.

**Captions do nothing**

```powershell
python -m pip install faster-whisper
```

Also confirm `ffmpeg` is on `PATH`.

**YouTube posting needs libraries**

```powershell
python -m pip install google-api-python-client google-auth-oauthlib keyring
```

**No facecam detected**

Use the manual facecam placement controls, or the blurred layout. Very small or covered facecams are hard to detect.

## Credits

- **TwitchDownloaderCLI** — MIT, by lay295. See `COPYRIGHT.txt` and `THIRD-PARTY-LICENSES.txt`.
- **YuNet face detector** — MIT. See `assets/models/LICENSE-YuNet.txt`.
- **Ding and camera-shutter sounds** — CC0 1.0. See `voices/SFX/CREDITS.txt`.
- **faster-whisper / CTranslate2** — used locally for speech recognition.
- **FFmpeg** — required external dependency.

## Repository

<https://github.com/Khian255/ClippingApp>

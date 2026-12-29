# ClippingApp

Turn long Twitch, Kick, or YouTube streams, regular YouTube videos, and podcasts into ready-to-post vertical clips.

ClippingApp finds reaction spikes in a stream's chat when a chat replay exists. For regular YouTube videos and podcasts it reads subtitles or transcribes the speech locally with Whisper instead. It scores the shortlist locally with chat/speech signals, audio loudness and optional sound-event detection, checks that the audio is actually usable, downloads only the strongest short sections, and finishes them as 1080×1920 videos with facecam framing, burned-in captions, a viral hook, and optional sound effects.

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

YouTube links use `yt-dlp`, its JavaScript challenge solver, and the [BgUtils PO-token provider](https://github.com/Brainicism/bgutil-ytdlp-pot-provider). Install or update the full package and the provider plugin (both are in `requirements.txt`):

```powershell
python -m pip install -U "yt-dlp[default]" "bgutil-ytdlp-pot-provider==2.0.2"
```

Build the provider script once. This needs **git**, **Node.js 22+**, and **npm** on `PATH`:

```powershell
git clone --depth 1 --branch 2.0.2 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git "$HOME\bgutil-ytdlp-pot-provider"
Push-Location "$HOME\bgutil-ytdlp-pot-provider\server"
npm ci
npx tsc
npm prune --omit=dev
Pop-Location
```

The app's `yt-dlp` calls automatically discover the provider at `%USERPROFILE%\bgutil-ytdlp-pot-provider\server`. Keep **Node.js 22+** on `PATH`; Deno 2.3+ also handles JavaScript challenges, but the provider script itself uses Node.js. Without the provider, YouTube metadata may load while audio/video downloads fail with `HTTP Error 403: Forbidden`. See the [yt-dlp EJS setup guide](https://github.com/yt-dlp/yt-dlp/wiki/EJS) and [PO Token guide](https://github.com/yt-dlp/yt-dlp/wiki/Po-Token-Guide).

### Local moment scoring

Moment finding in Clip App and Clip Studio Pro is always scored locally — no account, API key or extra service is needed. The scorer looks at a shortlist of candidates (chat spikes or speech moments), then combines:

- chat/spike strength or speech hook signals;
- speech rate for subtitle/transcription candidates;
- audio loudness from the short audio check;
- optional sound reactions (laughter, shout, gasp, cheer) from [YAMNet](https://www.kaggle.com/models/google/yamnet), run through `onnxruntime`.

The YAMNet model is converted by [zeropointnine/yamnet-onnx](https://huggingface.co/zeropointnine/yamnet-onnx) and pinned to a checksum. The first audio-check run downloads the 16 MB file once into `work/models/yamnet-ac2ca3bd.onnx`; it is reused offline. If the download or model is unavailable, ranking continues with loudness, chat and speech signals. See `licenses/` for the third-party notices.

Scoring only reorders and trims existing candidates; it never downloads the full stream. The scores are simple NumPy/ONNX feature math, kept separate in `moment_ranker.py` so they can be reused as an Android/mobile reference later.

Moment finding works in this order:

- **Live-stream chat** — Twitch, Kick (with an exported chat file), and YouTube streams that kept their chat replay.
- **Regular YouTube videos** — available subtitles are read directly; when none are usable, the audio is transcribed locally with faster-whisper.
- **Podcasts** — choose a local audio/video file, paste a direct media URL, or paste an RSS/Atom feed URL to use its latest episode. YouTube-hosted podcast episodes also work through the YouTube fallback.

Audio-only podcast episodes are turned into a vertical 1080×1920 waveform/cover video when the clip is cut, so the vertical, captions, hook, and effects steps keep working. The first speech fallback downloads a Whisper model if needed and can take a while on long sources.

## Requirements

- Windows 10 or 11 (the workflow is Windows-first)
- Python 3.10–3.12
- `ffmpeg` and `ffprobe` on `PATH`
- Node.js 22+ on `PATH` for YouTube downloads and PO-token generation (Deno 2.3+ can handle JavaScript challenges, but the PO-token provider script needs Node.js)
- Free disk space for clips, Whisper models, renders, and the optional 16 MB audio reaction model
- GPU is not required; captioning and local moment scoring use CPU by default

Optional for YouTube uploads:

- A Google OAuth **Desktop app** client JSON
- `google-api-python-client`, `google-auth-oauthlib`, and `keyring` (included in `requirements.txt`)

## What it does

- **Chat, subtitle, and speech moment finding** — detects spikes in live chat, or picks hook-heavy, high-signal spoken moments from subtitles/speech for regular videos and podcasts.
- **Local moment scoring** — always scores the strongest candidates with chat/speech signals, loudness, and optional YAMNet sound reactions; it never sends prompts to a remote service.
- **Audio verification** — skips muted or silent sections and moves clips onto the audible reaction.
- **Automatic downloads** — fetches only the selected moments (30–60 seconds by default, about 20 seconds in the Shorts preset).
- **Automatic or manual timing** — Automatic snaps each clip to sentence boundaries for speech or natural chat groups, while Manual uses the lead/tail seconds you type. The Shorts preset targets about 20 seconds; the standard target is 30 seconds.
- **Vertical layout** — finds the streamer's facecam, puts it on top, and renders a larger 1:1 gameplay crop below without the duplicate facecam. Clips without a facecam use the blurred background fallback.
- **Captions** — word-by-word captions with the spoken word highlighted, placed where you click on a preview.
- **Auto hook** — a short reaction teaser with a fully red bouncing arrow aimed at the face, auto-found chat/audio/video peak, green ding flash, and camera-shutter white-flash transition into the full clip. The Shorts preset uses a **cold open** instead: the first seconds play under the hook, then the clip continues after them without replaying the reaction.
- **Text hooks** — automatically burns the strongest spoken line into the hook, with an optional custom text override.
- **Cancel button** — stops active downloads, audio checks, and background jobs, and removes in-progress download fragments.
- **One final file** — choose Original, Vertical, Captioned, or Hook; the raw download and unused intermediate renders are removed after the final is made.
- **Custom output** — pick the clips folder and optionally name the file; batches become `name_1`, `name_2`, and so on.
- **Sound effects** — add a ding/green flash or shutter/white flash at exact timestamps.
- **YouTube posting** — link an account once and upload with your own title and description.

## The six-page workflow

Run `python clip_studio_pro.py` and work left to right.

| Page | What it does |
| --- | --- |
| **1. Get clips** | Paste a Twitch, Kick, YouTube, podcast, RSS feed, or media link, or use **Choose audio/video...** for a local podcast file. Choose the clips folder, a preset if wanted, Automatic or Manual timing, and one final output (Original, Vertical, Captioned, or Hook), optionally type a name, then find and download the strongest moments. Candidates are scored locally from chat/speech, loudness and optional sound reactions. Only the chosen final file is kept. Use **Cancel** in the header to stop an active job. |
| **2. Vertical 9:16** | Preview and render 1080×1920 layouts. Facecam detection is automatic; the default layout uses a larger 1:1 gameplay crop without the duplicate facecam. Manual placement and the blurred layout are available when needed. |
| **3. Captions** | Click the phone preview to choose caption placement, then transcribe and burn in captions. It makes a video vertical first if required. |
| **4. Auto hook** | Preview or add the hook. Set a reaction peak in seconds, or leave it blank to auto-find the strongest chat spike (when chat is saved), then audio/video reaction. Enable **Auto text hook** to burn in the strongest spoken line, or type custom text to override it. The red arrow is aimed at the detected face. **Cold open (no replay)** uses the actual clip start and resumes the clip after the hook instead of showing a teaser twice. |
| **5. Effects** | Add ding or camera-shutter events at timestamps and render them into the video. |
| **6. Post** | Link a YouTube account and upload the finished file. |

Each processing page from **Vertical** onward has a **Choose file...** button, so you can pick any local video for that step without adding it on Page 1 first. Selecting a file only selects it; nothing runs until you press that page's action button.

The project list is saved in `work/clip_studio_pro.json`, so you can close the app and continue later.

## Shorts preset

Page 1 has a **Preset** selector and a **Clip timing** selector. `YouTube Shorts - Cold Open (20s)` sets:

```text
Clip timing: Automatic (target about 20s, natural chat/speech boundaries)
Final output: Hook
Hook: 2.5s cold open, zoomed facecam, red arrow, ding + shutter, auto text
```

Automatic timing ignores the lead/tail seconds and aims for a complete sentence or chat exchange near the moment (roughly 8–30s for Shorts, about 12–45s normally). Manual timing uses the lead/tail boxes. The first 2.5 seconds are the actual start of the clip under the hook. The main clip then resumes at 2.5 seconds, so the reaction appears once and the output stays close to the target length. Leave **Cold open (no replay)** off on Page 4 to keep the original teaser + full-clip hook.

The preset applies to **new downloads only**; existing files are not re-rendered or deleted. At startup it re-applies its own timing/output so the next job uses automatic 20-second Shorts settings. Changing the timing, seconds, manual length, or final output switches the selector back to `Custom`. One-click may skip moments that already have an old 50-second download because the app avoids clips closer than 30 seconds; use **Find moments only** then **Download selected** to see and download the new tight versions.

## Output files

By default, finished clips go to `clips/`. Page 1 can point at another folder; the choice is remembered in `work/clip_app_settings.json`.

The final-output selector decides what remains on disk:

```text
Original    stream_00-12-34.mp4
Vertical    stream_00-12-34_vertical.mp4
Captioned   stream_00-12-34_vertical_captioned.mp4
Hook        stream_00-12-34_hook.mp4
```

The raw download and every intermediate stage are deleted after the chosen file is made. Automatic names keep the stage suffix shown above. Custom names are exact: `name.mp4`, or `name_1.mp4`, `name_2.mp4`, ... for a batch.

Manual pages still use the staged pipeline:

```text
vertical -> captions -> hook -> effects -> post
```

Posting prefers `_fx.mp4`, then `_hook.mp4`, then the captioned or vertical version, and falls back to the selected final file.

## Standalone tools

The bundled standalone apps use the default `clips/`, `work/`, and `voices/SFX/` folders. If Page 1 uses a custom clips folder, add those files to the standalone app manually:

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
├── hook_text.py                auto hook-text scoring and ASS overlay
├── moment_ranker.py            local candidate scoring and optional YAMNet ONNX
├── post_app.py                 YouTube uploader
├── auto_engine.py              experimental automation helpers
├── speech_clipper.py           subtitle/speech and podcast moment finder
├── clip_studio.py              older combined app
├── chat_clipper.py             CLI analysis
├── licenses/                  FluidCut local and YAMNet license texts
├── tests/                     local scoring and integration tests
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

- The first caption or speech-transcription run downloads a Whisper model and may take a while.
- YouTube streams use their chat replay when available; regular videos and podcasts fall back to subtitles or speech transcription.
- Kick chat must be exported first; the app can then use that chat file.
- Local moment scoring is CPU-only by default. The audio reaction model is optional: if it is not downloaded, cannot be verified, or `onnxruntime` is unavailable, scoring still runs with loudness, chat and speech signals. Re-sorting never changes clip timestamps; the audio check only recenters clips as described above.
- Facecam detection is best-effort. The blurred layout is the fallback, and manual placement is available.
- Vertical renders are reused only when they match the current layout settings. Old `_vertical.mp4` files are re-made automatically when the raw clip is still present; a final captioned or hook file whose raw clip was deleted must be downloaded again to use a new layout.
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

**YouTube links fail, show "No supported JavaScript runtime", or return HTTP Error 403**

If metadata loads but the download fails with `HTTP Error 403: Forbidden`, update the packages and make sure the PO-token provider is working. The app already forces PO-token fetching for YouTube:

```powershell
python -m pip install -U "yt-dlp[default]" "bgutil-ytdlp-pot-provider==2.0.2"
```

Install **Node.js 22+** and make sure it is on `PATH`. Confirm the provider server was built:

```powershell
Test-Path "$HOME\bgutil-ytdlp-pot-provider\server\build\generate_once.js"
node --version
```

If the path is missing, run the one-time provider build from [Quick start](#quick-start). The app enables Node and forces PO-token fetching automatically, but if YouTube still returns 403 after the provider checks pass, YouTube may be temporarily throttling your network/IP: wait several minutes and retry, or try another internet connection. Check the exact yt-dlp error in the app log if it persists. YouTube live streams use chat replay when available; regular videos automatically fall back to subtitles or local speech transcription.

**Local audio reaction model is unavailable**

The first audio check downloads the 16 MB YAMNet model into `work/models/`. If the download is blocked or fails its checksum, the app logs a warning and keeps scoring with loudness, chat and speech signals. Reconnect and delete `work/models/yamnet-ac2ca3bd.onnx` (and any `.part` file) to retry; `onnxruntime` is listed in `requirements.txt`.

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

- **Khian255** — creator and maintainer of ClippingApp ([GitHub](https://github.com/Khian255)).
- **TwitchDownloaderCLI** — MIT, by lay295. See `COPYRIGHT.txt` and `THIRD-PARTY-LICENSES.txt`.
- **YuNet face detector** — MIT. See `assets/models/LICENSE-YuNet.txt`.
- **Ding and camera-shutter sounds** — CC0 1.0. See `voices/SFX/CREDITS.txt`.
- **faster-whisper / CTranslate2** — used locally for speech recognition.
- **bgutil-ytdlp-pot-provider** — GPL-3.0, by Brainicism; generates YouTube PO tokens. Installed and built separately as described in Quick start.
- **FluidCut local** — MIT, Copyright (c) 2026 Cyphen Innovations Private Limited. Candidate signal scoring in `moment_ranker.py` is adapted from its `signals.py`; see `licenses/fluidcut-local-LICENSE.txt`.
- **YAMNet / yamnet-onnx** — the audio reaction model is a conversion of Google's YAMNet, distributed under Apache-2.0 metadata by zeropointnine; see `licenses/yamnet-onnx-LICENSE.txt` and `THIRD-PARTY-NOTICES.md`.
- **FFmpeg** — required external dependency.

## Repository

<https://github.com/Khian255/ClippingApp>

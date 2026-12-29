# gretong quickstart demo film

[![Silent autoplay preview of the gretong demo](gretong-demo-autoplay.gif)](gretong-demo.mp4)

The GIF above autoplays and loops the full film silently (1152×648, 20 fps, 7.6 MB,
under GitHub's 10 MB image cap). Click it for **[`gretong-demo.mp4`](gretong-demo.mp4)**
— 37.2 s · 1920×1080 · 60 fps · H.264 + stereo AAC, with the original score — or
open the [poster](poster.png).

GitHub strips `autoplay`/`loop` from Markdown `<video>` tags and its CSP blocks
repository-hosted `<video>` sources, so a silent GIF rendered from the delivered
film is the reliable inline autoplay path on GitHub and package indexes.

A short, mute-readable tutorial that follows one request from downloading the
standalone Windows executable to a `"200 OK"` answer and the optional 9Router
relay. No voice-over: on-screen copy, an original score, and UI sound design
carry the film (cuts land on the 100 BPM bar grid).

## What the film shows

| # | Time | Frames | Scene | On screen |
|---|---|---|---|---|
| 0 | 0.0–2.4 s | 0–143 | Hook | Headline “Free models. One local endpoint.” plus a `POST /v1/chat/completions` → `"OK"` exchange |
| 1 | 2.4–9.6 s | 144–575 | 01 / Install | PowerShell: download `gretong-windows-x64.exe` from the latest GitHub release, progress bar, `.\gretong.exe --version` → `gretong 1.0.4` |
| 2 | 9.6–14.4 s | 576–863 | 02 / Start | `.\gretong.exe start` → started on port 20218, farming on; `.\gretong.exe status` → running (pid) |
| 3 | 14.4–24.0 s | 864–1439 | 03 / Request | Three-line `curl.exe` call with `@grt/iii/big-pickle`; flow strip `OpenAI client → gateway :20218 → III engine → 200 OK`; JSON answer with `"OK"` highlighted |
| 4 | 24.0–31.2 s | 1440–1871 | 04 / Relay | `.\gretong.exe relay start --port 30200`, `relay status`; flow strip `9Router → relay :30200 → III engine` |
| 5 | 31.2–33.6 s | 1872–2015 | 05 / Stop | `.\gretong.exe relay stop` → `relay stopped`; `.\gretong.exe stop` → `stopped` |
| 6 | 33.6–37.2 s | 2016–2231 | End card | `gretong` lockup, tagline, `github.com/oyi77/gretong`, version line; clean still ending |

**Key teaching lines**

- “Standalone Windows binary — no Python, no git, no pip.” (macOS/Linux: `install.sh | sh`)
- “Explicit `@grt/iii/...` always stays on the III engine.”
- “Same III engine — point 9Router or a LAN client at `:30200`.”
- “State, cooldowns and logs stay in `~/.gretong`.”

## Accuracy, staging and safe example content

The film is a **designed motion-graphics reconstruction**, not a screen recording
of a live session. Every command and status line is taken from the v1.0.4 CLI
contract and was checked against the real standalone executable in an isolated
temporary home and port. For clarity and privacy:

- Typing, download progress, and timing are compressed to fit 37 seconds.
- Process IDs `4821` and `7312` in the `status` lines are **sample values**; your
  run will print different PIDs.
- The JSON response is a trimmed, syntax-highlighted rendering of the
  OpenAI-compatible `chat.completion` shape (the real response carries extra
  fields such as `id`, `created`, `object`, and usage metadata). The request
  uses the real model id `@grt/iii/big-pickle` and the non-streaming path;
  `"stream": true` is also supported.
- No live accounts, tokens, farmed pool state, or private endpoints are shown.
  The clip does not depict the account farmer or live quota dashboards — see
  [README](../../README.md), [III.md](../III.md), and [CONFIGURATION.md](../CONFIGURATION.md)
  for how those work.
- The hook panel is the same request/response, simplified for a two-second read.

## Source and files

| File | Purpose |
|---|---|
| `index.html` + `js/` | Editable Canvas film source. `core.js` helpers, `scenes-a/b/c.js` scene drawing, `main.js` frame switch, Cinetic render hook, and browser preview player |
| `tools/make_score.py` | Synthesizes the original score and UI effects into `audio/` (WAV 48 kHz stereo) |
| `tools/finish_demo.py` | Builds the cue list, mixes, and runs Cinetic Studio `stage.finish` for the final mux |
| `audio/` | `score.wav`, effects (`key`, `ping`, `thump`, `rise`, `whoosh`, `success`, `resolve`), `cues.json`, `cue-sheet.md`, `mix.json`, `score-spec.json`, `preview-mix.m4a` |
| `proof/` | Stills sampled from the source at key frames (`hook-100`, `install-364`, `install-520`, `start-756`, `request-1284`, `relay-1720`, `stop-1982`, `end-2156`) |
| `gretong-demo.mp4`, `poster.png` | Delivered film and README poster frame (frame 1284) |
| `gretong-demo-autoplay.gif` | Silent looping README autoplay preview rendered from the delivered film (1152×648, 20 fps, 128-colour palette, 7.6 MB) |

The film was authored with [Cinetic Studio](https://github.com/Leonxlnx/cinetic)
(`canvas_movie.py` frame-exact Canvas renderer, `stage.py` mix + two-pass
loudness/true-peak finish, `review.py` delivery checks). Keeping the HTML and
build scripts here means the film can be edited outside the skill folder.

## Editing and previewing

`index.html` is both the render source and a small player:

- **Preview in a browser:** serve this folder (`python -m http.server 8080` in
  `docs/demo`, then open `http://localhost:8080`) and press **Play**. Sound uses
  `audio/preview-mix.m4a`. The player is not needed for rendering.
- **Render mode:** `index.html?cinetic=render` exposes
  `window.cinetic = { canvas, fps, frames, cuts, ready, draw(f, n) }`; drawing is
  deterministic from the frame index and the page is 1920×1080.
- **Edit copy/timing:** scene text, type-on spans, and the cut points live in
  `js/scenes-a.js`, `js/scenes-b.js`, `js/scenes-c.js` and `CUTS` in
  `js/core.js`. If you change timing, update the matching typing spans in
  `tools/finish_demo.py` so key ticks stay in sync.

## Rebuild from source

Prerequisites: Windows with Chrome installed (or Playwright's Chromium), FFmpeg
and ffprobe on `PATH` (or in the default `C:\ffmpeg\...\bin` location), Python
3.10+ with `numpy`, `scipy`, `playwright`, `opencv-python-headless`, and a local
checkout of Cinetic Studio (`canvas_movie.py`, `stage.py`, `review.py`).

```powershell
# from the repository root; use a venv with the packages above
$py = "build\demo-venv\Scripts\python.exe"
$cinetic = "$env:TEMP\cinetic-skill-repo\skills\cinetic-studio"

# 1. regenerate the original score and effects (deterministic seed)
& $py docs\demo\tools\make_score.py

# 2. render the silent 1920x1080 60 fps Canvas film (2232 frames)
& $py "$cinetic\scripts\canvas_movie.py" docs\demo\index.html `
  --channel chrome --movie docs\demo\picture-silent.mp4 --samples 1 --threads 4

# 3. cue, mix, normalize to -14.5 LUFS, true peak <= -1 dBTP, mux, and build
#    audio/preview-mix.m4a + docs/demo/gretong-demo-autoplay.gif
& $py docs\demo\tools\finish_demo.py --picture docs\demo\picture-silent.mp4 `
  --cinetic $cinetic --force

# 4. poster frame (optional: proof/request-1284.png is the same source frame)
& $py "$cinetic\scripts\canvas_movie.py" docs\demo\index.html `
  --channel chrome --still docs\demo\poster.png --frame 1284

# 5. delivery check
& $py "$cinetic\scripts\review.py" docs\demo\gretong-demo.mp4 --web
```

`finish_demo.py` consumes the silent intermediate and deletes it unless
`--keep-picture` is passed (large intermediates stay out of git), and keeps
`audio/cues.json`, `audio/cue-sheet.md`, and `audio/mix.json` as the cue log and
mix record. On a machine without a Cinetic checkout, pass `--cinetic` or set
`CINETIC_STUDIO`; FFmpeg can also be provided via `PATH`.

## Audio credits

- **Score and sound design:** original, synthesized from scratch by
  `tools/make_score.py` using NumPy/SciPy oscillators, filtered noise, and
  envelopes. No third-party samples, loops, or recordings. Licensed under the
  repository's MIT license.
- **Score:** “gretong — One local endpoint”, 100 BPM, 16 bars in D major
  (Dmaj9 · Bm7 · Gmaj7 · A6 · A7sus · Dmaj9 resolve); detuned pad, sub-bass,
  soft kick/hats, bell pluck with dotted echo, and high shimmer from the request
  scene onward. Details in `audio/score-spec.json`.
- **Cue list:** scene cuts, typing ticks, download riser, flow pings, the hero
  `"OK"` chime, and the end resolve; see `audio/cue-sheet.md` and
  `audio/cues.json`.
- **Tooling:** Cinetic Studio `canvas_movie.py`, `stage.py`, and `review.py`.

## Delivered checks (v1.0.4 render)

- **Picture:** 2232 frames, 37.200 s, 1920×1080, 60 fps CFR, H.264 High
  yuv420p, Rec.709 limited range (container and AVC headers agree), square
  pixels, progressive; both streams start at 0.000 s.
- **Sound:** AAC-LC stereo 48 kHz (~307 kb/s), integrated loudness
  **-14.5 LUFS**, true peak **-1.8 dBTP**, LRA 3.0 LU; `stage.finish` needed no
  trim (0.0 dB, first attempt). 150 cues (117 keyboard ticks + 33 scene/flow
  sounds).
- **Review:** Cinetic `review.py --web --auto` reported no errors; every cue
  contact in the delivered file sits within ±4 frames of its picture event, and
  the six cuts are flagged among the largest changes. The last 2.4 s is a clean
  still end card.
- **Preview player:** checked in Chrome from a local file/HTTP origin — Play,
  Pause, scrub, and audio sync against `audio/preview-mix.m4a` work with no
  console errors.
- **Autoplay preview:** `gretong-demo-autoplay.gif` is rendered from the final
  MP4 (1152×648, 20 fps, 744 frames, 37.2 s, 128-colour per-frame-diff palette
  with bayer dithering, infinite loop, no audio); verified animating and looping
  in Chrome, 7.6 MB (under GitHub's 10 MB image limit).
- **Rebuild time:** about 5¼ minutes for the 2232-frame Canvas render on the
  build machine (Chrome headless, H.264 CRF 15).

## Notes and limits

- Rendered in RGB on a 1920×1080 Canvas, encoded in Rec.709 H.264 (yuv420p)
  with stereo 48 kHz AAC; designed to remain readable muted (captions and
  high-contrast labels) and to end on a clean still.
- The demo covers the quickstart path only. Farming, egress rotation
  (WARP/Tor/usque), quota breaker behaviour, relay tokens, and failure modes are
  documented in [III.md](../III.md), [RELAY.md](../RELAY.md),
  [CONFIGURATION.md](../CONFIGURATION.md), and [REFERENCE.md](../REFERENCE.md).
- Quota/egress rotation is best-effort; no tool can clear a bucket that is
  exhausted on every exit at once. The film makes no claim otherwise.

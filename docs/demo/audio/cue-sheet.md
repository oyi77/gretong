# gretong demo film — sound design cue sheet

Original score: 100 BPM, D major, 37.2 s; mood: calm, optimistic, technical.
All sound is synthesized by `docs/demo/tools/make_score.py` (no third-party samples).

- Mix: stereo AAC 48 kHz, target -14.5 LUFS, measured true peak -1.8 dBTP
- Loudnorm trim: 0.0 dB, attempts: 1
- Cue frames are on the 60 fps film clock; `hit` is the contact frame of each sound.

## Scene map

| Scene | Frames | Time | Music / sound |
|---|---|---|---|
| Hook | 0–143 | 0.0–2.4 s | Dmaj9 pad swell; success chime + soft thump as `"OK"` lands |
| 01 Install | 144–575 | 2.4–9.6 s | Bm7–Gmaj7–A6 groove; key ticks, riser under download, pings on ready |
| 02 Start | 576–863 | 9.6–14.4 s | Dmaj9–Bm7; key ticks, pings on start/status lines |
| 03 Request | 864–1439 | 14.4–24.0 s | Gmaj7–A6–Dmaj9–Bm7; typing, three flow pings, hero chime on 200 OK |
| 04 Relay | 1440–1871 | 24.0–31.2 s | Gmaj7–A6–Bm7; relay start/status pings, flow pings |
| 05 Stop | 1872–2015 | 31.2–33.6 s | A7sus falling pings as services stop |
| End card | 2016–2231 | 33.6–37.2 s | Dmaj9 resolve chord + ascending chime, fade to clean still |

## Effects and cut cues

| Frame | Time | Scene | Sound | Peak dBFS | Pan | Action |
|---:|---:|---|---|---:|---:|---|
| 72 | 1.20 s | Hook | `success.wav` | -6.5 | +0.00 | hook · OK answer lands |
| 72 | 1.20 s | Hook | `thump.wav` | -15.0 | +0.00 | hook · answer body |
| 144 | 2.40 s | Install | `whoosh.wav` | -15.5 | +0.00 | scene cut @ 2.4s |
| 432 | 7.20 s | Install | `ping.wav` | -17.0 | +0.18 | download complete |
| 432 | 7.20 s | Install | `rise.wav` | -20.0 | +0.00 | download progress completes |
| 488 | 8.13 s | Install | `ping.wav` | -18.0 | -0.08 | version printed |
| 576 | 9.60 s | Start | `whoosh.wav` | -15.5 | +0.00 | scene cut @ 9.6s |
| 638 | 10.63 s | Start | `ping.wav` | -18.0 | -0.12 | started on 20218 |
| 648 | 10.80 s | Start | `ping.wav` | -19.5 | +0.14 | api url ready |
| 714 | 11.90 s | Start | `ping.wav` | -20.5 | -0.05 | status line |
| 722 | 12.03 s | Start | `ping.wav` | -17.5 | +0.12 | status ok |
| 864 | 14.40 s | Request | `whoosh.wav` | -15.5 | +0.00 | scene cut @ 14.4s |
| 1084 | 18.07 s | Request | `ping.wav` | -17.0 | -0.42 | request leaves client |
| 1120 | 18.67 s | Request | `ping.wav` | -17.0 | -0.15 | gateway forwards to III |
| 1156 | 19.27 s | Request | `ping.wav` | -16.5 | +0.20 | III engine answers |
| 1188 | 19.80 s | Request | `thump.wav` | -13.5 | +0.00 | 200 OK landing |
| 1188 | 19.80 s | Request | `success.wav` | -6.0 | +0.00 | hero · content OK arrives |
| 1188 | 19.80 s | Request | `whoosh.wav` | -22.0 | +0.00 | response settles |
| 1440 | 24.00 s | Relay | `whoosh.wav` | -15.5 | +0.00 | scene cut @ 24.0s |
| 1502 | 25.03 s | Relay | `ping.wav` | -18.0 | -0.10 | relay started on 30200 |
| 1512 | 25.20 s | Relay | `ping.wav` | -19.5 | +0.12 | relay api url |
| 1574 | 26.23 s | Relay | `ping.wav` | -20.5 | -0.04 | relay status |
| 1584 | 26.40 s | Relay | `ping.wav` | -17.5 | +0.10 | relay status ok |
| 1608 | 26.80 s | Relay | `ping.wav` | -17.5 | -0.30 | 9Router calls relay |
| 1648 | 27.47 s | Relay | `ping.wav` | -17.0 | +0.05 | relay forwards |
| 1692 | 28.20 s | Relay | `ping.wav` | -19.0 | +0.30 | relay response returns |
| 1872 | 31.20 s | Stop | `whoosh.wav` | -15.5 | +0.00 | scene cut @ 31.2s |
| 1908 | 31.80 s | Stop | `ping.wav` | -19.0 | -0.10 | relay stopped |
| 1944 | 32.40 s | Stop | `ping.wav` | -19.0 | +0.08 | gateway stopped |
| 1950 | 32.50 s | Stop | `ping.wav` | -18.0 | +0.14 | all stopped |
| 2016 | 33.60 s | End | `thump.wav` | -15.5 | +0.00 | end card arrival |
| 2016 | 33.60 s | End | `whoosh.wav` | -15.5 | +0.00 | scene cut @ 33.6s |
| 2040 | 34.00 s | End | `resolve.wav` | -8.5 | +0.00 | final resolve chime |

## Typing cues

117 keyboard ticks are spread across the command typing spans (see `audio/cues.json` for every cue):

- .\gretong.exe install helper 1: frames 159–252 (15 ticks)
- .\gretong.exe install helper 2: frames 257–326 (12 ticks)
- .\gretong.exe --version: frames 444–482 (7 ticks)
- .\gretong.exe start: frames 590–624 (5 ticks)
- .\gretong.exe status: frames 668–702 (6 ticks)
- curl.exe request line: frames 875–938 (13 ticks)
- header line: frames 939–978 (9 ticks)
- json body: frames 981–1072 (21 ticks)
- .\gretong.exe relay start --port 30200: frames 1453–1492 (9 ticks)
- .\gretong.exe relay status: frames 1529–1562 (8 ticks)
- .\gretong.exe relay stop: frames 1881–1900 (6 ticks)
- .\gretong.exe stop: frames 1919–1936 (6 ticks)

The complete machine-readable list (every cue, including each key tick) lives in
`audio/cues.json`; it doubles as the contact log for Cinetic Studio's `review.py`.

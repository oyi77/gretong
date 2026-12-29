"""Mux the gretong demo film with its original score and sound design.

Uses Cinetic Studio's ``stage.finish`` (two-pass loudness, true-peak aware AAC
mux) on the silent Canvas render produced by ``canvas_movie.py``.

    python docs/demo/tools/finish_demo.py --picture docs/demo/picture-silent.mp4

Requires ``ffmpeg`` / ``ffprobe`` on PATH and a checkout of Cinetic Studio's
skill folder (pass ``--cinetic``, set ``CINETIC_STUDIO``, or keep it at the
default temp checkout path). All cue frames are on the film clock (60 fps).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AUDIO = ROOT / "audio"
FPS = 60
FRAMES = 2232
SECONDS = FRAMES / FPS  # 37.2 s
OUTPUT = ROOT / "gretong-demo.mp4"
AUTOPLAY = ROOT / "gretong-demo-autoplay.gif"  # silent looping README preview
AUTOPLAY_W, AUTOPLAY_H, AUTOPLAY_FPS = 1152, 648, 20
AUTOPLAY_COLORS = 128

# Mirrors the typing spans in docs/demo/js/scenes-*.js (scene-local frames).
INSTALL = 144
START = 576
REQUEST = 864
RELAY = 1440
STOP = 1872
END = 2016

INSTALL_CMDS = [
    (14, 104, 108, 70, ".\\gretong.exe install helper 1"),
    (112, 180, 182, 55, ".\\gretong.exe install helper 2"),
    (298, 336, 338, 24, ".\\gretong.exe --version"),
]
START_CMDS = [
    (12, 46, 48, 19, ".\\gretong.exe start"),
    (90, 124, 126, 22, ".\\gretong.exe status"),
]
REQUEST_CMDS = [
    (10, 70, 74, 57, "curl.exe request line"),
    (74, 110, 114, 39, "header line"),
    (116, 202, 208, 100, "json body"),
]
RELAY_CMDS = [
    (12, 50, 52, 36, ".\\gretong.exe relay start --port 30200"),
    (88, 120, 122, 33, ".\\gretong.exe relay status"),
]
STOP_CMDS = [
    (8, 26, 28, 25, ".\\gretong.exe relay stop"),
    (46, 62, 64, 21, ".\\gretong.exe stop"),
]


def find_stage(explicit: str | None) -> Path:
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    env = os.environ.get("CINETIC_STUDIO")
    if env:
        candidates.append(Path(env))
    temp = Path(os.environ.get("TEMP", os.environ.get("TMP", ".")))
    candidates += [
        temp / "cinetic-skill-repo" / "skills" / "cinetic-studio",
        Path.home() / ".claude" / "skills" / "cinetic-studio",
        Path.home() / ".config" / "opencode" / "skills" / "cinetic-studio",
    ]
    for cand in candidates:
        if (cand / "scripts" / "stage.py").is_file():
            return cand / "scripts"
        if (cand / "stage.py").is_file():
            return cand
    raise SystemExit(
        "Cinetic stage.py not found. Pass --cinetic <skill folder> or set CINETIC_STUDIO."
    )


def ensure_ffmpeg_on_path() -> None:
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        return
    extra = [
        Path(r"C:\ffmpeg\ffmpeg-master-latest-win64-gpl-shared\ffmpeg-master-latest-win64-gpl-shared\bin"),
        Path(r"C:\ffmpeg\bin"),
    ]
    for folder in extra:
        if (folder / "ffmpeg.exe").is_file():
            os.environ["PATH"] = str(folder) + os.pathsep + os.environ["PATH"]
            return
    raise SystemExit("ffmpeg and ffprobe must be on PATH.")


def build_cues(stage, effects: dict) -> list:
    cues = []

    def add(kind: str, frame: int, db: float, *, pan: float = 0.0,
            action: str = "", speed: float = 1.0, tail: float = 0.028):
        e = effects[kind]
        f = int(round(frame))
        if not 0 <= f < FRAMES:
            raise ValueError(f"cue frame {f} outside film")
        cues.append(
            stage.Cue(
                file=str(AUDIO / e["file"]),
                frame=f,
                hit_ms=float(e["hit_ms"]),
                start=0.0,
                length=float(e["seconds"]),
                db=float(db),
                action=action,
                pan=float(pan),
                speed=float(speed),
                reverse=False,
                tail=float(tail),
            )
        )

    def type_cmd(base: int, start: int, end: int, enter: int, chars: int,
                 label: str, *, step: int = 5, seed: int = 0):
        span = max(1, end - start)
        for k in range(0, chars, step):
            # typeCount() reveals character k when floor(frac * chars) >= k + 1.
            frame = start + (k + 1) * span / chars
            wobble = ((k * 7 + seed * 3) % 5) - 2
            pan = (((k * 5 + seed) % 9) - 4) / 22.0
            add("key", base + frame, -22.5 + wobble * 0.7, pan=pan,
                action=f"type · {label}")
        add("key", base + enter, -15.5, action=f"enter · {label}", speed=0.82)

    # -- Hook ---------------------------------------------------------------
    add("success", 72, -6.5, action="hook · OK answer lands")
    add("thump", 72, -15.0, action="hook · answer body")

    # -- 01 Install ---------------------------------------------------------
    for i, (a, b, e, n, label) in enumerate(INSTALL_CMDS):
        type_cmd(INSTALL, a, b, e, n, label, step=5 if i < 2 else 4, seed=i + 1)
    add("rise", INSTALL + 288, -20.0, action="download progress completes")
    add("ping", INSTALL + 288, -17.0, pan=0.18, action="download complete")
    add("ping", INSTALL + 344, -18.0, pan=-0.08, action="version printed", speed=1.06)

    # -- 02 Start -----------------------------------------------------------
    type_cmd(START, *START_CMDS[0][:3], START_CMDS[0][3], START_CMDS[0][4], seed=11)
    add("ping", START + 62, -18.0, pan=-0.12, action="started on 20218")
    add("ping", START + 72, -19.5, pan=0.14, action="api url ready", speed=1.12)
    type_cmd(START, *START_CMDS[1][:3], START_CMDS[1][3], START_CMDS[1][4], seed=12)
    add("ping", START + 138, -20.5, pan=-0.05, action="status line", speed=0.94)
    add("ping", START + 146, -17.5, pan=0.12, action="status ok", speed=1.06)

    # -- 03 Request ---------------------------------------------------------
    for i, (a, b, e, n, label) in enumerate(REQUEST_CMDS):
        type_cmd(REQUEST, a, b, e, n, label, step=5, seed=21 + i)
    add("ping", REQUEST + 220, -17.0, pan=-0.42, action="request leaves client", speed=0.9)
    add("ping", REQUEST + 256, -17.0, pan=-0.15, action="gateway forwards to III", speed=0.98)
    add("ping", REQUEST + 292, -16.5, pan=0.2, action="III engine answers", speed=1.08)
    add("whoosh", REQUEST + 324, -22.0, action="response settles")
    add("thump", REQUEST + 324, -13.5, action="200 OK landing")
    add("success", REQUEST + 324, -6.0, action="hero · content OK arrives")

    # -- 04 Relay -----------------------------------------------------------
    type_cmd(RELAY, *RELAY_CMDS[0][:3], RELAY_CMDS[0][3], RELAY_CMDS[0][4], seed=31)
    add("ping", RELAY + 62, -18.0, pan=-0.1, action="relay started on 30200")
    add("ping", RELAY + 72, -19.5, pan=0.12, action="relay api url", speed=1.1)
    type_cmd(RELAY, *RELAY_CMDS[1][:3], RELAY_CMDS[1][3], RELAY_CMDS[1][4], seed=32)
    add("ping", RELAY + 134, -20.5, pan=-0.04, action="relay status", speed=0.94)
    add("ping", RELAY + 144, -17.5, pan=0.1, action="relay status ok", speed=1.04)
    add("ping", RELAY + 168, -17.5, pan=-0.3, action="9Router calls relay", speed=0.9)
    add("ping", RELAY + 208, -17.0, pan=0.05, action="relay forwards", speed=0.98)
    add("ping", RELAY + 252, -19.0, pan=0.3, action="relay response returns", speed=1.08)

    # -- 05 Stop ------------------------------------------------------------
    type_cmd(STOP, *STOP_CMDS[0][:3], STOP_CMDS[0][3], STOP_CMDS[0][4], seed=41)
    add("ping", STOP + 36, -19.0, pan=-0.1, action="relay stopped", speed=0.9)
    type_cmd(STOP, *STOP_CMDS[1][:3], STOP_CMDS[1][3], STOP_CMDS[1][4], seed=42)
    add("ping", STOP + 72, -19.0, pan=0.08, action="gateway stopped", speed=0.84)
    add("ping", STOP + 78, -18.0, pan=0.14, action="all stopped", speed=0.78)

    # -- Cut whooshes and end resolve --------------------------------------
    for cut in (INSTALL, START, REQUEST, RELAY, STOP, END):
        add("whoosh", cut, -15.5, action=f"scene cut @ {cut / FPS:.1f}s")
    add("thump", END, -15.5, action="end card arrival")
    add("resolve", END + 24, -8.5, action="final resolve chime")

    cues.sort(key=lambda c: (c.frame, c.action))
    return cues


def make_autoplay(film: Path) -> dict:
    """Make the silent looping GIF that autoplays in the GitHub README.

    GitHub strips ``autoplay``/``loop`` from Markdown <video> tags and its CSP
    blocks repo-hosted ``<video>`` sources, so an animated image is the reliable
    inline autoplay path on GitHub (and package indexes). The GIF is generated
    from the delivered film, with a 128-colour per-frame-diff palette and bayer
    dithering so flat UI colours and text stay clean, and stays under GitHub's
    10 MB image limit. Clicking it opens the full 37.2 s MP4 with sound.
    """
    fc = (
        f"[0:v]fps={AUTOPLAY_FPS},scale={AUTOPLAY_W}:{AUTOPLAY_H}:flags=lanczos,"
        "split[a][b];"
        f"[a]palettegen=max_colors={AUTOPLAY_COLORS}:stats_mode=diff:"
        "reserve_transparent=0[p];"
        "[b][p]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle"
    )
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-v", "error", "-y", "-i", str(film), "-an",
            "-filter_complex", fc, "-loop", "0", str(AUTOPLAY),
        ],
        check=True,
    )
    size = AUTOPLAY.stat().st_size
    if size > 10_000_000:
        raise SystemExit(f"Autoplay GIF is {size} bytes; GitHub's image cap is 10 MB.")
    return {
        "file": AUTOPLAY.name,
        "width": AUTOPLAY_W,
        "height": AUTOPLAY_H,
        "fps": AUTOPLAY_FPS,
        "colors": AUTOPLAY_COLORS,
        "palette": "palettegen stats_mode=diff + paletteuse bayer dither (rectangle diff)",
        "loop": 0,
        "audio": False,
        "bytes": size,
    }


def write_cue_sheet(cues: list, info: dict) -> None:
    lines = [
        "# gretong demo film — sound design cue sheet",
        "",
        f"Original score: 100 BPM, D major, {SECONDS:.1f} s; mood: calm, optimistic, technical.",
        "All sound is synthesized by `docs/demo/tools/make_score.py` (no third-party samples).",
        "",
        f"- Mix: stereo AAC 48 kHz, target -14.5 LUFS, measured true peak {info['true_peak_dbtp']} dBTP",
        f"- Loudnorm trim: {info['trim_db']} dB, attempts: {info['attempts']}",
        "- Cue frames are on the 60 fps film clock; `hit` is the contact frame of each sound.",
        "",
        "## Scene map",
        "",
        "| Scene | Frames | Time | Music / sound |",
        "|---|---|---|---|",
        "| Hook | 0–143 | 0.0–2.4 s | Dmaj9 pad swell; success chime + soft thump as `\"OK\"` lands |",
        "| 01 Install | 144–575 | 2.4–9.6 s | Bm7–Gmaj7–A6 groove; key ticks, riser under download, pings on ready |",
        "| 02 Start | 576–863 | 9.6–14.4 s | Dmaj9–Bm7; key ticks, pings on start/status lines |",
        "| 03 Request | 864–1439 | 14.4–24.0 s | Gmaj7–A6–Dmaj9–Bm7; typing, three flow pings, hero chime on 200 OK |",
        "| 04 Relay | 1440–1871 | 24.0–31.2 s | Gmaj7–A6–Bm7; relay start/status pings, flow pings |",
        "| 05 Stop | 1872–2015 | 31.2–33.6 s | A7sus falling pings as services stop |",
        "| End card | 2016–2231 | 33.6–37.2 s | Dmaj9 resolve chord + ascending chime, fade to clean still |",
        "",
        "## Effects and cut cues",
        "",
        "| Frame | Time | Scene | Sound | Peak dBFS | Pan | Action |",
        "|---:|---:|---|---|---:|---:|---|",
    ]

    def scene_of(frame: int) -> str:
        for name, a, b in (
            ("Hook", 0, INSTALL), ("Install", INSTALL, START), ("Start", START, REQUEST),
            ("Request", REQUEST, RELAY), ("Relay", RELAY, STOP), ("Stop", STOP, END),
            ("End", END, FRAMES),
        ):
            if a <= frame < b:
                return name
        return "?"

    keys = [c for c in cues if Path(c.file).name == "key.wav"]
    others = [c for c in cues if Path(c.file).name != "key.wav"]
    for c in others:
        lines.append(
            f"| {c.frame} | {c.frame / FPS:.2f} s | {scene_of(c.frame)} | "
            f"`{Path(c.file).name}` | {c.db:.1f} | {c.pan:+.2f} | {c.action} |"
        )
    lines += [
        "",
        "## Typing cues",
        "",
        f"{len(keys)} keyboard ticks are spread across the command typing spans "
        "(see `audio/cues.json` for every cue):",
        "",
    ]
    spans: dict[str, list] = {}
    for c in keys:
        label = c.action.split(" · ", 1)[-1]
        spans.setdefault(label, []).append(c)
    for label, items in spans.items():
        frames = [c.frame for c in items]
        lines.append(f"- {label}: frames {min(frames)}–{max(frames)} ({len(items)} ticks)")
    lines += [
        "",
        "The complete machine-readable list (every cue, including each key tick) lives in",
        "`audio/cues.json`; it doubles as the contact log for Cinetic Studio's `review.py`.",
        "",
    ]
    (AUDIO / "cue-sheet.md").write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--picture", default=str(ROOT / "picture-silent.mp4"),
                        help="silent 1920x1080 60 fps Canvas render")
    parser.add_argument("--output", default=str(OUTPUT))
    parser.add_argument("--cinetic", default=None, help="path to cinetic-studio skill folder")
    parser.add_argument("--force", action="store_true", help="replace previous outputs")
    parser.add_argument("--keep-picture", action="store_true",
                        help="do not delete the silent intermediate after muxing")
    args = parser.parse_args()

    ensure_ffmpeg_on_path()
    sys.path.insert(0, str(find_stage(args.cinetic)))
    import stage  # noqa: E402

    picture = Path(args.picture).resolve()
    output = Path(args.output).resolve()
    if not picture.is_file():
        raise SystemExit(f"Silent picture missing: {picture}")
    effects = json.loads((AUDIO / "effects.json").read_text(encoding="utf-8"))
    bed = str(AUDIO / "score.wav")
    cues = build_cues(stage, effects)
    ducks = [
        (REQUEST + 324, 0.14, 0.55, 2.5),  # hero 200 OK chime
        (END + 24, 0.25, 0.85, 2.0),       # final resolve
    ]

    log_path = AUDIO / "cues.json"
    mix_path = AUDIO / "mix.json"
    preview_path = AUDIO / "preview-mix.m4a"
    derived = [output, log_path, mix_path, preview_path, AUTOPLAY, AUDIO / "cue-sheet.md"]
    if args.force:
        for p in derived:
            if p.exists():
                p.unlink()
    elif output.exists() or log_path.exists():
        raise SystemExit("Outputs exist; pass --force to rebuild.")

    info = stage.finish(
        str(picture), str(output), SECONDS, FPS, (bed, 0.0),
        cues=cues, ducks=ducks, fade=0.55, lufs=-14.5,
        log=str(log_path), max_peak=-1.0,
    )
    print("finish:", info)

    subprocess.run(
        ["ffmpeg", "-hide_banner", "-v", "error", "-y", "-i", str(output),
         "-vn", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
         "-movflags", "+faststart", str(preview_path)],
        check=True,
    )
    autoplay = make_autoplay(output)
    print(f"autoplay preview: {AUTOPLAY.name} ({autoplay['bytes'] / 1e6:.2f} MB GIF)")

    result = {
        "picture_frames": FRAMES,
        "fps": FPS,
        "duration_s": SECONDS,
        "bed": "audio/score.wav",
        "target_lufs": -14.5,
        "max_peak_dbtp": -1.0,
        "cues": len(cues),
        "ducks": [
            {"frame": f, "lead_s": l, "recovery_s": r, "dip_db": d}
            for f, l, r, d in ducks
        ],
        "autoplay_preview": autoplay,
        **info,
    }
    mix_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    write_cue_sheet(cues, info)

    if not args.keep_picture:
        picture.unlink()
        print("removed silent intermediate:", picture)

    print("wrote:", output, f"({output.stat().st_size / 1e6:.2f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

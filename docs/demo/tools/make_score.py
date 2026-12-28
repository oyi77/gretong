"""Generate gretong demo film's original score and UI sound effects.

Everything here is synthesized from scratch with NumPy/SciPy (no third-party
audio samples), so the film carries no music-licensing obligations.

Run with a Python that has numpy + scipy:
    python docs/demo/tools/make_score.py
Outputs 48 kHz stereo WAVs into docs/demo/audio/ plus effects.json.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
from scipy.io import wavfile
from scipy.signal import butter, sosfilt

SR = 48000
BPM = 100.0
BEAT = 60.0 / BPM          # 0.6 s
BAR = 4.0 * BEAT           # 2.4 s
TOTAL = 37.2               # 62 beats = 16 bars minus 2 beats
N = int(round(TOTAL * SR))
ROOT = Path(__file__).resolve().parents[1]
AUDIO = ROOT / "audio"
AUDIO.mkdir(parents=True, exist_ok=True)
RNG = np.random.default_rng(20261228)


def mtof(midi: float) -> float:
    return 440.0 * 2.0 ** ((midi - 69.0) / 12.0)


def db(x: float) -> float:
    return 10.0 ** (x / 20.0)


def rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(x, dtype=np.float64))))


def norm_rms(x: np.ndarray, target_db: float) -> np.ndarray:
    return x * (db(target_db) / max(rms(x), 1e-12))


def peak_norm(x: np.ndarray, peak: float = 0.92) -> np.ndarray:
    return x * (peak / max(float(np.max(np.abs(x))), 1e-12))


def pan_gains(pan: float) -> tuple[float, float]:
    ang = (max(-1.0, min(1.0, pan)) + 1.0) * math.pi / 4.0
    return math.cos(ang), math.sin(ang)


def add_stereo(L: np.ndarray, R: np.ndarray, sig: np.ndarray, t0: float,
               pan: float = 0.0, gain: float = 1.0) -> None:
    i0 = int(round(t0 * SR))
    if i0 >= N or len(sig) == 0:
        return
    src0 = 0
    if i0 < 0:
        src0 = -i0
        i0 = 0
    n = min(len(sig) - src0, N - i0)
    if n <= 0:
        return
    gl, gr = pan_gains(pan)
    part = sig[src0:src0 + n] * gain
    L[i0:i0 + n] += part * gl
    R[i0:i0 + n] += part * gr


def add_mono(buf: np.ndarray, sig: np.ndarray, t0: float, gain: float = 1.0) -> None:
    i0 = int(round(t0 * SR))
    if i0 >= len(buf) or len(sig) == 0:
        return
    src0 = 0
    if i0 < 0:
        src0 = -i0
        i0 = 0
    n = min(len(sig) - src0, len(buf) - i0)
    if n > 0:
        buf[i0:i0 + n] += sig[src0:src0 + n] * gain


def fade_edges(y: np.ndarray, fade_in: float = 0.002, fade_out: float = 0.01) -> np.ndarray:
    y = y.copy()
    a = min(len(y), int(fade_in * SR))
    b = min(len(y), int(fade_out * SR))
    if a > 0:
        w = np.sin(np.linspace(0, math.pi / 2, a)) ** 2
        y[:a] *= w[:, None] if y.ndim == 2 else w
    if b > 0:
        w = np.cos(np.linspace(0, math.pi / 2, b)) ** 2
        y[-b:] *= w[:, None] if y.ndim == 2 else w
    return y


# --------------------------------------------------------------------------
# Score
# --------------------------------------------------------------------------

VOICINGS = {
    "Dmaj9": [50, 57, 61, 64, 66],
    "Bm7": [47, 54, 57, 62],
    "Gmaj7": [55, 59, 62, 66],
    "A6": [57, 64, 66, 71, 73],
    "A7sus": [57, 62, 64, 67],
}

# (start_beat, length_beats, bass_root_midi, chord_name)
CHORDS = [
    (0, 4, 38, "Dmaj9"),    # hook
    (4, 4, 35, "Bm7"),      # install
    (8, 4, 43, "Gmaj7"),
    (12, 4, 45, "A6"),
    (16, 4, 38, "Dmaj9"),   # start
    (20, 4, 35, "Bm7"),
    (24, 4, 43, "Gmaj7"),   # request
    (28, 4, 45, "A6"),
    (32, 4, 38, "Dmaj9"),
    (36, 4, 35, "Bm7"),
    (40, 4, 43, "Gmaj7"),   # relay
    (44, 4, 45, "A6"),
    (48, 4, 35, "Bm7"),
    (52, 4, 45, "A7sus"),   # stop
    (56, 6, 38, "Dmaj9"),   # end
]


def build_pad() -> tuple[np.ndarray, np.ndarray]:
    L = np.zeros(N, dtype=np.float64)
    R = np.zeros(N, dtype=np.float64)
    for start_beat, beats, _root, name in CHORDS:
        notes = VOICINGS[name]
        t0 = max(0.0, start_beat * BEAT - 0.12)
        dur = beats * BEAT + 0.58
        n = int(dur * SR)
        t = np.arange(n) / SR
        env = np.ones(n)
        a = min(n, int(0.32 * SR))
        r = min(n, int(0.62 * SR))
        env[:a] *= np.sin(np.linspace(0, math.pi / 2, a)) ** 2
        env[-r:] *= np.cos(np.linspace(0, math.pi / 2, r)) ** 2
        env *= 0.92 + 0.08 * np.sin(2 * math.pi * 0.13 * t + start_beat * 0.7)
        for j, midi in enumerate(notes):
            f0 = mtof(midi)
            for det, pan in ((-3.0, -0.48), (0.0, 0.0), (3.0, 0.48)):
                f = f0 * 2.0 ** (det / 1200.0)
                y = (
                    np.sin(2 * math.pi * f * t + 0.31 * j)
                    + 0.30 * np.sin(2 * math.pi * 2 * f * t + 0.73 * j)
                    + 0.09 * np.sin(2 * math.pi * 3 * f * t + 1.17 * j)
                ) * env
                gl, gr = pan_gains(pan)
                i0 = int(round(t0 * SR))
                if i0 >= N:
                    continue
                m = min(n, N - i0)
                if m > 0:
                    L[i0:i0 + m] += y[:m] * gl
                    R[i0:i0 + m] += y[:m] * gr
    sos = butter(2, 1650, "low", fs=SR, output="sos")
    L = sosfilt(sos, L)
    R = sosfilt(sos, R)
    L = norm_rms(L, -22.0)
    R = norm_rms(R, -22.0)
    return L, R


def build_shimmer() -> tuple[np.ndarray, np.ndarray]:
    L = np.zeros(N, dtype=np.float64)
    R = np.zeros(N, dtype=np.float64)
    for start_beat, beats, _root, name in CHORDS:
        if start_beat < 24:
            continue
        notes = VOICINGS[name]
        t0 = start_beat * BEAT - 0.05
        dur = beats * BEAT + 0.5
        n = min(int(dur * SR), N - int(t0 * SR))
        if n <= 0:
            continue
        t = np.arange(n) / SR
        env = np.ones(n)
        a = min(n, int(0.5 * SR))
        r = min(n, int(0.6 * SR))
        env[:a] *= np.sin(np.linspace(0, math.pi / 2, a)) ** 2
        env[-r:] *= np.cos(np.linspace(0, math.pi / 2, r)) ** 2
        for midi, pan in ((notes[-1] + 12, -0.35), (notes[-2] + 24, 0.35)):
            f = mtof(midi)
            y = (np.sin(2 * math.pi * f * t) + 0.2 * np.sin(2 * math.pi * 2 * f * t)) * env
            y *= 0.7 + 0.3 * np.sin(2 * math.pi * 0.21 * t + pan)
            i0 = int(round(t0 * SR))
            m = min(n, N - i0)
            if m <= 0:
                continue
            gl, gr = pan_gains(pan)
            L[i0:i0 + m] += y[:m] * gl
            R[i0:i0 + m] += y[:m] * gr
    L = norm_rms(L, -35.0)
    R = norm_rms(R, -35.0)
    return L, R


def bass_note(midi: float, dur: float, amp: float = 1.0, attack: float = 0.012,
              tau: float = 0.50, release: float = 0.12, swell: bool = False) -> np.ndarray:
    n = int(dur * SR)
    t = np.arange(n) / SR
    f = mtof(midi)
    y = np.sin(2 * math.pi * f * t) + 0.16 * np.sin(2 * math.pi * 2 * f * t + 0.4)
    if swell:
        env = np.sin(np.clip(t / max(attack, 1e-3), 0, 1) * math.pi / 2) ** 2
        rel = min(n, int(release * SR))
        if rel > 0:
            env[-rel:] *= np.cos(np.linspace(0, math.pi / 2, rel)) ** 2
        env *= 0.82 + 0.18 * np.exp(-t / 1.4)
    else:
        env = (1.0 - np.exp(-t / max(attack, 1e-3))) * np.exp(-t / tau)
        rel = min(n, int(release * SR))
        if rel > 0:
            env[-rel:] *= np.cos(np.linspace(0, math.pi / 2, rel)) ** 2
    return y * env * amp


def build_bass() -> np.ndarray:
    b = np.zeros(N, dtype=np.float64)
    # Hook: one long soft root.
    add_mono(b, bass_note(38, 2.45, amp=0.75, attack=0.15, release=0.5, swell=True), 0.0)
    # Install through relay: two pulses per bar.
    for start_beat, beats, root, _name in CHORDS:
        if 4 <= start_beat < 52:
            for off, amp, dur in ((0.0, 1.0, 1.18), (2.0, 0.74, 0.95)):
                t0 = (start_beat + off) * BEAT
                add_mono(b, bass_note(root, dur, amp=amp, tau=0.48), t0)
    # Stop bar: thin sustained A.
    add_mono(b, bass_note(45, 2.3, amp=0.55, attack=0.06, release=0.7, swell=True), 52 * BEAT)
    # End: sustained D.
    add_mono(b, bass_note(38, 3.45, amp=0.85, attack=0.16, release=1.1, swell=True), 56 * BEAT)
    sos = butter(2, 420, "low", fs=SR, output="sos")
    b = sosfilt(sos, b)
    return norm_rms(b, -25.5)


def kick() -> np.ndarray:
    n = int(0.34 * SR)
    t = np.arange(n) / SR
    f = 46.0 + 68.0 * np.exp(-t * 27.0)
    phase = 2 * math.pi * np.cumsum(f) / SR
    y = np.sin(phase) * np.exp(-t / 0.115) * (1 - np.exp(-t / 0.002))
    return fade_edges(y, 0.001, 0.03)


def hat(rng: np.random.Generator) -> np.ndarray:
    n = int(0.09 * SR)
    t = np.arange(n) / SR
    noise = rng.standard_normal(n)
    sos = butter(2, [6200, 10200], "bandpass", fs=SR, output="sos")
    y = sosfilt(sos, noise) * np.exp(-t / 0.014) * (1 - np.exp(-t / 0.0015))
    return fade_edges(y, 0.0005, 0.02)


def build_percussion() -> tuple[np.ndarray, np.ndarray]:
    L = np.zeros(N, dtype=np.float64)
    R = np.zeros(N, dtype=np.float64)
    k = kick()
    bar_i = 0
    for start_beat, _beats, _root, _name in CHORDS:
        if not (4 <= start_beat < 52):
            continue
        for off, amp in ((0.0, 1.0), (2.0, 0.72 if bar_i % 4 != 3 else 0.0)):
            if amp > 0:
                add_stereo(L, R, k, (start_beat + off) * BEAT, 0.0, amp * 0.9)
        for off, amp, pan in ((0.5, 0.55, -0.32), (1.5, 0.38, 0.32),
                              (2.5, 0.50, -0.22), (3.5, 0.36, 0.24)):
            h = hat(RNG)
            add_stereo(L, R, h, (start_beat + off) * BEAT, pan, amp * 0.7)
        bar_i += 1
    r = max(rms(L), rms(R))
    scale = db(-33.0) / max(r, 1e-12)
    return L * scale, R * scale


def pluck_synth(midi: float, amp: float, bright: float = 1.0) -> np.ndarray:
    n = int(0.62 * SR)
    t = np.arange(n) / SR
    f = mtof(midi)
    env = (1 - np.exp(-t / 0.004)) * np.exp(-t / 0.14)
    y = (
        np.sin(2 * math.pi * f * t)
        + 0.30 * np.sin(2 * math.pi * 2 * f * t) * np.exp(-t / 0.07) * bright
        + 0.10 * np.sin(2 * math.pi * 3 * f * t) * np.exp(-t / 0.04) * bright
    ) * env * amp
    return fade_edges(y, 0.001, 0.05)


def build_pluck() -> tuple[np.ndarray, np.ndarray]:
    dryL = np.zeros(N, dtype=np.float64)
    dryR = np.zeros(N, dtype=np.float64)
    # Sparse hook phrase.
    for t0, midi, amp, pan in ((0.6, 74, 0.55, -0.2), (1.8, 81, 0.5, 0.2)):
        add_stereo(dryL, dryR, pluck_synth(midi, amp), t0, pan)
    pattern = [0, 2, 1, 3, 2, 4, 1, 2]
    offsets = [0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5]
    vels = [0.82, 0.52, 0.68, 0.46, 0.72, 0.44, 0.60, 0.42]
    pans = [-0.34, 0.18, 0.38, -0.15, 0.22, -0.36, 0.12, 0.32]
    bar_i = 0
    for start_beat, _beats, _root, name in CHORDS:
        if not (4 <= start_beat < 52):
            continue
        notes = [m + 12 for m in VOICINGS[name]]
        for step, off in enumerate(offsets):
            if step == 7 and bar_i % 2 == 1:
                continue
            midi = notes[pattern[step] % len(notes)]
            if step == 5 and bar_i % 4 == 2:
                midi += 12
            add_stereo(dryL, dryR, pluck_synth(midi, vels[step], 0.85),
                       (start_beat + off) * BEAT, pans[step])
        bar_i += 1

    # Simple stereo ping-pong echo (3/16 note = 0.225 s).
    L = dryL.copy()
    R = dryR.copy()
    delay = int(round(0.225 * SR))
    gain = 0.26
    for rep in range(1, 4):
        sh = delay * rep
        if sh >= N:
            break
        g = gain ** rep
        if rep % 2 == 1:
            L[sh:] += dryR[:N - sh] * g
            R[sh:] += dryL[:N - sh] * g * 0.55
        else:
            L[sh:] += dryL[:N - sh] * g
            R[sh:] += dryR[:N - sh] * g
    r = max(rms(L), rms(R))
    scale = db(-31.0) / max(r, 1e-12)
    return L * scale, R * scale


def build_score() -> None:
    padL, padR = build_pad()
    shL, shR = build_shimmer()
    bass = build_bass()
    percL, percR = build_percussion()
    plL, plR = build_pluck()

    L = padL + shL + percL + plL + bass * 0.707
    R = padR + shR + percR + plR + bass * 0.707
    # Global fades and safe peak.
    fi = int(0.06 * SR)
    fo = int(0.9 * SR)
    env = np.ones(N)
    env[:fi] *= np.sin(np.linspace(0, math.pi / 2, fi)) ** 2
    env[-fo:] *= np.cos(np.linspace(0, math.pi / 2, fo)) ** 2
    L *= env
    R *= env
    peak = max(float(np.max(np.abs(L))), float(np.max(np.abs(R))))
    if peak > 0.9:
        L *= 0.9 / peak
        R *= 0.9 / peak
    stereo = np.stack([L, R], axis=1)
    wavfile.write(AUDIO / "score.wav", SR, np.clip(stereo * 32767.0, -32768, 32767).astype(np.int16))
    spec = {
        "title": "gretong — One local endpoint (original demo score)",
        "author": "Original synthesis generated by docs/demo/tools/make_score.py",
        "license": "Same license as this repository (MIT); no third-party samples",
        "tempo_bpm": BPM,
        "beats": 62,
        "duration_s": TOTAL,
        "sample_rate": SR,
        "sections": [
            {"name": "hook", "start_s": 0.0, "end_s": 2.4},
            {"name": "install", "start_s": 2.4, "end_s": 9.6},
            {"name": "start", "start_s": 9.6, "end_s": 14.4},
            {"name": "request", "start_s": 14.4, "end_s": 24.0},
            {"name": "relay", "start_s": 24.0, "end_s": 31.2},
            {"name": "stop", "start_s": 31.2, "end_s": 33.6},
            {"name": "end", "start_s": 33.6, "end_s": 37.2},
        ],
        "chords": [
            {"start_beat": b, "length_beats": l, "root_midi": r, "chord": n,
             "start_s": round(b * BEAT, 3)}
            for b, l, r, n in CHORDS
        ],
        "buses": {
            "pad": {"rms_db": -22.0, "description": "detuned warm sine/partial pad"},
            "shimmer": {"rms_db": -35.0, "description": "high octave air pad"},
            "bass": {"rms_db": -25.5, "description": "sine sub pulses"},
            "percussion": {"rms_db": -33.0, "description": "soft kick + filtered noise hats"},
            "pluck": {"rms_db": -31.0, "description": "bell pluck arpeggio with ping-pong echo"},
        },
    }
    (AUDIO / "score-spec.json").write_text(json.dumps(spec, indent=2), encoding="utf-8")
    print(f"score.wav: {TOTAL:.1f}s, peak {peak:.3f}, mixed peak {max(max(abs(L)), max(abs(R))):.3f}")


# --------------------------------------------------------------------------
# UI sound effects (mono or stereo; normalized; hit position recorded)
# --------------------------------------------------------------------------

def write_effect(name: str, y: np.ndarray, fade_in: float = 0.0005, fade_out: float = 0.015) -> dict:
    y = fade_edges(y, fade_in, fade_out)
    peak = float(np.max(np.abs(y)))
    yn = y / max(peak, 1e-12) * 0.96
    pcm = np.clip(yn[:, None] * 32767.0 if yn.ndim == 1 else yn * 32767.0, -32768, 32767).astype(np.int16)
    wavfile.write(AUDIO / name, SR, pcm)
    mono = np.abs(yn if yn.ndim == 1 else yn.mean(axis=1))
    hit = int(np.argmax(mono))
    info = {
        "file": name,
        "seconds": round(len(y) / SR, 4),
        "hit_ms": round(hit / SR * 1000.0, 3),
    }
    print(f"{name}: {info['seconds']}s hit {info['hit_ms']}ms")
    return info


def make_key() -> np.ndarray:
    n = int(0.09 * SR)
    t = np.arange(n) / SR
    noise = RNG.standard_normal(n)
    sos = butter(2, [950, 4800], "bandpass", fs=SR, output="sos")
    click = sosfilt(sos, noise) * np.exp(-t / 0.009)
    body = 0.5 * np.sin(2 * math.pi * 1900 * t) * np.exp(-t / 0.006)
    thock = 0.35 * np.sin(2 * math.pi * 240 * t) * np.exp(-t / 0.016)
    return click + body + thock


def make_whoosh() -> np.ndarray:
    n = int(0.58 * SR)
    t = np.arange(n) / SR
    peak_t = 0.16
    env = np.where(t < peak_t, (t / peak_t) ** 2.4, np.exp(-(t - peak_t) / 0.10))
    nL = RNG.standard_normal(n)
    nR = RNG.standard_normal(n)
    sos = butter(2, [420, 3800], "bandpass", fs=SR, output="sos")
    a = sosfilt(sos, nL) * env
    b = sosfilt(sos, nR) * env
    # Slow downward filtered tone for shape.
    f = 250 + 170 * np.sin(np.clip(t / peak_t, 0, 1) * math.pi / 2)
    tone = np.sin(2 * math.pi * np.cumsum(f) / SR) * env * 0.16
    L = (a * 0.85 + b * 0.25 + tone)
    R = (b * 0.85 + a * 0.25 + tone)
    y = np.stack([L, R], axis=1)
    return y / max(float(np.max(np.abs(y))), 1e-12)


def make_ping() -> np.ndarray:
    n = int(0.8 * SR)
    t = np.arange(n) / SR
    L = np.zeros(n)
    R = np.zeros(n)
    for midi, amp, pan, tau in ((81, 1.0, -0.15, 0.24), (88, 0.42, 0.15, 0.18), (93, 0.22, 0.0, 0.12)):
        f = mtof(midi)
        y = (np.sin(2 * math.pi * f * t) + 0.25 * np.sin(2 * math.pi * 2 * f * t)) * (1 - np.exp(-t / 0.002)) * np.exp(-t / tau) * amp
        gl, gr = pan_gains(pan)
        L += y * gl
        R += y * gr
    y = np.stack([L, R], axis=1)
    return y / max(float(np.max(np.abs(y))), 1e-12)


def make_success() -> np.ndarray:
    n = int(1.45 * SR)
    t = np.arange(n) / SR
    L = np.zeros(n)
    R = np.zeros(n)
    notes = [
        (74, 0.00, 0.45, 0.0, 0.55),    # D5 body
        (86, 0.00, 0.95, -0.28, 0.42),  # D6
        (90, 0.075, 0.78, 0.12, 0.40),  # F#6
        (93, 0.150, 0.65, 0.30, 0.36),  # A6
    ]
    for midi, delay, amp, pan, tau in notes:
        i0 = int(delay * SR)
        tt = t[:n - i0]
        f = mtof(midi)
        y = (
            np.sin(2 * math.pi * f * tt)
            + 0.30 * np.sin(2 * math.pi * 2 * f * tt)
            + 0.10 * np.sin(2 * math.pi * 3 * f * tt)
        ) * (1 - np.exp(-tt / 0.003)) * np.exp(-tt / tau) * amp
        gl, gr = pan_gains(pan)
        L[i0:] += y * gl
        R[i0:] += y * gr
    y = np.stack([L, R], axis=1)
    return y / max(float(np.max(np.abs(y))), 1e-12)


def make_thump() -> np.ndarray:
    n = int(0.62 * SR)
    t = np.arange(n) / SR
    f = 55.0 + 100.0 * np.exp(-t * 22.0)
    phase = 2 * math.pi * np.cumsum(f) / SR
    body = np.sin(phase) * np.exp(-t / 0.16) * (1 - np.exp(-t / 0.003))
    noise = RNG.standard_normal(n)
    sos = butter(2, [160, 900], "bandpass", fs=SR, output="sos")
    click = sosfilt(sos, noise) * np.exp(-t / 0.012) * 0.35
    y = body + click
    return y / max(float(np.max(np.abs(y))), 1e-12)


def make_rise() -> np.ndarray:
    n = int(0.98 * SR)
    t = np.arange(n) / SR
    peak_t = 0.84
    ramp = np.clip(t / peak_t, 0, 1)
    env = np.where(t < peak_t, ramp ** 2.2, np.exp(-(t - peak_t) / 0.022))
    f = 150.0 * (1.0 + 2.4 * ramp ** 1.6)
    phase = 2 * math.pi * np.cumsum(f) / SR
    tone = np.sin(phase) + 0.28 * np.sin(2 * phase)
    noise = RNG.standard_normal(n)
    sos = butter(2, [650, 5200], "bandpass", fs=SR, output="sos")
    air = sosfilt(sos, noise) * (0.25 + 0.75 * ramp)
    y = (tone * 0.75 + air * 0.55) * env
    return y / max(float(np.max(np.abs(y))), 1e-12)


def make_resolve() -> np.ndarray:
    n = int(2.8 * SR)
    t = np.arange(n) / SR
    L = np.zeros(n)
    R = np.zeros(n)
    # Low swell that leads into the chime.
    for midi, amp, pan, attack, tau in ((50, 0.35, -0.3, 0.20, 1.8),
                                        (57, 0.28, 0.3, 0.22, 1.7),
                                        (62, 0.22, 0.0, 0.24, 1.6)):
        f = mtof(midi)
        env = np.sin(np.clip(t / attack, 0, 1) * math.pi / 2) ** 2 * np.exp(-np.maximum(t - 0.2, 0) / tau)
        y = (np.sin(2 * math.pi * f * t) + 0.2 * np.sin(2 * math.pi * 2 * f * t)) * env * amp
        gl, gr = pan_gains(pan)
        L += y * gl
        R += y * gr
    # Ascending D-major chime.
    chimes = [
        (74, 0.20, 0.90, -0.25, 0.60),
        (78, 0.27, 0.74, 0.18, 0.55),
        (81, 0.34, 0.64, -0.10, 0.50),
        (86, 0.41, 0.56, 0.28, 0.46),
        (90, 0.50, 0.34, -0.20, 0.40),
    ]
    for midi, delay, amp, pan, tau in chimes:
        f = mtof(midi)
        i0 = int(delay * SR)
        tt = t[:n - i0] - delay
        env = (1 - np.exp(-np.maximum(tt, 0) / 0.004)) * np.exp(-np.maximum(tt, 0) / tau)
        env[:i0] = 0.0 if i0 > 0 else env[:1]
        y = (
            np.sin(2 * math.pi * f * np.maximum(tt, 0) * (t[:n - i0] >= delay))
            + 0.26 * np.sin(2 * math.pi * 2 * f * np.maximum(tt, 0) * (t[:n - i0] >= delay))
        ) * env * amp
        gl, gr = pan_gains(pan)
        L[i0:] += y * gl
        R[i0:] += y * gr
    y = np.stack([L, R], axis=1)
    return y / max(float(np.max(np.abs(y))), 1e-12)


def build_effects() -> None:
    effects = {
        "key": write_effect("key.wav", make_key()),
        "whoosh": write_effect("whoosh.wav", make_whoosh(), 0.001, 0.04),
        "ping": write_effect("ping.wav", make_ping(), 0.001, 0.05),
        "success": write_effect("success.wav", make_success(), 0.0005, 0.12),
        "thump": write_effect("thump.wav", make_thump(), 0.001, 0.05),
        "rise": write_effect("rise.wav", make_rise(), 0.001, 0.02),
        "resolve": write_effect("resolve.wav", make_resolve(), 0.002, 0.35),
    }
    (AUDIO / "effects.json").write_text(json.dumps(effects, indent=2), encoding="utf-8")


if __name__ == "__main__":
    build_score()
    build_effects()

"""Procedural R2-D2 droid sound synthesizer (pure stdlib WAV generator)."""
from __future__ import annotations

import math
import struct
import wave
from pathlib import Path
from typing import List, Tuple

SAMPLE_RATE = 44100


def _synth_chirp(
    f_start: float,
    f_end: float,
    duration: float,
    amp: float = 0.55,
    fm_rate: float = 0.0,
    fm_depth: float = 0.0,
) -> List[float]:
    n = max(1, int(SAMPLE_RATE * duration))
    samples: List[float] = []
    phase = 0.0
    for i in range(n):
        t = i / SAMPLE_RATE
        u = i / n
        # Smooth attack/release envelope to avoid clicks
        env = 1.0
        fade = min(0.012, duration * 0.2)
        if t < fade:
            env = t / fade
        elif t > duration - fade:
            env = max(0.0, (duration - t) / fade)

        # Exponential frequency glide sounds much more droid-like than linear
        freq = f_start * ((f_end / max(1.0, f_start)) ** u)
        if fm_rate > 0.0 and fm_depth > 0.0:
            freq += math.sin(2.0 * math.pi * fm_rate * t) * fm_depth

        phase += 2.0 * math.pi * max(40.0, freq) / SAMPLE_RATE
        # Slight 2nd/3rd harmonic gives that iconic metallic R2-D2 timbre
        val = (
            0.72 * math.sin(phase)
            + 0.20 * math.sin(2.0 * phase)
            + 0.08 * math.sin(3.0 * phase)
        )
        samples.append(val * env * amp)
    return samples


def _silence(duration: float) -> List[float]:
    return [0.0] * max(1, int(SAMPLE_RATE * duration))


def _write_wav(path: Path, samples: List[float]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = bytearray()
    for s in samples:
        clamped = max(-0.96, min(0.96, s))
        frames.extend(struct.pack("<h", int(clamped * 32767)))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(bytes(frames))
    return path


def generate_r2d2_pack(out_dir: Path) -> dict[str, Path]:
    """Generate start, finish, and error R2-D2 WAV effects if missing."""
    out_dir.mkdir(parents=True, exist_ok=True)
    files: dict[str, Path] = {}

    # 1) Start cleaning: upbeat enthusiastic R2-D2 chirp sequence!
    start_path = out_dir / "r2d2_start.wav"
    if not start_path.exists():
        s: List[float] = []
        s += _synth_chirp(1150, 2400, 0.09, 0.55)
        s += _silence(0.03)
        s += _synth_chirp(2600, 1750, 0.08, 0.50)
        s += _silence(0.025)
        s += _synth_chirp(1400, 3100, 0.14, 0.58, fm_rate=38, fm_depth=140)
        s += _silence(0.035)
        s += _synth_chirp(2200, 2900, 0.07, 0.50)
        s += _silence(0.02)
        s += _synth_chirp(1800, 3550, 0.19, 0.60, fm_rate=26, fm_depth=90)
        _write_wav(start_path, s)
    files["start"] = start_path

    # 2) Finish / return to dock: cheerful mission-complete warble
    finish_path = out_dir / "r2d2_finish.wav"
    if not finish_path.exists():
        s = []
        s += _synth_chirp(2800, 2100, 0.10, 0.52)
        s += _silence(0.03)
        s += _synth_chirp(1950, 2650, 0.11, 0.52, fm_rate=30, fm_depth=80)
        s += _silence(0.03)
        s += _synth_chirp(2450, 1650, 0.12, 0.50)
        s += _silence(0.025)
        s += _synth_chirp(1500, 2250, 0.20, 0.55, fm_rate=20, fm_depth=55)
        _write_wav(finish_path, s)
    files["finish"] = finish_path

    # 3) Error / stuck: classic dramatic descending R2-D2 sad/alarm wail
    error_path = out_dir / "r2d2_error.wav"
    if not error_path.exists():
        s = []
        s += _synth_chirp(3200, 2900, 0.09, 0.58, fm_rate=42, fm_depth=180)
        s += _silence(0.03)
        s += _synth_chirp(2950, 920, 0.42, 0.62, fm_rate=28, fm_depth=110)
        s += _silence(0.04)
        s += _synth_chirp(1100, 620, 0.22, 0.55)
        _write_wav(error_path, s)
    files["error"] = error_path

    return files

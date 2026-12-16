"""Ben Burtt / ARP-2600 inspired procedural R2-D2 emotional sound synthesizer (pure stdlib).

Implements 10 distinct situational R2-D2 vocalizations modeled on Star Wars sound design:
- start     : Excited / Ready ascending chatter & whistle (mission start)
- finish    : Happy / Triumphant sparkling cascade (cleaning completed)
- dock      : Dutiful "Roger that, heading home" 2-note acknowledgment & hum
- charging  : Relieved / Cozy purr-trill sigh (docked & charging)
- pause     : Curious / Inquisitive questioning cadence ("beep-boop... whirrr?")
- seek      : Playful "Hey! I'm over here!" bouncy double-whistle + S&H chatter
- volume    : Short crisp 2-blip droid acknowledgment (0.22s)
- scream    : Iconic panicked R2-D2 shriek ("WAAAAOOOOOW!!") + ring-mod alarm (stuck/jam)
- sad       : Dejected descending groan ("bweee-ooooh...") (low battery)
- grumpy    : Annoyed / sassy ring-modulated rasp + downward raspberry (bumper/collision/dust full)
- boot      : Wake-up S&H computer chatter + friendly rising greeting
"""
from __future__ import annotations

import math
import random
import struct
import wave
from pathlib import Path
from typing import Dict, List

SAMPLE_RATE = 44100


def _silence(duration: float, sr: int = SAMPLE_RATE) -> List[float]:
    return [0.0] * max(1, int(sr * duration))


def _arp_chirp(
    f_start: float,
    f_end: float,
    duration: float,
    amp: float = 0.72,
    fm_rate: float = 0.0,
    fm_depth: float = 0.0,
    ring_hz: float = 0.0,
    ring_mix: float = 0.0,
    curve: float = 1.0,
    sr: int = SAMPLE_RATE,
) -> List[float]:
    """ARP-2600 style resonant oscillator chirp with exponential curve, FM vibrato, and optional ring-mod."""
    n = max(1, int(sr * duration))
    out: List[float] = []
    phase = 0.0
    ring_phase = 0.0
    fade_in = min(0.010, duration * 0.18)
    fade_out = min(0.016, duration * 0.22)

    for i in range(n):
        t = i / sr
        u = (i / n) ** curve
        if t < fade_in:
            env = t / max(1e-6, fade_in)
        elif t > duration - fade_out:
            env = max(0.0, (duration - t) / max(1e-6, fade_out))
        else:
            env = 1.0

        freq = f_start * ((f_end / max(20.0, f_start)) ** u)
        if fm_rate > 0.0 and fm_depth > 0.0:
            freq += math.sin(2.0 * math.pi * fm_rate * t) * fm_depth

        phase += 2.0 * math.pi * max(40.0, freq) / sr
        # Metallic resonant self-oscillation + subtle 2nd/3rd harmonics
        base = (
            0.70 * math.sin(phase)
            + 0.21 * math.sin(2.0 * phase)
            + 0.09 * math.sin(3.0 * phase)
        )
        if ring_hz > 0.0 and ring_mix > 0.0:
            ring_phase += 2.0 * math.pi * ring_hz / sr
            ring_sig = base * math.sin(ring_phase)
            base = (1.0 - ring_mix) * base + ring_mix * ring_sig * 1.45

        # Gentle analog soft-clipping (warm ARP ladder character)
        val = math.tanh(base * 1.25) * env * amp
        out.append(val)
    return out


def _vocal_contour(
    points_hz: List[float],
    duration: float,
    amp: float = 0.78,
    fm_rate: float = 34.0,
    fm_depth: float = 110.0,
    ring_hz: float = 0.0,
    ring_mix: float = 0.0,
    breath_noise: float = 0.0,
    sr: int = SAMPLE_RATE,
) -> List[float]:
    """Multi-breakpoint pitch contour mimicking Ben Burtt's vocal CV tracking on ARP 2600."""
    n = max(1, int(sr * duration))
    out: List[float] = []
    phase = 0.0
    ring_phase = 0.0
    rng = random.Random(1977)
    segs = max(1, len(points_hz) - 1)
    fade_in = min(0.014, duration * 0.12)
    fade_out = min(0.035, duration * 0.20)

    for i in range(n):
        t = i / sr
        pos = (i / n) * segs
        idx = min(segs - 1, int(pos))
        frac = pos - idx
        # Smoothstep interpolation for natural human-like inflection
        smooth = frac * frac * (3.0 - 2.0 * frac)
        f0 = points_hz[idx]
        f1 = points_hz[idx + 1]
        freq = f0 * ((f1 / max(20.0, f0)) ** smooth)

        if fm_rate > 0.0 and fm_depth > 0.0:
            freq += math.sin(2.0 * math.pi * fm_rate * t) * fm_depth

        phase += 2.0 * math.pi * max(40.0, freq) / sr
        # Formant-like overtone blend
        sig = (
            0.62 * math.sin(phase)
            + 0.25 * math.sin(2.0 * phase + 0.3)
            + 0.13 * math.sin(3.0 * phase)
        )
        if ring_hz > 0.0 and ring_mix > 0.0:
            ring_phase += 2.0 * math.pi * ring_hz / sr
            sig = (1.0 - ring_mix) * sig + ring_mix * (sig * math.sin(ring_phase) * 1.4)
        if breath_noise > 0.0:
            sig += (rng.random() * 2.0 - 1.0) * breath_noise

        if t < fade_in:
            env = t / max(1e-6, fade_in)
        elif t > duration - fade_out:
            env = max(0.0, (duration - t) / max(1e-6, fade_out))
        else:
            env = 1.0

        out.append(math.tanh(sig * 1.35) * env * amp)
    return out


def _chatter_burst(
    notes: List[tuple],
    gap: float = 0.018,
    amp: float = 0.72,
    sr: int = SAMPLE_RATE,
) -> List[float]:
    """ARP-2600 Sample & Hold style rapid R2-D2 chatter sequence."""
    out: List[float] = []
    for f1, f2, dur in notes:
        out += _arp_chirp(f1, f2, dur, amp=amp, fm_rate=28.0, fm_depth=60.0, sr=sr)
        if gap > 0:
            out += _silence(gap, sr=sr)
    return out


# ---------- 10 Authentic Situational R2-D2 Voices ----------


def synth_r2d2_emotion(kind: str, sr: int = SAMPLE_RATE) -> List[float]:
    """Synthesize a distinct Ben Burtt-style R2-D2 vocalization for the given robot situation."""
    k = kind.lower().strip()

    if k == "start":
        # Excited / Ready! Upbeat rising chatter + triumphant launch whistle
        s: List[float] = []
        s += _chatter_burst(
            [(1250, 2350, 0.065), (2700, 1850, 0.055), (1500, 2950, 0.085), (2200, 1650, 0.05)],
            gap=0.018,
            amp=0.76,
            sr=sr,
        )
        s += _vocal_contour([1750, 2600, 2250, 3550], 0.24, amp=0.82, fm_rate=34, fm_depth=115, sr=sr)
        return s

    if k == "finish":
        # Happy / Triumphant! Sparkling celebratory ascending cascade
        s = []
        s += _arp_chirp(1500, 2400, 0.075, 0.74, sr=sr)
        s += _silence(0.02, sr=sr)
        s += _arp_chirp(2100, 3150, 0.085, 0.76, fm_rate=30, fm_depth=70, sr=sr)
        s += _silence(0.02, sr=sr)
        s += _arp_chirp(2900, 2100, 0.065, 0.70, sr=sr)
        s += _silence(0.018, sr=sr)
        s += _vocal_contour([2200, 3400, 2850, 3700, 3200], 0.30, amp=0.82, fm_rate=26, fm_depth=95, sr=sr)
        s += _silence(0.025, sr=sr)
        s += _arp_chirp(1900, 2750, 0.11, 0.72, sr=sr)
        return s

    if k == "dock":
        # Dutiful / "Roger that, heading home!" crisp 2-tone confirmation + steady hum
        s = []
        s += _arp_chirp(2450, 1950, 0.08, 0.74, sr=sr)
        s += _silence(0.025, sr=sr)
        s += _arp_chirp(1950, 2600, 0.09, 0.74, sr=sr)
        s += _silence(0.04, sr=sr)
        s += _vocal_contour([2300, 1750, 1550, 1900], 0.28, amp=0.72, fm_rate=18, fm_depth=45, sr=sr)
        return s

    if k == "charging":
        # Relieved / Cozy purr-sigh ("ahhh, back on power")
        s = []
        s += _arp_chirp(1750, 1350, 0.11, 0.68, fm_rate=22, fm_depth=40, sr=sr)
        s += _silence(0.03, sr=sr)
        s += _vocal_contour([1450, 1180, 960, 1280, 1150], 0.42, amp=0.72, fm_rate=16, fm_depth=35, sr=sr)
        return s

    if k == "pause":
        # Curious / Inquisitive ("Beep-boop... whirrr?") rising question inflection!
        s = []
        s += _arp_chirp(1650, 1300, 0.075, 0.72, sr=sr)
        s += _silence(0.028, sr=sr)
        s += _arp_chirp(1200, 1550, 0.075, 0.72, sr=sr)
        s += _silence(0.05, sr=sr)
        s += _vocal_contour([1450, 1350, 1750, 2850], 0.26, amp=0.78, fm_rate=22, fm_depth=60, sr=sr)
        return s

    if k == "seek":
        # Playful "Hey! I'm over here!" bouncy double whistle + happy chatter
        s = []
        s += _arp_chirp(1700, 3100, 0.10, 0.80, fm_rate=28, fm_depth=75, sr=sr)
        s += _silence(0.035, sr=sr)
        s += _arp_chirp(1850, 3350, 0.12, 0.82, fm_rate=32, fm_depth=90, sr=sr)
        s += _silence(0.04, sr=sr)
        s += _chatter_burst(
            [(2600, 1900, 0.055), (1650, 2750, 0.065), (2950, 2150, 0.055), (2100, 3250, 0.09)],
            gap=0.016,
            amp=0.76,
            sr=sr,
        )
        return s

    if k == "volume":
        # Short crisp 2-blip acknowledgment (0.21s — snappy & unobtrusive)
        s = []
        s += _arp_chirp(1950, 2550, 0.065, 0.72, sr=sr)
        s += _silence(0.025, sr=sr)
        s += _arp_chirp(2450, 2950, 0.085, 0.74, sr=sr)
        return s

    if k in ("scream", "error"):
        # THE ICONIC R2-D2 PANIC SCREAM ("WAAAAOOOOOW!!") + frantic alarm trill!
        s = []
        # Sharp startled intake chirp
        s += _arp_chirp(1300, 2900, 0.055, 0.82, sr=sr)
        s += _silence(0.018, sr=sr)
        # Signature high-pitched shriek swooping up to ~3.9 kHz, quivering, then plunging down
        s += _vocal_contour(
            [1800, 3850, 3600, 3950, 2700, 1750, 1150, 720],
            0.78,
            amp=0.88,
            fm_rate=44.0,
            fm_depth=175.0,
            ring_hz=420.0,
            ring_mix=0.22,
            breath_noise=0.04,
            sr=sr,
        )
        s += _silence(0.035, sr=sr)
        # Angry panicked sputter at end
        s += _arp_chirp(1450, 780, 0.14, 0.80, fm_rate=55, fm_depth=160, ring_hz=260, ring_mix=0.45, sr=sr)
        return s

    if k == "sad":
        # Classic R2-D2 sad/dejected descending groan ("Bweee-ooooh... womp") for low battery
        s = []
        s += _vocal_contour([2250, 1800, 1250, 820], 0.36, amp=0.76, fm_rate=14, fm_depth=35, sr=sr)
        s += _silence(0.04, sr=sr)
        s += _vocal_contour([1350, 980, 660, 520], 0.42, amp=0.72, fm_rate=11, fm_depth=25, sr=sr)
        return s

    if k == "grumpy":
        # Annoyed / Sassy R2-D2 back-talk grumble (ring-mod low rasp + downward raspberry!)
        s = []
        s += _arp_chirp(920, 640, 0.11, 0.78, fm_rate=48, fm_depth=120, ring_hz=185, ring_mix=0.58, sr=sr)
        s += _silence(0.025, sr=sr)
        s += _arp_chirp(1350, 980, 0.08, 0.75, ring_hz=240, ring_mix=0.45, sr=sr)
        s += _silence(0.025, sr=sr)
        s += _vocal_contour(
            [1150, 760, 490, 390],
            0.26,
            amp=0.80,
            fm_rate=62,
            fm_depth=140,
            ring_hz=155,
            ring_mix=0.62,
            sr=sr,
        )
        return s

    if k == "boot":
        # Wake-up S&H computer chatter + friendly rising greeting
        s = []
        s += _chatter_burst(
            [(950, 1450, 0.045), (1950, 1200, 0.04), (1350, 2150, 0.05), (2450, 1750, 0.045)],
            gap=0.015,
            amp=0.72,
            sr=sr,
        )
        s += _arp_chirp(1400, 2650, 0.16, 0.76, fm_rate=24, fm_depth=65, sr=sr)
        return s

    raise ValueError(f"Unknown R2-D2 emotion kind: {kind}")


R2D2_EMOTION_CATALOG: Dict[str, str] = {
    "start": "Старт уборки — бодрое предвкушение + свист",
    "finish": "Уборка завершена — радостный победный каскад",
    "dock": "Возврат на базу — деловое «Понял, иду домой»",
    "charging": "Зарядка пошла — уютный довольный вздох",
    "pause": "Пауза / стоп — вопросительное «Бип-буп… а?»",
    "seek": "Поиск («Найти») — игривое «Эй, я здесь!»",
    "volume": "Громкость — короткий чёткий двойной блип",
    "scream": "Зажевал / застрял — легендарный панический визг R2-D2!",
    "sad": "Села батарея — грустное жалобное «уиии-ооо…»",
    "grumpy": "Удар / бампер / полный бак — ворчливое недовольство",
    "boot": "Пробуждение / продолжение — бодрое компьютерное чириканье",
}


def _write_wav(path: Path, samples: List[float], sr: int = SAMPLE_RATE) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = struct.pack(
        f"<{len(samples)}h",
        *[max(-32767, min(32767, int(max(-0.96, min(0.96, s)) * 32767))) for s in samples],
    )
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(frames)
    return path


def generate_r2d2_pack(out_dir: Path, force: bool = False) -> Dict[str, Path]:
    """Generate start, finish, and error (scream) R2-D2 WAV effects."""
    out_dir.mkdir(parents=True, exist_ok=True)
    files: Dict[str, Path] = {}
    for kind in ("start", "finish", "error"):
        p = out_dir / f"r2d2_{kind}.wav"
        if force or not p.exists():
            _write_wav(p, synth_r2d2_emotion(kind, sr=SAMPLE_RATE), sr=SAMPLE_RATE)
        files[kind] = p
    return files

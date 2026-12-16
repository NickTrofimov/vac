"""Tests for procedural R2-D2 WAV synthesizer."""
from __future__ import annotations

import struct
import wave
from pathlib import Path

from src.media.r2d2 import SAMPLE_RATE, generate_r2d2_pack


def test_generate_r2d2_pack_produces_valid_wavs(tmp_path: Path):
    files = generate_r2d2_pack(tmp_path / "r2d2")
    assert set(files.keys()) == {"start", "finish", "error"}

    for kind, path in files.items():
        assert path.exists(), f"{kind} wav missing"
        with wave.open(str(path), "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getsampwidth() == 2
            assert wf.getframerate() == SAMPLE_RATE
            n_frames = wf.getnframes()
            duration = n_frames / SAMPLE_RATE
            assert 0.35 <= duration <= 2.0, f"unexpected duration {duration} for {kind}"
            raw = wf.readframes(n_frames)
            samples = struct.unpack(f"<{n_frames}h", raw)
            peak = max(abs(x) for x in samples)
            assert peak > 5000, f"{kind} wav appears silent (peak={peak})"

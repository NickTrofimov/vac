"""Unit & API tests for D60S MAX DP 35 voicepack codec, tarball builder, rotation, and flashing."""
from __future__ import annotations

import json
import tarfile
import wave
from pathlib import Path
from typing import Any, List, Optional, Tuple

from fastapi.testclient import TestClient

from src.api import create_app
from src.config import ConfigStore, Settings
from src.controller import VacuumController
from src.media.player import MediaOrchestrator
from src.media.spotify import SpotifyClient
from src.voicepack import (
    START_CLEAN_NAMES,
    VOICE_SAMPLE_RATE,
    VoicePackManager,
    build_voice_pack_tarball,
    decode_voice_0x35,
    encode_voice_0x34,
    floats_to_wav_bytes,
    r2d2_start_samples,
)
from tests.conftest import FakeTransport


def test_voice_0x34_and_0x35_codec_roundtrip():
    md5 = "bbc893506ac88e2741fc8c8de7e160d1"
    url = "https://cdn.jsdelivr.net/gh/NickTrofimov/vac@abc123/voice_packs/01_bodies.tar.gz"
    b64 = encode_voice_0x34(4, md5, url)
    assert isinstance(b64, str) and len(b64) > 40

    # Valid 0x35 push packet captured from D60S MAX: (voice_id=4, status=3, progress=100)
    # Build expected 0x35 frame directly and verify checksum decoding
    import base64
    import struct

    body = b"\x35" + struct.pack(">I", 4) + bytes([3, 100])
    frame = b"\xab\x00" + struct.pack(">I", len(body)) + body + bytes([sum(body) & 0xFF])
    assert decode_voice_0x35(base64.b64encode(frame).decode("ascii")) == (4, 3, 100)

    # Corrupted checksum must return None
    bad = frame[:-1] + bytes([(frame[-1] + 1) & 0xFF])
    assert decode_voice_0x35(base64.b64encode(bad).decode("ascii")) is None


def test_build_voice_pack_tarball_wav_format_and_hardlinks(tmp_path: Path):
    # Create a tiny valid 16kHz mono WAV source track
    src_wav = tmp_path / "sample_rock.wav"
    src_wav.write_bytes(floats_to_wav_bytes(r2d2_start_samples() * 2, sr=VOICE_SAMPLE_RATE))

    out_tar = tmp_path / "test_pack.tar.gz"
    meta = build_voice_pack_tarball(out_tar, music_path=src_wav, duration_sec=5.0)
    assert out_tar.exists()
    assert len(meta["md5"]) == 32
    assert meta["size_bytes"] > 1000

    with tarfile.open(out_tar, "r:gz") as tar:
        members = {m.name: m for m in tar.getmembers()}
        assert "start_clean.wav" in members
        assert members["start_clean.wav"].isreg()
        # Aliases must be POSIX hardlinks to save robot flash space
        for alias in START_CLEAN_NAMES[1:]:
            assert alias in members
            assert members[alias].islnk()
            assert members[alias].linkname == "start_clean.wav"

        # Verify WAV audio format inside archive (8kHz/16kHz, 16-bit, mono PCM)
        fh = tar.extractfile(members["start_clean.wav"])
        assert fh is not None
        with wave.open(fh, "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getsampwidth() == 2
            assert wf.getframerate() == VOICE_SAMPLE_RATE
        # Volume trigger is hardlinked to start_clean.wav for Continuous DJ mode!
        assert members["volume.wav"].islnk()
        assert members["volume.wav"].linkname == "start_clean.wav"


class VoiceFakeTransport(FakeTransport):
    def __init__(self):
        super().__init__()
        self.flashed: List[Tuple[str, int, str]] = []

    def flash_voice_pack(
        self, device: Any, voice_id: int, payload_b64: str, timeout_sec: float = 45.0
    ) -> Tuple[bool, Optional[str]]:
        self.flashed.append((device.id, voice_id, payload_b64))
        return True, None


def _seed_manifest(vp_dir: Path) -> None:
    vp_dir.mkdir(parents=True, exist_ok=True)
    packs = [
        {
            "id": "01_bodies",
            "name": "R2-D2 + Bodies",
            "filename": "01_bodies.tar.gz",
            "md5": "1" * 32,
            "size_bytes": 2100000,
            "duration_sec": 82.0,
            "has_music": True,
            "cdn_url": "https://cdn.jsdelivr.net/gh/NickTrofimov/vac@sha/voice_packs/01_bodies.tar.gz",
        },
        {
            "id": "02_firestarter",
            "name": "R2-D2 + Firestarter",
            "filename": "02_firestarter.tar.gz",
            "md5": "2" * 32,
            "size_bytes": 2200000,
            "duration_sec": 82.0,
            "has_music": True,
            "cdn_url": "https://cdn.jsdelivr.net/gh/NickTrofimov/vac@sha/voice_packs/02_firestarter.tar.gz",
        },
        {
            "id": "00_r2d2_only",
            "name": "Только R2-D2",
            "filename": "00_r2d2_only.tar.gz",
            "md5": "0" * 32,
            "size_bytes": 30000,
            "duration_sec": 1.0,
            "has_music": False,
            "cdn_url": "https://cdn.jsdelivr.net/gh/NickTrofimov/vac@sha/voice_packs/00_r2d2_only.tar.gz",
        },
    ]
    (vp_dir / "manifest.json").write_text(json.dumps({"packs": packs}), encoding="utf-8")
    (vp_dir / "01_bodies.tar.gz").write_bytes(b"fake-gz-data")


def test_voicepack_rotation_and_controller_integration(tmp_settings: Settings, config_store: ConfigStore):
    # Give tmp_settings its own isolated voice_packs_dir
    tmp_settings.voice_packs_dir = tmp_settings.data_dir / "voice_packs"
    _seed_manifest(tmp_settings.voice_packs_dir)

    tr = VoiceFakeTransport()
    vp = VoicePackManager(tmp_settings, config_store)
    sp = SpotifyClient("", "", "", tmp_settings.spotify_tokens_file)
    media = MediaOrchestrator(tmp_settings, config_store, sp)
    ctrl = VacuumController(tmp_settings, config_store, tr, media, voicepack=vp)
    ctrl.discover()

    # Add DP 35 & DP 26 capabilities onto sample D60S MAX device
    d60 = ctrl.devices["dev_d60s"]
    d60.code_to_dp["voice_data"] = "35"
    d60.dp_to_code["35"] = "voice_data"
    d60.code_to_dp["volume_set"] = "26"
    d60.dp_to_code["26"] = "volume_set"

    # Explicit round-robin rotation mode
    vp.update_config({"selected_pack_id": "__rotate__", "dj_continuous": False})

    # First clean should auto-flash 01_bodies (rotating music packs only, skipping 00_r2d2_only)
    r1 = ctrl.perform_action("dev_d60s", "start", verify_delay_sec=0)
    assert r1["ok"] is True
    assert vp.get_config()["last_pack_id"] == "01_bodies"
    assert len(tr.flashed) == 1

    # Second clean should rotate to 02_firestarter with a fresh voice_id
    r2 = ctrl.perform_action("dev_d60s", "start", verify_delay_sec=0)
    assert r2["ok"] is True
    assert vp.get_config()["last_pack_id"] == "02_firestarter"
    assert len(tr.flashed) == 2
    assert tr.flashed[1][1] != tr.flashed[0][1]

    # Third clean wraps back to 01_bodies
    r3 = ctrl.perform_action("dev_d60s", "start", verify_delay_sec=0)
    assert r3["ok"] is True
    assert vp.get_config()["last_pack_id"] == "01_bodies"

    # Pinning 01_bodies skips redundant re-flash since it's already on the robot
    vp.update_config({"selected_pack_id": "01_bodies"})
    r4 = ctrl.perform_action("dev_d60s", "start", verify_delay_sec=0)
    assert r4["ok"] is True
    assert len(tr.flashed) == 3  # no extra flash!

    # Transitioning from cleaning -> charging must interrupt residual music via short R2-D2 seek chirp (NOT volume_set!)
    tmp_settings.poll_interval_active_sec = 0
    tr.dps_state["dev_d60s"]["5"] = "charging"
    ctrl.step_watchdog_once()
    assert ("dev_d60s", {"seek": True}) in tr.sent_commands

    # Manual silence button interrupts playing music immediately
    tr.sent_commands.clear()
    s_res = ctrl.perform_action("dev_d60s", "silence")
    assert s_res["ok"] is True
    assert ("dev_d60s", {"seek": True}) in tr.sent_commands


def test_voicepack_api_endpoints_and_public_base_url(tmp_settings: Settings):
    tmp_settings.voice_packs_dir = tmp_settings.data_dir / "voice_packs"
    tmp_settings.public_base_url = "https://vac.example.com"
    _seed_manifest(tmp_settings.voice_packs_dir)

    tr = VoiceFakeTransport()
    app = create_app(settings=tmp_settings, transport=tr, start_background=False)
    d60 = app.state.controller.devices["dev_d60s"]
    d60.code_to_dp["voice_data"] = "35"
    d60.dp_to_code["35"] = "voice_data"
    d60.code_to_dp["volume_set"] = "26"
    d60.dp_to_code["26"] = "volume_set"

    with TestClient(app) as client:
        vp_resp = client.get("/api/voicepacks").json()
        assert vp_resp["ok"] is True
        # Self-hosted VPS URL overrides CDN URL when PUBLIC_BASE_URL is set
        p0 = vp_resp["voicepack"]["packs"][0]
        assert p0["download_url"] == "https://vac.example.com/api/voicepacks/files/01_bodies.tar.gz"

        # File serving works
        f_resp = client.get("/api/voicepacks/files/01_bodies.tar.gz")
        assert f_resp.status_code == 200
        assert f_resp.content == b"fake-gz-data"

        # Update settings + manual flash
        s_resp = client.post(
            "/api/voicepacks/settings",
            json={"enabled": True, "selected_pack_id": "02_firestarter", "robot_volume": 85},
        )
        assert s_resp.status_code == 200
        assert s_resp.json()["voicepack"]["robot_volume"] == 85

        fl = client.post(
            "/api/voicepacks/flash",
            json={"device_id": "dev_d60s", "pack_id": "02_firestarter", "start_after": False},
        )
        assert fl.status_code == 200
        assert fl.json()["ok"] is True
        assert fl.json()["pack_id"] == "02_firestarter"

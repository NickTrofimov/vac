"""Tests for Auto-Unjam rescue maneuvers, safety locks, and 11-emotion R2-D2 repertoire."""
from __future__ import annotations

import hashlib
import tarfile
from pathlib import Path

from fastapi.testclient import TestClient

from src.api import create_app
from src.config import ConfigStore, Settings
from src.controller import VacuumController
from src.media.player import MediaOrchestrator
from src.media.r2d2 import R2D2_EMOTION_CATALOG, synth_r2d2_emotion
from src.media.spotify import SpotifyClient
from src.voicepack import VOICE_SAMPLE_RATE, build_voice_pack_tarball, floats_to_wav_bytes
from tests.conftest import FakeTransport


def _enable_direction_dp(ctrl: VacuumController) -> None:
    d60 = ctrl.devices["dev_d60s"]
    d60.code_to_dp["direction_control"] = "12"
    d60.dp_to_code["12"] = "direction_control"
    d60.direction_options = ["backward", "turn_left", "turn_right", "stop"]


def test_all_11_r2d2_emotions_are_distinct_and_packed(tmp_path: Path):
    hashes = {}
    for kind in R2D2_EMOTION_CATALOG:
        samples = synth_r2d2_emotion(kind, sr=VOICE_SAMPLE_RATE)
        assert len(samples) >= int(VOICE_SAMPLE_RATE * 0.15)
        peak = max(abs(x) for x in samples)
        assert peak > 0.35, f"{kind} too quiet: {peak}"
        h = hashlib.md5(floats_to_wav_bytes(samples, sr=VOICE_SAMPLE_RATE)).hexdigest()
        hashes[kind] = h

    # Every single emotion must produce a genuinely distinct audio waveform
    assert len(set(hashes.values())) == len(R2D2_EMOTION_CATALOG)

    # Verify voicepack embeds distinct files for scream, sad, grumpy, pause, seek, volume, charging, dock, finish
    out_tar = tmp_path / "r2_emotions.tar.gz"
    build_voice_pack_tarball(out_tar, music_path=None)
    with tarfile.open(out_tar, "r:gz") as tar:
        names = set(tar.getnames())
        for expected in (
            "start_clean.wav",
            "clean_finish.wav",
            "back_dock.wav",
            "charging.wav",
            "pause.wav",
            "find_me.wav",
            "volume.wav",
            "roll_brush.wav",
            "low_power.wav",
            "collision.wav",
            "power_on.wav",
        ):
            assert expected in names, f"Missing {expected} in voicepack"


def test_unjam_reverses_alternates_turns_and_resumes(
    tmp_settings: Settings, config_store: ConfigStore, fake_transport: FakeTransport
):
    sp = SpotifyClient("", "", "", tmp_settings.spotify_tokens_file)
    media = MediaOrchestrator(tmp_settings, config_store, sp)
    ctrl = VacuumController(tmp_settings, config_store, fake_transport, media)
    ctrl.discover()
    _enable_direction_dp(ctrl)

    # Simulate roll_brush tangle fault (bit 10 = 1024) that clears after reverse
    d60 = ctrl.devices["dev_d60s"]
    d60.state["fault"] = 1024
    fake_transport.dps_state["dev_d60s"]["28"] = 0  # cleared upon poll after reverse

    res1 = ctrl.unjam_robot(d60, source="test", resume_after=True, pulse_sec=0.0)
    assert res1["ok"] is True
    assert res1["turn"] == "turn_left"
    assert res1["resumed"] is True

    cmds = [c for dev_id, c in fake_transport.sent_commands if dev_id == "dev_d60s"]
    assert {"pause": True} in cmds
    assert {"direction_control": "backward"} in cmds
    assert {"direction_control": "turn_left"} in cmds
    assert {"direction_control": "stop"} in cmds
    assert any(c.get("power_go") is True for c in cmds)

    # Second attempt alternates to turn_right
    res2 = ctrl.unjam_robot(d60, source="test", resume_after=False, pulse_sec=0.0)
    assert res2["ok"] is True
    assert res2["turn"] == "turn_right"


def test_unjam_safety_lock_blocks_cliff_anti_falling(
    tmp_settings: Settings, config_store: ConfigStore, fake_transport: FakeTransport
):
    sp = SpotifyClient("", "", "", tmp_settings.spotify_tokens_file)
    media = MediaOrchestrator(tmp_settings, config_store, sp)
    ctrl = VacuumController(tmp_settings, config_store, fake_transport, media)
    ctrl.discover()
    _enable_direction_dp(ctrl)

    # Bit 12 = 4096 (anti_falling cliff sensor) MUST NEVER auto-reverse!
    d60 = ctrl.devices["dev_d60s"]
    d60.state["fault"] = 4096
    fake_transport.sent_commands.clear()

    res = ctrl.unjam_robot(d60, source="auto_watchdog", resume_after=True, pulse_sec=0.0)
    assert res["ok"] is False
    assert "anti_falling" in res["error"]
    assert fake_transport.sent_commands == []


def test_watchdog_auto_unjams_on_tangle_and_respects_max_attempts(
    tmp_settings: Settings, config_store: ConfigStore, fake_transport: FakeTransport
):
    tmp_settings.poll_interval_active_sec = 0  # zero sleep in unit test
    cfg = config_store.load()
    cfg["unjam"] = {"enabled": True, "max_attempts": 1, "cooldown_sec": 0, "reverse_pulses": 2, "resume_after": True}
    config_store.save(cfg)

    sp = SpotifyClient("", "", "", tmp_settings.spotify_tokens_file)
    media = MediaOrchestrator(tmp_settings, config_store, sp)
    ctrl = VacuumController(tmp_settings, config_store, fake_transport, media)
    ctrl.discover()
    _enable_direction_dp(ctrl)

    # Trigger wheel_wind fault (bit 3 = 8) while cleaning
    fake_transport.dps_state["dev_d60s"]["5"] = "paused"
    fake_transport.dps_state["dev_d60s"]["28"] = 8

    ctrl.step_watchdog_once()
    assert ctrl._unjam_attempts["dev_d60s"] == 1
    assert any(c == {"direction_control": "backward"} for _, c in fake_transport.sent_commands)

    # Second tick must NOT exceed max_attempts=1
    count_before = len(fake_transport.sent_commands)
    ctrl.step_watchdog_once()
    assert ctrl._unjam_attempts["dev_d60s"] == 1
    assert len(fake_transport.sent_commands) == count_before


def test_unjam_and_r2d2_emotion_api_endpoints(tmp_settings: Settings, fake_transport: FakeTransport):
    app = create_app(settings=tmp_settings, transport=fake_transport, start_background=False)
    with TestClient(app) as client:
        r = client.post(
            "/api/unjam/settings",
            json={"enabled": True, "max_attempts": 4, "cooldown_sec": 10, "reverse_pulses": 3, "resume_after": True},
        )
        assert r.status_code == 200
        assert r.json()["unjam"]["max_attempts"] == 4

        wav = client.get("/api/media/r2d2/emotion/scream.wav")
        assert wav.status_code == 200
        assert wav.content[:4] == b"RIFF"

        bad = client.get("/api/media/r2d2/emotion/nonexistent.wav")
        assert bad.status_code == 404

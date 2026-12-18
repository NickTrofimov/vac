"""QA Regression Suite: security, concurrency, coordinate math, voicepack DJ, and API edge cases."""
from __future__ import annotations

import base64
import json
import struct
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.api import create_app
from src.config import ConfigStore, Settings
from src.controller import VacuumController
from src.map_engine import (
    MapManager,
    _decode_coord_16,
    _encode_coord_16,
    decode_tuya_map,
    encode_spot_clean_0x16,
    encode_virtual_area_0x1a,
    encode_virtual_wall_0x12,
    encode_zone_clean_0x28,
)
from src.media.player import MediaOrchestrator
from src.media.spotify import SpotifyClient
from src.voicepack import VoicePackManager


def _make_full_d60s_settings(tmp_path: Path, sample_devices: list) -> Settings:
    devs = json.loads(json.dumps(sample_devices))
    d0 = devs[0]
    d0["local_strategy"].update(
        {
            "12": {"status_code": "direction_control"},
            "15": {"status_code": "command_trans"},
            "26": {"status_code": "volume_set"},
            "35": {"status_code": "voice_data"},
        }
    )
    d0["status"].update({"volume_set": 100})
    vp_dir = tmp_path / "voice_packs"
    vp_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "packs": [
            {
                "id": "01_rock",
                "name": "R2-D2 + Rock 1",
                "filename": "01_rock.tar.gz",
                "md5": "0" * 32,
                "size_bytes": 1024,
                "duration_sec": 200.0,
                "has_music": True,
                "cdn_url": "https://cdn.example.com/01_rock.tar.gz",
            },
            {
                "id": "02_rock",
                "name": "R2-D2 + Rock 2",
                "filename": "02_rock.tar.gz",
                "md5": "1" * 32,
                "size_bytes": 1024,
                "duration_sec": 210.0,
                "has_music": True,
                "cdn_url": "https://cdn.example.com/02_rock.tar.gz",
            },
        ]
    }
    (vp_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (vp_dir / "01_rock.tar.gz").write_bytes(b"fake-gz")
    s = Settings.from_env(data_dir=tmp_path / "data", media_dir=tmp_path / "media", voice_packs_dir=vp_dir)
    s.app_pin = ""
    s.devices_file.write_text(json.dumps(devs), encoding="utf-8")
    return s


def test_coord_16_roundtrip_and_precision():
    """Verify _encode_coord_16 matches @ray-js/robot-protocol getHexXYFromXY without float truncation."""
    test_points = [
        (0.0, 0.0),
        (10.3, 20.7),
        (78.0, 98.0),
        (198.9, 193.4),
        (5.1, 15.9),
        (120.5, 42.2),
    ]
    for origin_x, origin_y in [(0.0, 0.0), (50.0, 60.0), (99.5, 100.3)]:
        for x, y in test_points:
            bx = _encode_coord_16(x, origin_x, invert=False, map_scale=1)
            by = _encode_coord_16(y, origin_y, invert=True, map_scale=1)
            ux = struct.unpack(">H", bx)[0]
            uy = struct.unpack(">H", by)[0]
            rx = _decode_coord_16(ux, origin_x, invert=False, map_scale=1)
            ry = _decode_coord_16(uy, origin_y, invert=True, map_scale=1)
            assert rx == pytest.approx(x, abs=0.11)
            assert ry == pytest.approx(y, abs=0.11)

    # Verify exact float precision case where int(round(10.3, 1)*10) could truncate
    bx_103 = struct.unpack(">H", _encode_coord_16(10.3, 0.0, invert=False))[0]
    assert bx_103 == 103
    # Verify spot frame decodes back cleanly
    b64 = encode_spot_clean_0x16((78.0, 98.0), origin=(0.0, 0.0))
    frame = base64.b64decode(b64)
    assert frame[:2] == b"\xaa\x00"
    assert frame[3] == 0x16
    ux, uy = struct.unpack(">HH", frame[4:8])
    assert _decode_coord_16(ux, 0.0, invert=False) == 78.0
    assert _decode_coord_16(uy, 0.0, invert=True) == 98.0


def test_map_encoders_reject_malformed_shapes():
    with pytest.raises(ValueError):
        encode_zone_clean_0x28([])
    with pytest.raises(ValueError):
        encode_zone_clean_0x28([[(1.0, 2.0), (3.0, 4.0)]])  # < 3 vertices
    with pytest.raises(ValueError):
        encode_virtual_wall_0x12([[(1.0, 2.0)]])  # < 2 endpoints
    with pytest.raises(ValueError):
        encode_virtual_area_0x1a([{"mode": 0, "points": [[1.0, 2.0]]}])  # < 3 vertices


def test_voicepack_flash_supports_random_dj_mode(tmp_path: Path, fake_transport):
    """Regression: POST /api/voicepacks/flash with pack_id='__random_dj__' must pick a pack instead of 404/error."""
    from tests.conftest import SAMPLE_DEVICES

    settings = _make_full_d60s_settings(tmp_path, SAMPLE_DEVICES)
    app = create_app(settings=settings, transport=fake_transport, start_background=False)
    client = TestClient(app)
    app.state.controller.discover()

    res = client.post(
        "/api/voicepacks/flash",
        json={"device_id": "dev_d60s", "pack_id": "__random_dj__", "start_after": False},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["pack_id"] in ("01_rock", "02_rock")


def test_prepare_for_cleaning_ignores_dj_volume_drift_of_one(tmp_path: Path, fake_transport):
    """Regression: volume 99 vs target 100 (from DJ flip) must NOT fire redundant DP 26 before start_clean."""
    from tests.conftest import SAMPLE_DEVICES

    settings = _make_full_d60s_settings(tmp_path, SAMPLE_DEVICES)
    store = ConfigStore(settings.state_file)
    vp = VoicePackManager(settings, store)
    ctrl = VacuumController(
        settings=settings,
        config_store=store,
        transport=fake_transport,
        media=MediaOrchestrator(settings, store, SpotifyClient("", "", "", settings.spotify_tokens_file)),
        voicepack=vp,
    )
    ctrl.discover()
    dev = ctrl.devices["dev_d60s"]
    dev.state["volume_set"] = 99  # drifted by 1 from previous DJ toggle
    fake_transport.sent_commands.clear()

    vp.prepare_for_cleaning(dev, fake_transport)
    vol_cmds = [c for _, c in fake_transport.sent_commands if "volume_set" in c]
    assert vol_cmds == []

    # Real drop (e.g. 20 -> 100) MUST still restore volume!
    dev.state["volume_set"] = 20
    vp.prepare_for_cleaning(dev, fake_transport)
    vol_cmds = [c for _, c in fake_transport.sent_commands if "volume_set" in c]
    assert vol_cmds == [{"volume_set": 100}]


def test_clean_zones_and_rooms_start_dj_and_handle_bad_inputs(tmp_path: Path, fake_transport):
    """Regression: clean_zones and clean_rooms start continuous DJ loop and gracefully reject invalid polygons."""
    from tests.conftest import SAMPLE_DEVICES

    settings = _make_full_d60s_settings(tmp_path, SAMPLE_DEVICES)
    store = ConfigStore(settings.state_file)
    vp = VoicePackManager(settings, store)
    ctrl = VacuumController(
        settings=settings,
        config_store=store,
        transport=fake_transport,
        media=MediaOrchestrator(settings, store, SpotifyClient("", "", "", settings.spotify_tokens_file)),
        voicepack=vp,
    )
    ctrl.discover()

    # Invalid polygon (only 2 points) -> ok=False instead of uncaught exception
    bad = ctrl.clean_zones("dev_d60s", [[[10, 10], [20, 20]]])
    assert bad["ok"] is False

    # Valid zone -> starts DJ loop
    good = ctrl.clean_zones("dev_d60s", [[[10, 10], [30, 10], [30, 30], [10, 30]]])
    assert good["ok"] is True
    assert "dev_d60s" in ctrl._dj_stops
    ctrl.stop_watchdog()

    # Valid room -> starts DJ loop
    good_r = ctrl.clean_rooms("dev_d60s", [1, 2])
    assert good_r["ok"] is True
    assert "dev_d60s" in ctrl._dj_stops
    ctrl.stop_watchdog()

    # Model without command_trans (dev_s1) -> clean error on virtual_areas / virtual_walls
    assert ctrl.set_virtual_areas("dev_s1", [])["ok"] is False
    assert ctrl.set_virtual_walls("dev_s1", [])["ok"] is False


def test_unjam_concurrent_lock_prevents_overlapping_rescue(tmp_path: Path, fake_transport):
    """Regression: concurrent manual + watchdog unjam must not interleave direction commands."""
    from tests.conftest import SAMPLE_DEVICES

    settings = _make_full_d60s_settings(tmp_path, SAMPLE_DEVICES)
    store = ConfigStore(settings.state_file)
    ctrl = VacuumController(
        settings=settings,
        config_store=store,
        transport=fake_transport,
        media=MediaOrchestrator(settings, store, SpotifyClient("", "", "", settings.spotify_tokens_file)),
    )
    ctrl.discover()
    dev = ctrl.devices["dev_d60s"]

    results = []

    def _run():
        results.append(ctrl.unjam_robot(dev, source="test", resume_after=False, pulse_sec=0.08))

    t1 = threading.Thread(target=_run)
    t1.start()
    time.sleep(0.03)
    r2 = ctrl.unjam_robot(dev, source="concurrent", resume_after=False, pulse_sec=0.01)
    t1.join(timeout=5)

    assert len(results) == 1
    assert results[0]["ok"] is True
    assert r2["ok"] is False
    assert "уже выполняется" in r2["error"]


def test_send_alert_macos_uses_safe_argv_no_injection(tmp_settings, fake_transport, config_store):
    """Regression: macOS osascript notification passes title/message via argv, immune to quote/backslash injection."""
    config_store.update(lambda c: c["notifications"].update({"macos_enabled": True}))
    ctrl = VacuumController(
        settings=tmp_settings,
        config_store=config_store,
        transport=fake_transport,
        media=MediaOrchestrator(tmp_settings, config_store, SpotifyClient("", "", "", tmp_settings.spotify_tokens_file)),
    )
    evil_msg = 'hello\\" & do shell script "id" & "'
    with patch("src.controller.subprocess.Popen") as popen_mock:
        ctrl.send_alert('Bad\\"Title', evil_msg)
        popen_mock.assert_called_once()
        cmd = popen_mock.call_args[0][0]
        assert cmd[0] == "osascript"
        assert "--" in cmd
        sep = cmd.index("--")
        assert cmd[sep + 1] == evil_msg
        assert cmd[sep + 2] == 'Bad\\"Title'


def test_api_security_validation_and_edge_cases(tmp_path: Path, fake_transport):
    """Test invalid schedule time, favicon 200, UTF-8 Spotify callback redirect, map import limits, and 404s."""
    from tests.conftest import SAMPLE_DEVICES

    settings = _make_full_d60s_settings(tmp_path, SAMPLE_DEVICES)
    app = create_app(settings=settings, transport=fake_transport, start_background=False)
    client = TestClient(app, follow_redirects=False)

    # 1) /favicon.ico returns 200 SVG (zero 404 console noise)
    fav = client.get("/favicon.ico")
    assert fav.status_code == 200
    assert "svg" in fav.headers["content-type"]

    # 2) Schedule invalid clock times (25:00, 12:99) rejected with 422
    bad_t1 = client.post("/api/schedules", json={"device_id": "dev_d60s", "time": "25:00", "days": ["mon"]})
    bad_t2 = client.post("/api/schedules", json={"device_id": "dev_d60s", "time": "12:99", "days": ["mon"]})
    assert bad_t1.status_code == 422
    assert bad_t2.status_code == 422

    # 3) Malformed login JSON returns 422, not 500
    bad_login = client.post("/api/auth/login", content="not-json", headers={"Content-Type": "application/json"})
    assert bad_login.status_code == 422

    # 4) Spotify callback with bad state (Russian error message) must redirect cleanly with URL-encoded Location, NOT 500!
    cb = client.get("/api/spotify/callback?code=abc&state=invalid_state")
    assert cb.status_code in (302, 307)
    assert "spotify_error=" in cb.headers["location"]
    cb.headers["location"].encode("latin-1")  # Must be valid ASCII/latin-1 HTTP header!

    # 5) Map import rejects empty file (400) and >5MB file (413)
    empty_imp = client.post("/api/map/dev_d60s/import", files={"file": ("empty.bin", b"")})
    assert empty_imp.status_code == 400
    huge_imp = client.post("/api/map/dev_d60s/import", files={"file": ("huge.bin", b"\x00" * (5 * 1024 * 1024 + 10))})
    assert huge_imp.status_code == 413

    # 6) Map action on unknown device returns 404
    assert client.post("/api/map/no_such_dev/clean_rooms", json={"room_ids": [1]}).status_code == 404
    assert client.post("/api/map/no_such_dev/clean_zones", json={"zones": [[[0, 0], [1, 0], [1, 1]]]}).status_code == 404
    assert client.post("/api/map/no_such_dev/goto_spot", json={"x": 10, "y": 10}).status_code == 404

    # 7) Media serving blocks non-audio files (e.g. .DS_Store / .json)
    (settings.music_dir / "secret.json").write_text('{"x":1}', encoding="utf-8")
    assert client.get("/api/media/music/secret.json").status_code == 404


def test_real_apartment_map_sample_decodes_cleanly():
    """Smoke test against real D60S MAX map binary if present in scratch (or synthetic fallback)."""
    sample = Path("/Users/nikolaitrofimov/.gemini/antigravity/brain/eb6be57b-5ca3-4b21-91c7-f9f4ca0ac970/scratch/map_729345002.bin")
    if not sample.exists():
        pytest.skip("Local map sample not present in CI")
    decoded = decode_tuya_map(sample.read_bytes())
    assert decoded["version"] == 1
    assert decoded["width"] == 199
    assert decoded["height"] == 194
    assert decoded["charge"] is not None
    assert decoded["charge"]["grid_x"] == 78.0
    assert decoded["charge"]["grid_y"] == 98.0
    assert len(decoded["rooms"]) == 2
    assert {r["name"] for r in decoded["rooms"]} == {"room1", "room2"}


def test_volume_on_dock_does_not_blast_music_and_silence_preserves_saved_volume(tmp_path: Path, fake_transport):
    """Regression: changing volume while docked must NOT fire DP 26 (which plays full song via volume.wav);
    silence must mute hardware via DP 26=0 + seek without wiping saved robot_volume."""
    from tests.conftest import SAMPLE_DEVICES

    settings = _make_full_d60s_settings(tmp_path, SAMPLE_DEVICES)
    store = ConfigStore(settings.state_file)
    vp = VoicePackManager(settings, store)
    ctrl = VacuumController(
        settings=settings,
        config_store=store,
        transport=fake_transport,
        media=MediaOrchestrator(settings, store, SpotifyClient("", "", "", settings.spotify_tokens_file)),
        voicepack=vp,
    )
    ctrl.discover()
    dev = ctrl.devices["dev_d60s"]
    dev.state["status"] = "charge_done"
    fake_transport.sent_commands.clear()

    # Setting 80% while docked saves robot_volume=80 WITHOUT sending DP 26!
    res = ctrl.perform_action("dev_d60s", "volume", 80)
    assert res["ok"] is True
    assert vp.get_config()["robot_volume"] == 80
    assert fake_transport.sent_commands == []

    # Silence mutes hardware (volume_set=0 + seek) while preserving saved robot_volume=80!
    sil = ctrl.perform_action("dev_d60s", "silence")
    assert sil["ok"] is True
    cmds = [c for _, c in fake_transport.sent_commands]
    assert {"volume_set": 0} in cmds
    assert {"seek": True} in cmds
    assert vp.get_config()["robot_volume"] == 80


def test_web_index_has_xss_escaping_and_dark_number_inputs():
    """Verify frontend contains escHtml/escJs, inline favicon, badge-warn, and dark-mode number input styles."""
    html = (Path(__file__).resolve().parent.parent / "web" / "index.html").read_text(encoding="utf-8")
    assert "function escHtml(" in html
    assert "function escJs(" in html
    assert ".badge-warn" in html
    assert 'input[type="number"]' in html
    assert 'rel="icon"' in html
    assert 'window.addEventListener("pointerup"' in html

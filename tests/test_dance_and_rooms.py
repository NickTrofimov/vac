"""Tests for Tesla-style Dance Mode (DP 12 + DP 26) and custom room names."""
from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from src.api import create_app
from src.config import ConfigStore, Settings
from src.dance import DANCE_PRESETS, DanceEngine
from src.models import VacuumDevice
from src.voicepack import VoicePackManager
from tests.conftest import SAMPLE_DEVICES


def _d60s_settings(tmp_path: Path) -> Settings:
    devs = json.loads(json.dumps(SAMPLE_DEVICES))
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
    (vp_dir / "manifest.json").write_text(
        json.dumps(
            {
                "packs": [
                    {
                        "id": "01_rock",
                        "name": "R2-D2 + Rock",
                        "filename": "01_rock.tar.gz",
                        "md5": "a" * 32,
                        "size_bytes": 1000,
                        "duration_sec": 200.0,
                        "has_music": True,
                        "cdn_url": "https://cdn.example.com/01_rock.tar.gz",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    s = Settings.from_env(data_dir=tmp_path / "data", media_dir=tmp_path / "media", voice_packs_dir=vp_dir)
    s.app_pin = ""
    s.devices_file.write_text(json.dumps(devs), encoding="utf-8")
    return s


def test_dance_undocks_plays_music_without_suction_and_finishes(tmp_path: Path, fake_transport):
    settings = _d60s_settings(tmp_path)
    store = ConfigStore(settings.state_file)
    vp = VoicePackManager(settings, store)
    dev = VacuumDevice.from_tuya_record(json.loads(settings.devices_file.read_text())[0])
    dev.online = True
    dev.state["status"] = "charging"
    dev.state["volume_set"] = 100

    engine = DanceEngine(transport=fake_transport, voicepack=vp, time_scale=0.0)
    res = engine.start(dev, preset_id="moonwalk", with_music=True, pack_id="__current__", loops=1, return_to_dock=True)
    assert res["ok"] is True
    assert engine._thread is not None
    engine._thread.join(timeout=3.0)
    assert engine.status_dict()["active"] is False

    cmds = [c for _, c in fake_transport.sent_commands]
    # Music triggered via volume toggle (100 -> 99) WITHOUT starting suction motor (power_go)
    assert {"volume_set": 99} in cmds
    assert not any(c.get("power_go") is True for c in cmds)
    # First motion commands step backward off the charging dock before turning
    dir_cmds = [c["direction_control"] for c in cmds if "direction_control" in c]
    assert dir_cmds[0] == "backward"
    assert dir_cmds[1] == "backward"
    assert dir_cmds[-1] == "stop"
    # Cleanly silences music via seek and returns to dock
    assert {"seek": True} in cmds
    assert {"switch_charge": True} in cmds


def test_dance_safety_locks_and_concurrent_rejection(tmp_path: Path, fake_transport):
    settings = _d60s_settings(tmp_path)
    dev = VacuumDevice.from_tuya_record(json.loads(settings.devices_file.read_text())[0])
    dev.online = True
    engine = DanceEngine(transport=fake_transport, time_scale=0.05)

    # Low battery blocked
    dev.state["electricity_left"] = 10
    assert engine.start(dev)["ok"] is False

    # Cliff / anti_falling fault blocked (bit 12 in SAMPLE_DEVICES fault_labels)
    dev.state["electricity_left"] = 90
    dev.state["fault"] = 1 << 12
    assert engine.start(dev)["ok"] is False

    # Clear fault -> starts, second concurrent start rejected, stop() terminates cleanly
    dev.state["fault"] = 0
    r1 = engine.start(dev, preset_id="tesla_show", with_music=False, loops=2)
    assert r1["ok"] is True
    r2 = engine.start(dev, preset_id="rock_spin", with_music=False, loops=1)
    assert r2["ok"] is False
    time.sleep(0.05)
    stop_res = engine.stop(dev, silence_music=True)
    assert stop_res["ok"] is True
    assert engine.status_dict()["active"] is False


def test_dance_and_room_names_api_endpoints(tmp_path: Path, fake_transport):
    settings = _d60s_settings(tmp_path)
    app = create_app(settings=settings, transport=fake_transport, start_background=False)
    app.state.controller.dance.time_scale = 0.0
    client = TestClient(app)
    app.state.controller.discover()

    # State exposes dance status and all 3 presets
    st = client.get("/api/state").json()
    assert len(st["dance_presets"]) == len(DANCE_PRESETS)
    assert st["dance"]["active"] is False

    # Start & stop dance via REST API
    r_start = client.post(
        "/api/devices/dev_d60s/dance/start",
        json={"preset": "rock_spin", "with_music": True, "loops": 1},
    )
    assert r_start.status_code == 200
    assert r_start.json()["ok"] is True
    if app.state.controller.dance._thread:
        app.state.controller.dance._thread.join(timeout=3.0)

    r_stop = client.post("/api/devices/dev_d60s/dance/stop")
    assert r_stop.status_code == 200
    assert r_stop.json()["ok"] is True

    # Save cached synthetic map and test custom room_names overlay
    app.state.map_manager.save_cached_map(
        "dev_d60s",
        {
            "version": 1,
            "width": 10,
            "height": 10,
            "origin_x": 0.0,
            "origin_y": 0.0,
            "rooms": [{"id": 1, "name": "room1", "pixels": 50, "color": "#10b981"}],
            "grid_b64": "",
        },
    )
    rn = client.post("/api/map/dev_d60s/room_names", json={"names": {"1": "Гостиная"}})
    assert rn.status_code == 200
    m = client.get("/api/map/dev_d60s").json()
    assert m["map"]["rooms"][0]["name"] == "Гостиная"


def test_redesigned_ui_has_no_tech_jargon_and_has_dance_controls():
    html = (Path(__file__).resolve().parent.parent / "web" / "index.html").read_text(encoding="utf-8")
    assert "DP 35" not in html
    assert "DP 15" not in html
    assert "ARP 2600" not in html
    assert "startDance(" in html
    assert "stopDance(" in html
    assert "renameRoom(" in html

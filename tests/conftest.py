"""Shared pytest fixtures: fake Tuya transport, sample D60S MAX & S1 specs, temp dirs."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from src.config import ConfigStore, Settings
from src.controller import VacuumController
from src.media.player import MediaOrchestrator
from src.media.spotify import SpotifyClient
from src.models import VacuumDevice
from src.transport.base import VacuumTransport

SAMPLE_DEVICES = [
    {
        "id": "dev_d60s",
        "name": "D60S MAX",
        "product_name": "D60S MAX",
        "local_key": "0123456789abcdef",
        "status": {
            "power_go": False,
            "pause": False,
            "switch_charge": False,
            "mode": "smart",
            "status": "charging",
            "electricity_left": 85,
            "suction": "normal",
            "cistern": "closed",
            "fault": 0,
        },
        "function": {
            "power_go": {"code": "power_go", "type": "Boolean", "values": "{}"},
            "pause": {"code": "pause", "type": "Boolean", "values": "{}"},
            "switch_charge": {"code": "switch_charge", "type": "Boolean", "values": "{}"},
            "mode": {"code": "mode", "type": "Enum", "values": '{"range":["smart","zone","pose","part"]}'},
            "suction": {"code": "suction", "type": "Enum", "values": '{"range":["gentle","normal","strong"]}'},
            "cistern": {"code": "cistern", "type": "Enum", "values": '{"range":["low","middle","high"]}'},
            "seek": {"code": "seek", "type": "Boolean", "values": "{}"},
            "reset_map": {"code": "reset_map", "type": "Boolean", "values": "{}"},
            "dust_collection_switch": {"code": "dust_collection_switch", "type": "Boolean", "values": "{}"},
        },
        "status_range": {
            "mode": {"code": "mode", "type": "Enum", "values": '{"range":["smart","zone","pose","part"]}'},
            "suction": {"code": "suction", "type": "Enum", "values": '{"range":["closed","gentle","normal","strong"]}'},
            "cistern": {"code": "cistern", "type": "Enum", "values": '{"range":["closed","low","middle","high"]}'},
            "fault": {
                "code": "fault",
                "type": "Bitmap",
                "values": '{"label":["unknow_fault","l_wheel_wind","r_wheel_wind","wheel_wind","l_wheel_sus","r_wheel_sus","wheel_sus","l_side_brush","r_side_brush","side_brush","roll_brush","collision","anti_falling","fan","no_dust_box","no_find_charger"]}',
            },
        },
        "local_strategy": {
            "1": {"status_code": "power_go"},
            "2": {"status_code": "pause"},
            "3": {"status_code": "switch_charge"},
            "4": {"status_code": "mode"},
            "5": {"status_code": "status"},
            "8": {"status_code": "electricity_left"},
            "9": {"status_code": "suction"},
            "10": {"status_code": "cistern"},
            "11": {"status_code": "seek"},
            "13": {"status_code": "reset_map"},
            "28": {"status_code": "fault"},
            "38": {"status_code": "dust_collection_switch"},
        },
    },
    {
        "id": "dev_s1",
        "name": "S1",
        "product_name": "S1",
        "local_key": "fedcba9876543210",
        "status": {
            "power": True,
            "power_go": False,
            "mode": "standby",
            "status": "charge_done",
            "electricity_left": 100,
            "suction": "normal",
            "fault": 0,
        },
        "function": {
            "power": {"code": "power", "type": "Boolean", "values": "{}"},
            "power_go": {"code": "power_go", "type": "Boolean", "values": "{}"},
            "mode": {"code": "mode", "type": "Enum", "values": '{"range":["standby","smart","wall_follow","spiral","chargego"]}'},
            "seek": {"code": "seek", "type": "Boolean", "values": "{}"},
            "suction": {"code": "suction", "type": "Enum", "values": '{"range":["quiet","normal","strong"]}'},
        },
        "status_range": {
            "mode": {"code": "mode", "type": "Enum", "values": '{"range":["standby","smart","wall_follow","spiral","chargego"]}'},
            "suction": {"code": "suction", "type": "Enum", "values": '{"range":["quiet","normal","strong"]}'},
            "fault": {"code": "fault", "type": "Bitmap", "values": '{"label":["0","1","2"]}'},
        },
        "local_strategy": {
            "1": {"status_code": "power"},
            "2": {"status_code": "power_go"},
            "3": {"status_code": "mode"},
            "5": {"status_code": "status"},
            "6": {"status_code": "electricity_left"},
            "13": {"status_code": "seek"},
            "14": {"status_code": "suction"},
            "18": {"status_code": "fault"},
        },
    },
]


class FakeTransport(VacuumTransport):
    name = "fake_lan"

    def __init__(self):
        self.online_map: Dict[str, bool] = {"dev_d60s": True, "dev_s1": True}
        self.dps_state: Dict[str, Dict[str, Any]] = {
            "dev_d60s": {"1": False, "2": False, "3": False, "4": "smart", "5": "charging", "8": 85, "9": "normal", "28": 0},
            "dev_s1": {"1": True, "2": False, "3": "standby", "5": "charge_done", "6": 100, "14": "normal", "18": 0},
        }
        self.sent_commands: List[Tuple[str, Dict[str, Any]]] = []
        self.fail_next_sends: int = 0

    def discover(self, devices: Dict[str, VacuumDevice]) -> Dict[str, Any]:
        matched = []
        for dev_id, dev in devices.items():
            if self.online_map.get(dev_id, False):
                dev.ip = "10.0.0.52" if dev_id == "dev_d60s" else "10.0.0.55"
                dev.online = True
                dev.transport_used = self.name
                dev.apply_dps(self.dps_state[dev_id])
                matched.append({"id": dev_id, "name": dev.name, "ip": dev.ip})
        return {"ok": True, "matched": matched}

    def poll_status(self, device: VacuumDevice) -> Tuple[bool, Optional[Dict[str, Any]], Optional[str]]:
        if not self.online_map.get(device.id, False):
            return False, None, "Offline in fake transport"
        return True, dict(self.dps_state[device.id]), None

    def send_codes(self, device: VacuumDevice, code_values: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
        if not self.online_map.get(device.id, False):
            return False, "Offline"
        if self.fail_next_sends > 0:
            self.fail_next_sends -= 1
            return False, "Transient socket error"
        self.sent_commands.append((device.id, dict(code_values)))
        dps = device.codes_to_dps(code_values)
        self.dps_state[device.id].update(dps)
        # Simulate realistic robot status transitions
        if code_values.get("power_go") is True and code_values.get("mode") != "chargego":
            self.dps_state[device.id]["5"] = "cleaning"
        elif code_values.get("pause") is True or code_values.get("power_go") is False:
            self.dps_state[device.id]["5"] = "paused"
        elif code_values.get("switch_charge") is True or code_values.get("mode") == "chargego":
            self.dps_state[device.id]["5"] = "goto_charge"
        device.apply_dps(self.dps_state[device.id])
        return True, None


@pytest.fixture
def tmp_settings(tmp_path: Path) -> Settings:
    data_dir = tmp_path / "data"
    media_dir = tmp_path / "media"
    s = Settings.from_env(data_dir=data_dir, media_dir=media_dir)
    s.app_pin = ""
    s.spotify_client_id = "test_client_id"
    s.spotify_client_secret = "test_client_secret"
    s.spotify_redirect_uri = "http://127.0.0.1:8799/api/spotify/callback"
    s.devices_file.write_text(json.dumps(SAMPLE_DEVICES), encoding="utf-8")
    return s


@pytest.fixture
def fake_transport() -> FakeTransport:
    return FakeTransport()


@pytest.fixture
def config_store(tmp_settings: Settings) -> ConfigStore:
    return ConfigStore(tmp_settings.state_file)

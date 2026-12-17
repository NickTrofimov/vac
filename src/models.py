"""Domain models, DP translation, and fault bitmap decoding."""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

ACTIVE_CLEANING_STATUSES = frozenset(
    {
        "smart",
        "cleaning",
        "smart_clean",
        "zone_clean",
        "part_clean",
        "wall_clean",
        "spot_clean",
        "mop_clean",
    }
)

STATUS_LABELS: Dict[str, str] = {
    "standby": "Ожидание",
    "smart": "Убирает (Авто)",
    "cleaning": "Убирает",
    "smart_clean": "Авто-уборка",
    "zone_clean": "Уборка зоны",
    "part_clean": "Локальная уборка",
    "wall_clean": "Вдоль стен",
    "spot_clean": "Точечная уборка",
    "mop_clean": "Влажная уборка",
    "paused": "На паузе",
    "goto_charge": "Едет на базу",
    "charging": "Заряжается",
    "charge_done": "Заряжен (100%)",
    "sleep": "Спит",
    "goto_pos": "Едет к точке",
    "pos_arrived": "Прибыл",
    "pos_unarrive": "Не смог доехать",
}

FAULT_LABELS: Dict[str, str] = {
    "unknow_fault": "Неизвестная ошибка",
    "l_wheel_wind": "Замотало левое колесо",
    "r_wheel_wind": "Замотало правое колесо",
    "wheel_wind": "Заблокированы колёса",
    "l_wheel_sus": "Левое колесо оторвано от пола",
    "r_wheel_sus": "Правое колесо оторвано от пола",
    "wheel_sus": "Колёса оторваны от пола (проверь посадку на базе/полу)",
    "l_side_brush": "Застряла левая щётка",
    "r_side_brush": "Застряла правая щётка",
    "side_brush": "Застряла боковая щётка",
    "roll_brush": "Застряла основная щётка",
    "collision": "Залип бампер столкновения",
    "anti_falling": "Сработал датчик падения (протри датчики снизу)",
    "fan": "Ошибка мотора всасывания",
    "no_dust_box": "Нет пылесборника",
    "no_find_charger": "Не смог найти базу (сбрось карту, если базу переносили)",
    "charge_fault": "Ошибка зарядки (протри контакты на базе)",
    "battery_fault": "Ошибка аккумулятора",
    "lower_power": "Критически низкий заряд",
    "switch_not_open": "Выключен тумблер питания",
    "lidar_fault": "Ошибка лидара",
    "lidar_stuck": "Застрял лидар",
    "robot_trap": "Робот застрял",
    "dust_full": "Переполнен пылесборник / мешок",
    "dest_unreach": "Точка недостижима",
    "dock_not_found": "Не найдена база",
    "cliff_stuck": "Загрязнён датчик обрыва",
    "bumper_stuck": "Залип бампер",
}

# Faults where backing up + turning away can free a tangled cord/sock/rug edge
UNJAMMABLE_FAULT_CODES = frozenset(
    {
        "l_wheel_wind",
        "r_wheel_wind",
        "wheel_wind",
        "l_side_brush",
        "r_side_brush",
        "side_brush",
        "roll_brush",
        "collision",
        "bumper_stuck",
        "robot_trap",
        "lidar_stuck",
        "dest_unreach",
    }
)

# Safety lock: NEVER auto-reverse on cliff/stairs/power faults!
UNSAFE_UNJAM_FAULT_CODES = frozenset(
    {
        "anti_falling",
        "cliff_stuck",
        "battery_fault",
        "charge_fault",
        "fan",
        "no_dust_box",
    }
)


def decode_fault_bitmap(fault_val: Any, labels: List[str]) -> List[Dict[str, str]]:
    if not fault_val:
        return []
    try:
        mask = int(fault_val)
    except (TypeError, ValueError):
        return []
    if mask == 0:
        return []
    out: List[Dict[str, str]] = []
    for idx, label in enumerate(labels):
        if mask & (1 << idx):
            out.append({"code": label, "text": FAULT_LABELS.get(label, label)})
    if not out:
        out.append({"code": f"bitmask_{mask}", "text": f"Код ошибки {mask}"})
    return out


@dataclass
class VacuumDevice:
    """Device specification + live state for one Tuya robot vacuum."""

    id: str
    name: str
    local_key: str
    product_name: str
    dp_to_code: Dict[str, str]
    code_to_dp: Dict[str, str]
    fault_labels: List[str]
    suction_options: List[str]
    cistern_options: List[str]
    mode_options: List[str]
    direction_options: List[str] = field(default_factory=list)
    ip: Optional[str] = None
    mac: Optional[str] = None
    version: float = 3.5
    online: bool = False
    transport_used: str = "none"
    last_seen: Optional[float] = None
    last_error: Optional[str] = None
    consecutive_failures: int = 0
    state: Dict[str, Any] = field(default_factory=dict)
    pending_retry: Optional[Dict[str, Any]] = None

    @classmethod
    def from_tuya_record(cls, raw: Dict[str, Any], cached_net: Optional[Dict[str, Any]] = None) -> "VacuumDevice":
        dp_to_code: Dict[str, str] = {}
        code_to_dp: Dict[str, str] = {}
        for dp_id, entry in (raw.get("local_strategy") or {}).items():
            code = entry.get("status_code")
            if code:
                dp_to_code[str(dp_id)] = code
                code_to_dp[code] = str(dp_id)

        functions = raw.get("function") or {}
        status_range = raw.get("status_range") or {}

        def parse_range(code: str) -> List[str]:
            spec = functions.get(code) or status_range.get(code) or {}
            try:
                return list(json.loads(spec.get("values", "{}")).get("range", []))
            except Exception:
                return []

        fault_labels: List[str] = []
        try:
            fault_labels = list(json.loads(status_range.get("fault", {}).get("values", "{}")).get("label", []))
        except Exception:
            pass

        cloud_info: Dict[str, Any] = {}
        b64_info = (raw.get("status") or {}).get("device_info")
        if isinstance(b64_info, str) and b64_info:
            try:
                cloud_info = json.loads(base64.b64decode(b64_info).decode("utf-8", errors="ignore"))
            except Exception:
                pass

        net = cached_net or {}
        return cls(
            id=str(raw["id"]),
            name=str(raw.get("name") or raw["id"]),
            local_key=str(raw.get("local_key", "")),
            product_name=str(raw.get("product_name") or raw.get("name") or ""),
            dp_to_code=dp_to_code,
            code_to_dp=code_to_dp,
            fault_labels=fault_labels,
            suction_options=parse_range("suction"),
            cistern_options=parse_range("cistern"),
            mode_options=parse_range("mode"),
            direction_options=parse_range("direction_control"),
            ip=net.get("ip") or cloud_info.get("IP"),
            mac=net.get("mac") or cloud_info.get("Mac"),
            version=float(net.get("version") or 3.5),
            state=dict(raw.get("status") or {}),
        )

    def apply_dps(self, dps: Dict[str, Any]) -> None:
        for dp_id, val in dps.items():
            code = self.dp_to_code.get(str(dp_id))
            if code:
                self.state[code] = val

    def codes_to_dps(self, code_values: Dict[str, Any]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for code, val in code_values.items():
            dp = self.code_to_dp.get(code)
            if dp is not None:
                out[dp] = val
        return out

    @property
    def status_code(self) -> str:
        return str(self.state.get("status") or "unknown")

    @property
    def is_cleaning(self) -> bool:
        return self.online and self.status_code in ACTIVE_CLEANING_STATUSES

    @property
    def battery(self) -> Optional[int]:
        val = self.state.get("electricity_left")
        return int(val) if isinstance(val, (int, float)) else None

    @property
    def faults(self) -> List[Dict[str, str]]:
        return decode_fault_bitmap(self.state.get("fault", 0), self.fault_labels)

    def to_dict(self) -> Dict[str, Any]:
        st = self.status_code
        return {
            "id": self.id,
            "name": self.name,
            "product_name": self.product_name,
            "ip": self.ip,
            "mac": self.mac,
            "version": self.version,
            "online": self.online,
            "transport": self.transport_used,
            "last_seen": datetime.fromtimestamp(self.last_seen).isoformat(timespec="seconds")
            if self.last_seen
            else None,
            "last_error": self.last_error,
            "battery": self.battery,
            "status": st,
            "status_ru": STATUS_LABELS.get(st, st),
            "is_cleaning": self.is_cleaning,
            "mode": self.state.get("mode"),
            "suction": self.state.get("suction"),
            "cistern": self.state.get("cistern"),
            "volume_set": self.state.get("volume_set"),
            "clean_time": self.state.get("clean_time"),
            "clean_area": self.state.get("clean_area"),
            "fault_raw": int(self.state.get("fault") or 0),
            "faults": self.faults,
            "consumables": {
                "edge_brush": self.state.get("edge_brush"),
                "roll_brush": self.state.get("roll_brush"),
                "filter": self.state.get("filter"),
                "duster_cloth": self.state.get("duster_cloth"),
            },
            "capabilities": {
                "has_pause": "pause" in self.code_to_dp,
                "has_switch_charge": "switch_charge" in self.code_to_dp,
                "has_chargego_mode": "chargego" in self.mode_options,
                "has_dust_collection": "dust_collection_switch" in self.code_to_dp,
                "has_seek": "seek" in self.code_to_dp,
                "has_reset_map": "reset_map" in self.code_to_dp,
                "has_voice_data": "voice_data" in self.code_to_dp,
                "has_volume": "volume_set" in self.code_to_dp,
                "has_direction_control": "direction_control" in self.code_to_dp,
                "direction_options": self.direction_options,
                "suction_options": self.suction_options,
                "cistern_options": self.cistern_options,
            },
            "pending_retry": self.pending_retry,
        }


# ---------- API Request Models (Python 3.9 compatible) ----------


class PinLoginRequest(BaseModel):
    pin: str = ""


class ActionRequest(BaseModel):
    action: str
    value: Any = None


class ScheduleCreateRequest(BaseModel):
    device_id: str
    time: str = Field(..., pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    days: List[str] = Field(default_factory=lambda: ["mon", "tue", "wed", "thu", "fri", "sat", "sun"])
    suction: Optional[str] = ""
    label: str = ""


class ScheduleToggleRequest(BaseModel):
    enabled: bool


class MediaSettingsRequest(BaseModel):
    r2d2_enabled: bool = True
    r2d2_on_start: bool = True
    r2d2_on_finish: bool = True
    r2d2_on_error: bool = True
    r2d2_volume: float = 0.9
    music_enabled: bool = True
    music_backend: str = "spotify"
    music_volume: float = 0.55
    local_track: str = "__shuffle__"
    spotify_device_id: str = ""
    spotify_playlist_url: str = ""
    server_audio_enabled: bool = True
    browser_audio_enabled: bool = True


class NotificationSettingsRequest(BaseModel):
    macos_enabled: bool = False
    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""


class VoicePackSettingsRequest(BaseModel):
    enabled: bool = True
    selected_pack_id: str = "__random_dj__"
    dj_continuous: bool = True
    robot_volume: int = Field(default=100, ge=0, le=100)


class VoicePackFlashRequest(BaseModel):
    device_id: str
    pack_id: str
    start_after: bool = False


class UnjamSettingsRequest(BaseModel):
    enabled: bool = True
    max_attempts: int = Field(default=3, ge=1, le=10)
    cooldown_sec: int = Field(default=12, ge=3, le=120)
    reverse_pulses: int = Field(default=3, ge=1, le=6)
    resume_after: bool = True


class ZoneCleanRequest(BaseModel):
    zones: List[List[List[float]]]
    clean_times: int = Field(default=1, ge=1, le=3)


class RoomCleanRequest(BaseModel):
    room_ids: List[int]
    clean_times: int = Field(default=1, ge=1, le=3)


class SpotCleanRequest(BaseModel):
    x: float
    y: float


class VirtualAreasRequest(BaseModel):
    areas: List[Dict[str, Any]]


class VirtualWallsRequest(BaseModel):
    walls: List[List[List[float]]]


class DanceStartRequest(BaseModel):
    preset: str = "tesla_show"
    with_music: bool = True
    pack_id: Optional[str] = "__current__"
    loops: int = Field(default=2, ge=1, le=6)
    return_to_dock: bool = False


class RoomNamesRequest(BaseModel):
    names: Dict[str, str]

"""Tesla-style choreographed Dance Mode for Tuya LiDAR vacuums (DP 12 + DP 26 on-robot speaker)."""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.models import UNSAFE_UNJAM_FAULT_CODES, VacuumDevice

# Extra faults that must block dancing (lifted off floor / tangled)
DANCE_BLOCKED_FAULTS = UNSAFE_UNJAM_FAULT_CODES | frozenset({"wheel_sus", "l_wheel_sus", "r_wheel_sus"})

# Choreography step: (direction_cmd, hold_sec, russian_step_label)
ChoreoStep = Tuple[str, float, str]

DANCE_PRESETS: Dict[str, Dict[str, Any]] = {
    "tesla_show": {
        "id": "tesla_show",
        "name": "Tesla Show",
        "desc": "Ритмичные покачивания, резкие повороты и 360° спины под трек",
        "steps": [
            ("turn_left", 0.45, "Покачивание влево"),
            ("turn_right", 0.45, "Покачивание вправо"),
            ("turn_left", 0.45, "Покачивание влево"),
            ("turn_right", 0.45, "Покачивание вправо"),
            ("stop", 0.25, "Пауза в такт"),
            ("turn_left", 2.2, "Пируэт 360°"),
            ("stop", 0.25, "Стоп-акцент"),
            ("backward", 0.65, "Шаг назад"),
            ("turn_right", 0.55, "Ритм вправо"),
            ("turn_left", 0.55, "Ритм влево"),
            ("turn_right", 0.55, "Ритм вправо"),
            ("turn_left", 0.55, "Ритм влево"),
            ("turn_right", 2.2, "Обратный спин 360°"),
            ("stop", 0.3, "Финальная точка"),
        ],
    },
    "rock_spin": {
        "id": "rock_spin",
        "name": "Рок-спин",
        "desc": "Быстрый драйв влево-вправо под гитарный рифф + двойное вращение",
        "steps": [
            ("turn_left", 0.35, "Бит влево"),
            ("turn_right", 0.35, "Бит вправо"),
            ("turn_left", 0.35, "Бит влево"),
            ("turn_right", 0.35, "Бит вправо"),
            ("turn_left", 0.35, "Бит влево"),
            ("turn_right", 0.35, "Бит вправо"),
            ("turn_right", 2.6, "Рок-спин"),
            ("stop", 0.25, "Брейк"),
            ("turn_left", 2.6, "Контр-спин"),
            ("turn_right", 0.4, "Финишный аккорд"),
            ("turn_left", 0.4, "Финишный аккорд"),
            ("stop", 0.2, "Стоп"),
        ],
    },
    "moonwalk": {
        "id": "moonwalk",
        "name": "Лунная походка",
        "desc": "Плавные шаги назад с разворотами и финальным кружением",
        "steps": [
            ("backward", 0.7, "Шаг назад #1"),
            ("turn_left", 0.5, "Разворот"),
            ("backward", 0.7, "Шаг назад #2"),
            ("turn_right", 1.0, "Полуоборот"),
            ("backward", 0.7, "Шаг назад #3"),
            ("turn_left", 0.5, "Выход в центр"),
            ("turn_right", 2.0, "Финальный пируэт"),
            ("stop", 0.3, "Поклон"),
        ],
    },
}

DOCK_UNDOCK_STEPS: List[ChoreoStep] = [
    ("backward", 0.85, "Съезд с базы"),
    ("backward", 0.75, "Отход от базы"),
    ("stop", 0.25, "Готов к танцу"),
]


class DanceEngine:
    """Runs choreographed DP 12 dance routines synced to on-robot DP 26/DP 35 music."""

    def __init__(
        self,
        transport: Any,
        voicepack: Optional[Any] = None,
        on_update: Optional[Callable[[], None]] = None,
        on_event: Optional[Callable[[str, str, str, str], None]] = None,
        time_scale: float = 1.0,
    ):
        self.transport = transport
        self.voicepack = voicepack
        self.on_update = on_update
        self.on_event = on_event
        self.time_scale = max(0.0, float(time_scale))

        self._lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._state: Dict[str, Any] = {
            "active": False,
            "device_id": None,
            "preset": None,
            "preset_name": None,
            "step_label": "",
            "progress_pct": 0,
            "started_at": None,
        }

    def list_presets(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for p in DANCE_PRESETS.values():
            dur = round(sum(s[1] for s in p["steps"]), 1)
            out.append({"id": p["id"], "name": p["name"], "desc": p["desc"], "duration_sec": dur})
        return out

    def status_dict(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def _emit_update(self) -> None:
        if self.on_update:
            try:
                self.on_update()
            except Exception:
                pass

    def _log(self, level: str, dev: VacuumDevice, msg: str) -> None:
        if self.on_event:
            try:
                self.on_event(level, dev.name, dev.id, msg)
            except Exception:
                pass

    def start(
        self,
        dev: VacuumDevice,
        preset_id: str = "tesla_show",
        with_music: bool = True,
        pack_id: Optional[str] = None,
        loops: int = 2,
        return_to_dock: bool = False,
    ) -> Dict[str, Any]:
        if "direction_control" not in dev.code_to_dp:
            return {"ok": False, "error": "Модель не поддерживает танец (нет управления движением)"}
        if not dev.online:
            return {"ok": False, "error": "Робот офлайн — танец невозможен"}

        fault_codes = {f["code"] for f in dev.faults}
        blocked = fault_codes & DANCE_BLOCKED_FAULTS
        if blocked:
            return {"ok": False, "error": f"Танец заблокирован ради безопасности ({', '.join(sorted(blocked))})"}
        if dev.battery is not None and dev.battery < 15:
            return {"ok": False, "error": f"Слишком низкий заряд для танца ({dev.battery}%)"}

        preset = DANCE_PRESETS.get(preset_id) or DANCE_PRESETS["tesla_show"]
        loop_cnt = max(1, min(6, int(loops)))

        with self._lock:
            if self._state["active"]:
                return {"ok": False, "error": "Танец уже идёт — сначала останови текущий"}
            self._stop_ev.clear()
            self._state = {
                "active": True,
                "device_id": dev.id,
                "preset": preset["id"],
                "preset_name": preset["name"],
                "step_label": "Подготовка...",
                "progress_pct": 0,
                "started_at": time.time(),
            }

        self._log("info", dev, f"🕺 Старт танца «{preset['name']}» ({loop_cnt}×)")
        self._emit_update()

        t = threading.Thread(
            target=self._run_worker,
            args=(dev, preset, with_music, pack_id, loop_cnt, return_to_dock),
            name=f"dance-{dev.id[:8]}",
            daemon=True,
        )
        self._thread = t
        t.start()
        return {"ok": True, "message": f"Танец «{preset['name']}» запущен!", "dance": self.status_dict()}

    def stop(self, dev: Optional[VacuumDevice] = None, silence_music: bool = True) -> Dict[str, Any]:
        was_active = False
        with self._lock:
            was_active = bool(self._state["active"])
            self._stop_ev.set()
            self._state["step_label"] = "Остановка..."

        if dev is not None and dev.online:
            if "direction_control" in dev.code_to_dp:
                self.transport.send_codes(dev, {"direction_control": "stop"})
            if silence_music and "seek" in dev.code_to_dp:
                self.transport.send_codes(dev, {"seek": True})

        if self._thread and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=2.0)

        with self._lock:
            self._state.update(
                {
                    "active": False,
                    "device_id": None,
                    "step_label": "",
                    "progress_pct": 0,
                    "started_at": None,
                }
            )
        if was_active and dev is not None:
            self._log("info", dev, "⏹ Танец остановлен")
        self._emit_update()
        return {"ok": True, "message": "Танец остановлен", "dance": self.status_dict()}

    def _sleep(self, sec: float) -> bool:
        """Sleep scaled seconds; returns True if stop was requested."""
        wait = sec * self.time_scale
        if wait <= 0:
            return self._stop_ev.is_set()
        return self._stop_ev.wait(wait)

    def _trigger_music(self, dev: VacuumDevice, pack_id: Optional[str]) -> None:
        if self.voicepack is None or "volume_set" not in dev.code_to_dp:
            return
        vp_cfg = self.voicepack.get_config()
        # Optional explicit track flash before dancing
        if pack_id and pack_id not in ("__current__", "") and "voice_data" in dev.code_to_dp:
            target_id = pack_id
            if target_id in ("__random_dj__", "__rotate__"):
                picked = self.voicepack.pick_next_pack()
                target_id = picked["id"] if picked else ""
            if target_id and target_id != vp_cfg.get("last_pack_id"):
                with self._lock:
                    self._state["step_label"] = "Загрузка трека в робота..."
                self._emit_update()
                self.voicepack.flash_pack(dev, self.transport, target_id)

        if self._stop_ev.is_set():
            return
        # Flip volume 100 <-> 99 to trigger volume.wav (hardlinked to full song!) without running suction motor!
        base_vol = max(2, min(100, int(vp_cfg.get("robot_volume", 100))))
        cur_vol = int(dev.state.get("volume_set") or base_vol)
        next_vol = (base_vol - 1) if cur_vol == base_vol else base_vol
        self.transport.send_codes(dev, {"volume_set": next_vol})

    def _run_worker(
        self,
        dev: VacuumDevice,
        preset: Dict[str, Any],
        with_music: bool,
        pack_id: Optional[str],
        loops: int,
        return_to_dock: bool,
    ) -> None:
        try:
            # Pause any ongoing cleaning before taking manual direction control
            if dev.is_cleaning and "pause" in dev.code_to_dp:
                self.transport.send_codes(dev, {"pause": True})
                if self._sleep(0.35):
                    return

            if with_music:
                self._trigger_music(dev, pack_id)
                if self._sleep(0.6):
                    return

            # Build full step list (auto step-off from charging dock so robot doesn't bump the base!)
            steps: List[ChoreoStep] = []
            if dev.status_code in ("charging", "charge_done"):
                steps.extend(DOCK_UNDOCK_STEPS)
            for _ in range(loops):
                steps.extend(preset["steps"])

            total = max(1, len(steps))
            for idx, (direction, hold_sec, label) in enumerate(steps):
                if self._stop_ev.is_set():
                    break
                with self._lock:
                    self._state["step_label"] = label
                    self._state["progress_pct"] = int((idx / total) * 100)
                self._emit_update()

                ok, _ = self.transport.send_codes(dev, {"direction_control": direction})
                if not ok:
                    self._log("warn", dev, f"Танец прерван: нет ответа на команду {direction}")
                    break
                if self._sleep(hold_sec):
                    break

            # Always stop motors cleanly
            self.transport.send_codes(dev, {"direction_control": "stop"})

            if not self._stop_ev.is_set():
                # Cut off leftover song cleanly after choreography ends
                if with_music and "seek" in dev.code_to_dp:
                    self.transport.send_codes(dev, {"seek": True})
                if return_to_dock and "switch_charge" in dev.code_to_dp:
                    self._sleep(0.5)
                    self.transport.send_codes(dev, {"switch_charge": True})
                self._log("info", dev, f"🏁 Танец «{preset['name']}» завершён!")
        finally:
            with self._lock:
                self._state.update(
                    {
                        "active": False,
                        "device_id": None,
                        "step_label": "",
                        "progress_pct": 0,
                        "started_at": None,
                    }
                )
            self._emit_update()

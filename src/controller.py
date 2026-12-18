"""Vacuum controller: state machine, reliable commands, reset_map, and watchdog."""
from __future__ import annotations

import json
import subprocess
import threading
import time
import urllib.request
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from src.config import ConfigStore, Settings
from src.dance import DanceEngine
from src.map_engine import (
    MapManager,
    encode_room_clean_0x14,
    encode_spot_clean_0x16,
    encode_virtual_area_0x1a,
    encode_virtual_wall_0x12,
    encode_zone_clean_0x28,
)
from src.media.player import MediaOrchestrator
from src.models import (
    ACTIVE_CLEANING_STATUSES,
    STATUS_LABELS,
    UNJAMMABLE_FAULT_CODES,
    UNSAFE_UNJAM_FAULT_CODES,
    VacuumDevice,
)
from src.transport.base import VacuumTransport
from src.transport.tuya_lan import TuyaLanTransport
from src.voicepack import VoicePackManager


class VacuumController:
    def __init__(
        self,
        settings: Settings,
        config_store: ConfigStore,
        transport: VacuumTransport,
        media: MediaOrchestrator,
        on_state_change: Optional[Callable[[], None]] = None,
        voicepack: Optional[VoicePackManager] = None,
        map_manager: Optional[MapManager] = None,
    ):
        self.settings = settings
        self.config_store = config_store
        self.transport = transport
        self.media = media
        self.on_state_change = on_state_change
        self.voicepack = voicepack
        self.map_manager = map_manager

        self.devices: Dict[str, VacuumDevice] = {}
        self._events_lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._watchdog_thread: Optional[threading.Thread] = None

        # Watchdog state-machine tracking (kept on self for deterministic unit testing)
        self._prev_online: Dict[str, bool] = {}
        self._prev_status: Dict[str, str] = {}
        self._prev_fault: Dict[str, int] = {}
        self._low_batt_alerted: set[str] = set()
        self._last_auto_scan: float = 0.0
        self._unjam_attempts: Dict[str, int] = {}
        self._last_unjam_ts: Dict[str, float] = {}

        # Continuous Randomizer DJ state per device (streams full songs back-to-back via DP 35 + DP 26!)
        self._dj_stops: Dict[str, threading.Event] = {}
        self._dj_lock = threading.Lock()
        self._unjam_locks: Dict[str, threading.Lock] = {}
        self._unjam_locks_guard = threading.Lock()

        self.dance = DanceEngine(
            transport=transport,
            voicepack=voicepack,
            on_update=self._notify_state_change,
            on_event=self.append_event,
        )

        self.load_devices()

    def load_devices(self) -> None:
        self.devices.clear()
        if not self.settings.devices_file.exists():
            return
        raw_list = json.loads(self.settings.devices_file.read_text(encoding="utf-8"))
        net_cache: Dict[str, Any] = {}
        if isinstance(self.transport, TuyaLanTransport):
            net_cache = self.transport.load_cache()
        elif hasattr(self.transport, "lan") and isinstance(self.transport.lan, TuyaLanTransport):
            net_cache = self.transport.lan.load_cache()

        for raw in raw_list:
            dev = VacuumDevice.from_tuya_record(raw, net_cache.get(raw["id"]))
            self.devices[dev.id] = dev
            self._prev_online[dev.id] = dev.online
            self._prev_status[dev.id] = dev.status_code
            self._prev_fault[dev.id] = int(dev.state.get("fault") or 0)

    def _notify_state_change(self) -> None:
        if self.on_state_change:
            try:
                self.on_state_change()
            except Exception:
                pass

    def append_event(self, level: str, dev_name: str, dev_id: str, message: str) -> Dict[str, Any]:
        evt = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "level": level,
            "device_name": dev_name,
            "device_id": dev_id,
            "message": message,
        }
        with self._events_lock:
            self.settings.events_file.parent.mkdir(parents=True, exist_ok=True)
            with self.settings.events_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(evt, ensure_ascii=False) + "\n")
        return evt

    def recent_events(self, limit: int = 60) -> List[Dict[str, Any]]:
        if not self.settings.events_file.exists():
            return []
        with self._events_lock:
            lines = self.settings.events_file.read_text(encoding="utf-8").splitlines()
        out: List[Dict[str, Any]] = []
        for line in lines[-limit:]:
            try:
                out.append(json.loads(line))
            except Exception:
                continue
        return list(reversed(out))

    def send_alert(self, title: str, message: str) -> None:
        cfg = self.config_store.load().get("notifications", {})
        if cfg.get("macos_enabled"):
            try:
                subprocess.Popen(
                    [
                        "osascript",
                        "-e",
                        "on run argv",
                        "-e",
                        "display notification (item 1 of argv) with title (item 2 of argv)",
                        "-e",
                        "end run",
                        "--",
                        str(message),
                        str(title),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                pass

        if cfg.get("telegram_enabled") and cfg.get("telegram_bot_token") and cfg.get("telegram_chat_id"):
            token = cfg["telegram_bot_token"].strip()
            chat_id = str(cfg["telegram_chat_id"]).strip()
            try:
                req = urllib.request.Request(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    data=json.dumps({"chat_id": chat_id, "text": f"{title}\n{message}"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                urllib.request.urlopen(req, timeout=5)
            except Exception:
                pass

    def discover(self) -> Dict[str, Any]:
        res = self.transport.discover(self.devices)
        for dev in self.devices.values():
            if dev.online and not self._prev_online.get(dev.id):
                self.append_event("info", dev.name, dev.id, f"Найден ({dev.transport_used}): {dev.ip or 'cloud'}")
                self._prev_online[dev.id] = True
                self._prev_status[dev.id] = dev.status_code
                self._prev_fault[dev.id] = int(dev.state.get("fault") or 0)
        self._last_auto_scan = time.time()
        self._notify_state_change()
        return res

    def poll_device(self, dev: VacuumDevice) -> bool:
        ok, dps, err = self.transport.poll_status(dev)
        if ok and dps is not None:
            dev.apply_dps(dps)
            dev.online = True
            dev.last_seen = time.time()
            dev.last_error = None
            dev.consecutive_failures = 0
            return True

        dev.last_error = err
        dev.consecutive_failures += 1
        if dev.consecutive_failures >= 2:
            dev.online = False
        return False

    def perform_action(
        self,
        dev_id: str,
        action: str,
        value: Any = None,
        source: str = "manual",
        verify_delay_sec: float = 3.0,
    ) -> Dict[str, Any]:
        dev = self.devices.get(dev_id)
        if not dev:
            return {"ok": False, "error": "Устройство не найдено"}

        if action == "refresh":
            ok = self.poll_device(dev)
            if not ok:
                self.discover()
                ok = self.poll_device(dev)
            self._notify_state_change()
            return {"ok": ok, "error": dev.last_error if not ok else None, "device": dev.to_dict()}

        if action == "start":
            if self.dance.status_dict().get("active"):
                self.dance.stop(dev, silence_music=False)
            return self.start_cleaning_reliable(
                dev, suction=value, source=source, verify_delay_sec=verify_delay_sec
            )

        if action == "pause":
            if self.dance.status_dict().get("active"):
                self.dance.stop(dev, silence_music=False)
            codes = {"pause": True} if "pause" in dev.code_to_dp else {"power_go": False, "mode": "standby"}
            ok, err = self.transport.send_codes(dev, codes)
            self.append_event("info" if ok else "error", dev.name, dev.id, f"Пауза ({source}): {'OK' if ok else err}")
            if ok:
                self._stop_dj_loop(dev.id)
                self._silence_robot_music(dev, delay_sec=1.2)
                self.media.on_cleaning_stopped(dev.id, play_finish_r2d2=False)
                self._prev_status[dev.id] = dev.status_code
            self._notify_state_change()
            return {"ok": ok, "error": err, "device": dev.to_dict()}

        if action == "stop":
            codes: Dict[str, Any] = {"power_go": False}
            if "standby" in dev.mode_options:
                codes["mode"] = "standby"
            ok, err = self.transport.send_codes(dev, codes)
            self.append_event("info" if ok else "error", dev.name, dev.id, f"Стоп ({source}): {'OK' if ok else err}")
            if ok:
                self._stop_dj_loop(dev.id)
                # Let the robot's built-in goto_charge.wav play its smooth 7s fade-out -> soft dock R2-D2!
                self.media.on_cleaning_stopped(dev.id, play_finish_r2d2=True)
                self._prev_status[dev.id] = dev.status_code
            self._notify_state_change()
            return {"ok": ok, "error": err, "device": dev.to_dict()}

        if action == "dock":
            if self.dance.status_dict().get("active"):
                self.dance.stop(dev, silence_music=False)
            if "switch_charge" in dev.code_to_dp:
                codes = {"switch_charge": True}
            elif "chargego" in dev.mode_options:
                codes = {"mode": "chargego", "power_go": True}
            else:
                return {"ok": False, "error": "Возврат на базу не поддерживается этой моделью"}
            ok, err = self.transport.send_codes(dev, codes)
            self.append_event("info" if ok else "error", dev.name, dev.id, f"Возврат на базу ({source}): {'OK' if ok else err}")
            if ok:
                self._stop_dj_loop(dev.id)
                # Let the robot's built-in goto_charge.wav play its smooth 7s fade-out -> soft dock R2-D2!
                self.media.on_cleaning_stopped(dev.id, play_finish_r2d2=True)
                self._prev_status[dev.id] = dev.status_code
            self._notify_state_change()
            return {"ok": ok, "error": err, "device": dev.to_dict()}

        if action == "seek":
            ok, err = self.transport.send_codes(dev, {"seek": True})
            self.append_event("info" if ok else "error", dev.name, dev.id, f"Поиск ({source}): {'OK' if ok else err}")
            self._notify_state_change()
            return {"ok": ok, "error": err, "device": dev.to_dict()}

        if action == "silence":
            if self.dance.status_dict().get("active"):
                self.dance.stop(dev, silence_music=False)
            self._stop_dj_loop(dev.id)
            ok = False
            err: Optional[str] = None
            # Mute speaker hardware immediately via DP 26=0 (without overwriting saved robot_volume!)
            # and send seek=True to interrupt any playing clip cleanly.
            if "volume_set" in dev.code_to_dp:
                ok_v, err_v = self.transport.send_codes(dev, {"volume_set": 0})
                ok = ok or ok_v
                err = err_v
            if "seek" in dev.code_to_dp:
                ok_s, err_s = self.transport.send_codes(dev, {"seek": True})
                ok = ok or ok_s
                if not ok:
                    err = err_s
            if not ok and err is None:
                err = "Команда отключения звука не поддерживается"
            self.append_event("info" if ok else "error", dev.name, dev.id, f"🔇 Стоп музыка ({source}): {'OK' if ok else err}")
            self._notify_state_change()
            return {"ok": ok, "error": err, "device": dev.to_dict()}

        if action == "empty_dust":
            if "dust_collection_switch" not in dev.code_to_dp:
                return {"ok": False, "error": "Станция самоочистки не поддерживается"}
            ok, err = self.transport.send_codes(dev, {"dust_collection_switch": True})
            self.append_event("info" if ok else "error", dev.name, dev.id, f"Выгрузка пыли ({source}): {'OK' if ok else err}")
            self._notify_state_change()
            return {"ok": ok, "error": err, "device": dev.to_dict()}

        if action == "reset_map":
            if "reset_map" not in dev.code_to_dp:
                return {"ok": False, "error": "Сброс карты не поддерживается этой моделью"}
            ok, err = self.transport.send_codes(dev, {"reset_map": True})
            msg = (
                "Старая карта сброшена! Поставь робота на новую базу и запусти уборку от базы, чтобы он запомнил новое положение."
                if ok
                else f"Ошибка сброса карты: {err}"
            )
            self.append_event("warn" if ok else "error", dev.name, dev.id, msg)
            self._notify_state_change()
            return {"ok": ok, "message": msg if ok else None, "error": None if ok else err, "device": dev.to_dict()}

        if action == "suction":
            if value not in dev.suction_options:
                return {"ok": False, "error": f"Доступные режимы: {dev.suction_options}"}
            ok, err = self.transport.send_codes(dev, {"suction": value})
            self.append_event("info" if ok else "error", dev.name, dev.id, f"Мощность -> {value}: {'OK' if ok else err}")
            self._notify_state_change()
            return {"ok": ok, "error": err, "device": dev.to_dict()}

        if action == "cistern":
            if value not in dev.cistern_options:
                return {"ok": False, "error": f"Доступные режимы воды: {dev.cistern_options}"}
            ok, err = self.transport.send_codes(dev, {"cistern": value})
            self.append_event("info" if ok else "error", dev.name, dev.id, f"Вода -> {value}: {'OK' if ok else err}")
            self._notify_state_change()
            return {"ok": ok, "error": err, "device": dev.to_dict()}

        if action == "volume":
            if "volume_set" not in dev.code_to_dp:
                return {"ok": False, "error": "Громкость не поддерживается этой моделью"}
            try:
                vol = max(0, min(100, int(value)))
            except (TypeError, ValueError):
                return {"ok": False, "error": "Громкость должна быть числом 0..100"}
            if self.voicepack:
                self.voicepack.update_config({"robot_volume": vol})

            # IMPORTANT: On D60S MAX, sending DP 26 triggers volume.wav (which is hardlinked to the full song in DJ packs!).
            # When the robot is parked/charging (not cleaning/dancing), save the target volume for the next clean
            # instead of firing DP 26 and blasting music on the charging dock (except vol==0 which safely mutes).
            is_active = dev.is_cleaning or bool(self.dance.status_dict().get("active"))
            if is_active or vol == 0:
                ok, err = self.transport.send_codes(dev, {"volume_set": vol})
                msg = f"Громкость динамика -> {vol}%: {'OK' if ok else err}"
                self.append_event("info" if ok else "error", dev.name, dev.id, msg)
                self._notify_state_change()
                return {"ok": ok, "message": f"Громкость {vol}%" if ok else None, "error": err, "device": dev.to_dict()}

            msg = f"Громкость {vol}% сохранена (применится при старте уборки)"
            self.append_event("info", dev.name, dev.id, msg)
            self._notify_state_change()
            return {"ok": True, "message": msg, "error": None, "device": dev.to_dict()}

        if action == "direction":
            if "direction_control" not in dev.code_to_dp:
                return {"ok": False, "error": "Ручное управление движением не поддерживается"}
            direction = str(value or "stop")
            valid_dirs = dev.direction_options or ["backward", "turn_left", "turn_right", "stop"]
            if direction not in valid_dirs:
                return {"ok": False, "error": f"Доступные направления: {valid_dirs}"}
            ok, err = self.transport.send_codes(dev, {"direction_control": direction})
            self.append_event("info" if ok else "error", dev.name, dev.id, f"Движение -> {direction}: {'OK' if ok else err}")
            self._notify_state_change()
            return {"ok": ok, "error": err, "device": dev.to_dict()}

        if action == "unjam":
            unjam_cfg = self.config_store.load().get("unjam", {})
            resume = bool(value) if isinstance(value, bool) else bool(unjam_cfg.get("resume_after", True))
            return self.unjam_robot(dev, source=source, resume_after=resume)

        return {"ok": False, "error": f"Неизвестная команда: {action}"}

    def _unjam_lock_for(self, dev_id: str) -> threading.Lock:
        with self._unjam_locks_guard:
            if dev_id not in self._unjam_locks:
                self._unjam_locks[dev_id] = threading.Lock()
            return self._unjam_locks[dev_id]

    def unjam_robot(
        self,
        dev: VacuumDevice,
        source: str = "manual",
        resume_after: bool = True,
        pulse_sec: float = 0.55,
    ) -> Dict[str, Any]:
        """Stop forward drive, reverse out of tangle/obstacle, turn away, and optionally resume cleaning."""
        if "direction_control" not in dev.code_to_dp:
            return {"ok": False, "error": "Модель не поддерживает ручной реверс (DP direction_control)"}

        lock = self._unjam_lock_for(dev.id)
        if not lock.acquire(blocking=False):
            return {"ok": False, "error": "Вытаскивание уже выполняется для этого робота"}
        try:
            return self._unjam_robot_locked(dev, source=source, resume_after=resume_after, pulse_sec=pulse_sec)
        finally:
            lock.release()

    def _unjam_robot_locked(
        self,
        dev: VacuumDevice,
        source: str = "manual",
        resume_after: bool = True,
        pulse_sec: float = 0.55,
    ) -> Dict[str, Any]:
        fault_codes = {f["code"] for f in dev.faults}
        unsafe = fault_codes & UNSAFE_UNJAM_FAULT_CODES
        if unsafe:
            msg = f"Отмена авто-реверса ради безопасности (ошибки: {', '.join(sorted(unsafe))})"
            self.append_event("warn", dev.name, dev.id, msg)
            self._notify_state_change()
            return {"ok": False, "error": msg, "device": dev.to_dict()}

        unjam_cfg = self.config_store.load().get("unjam", {})
        pulses = max(1, min(6, int(unjam_cfg.get("reverse_pulses", 3))))
        attempt_num = self._unjam_attempts.get(dev.id, 0) + 1
        self._unjam_attempts[dev.id] = attempt_num
        self._last_unjam_ts[dev.id] = time.time()

        # Alternate left/right escape turn across attempts
        turn_cmd = "turn_left" if (attempt_num % 2 == 1) else "turn_right"

        # 1) Immediately stop driving forward into the cable/sock
        if "pause" in dev.code_to_dp:
            self.transport.send_codes(dev, {"pause": True})
        self.transport.send_codes(dev, {"direction_control": "stop"})
        if pulse_sec > 0:
            time.sleep(min(0.25, pulse_sec))

        # 2) Back up in steady pulses so roller/wheels release the obstacle
        ok_rev = False
        last_err: Optional[str] = None
        for _ in range(pulses):
            ok, err = self.transport.send_codes(dev, {"direction_control": "backward"})
            if ok:
                ok_rev = True
            else:
                last_err = err
            if pulse_sec > 0:
                time.sleep(pulse_sec)
        self.transport.send_codes(dev, {"direction_control": "stop"})

        # 3) Turn away from the obstacle + short extra pull-back
        if ok_rev:
            self.transport.send_codes(dev, {"direction_control": turn_cmd})
            if pulse_sec > 0:
                time.sleep(pulse_sec * 1.2)
            self.transport.send_codes(dev, {"direction_control": "backward"})
            if pulse_sec > 0:
                time.sleep(pulse_sec * 0.7)
            self.transport.send_codes(dev, {"direction_control": "stop"})

        self.poll_device(dev)
        remaining_unjammable = {f["code"] for f in dev.faults} & UNJAMMABLE_FAULT_CODES
        resumed = False

        if ok_rev and resume_after and not remaining_unjammable and not ({f["code"] for f in dev.faults} & UNSAFE_UNJAM_FAULT_CODES):
            cmd: Dict[str, Any] = {"power_go": True}
            if "pause" in dev.code_to_dp:
                cmd["pause"] = False
            ok_go, _ = self.transport.send_codes(dev, cmd)
            resumed = bool(ok_go)

        if not ok_rev:
            msg = f"Не удалось выполнить реверс ({source}): {last_err}"
            self.append_event("error", dev.name, dev.id, msg)
            self._notify_state_change()
            return {"ok": False, "error": msg, "device": dev.to_dict()}

        turn_ru = "влево" if turn_cmd == "turn_left" else "вправо"
        status_note = "→ продолжаю уборку" if resumed else (
            f"→ ошибка осталась ({', '.join(sorted(remaining_unjammable))})" if remaining_unjammable else "→ освобождён"
        )
        msg = f"↩ Вытаскивание ({source}, попытка {attempt_num}): отъезд назад + разворот {turn_ru} {status_note}"
        self.append_event("info" if not remaining_unjammable else "warn", dev.name, dev.id, msg)
        self._notify_state_change()
        return {
            "ok": True,
            "message": msg,
            "attempt": attempt_num,
            "turn": turn_cmd,
            "resumed": resumed,
            "remaining_faults": sorted(remaining_unjammable),
            "device": dev.to_dict(),
        }

    def start_cleaning_reliable(
        self,
        dev: VacuumDevice,
        suction: Optional[str] = None,
        source: str = "manual",
        allow_queue: bool = False,
        verify_delay_sec: float = 3.0,
    ) -> Dict[str, Any]:
        """Start cleaning with rediscovery, wake-up, verification retries, and R2-D2 + Rock trigger."""
        if not dev.online:
            if not self.poll_device(dev):
                self.discover()

        if not dev.online:
            msg = f"Робот офлайн — запуск ({source}) не удался"
            self.append_event("warn", dev.name, dev.id, msg)
            if allow_queue:
                dev.pending_retry = {
                    "suction": suction,
                    "source": source,
                    "expires_at": time.time() + 7200,
                }
                self.append_event("info", dev.name, dev.id, "Поставлен в очередь дозапуска (до 2 часов)")
            self.send_alert(f"{dev.name}: не удалось запустить уборку", msg)
            self._notify_state_change()
            return {"ok": False, "error": msg, "device": dev.to_dict()}

        # Auto-rotate & flash R2-D2 + Rock voice pack directly to robot's built-in speaker before starting!
        initial_track_dur: float = 0.0
        if self.voicepack is not None:
            vp_res = self.voicepack.prepare_for_cleaning(dev, self.transport)
            if not vp_res.get("skipped"):
                if vp_res.get("ok"):
                    pack_label = vp_res.get("pack_name") or vp_res.get("pack_id") or ""
                    initial_track_dur = float(vp_res.get("duration_sec") or 0.0)
                    note = "уже в памяти" if vp_res.get("reused") else "залит в динамик робота"
                    self.append_event("info", dev.name, dev.id, f"🎵 Трек «{pack_label}» ({note})")
                else:
                    self.append_event(
                        "warn",
                        dev.name,
                        dev.id,
                        f"Не удалось обновить трек в динамике ({vp_res.get('error')}) — запускаю уборку с текущим",
                    )

        last_err = ""
        for attempt in range(1, 4):
            if "power" in dev.code_to_dp and not dev.state.get("power"):
                self.transport.send_codes(dev, {"power": True})
                if verify_delay_sec > 0:
                    time.sleep(min(0.6, verify_delay_sec))

            cmd: Dict[str, Any] = {}
            if "power" in dev.code_to_dp:
                cmd["power"] = True
            if "mode" in dev.code_to_dp and "smart" in dev.mode_options:
                cmd["mode"] = "smart"
            cmd["power_go"] = True
            if "pause" in dev.code_to_dp and dev.state.get("pause"):
                cmd["pause"] = False
            if suction and suction in dev.suction_options:
                cmd["suction"] = suction

            ok, err = self.transport.send_codes(dev, cmd)
            if not ok:
                last_err = err or "ошибка отправки"
                if verify_delay_sec > 0:
                    time.sleep(min(1.5, verify_delay_sec))
                continue

            if verify_delay_sec > 0:
                time.sleep(verify_delay_sec)
            self.poll_device(dev)

            cur = dev.status_code
            if cur in ACTIVE_CLEANING_STATUSES or dev.state.get("power_go") is True:
                dev.pending_retry = None
                self._prev_status[dev.id] = cur
                msg = f"Уборка запущена ({source}, попытка {attempt}, статус: {STATUS_LABELS.get(cur, cur)})"
                self.append_event("info", dev.name, dev.id, msg)
                self.media.on_cleaning_started(dev.id)
                if initial_track_dur > 30.0:
                    self._start_dj_loop(dev, initial_track_dur)
                self._notify_state_change()
                return {"ok": True, "message": msg, "device": dev.to_dict()}

            last_err = f"Попытка {attempt}: робот остался в статусе '{cur}'"

        msg = f"Не удалось подтвердить старт уборки ({source}): {last_err}"
        self.append_event("error", dev.name, dev.id, msg)
        self.send_alert(f"{dev.name}: сбой запуска уборки", msg)
        self._notify_state_change()
        return {"ok": False, "error": msg, "device": dev.to_dict()}

    # ---------- Watchdog State Machine ----------

    def step_watchdog_once(self) -> None:
        """Single deterministic watchdog tick (used by background thread and unit tests)."""
        any_offline = False
        changed = False

        for dev in self.devices.values():
            prev_on = self._prev_online.get(dev.id, False)
            prev_st = self._prev_status.get(dev.id, dev.status_code)
            prev_flt = self._prev_fault.get(dev.id, 0)

            self.poll_device(dev)
            now_on = dev.online
            if not now_on:
                any_offline = True

            if prev_on and not now_on:
                msg = f"Потеряна связь ({dev.last_error or 'нет ответа'}). Последний заряд: {dev.battery}%"
                self.append_event("error", dev.name, dev.id, msg)
                self.send_alert(f"{dev.name}: офлайн!", msg)
                self.media.on_cleaning_stopped(dev.id, play_finish_r2d2=False)
                changed = True
            elif not prev_on and now_on:
                msg = f"Вернулся онлайн ({dev.ip or dev.transport_used}), заряд {dev.battery}%"
                self.append_event("info", dev.name, dev.id, msg)
                self.send_alert(f"{dev.name}: снова онлайн", msg)
                changed = True
            self._prev_online[dev.id] = now_on

            if not now_on:
                continue

            # Status transition -> trigger R2-D2 & American Rock!
            cur_st = dev.status_code
            was_cleaning = prev_st in ACTIVE_CLEANING_STATUSES
            is_cleaning = cur_st in ACTIVE_CLEANING_STATUSES

            if cur_st != prev_st:
                self.append_event(
                    "info",
                    dev.name,
                    dev.id,
                    f"Статус: {STATUS_LABELS.get(prev_st, prev_st)} → {STATUS_LABELS.get(cur_st, cur_st)}",
                )
                if is_cleaning and not was_cleaning:
                    self.media.on_cleaning_started(dev.id)
                elif was_cleaning and not is_cleaning:
                    # Finished or returning to dock -> stop DJ immediately.
                    # During goto_charge, let goto_charge.wav smoothly fade out music; only force-interrupt on pause/standby.
                    self._stop_dj_loop(dev.id)
                    if cur_st != "goto_charge":
                        self._silence_robot_music(dev, delay_sec=1.2 if self.settings.poll_interval_active_sec > 0 else 0.0)
                    self.media.on_cleaning_stopped(dev.id, play_finish_r2d2=True)
                elif cur_st in ("charging", "charge_done") and prev_st == "goto_charge":
                    self._stop_dj_loop(dev.id)
                if cur_st in ("charging", "charge_done", "standby"):
                    self._unjam_attempts[dev.id] = 0
                self._prev_status[dev.id] = cur_st
                changed = True

            # Fault transition + Auto-Unjam rescue when tangled/stuck!
            cur_flt = int(dev.state.get("fault") or 0)
            if cur_flt != prev_flt:
                if cur_flt:
                    txt = "; ".join(f["text"] for f in dev.faults)
                    self.append_event("error", dev.name, dev.id, f"Ошибка робота: {txt}")
                    self.send_alert(f"{dev.name}: ошибка!", txt)
                    self.media.on_device_error(dev.id)
                else:
                    self.append_event("info", dev.name, dev.id, "Ошибки робота сброшены")
                self._prev_fault[dev.id] = cur_flt
                changed = True

            if cur_flt and "direction_control" in dev.code_to_dp:
                unjam_cfg = self.config_store.load().get("unjam", {})
                fault_codes = {f["code"] for f in dev.faults}
                can_unjam = bool(fault_codes & UNJAMMABLE_FAULT_CODES) and not (fault_codes & UNSAFE_UNJAM_FAULT_CODES)
                max_att = int(unjam_cfg.get("max_attempts", 3))
                cooldown = float(unjam_cfg.get("cooldown_sec", 12))
                since_last = time.time() - self._last_unjam_ts.get(dev.id, 0.0)
                if (
                    unjam_cfg.get("enabled", True)
                    and can_unjam
                    and self._unjam_attempts.get(dev.id, 0) < max_att
                    and since_last >= cooldown
                ):
                    self.unjam_robot(
                        dev,
                        source="auto_watchdog",
                        resume_after=bool(unjam_cfg.get("resume_after", True)),
                        pulse_sec=0.55 if self.settings.poll_interval_active_sec > 0 else 0.0,
                    )
                    changed = True

            # Low battery off dock
            batt = dev.battery
            if batt is not None and batt <= 15 and cur_st not in ("charging", "charge_done"):
                if dev.id not in self._low_batt_alerted:
                    msg = f"Низкий заряд ({batt}%) и не на зарядке ({STATUS_LABELS.get(cur_st, cur_st)})"
                    self.append_event("warn", dev.name, dev.id, msg)
                    self.send_alert(f"{dev.name}: садится батарея!", msg)
                    self._low_batt_alerted.add(dev.id)
                    changed = True
            elif batt is not None and batt > 25:
                self._low_batt_alerted.discard(dev.id)

            # Queued schedule retry when robot comes back online with enough charge
            pending = dev.pending_retry
            if pending:
                if time.time() > pending["expires_at"]:
                    dev.pending_retry = None
                    self.append_event("warn", dev.name, dev.id, "Отложенный запуск по расписанию истёк")
                    changed = True
                elif batt is None or batt >= 30:
                    dev.pending_retry = None
                    self.start_cleaning_reliable(
                        dev, suction=pending.get("suction"), source="schedule_retry", verify_delay_sec=2.0
                    )
                    changed = True

        if any_offline and (time.time() - self._last_auto_scan > self.settings.auto_rescan_sec):
            self.discover()
            changed = True

        if changed:
            self._notify_state_change()

    def start_watchdog(self) -> None:
        if self._watchdog_thread and self._watchdog_thread.is_alive():
            return
        self._stop_ev.clear()
        self._watchdog_thread = threading.Thread(target=self._watchdog_loop, name="vacuum-watchdog", daemon=True)
        self._watchdog_thread.start()

    def stop_watchdog(self) -> None:
        self._stop_ev.set()
        self.dance.stop(silence_music=False)
        with self._dj_lock:
            for ev in self._dj_stops.values():
                ev.set()

    # ---------- Continuous Randomizer DJ Engine (Full Songs Back-to-Back on Robot Speaker!) ----------

    def _stop_dj_loop(self, dev_id: str) -> None:
        with self._dj_lock:
            ev = self._dj_stops.pop(dev_id, None)
            if ev:
                ev.set()

    def _silence_robot_music(self, dev: VacuumDevice, delay_sec: float = 1.2) -> None:
        """Interrupt any still-playing long music track on dock/pause using a short 0.5s R2-D2 seek chirp.

        Note: NEVER use volume_set=0 here because DP 26 triggers volume.wav (which is linked to music in DJ mode)!
        Sending DP 11 (seek -> short 0.5s find_me.wav) immediately interrupts the single-channel audio player.
        """
        if self.voicepack is None or "seek" not in dev.code_to_dp:
            return
        if not self.voicepack.get_config().get("enabled", True):
            return

        def _do_interrupt() -> None:
            if delay_sec > 0 and self._stop_ev.wait(delay_sec):
                return
            if not dev.is_cleaning:
                self.transport.send_codes(dev, {"seek": True})

        if delay_sec <= 0:
            _do_interrupt()
        else:
            threading.Thread(target=_do_interrupt, name=f"mute-{dev.id[:8]}", daemon=True).start()

    def _start_dj_loop(self, dev: VacuumDevice, initial_duration_sec: float) -> None:
        if self.voicepack is None or "voice_data" not in dev.code_to_dp or "volume_set" not in dev.code_to_dp:
            return
        vp_cfg = self.voicepack.get_config()
        if not vp_cfg.get("enabled", True) or not vp_cfg.get("dj_continuous", True):
            return
        if vp_cfg.get("selected_pack_id", "__random_dj__") not in ("__random_dj__", "__rotate__"):
            return
        music_packs = [p for p in self.voicepack.list_packs() if p.get("has_music", True)]
        if len(music_packs) < 1:
            return

        self._stop_dj_loop(dev.id)
        stop_ev = threading.Event()
        with self._dj_lock:
            self._dj_stops[dev.id] = stop_ev

        def _dj_worker() -> None:
            cur_dur = max(45.0, float(initial_duration_sec))
            while not stop_ev.is_set() and not self._stop_ev.is_set():
                # Pre-flash next random song ~26s before current full song ends
                pre_wait = max(15.0, cur_dur - 26.0)
                if stop_ev.wait(pre_wait):
                    break
                if not dev.online or not dev.is_cleaning:
                    break

                nxt = self.voicepack.pick_next_pack() if self.voicepack else None
                if not nxt:
                    break

                t_flash_start = time.time()
                res = self.voicepack.flash_pack(dev, self.transport, nxt["id"])
                if not res.get("ok"):
                    self.append_event("warn", dev.name, dev.id, f"🎧 DJ: не удалось подгрузить «{nxt['name']}»: {res.get('error')}")
                    if stop_ev.wait(30.0):
                        break
                    continue

                # Wait remaining seconds until current song finishes so transition is seamless
                elapsed_flash = time.time() - t_flash_start
                rem = max(0.5, 25.0 - elapsed_flash)
                if stop_ev.wait(rem):
                    break
                if not dev.online or not dev.is_cleaning:
                    break

                # Flip volume 99 <-> 100 (or target_vol <-> target_vol-1) to trigger next full song without stopping!
                base_vol = max(2, min(100, int(self.voicepack.get_config().get("robot_volume", 100))))
                cur_vol = int(dev.state.get("volume_set") or base_vol)
                next_vol = (base_vol - 1) if cur_vol == base_vol else base_vol
                ok_v, _ = self.transport.send_codes(dev, {"volume_set": next_vol})
                if ok_v:
                    self.append_event("info", dev.name, dev.id, f"🎧 DJ на ходу → «{nxt['name']}» ({int(nxt.get('duration_sec') or 200)}с)")
                    self._notify_state_change()
                cur_dur = max(45.0, float(nxt.get("duration_sec") or 200.0))

        t = threading.Thread(target=_dj_worker, name=f"dj-{dev.id[:8]}", daemon=True)
        t.start()

    # ---------- 100% Local LAN Map & Zone Control (DP 15 command_trans) ----------

    def _map_origin(self, dev_id: str) -> tuple:
        if self.map_manager:
            cached = self.map_manager.load_cached_map(dev_id)
            if cached:
                return float(cached.get("origin_x") or 0.0), float(cached.get("origin_y") or 0.0)
        return (0.0, 0.0)

    def clean_zones(self, dev_id: str, zones: List[List[List[float]]], clean_times: int = 1) -> Dict[str, Any]:
        dev = self.devices.get(dev_id)
        if not dev:
            return {"ok": False, "error": "Устройство не найдено"}
        if "command_trans" not in dev.code_to_dp:
            return {"ok": False, "error": "Уборка зон (DP 15) не поддерживается этой моделью"}
        if not zones:
            return {"ok": False, "error": "Нарисуй хотя бы одну зону на карте"}

        origin = self._map_origin(dev_id)
        try:
            poly_zones = [[(float(pt[0]), float(pt[1])) for pt in z] for z in zones]
            payload_b64 = encode_zone_clean_0x28(poly_zones, origin=origin, clean_times=clean_times, version="0")
        except (ValueError, TypeError, IndexError) as exc:
            return {"ok": False, "error": f"Некорректные координаты зоны: {exc}"}

        initial_track_dur: float = 0.0
        if self.voicepack is not None:
            vp_res = self.voicepack.prepare_for_cleaning(dev, self.transport)
            if not vp_res.get("skipped") and vp_res.get("ok"):
                initial_track_dur = float(vp_res.get("duration_sec") or 0.0)

        ok1, err1 = self.transport.send_codes(dev, {"command_trans": payload_b64})
        if not ok1:
            return {"ok": False, "error": f"Ошибка отправки зоны (DP 15): {err1}"}

        cmd: Dict[str, Any] = {"power_go": True}
        if "part" in dev.mode_options:
            cmd["mode"] = "part"
        ok2, err2 = self.transport.send_codes(dev, cmd)
        if ok2:
            self.media.on_cleaning_started(dev.id)
            if initial_track_dur > 30.0:
                self._start_dj_loop(dev, initial_track_dur)
        msg = f"🗺️ Локальная уборка зоны ({len(zones)} зон, {clean_times}×): {'OK' if ok2 else err2}"
        self.append_event("info" if ok2 else "error", dev.name, dev.id, msg)
        self._notify_state_change()
        return {"ok": ok2, "message": msg if ok2 else None, "error": None if ok2 else err2, "device": dev.to_dict()}

    def clean_rooms(self, dev_id: str, room_ids: List[int], clean_times: int = 1) -> Dict[str, Any]:
        dev = self.devices.get(dev_id)
        if not dev:
            return {"ok": False, "error": "Устройство не найдено"}
        if "command_trans" not in dev.code_to_dp:
            return {"ok": False, "error": "Уборка комнат (DP 15) не поддерживается этой моделью"}
        if not room_ids:
            return {"ok": False, "error": "Выбери хотя бы одну комнату на карте"}

        try:
            payload_b64 = encode_room_clean_0x14(room_ids, clean_times=clean_times, version="0")
        except (ValueError, TypeError) as exc:
            return {"ok": False, "error": f"Некорректный список комнат: {exc}"}

        initial_track_dur: float = 0.0
        if self.voicepack is not None:
            vp_res = self.voicepack.prepare_for_cleaning(dev, self.transport)
            if not vp_res.get("skipped") and vp_res.get("ok"):
                initial_track_dur = float(vp_res.get("duration_sec") or 0.0)

        ok1, err1 = self.transport.send_codes(dev, {"command_trans": payload_b64})
        if not ok1:
            return {"ok": False, "error": f"Ошибка отправки комнат (DP 15): {err1}"}

        cmd: Dict[str, Any] = {"power_go": True}
        if "zone" in dev.mode_options:
            cmd["mode"] = "zone"
        ok2, err2 = self.transport.send_codes(dev, cmd)
        if ok2:
            self.media.on_cleaning_started(dev.id)
            if initial_track_dur > 30.0:
                self._start_dj_loop(dev, initial_track_dur)
        msg = f"🗺️ Локальная уборка комнат {room_ids} ({clean_times}×): {'OK' if ok2 else err2}"
        self.append_event("info" if ok2 else "error", dev.name, dev.id, msg)
        self._notify_state_change()
        return {"ok": ok2, "message": msg if ok2 else None, "error": None if ok2 else err2, "device": dev.to_dict()}

    def goto_spot(self, dev_id: str, x: float, y: float) -> Dict[str, Any]:
        dev = self.devices.get(dev_id)
        if not dev:
            return {"ok": False, "error": "Устройство не найдено"}
        if "command_trans" not in dev.code_to_dp:
            return {"ok": False, "error": "Отправка в точку (DP 15) не поддерживается этой моделью"}

        origin = self._map_origin(dev_id)
        payload_b64 = encode_spot_clean_0x16((float(x), float(y)), origin=origin, version="0")
        ok1, err1 = self.transport.send_codes(dev, {"command_trans": payload_b64})
        if not ok1:
            return {"ok": False, "error": f"Ошибка отправки точки (DP 15): {err1}"}

        cmd: Dict[str, Any] = {"power_go": True}
        if "pose" in dev.mode_options:
            cmd["mode"] = "pose"
        ok2, err2 = self.transport.send_codes(dev, cmd)
        msg = f"📍 Едет в точку ({x:.1f}, {y:.1f}) локально: {'OK' if ok2 else err2}"
        self.append_event("info" if ok2 else "error", dev.name, dev.id, msg)
        self._notify_state_change()
        return {"ok": ok2, "message": msg if ok2 else None, "error": None if ok2 else err2, "device": dev.to_dict()}

    def set_virtual_areas(self, dev_id: str, areas: List[Dict[str, Any]]) -> Dict[str, Any]:
        dev = self.devices.get(dev_id)
        if not dev:
            return {"ok": False, "error": "Устройство не найдено"}
        if "command_trans" not in dev.code_to_dp:
            return {"ok": False, "error": "Запретные зоны (DP 15) не поддерживаются этой моделью"}
        origin = self._map_origin(dev_id)
        try:
            payload_b64 = encode_virtual_area_0x1a(areas, origin=origin, version="0")
        except (ValueError, TypeError, IndexError) as exc:
            return {"ok": False, "error": f"Некорректные запретные зоны: {exc}"}
        ok, err = self.transport.send_codes(dev, {"command_trans": payload_b64})
        msg = f"🚫 Запретные зоны ({len(areas)} шт.) сохранены в роботе локально: {'OK' if ok else err}"
        self.append_event("info" if ok else "error", dev.name, dev.id, msg)
        self._notify_state_change()
        return {"ok": ok, "message": msg if ok else None, "error": None if ok else err}

    def set_virtual_walls(self, dev_id: str, walls: List[List[List[float]]]) -> Dict[str, Any]:
        dev = self.devices.get(dev_id)
        if not dev:
            return {"ok": False, "error": "Устройство не найдено"}
        if "command_trans" not in dev.code_to_dp:
            return {"ok": False, "error": "Виртуальные стены (DP 15) не поддерживаются этой моделью"}
        origin = self._map_origin(dev_id)
        try:
            seg_walls = [[(float(pt[0]), float(pt[1])) for pt in w] for w in walls]
            payload_b64 = encode_virtual_wall_0x12(seg_walls, origin=origin, version="0")
        except (ValueError, TypeError, IndexError) as exc:
            return {"ok": False, "error": f"Некорректные виртуальные стены: {exc}"}
        ok, err = self.transport.send_codes(dev, {"command_trans": payload_b64})
        msg = f"🧱 Виртуальные стены ({len(walls)} шт.) сохранены в роботе локально: {'OK' if ok else err}"
        self.append_event("info" if ok else "error", dev.name, dev.id, msg)
        self._notify_state_change()
        return {"ok": ok, "message": msg if ok else None, "error": None if ok else err}

    def _watchdog_loop(self) -> None:
        self.discover()
        while not self._stop_ev.is_set():
            any_cleaning = any(d.is_cleaning for d in self.devices.values())
            wait_sec = (
                self.settings.poll_interval_active_sec if any_cleaning else self.settings.poll_interval_idle_sec
            )
            self._stop_ev.wait(wait_sec)
            if self._stop_ev.is_set():
                break
            try:
                self.step_watchdog_once()
            except Exception:
                pass

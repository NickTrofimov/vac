"""Persistent sleep-proof wall-clock cleaning schedule engine.

Unlike APScheduler's long monotonic Event.wait(86400) — which freezes during macOS sleep
and drifts hours behind wall-clock time — this scheduler checks real wall-clock datetime.now()
every 10 seconds, survives sleep/wake cleanly, catches up brief wakes (<= 15 min),
and never double-fires on the same calendar day.
"""
from __future__ import annotations

import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from src.config import ConfigStore
from src.controller import VacuumController

VALID_DAYS = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
DAY_TO_WEEKDAY = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
WEEKDAY_TO_DAY = {v: k for k, v in DAY_TO_WEEKDAY.items()}


def _parse_hhmm(time_str: str) -> Optional[tuple]:
    try:
        h_s, m_s = str(time_str).strip().split(":")
        hour, minute = int(h_s), int(m_s)
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute
    except Exception:
        pass
    return None


def compute_next_run(sched: Dict[str, Any], now: Optional[datetime] = None) -> Optional[datetime]:
    """Compute the next future wall-clock run datetime for a schedule."""
    if not sched.get("enabled", True):
        return None
    days = {d for d in (sched.get("days") or []) if d in VALID_DAYS}
    if not days:
        return None
    hm = _parse_hhmm(sched.get("time", ""))
    if hm is None:
        return None
    hour, minute = hm

    ref = now or datetime.now().astimezone()
    last_fired = str(sched.get("last_fired_date") or "")
    for offset in range(0, 8):
        cand_date = (ref + timedelta(days=offset)).date()
        day_code = WEEKDAY_TO_DAY[cand_date.weekday()]
        if day_code not in days:
            continue
        cand_dt = ref.replace(
            year=cand_date.year,
            month=cand_date.month,
            day=cand_date.day,
            hour=hour,
            minute=minute,
            second=0,
            microsecond=0,
        )
        if cand_date.isoformat() == last_fired:
            continue
        if cand_dt > ref:
            return cand_dt
    return None


class CleaningScheduler:
    def __init__(
        self,
        config_store: ConfigStore,
        controller: VacuumController,
        tick_interval_sec: float = 10.0,
        catchup_grace_sec: float = 900.0,
        now_fn: Optional[Callable[[], datetime]] = None,
    ):
        self.config_store = config_store
        self.controller = controller
        self.tick_interval_sec = max(0.5, float(tick_interval_sec))
        self.catchup_grace_sec = max(60.0, float(catchup_grace_sec))
        self._now_fn = now_fn or (lambda: datetime.now().astimezone())

        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._started_at: Optional[datetime] = None
        self._fired_today: Dict[str, str] = {}
        self._missed_logged: Dict[str, str] = {}

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop_ev.clear()
            self._started_at = self._now_fn()
            self._thread = threading.Thread(target=self._loop, name="cleaning-scheduler", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop_ev.set()
        t = self._thread
        if t and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=2.0)

    def reload_jobs(self) -> None:
        """No-op kept for API compatibility — schedules are read live from ConfigStore each tick."""
        return None

    def _loop(self) -> None:
        while not self._stop_ev.is_set():
            try:
                self.tick_once()
            except Exception:
                pass
            self._stop_ev.wait(self.tick_interval_sec)

    def _execute_schedule(self, schedule_id: str, device_id: str, suction: Optional[str]) -> None:
        dev = self.controller.devices.get(device_id)
        if not dev:
            return
        self.controller.append_event("info", dev.name, dev.id, f"Запуск по графику ({schedule_id})")
        self.controller.start_cleaning_reliable(
            dev,
            suction=suction or None,
            source=f"schedule:{schedule_id}",
            allow_queue=True,
        )

    def _mark_fired(self, schedule_id: str, today_iso: str) -> None:
        self._fired_today[schedule_id] = today_iso

        def _mut(cfg: Dict[str, Any]) -> None:
            for s in cfg.get("schedules", []):
                if s.get("id") == schedule_id:
                    s["last_fired_date"] = today_iso
                    return

        self.config_store.update(_mut)

    def tick_once(self, now: Optional[datetime] = None, run_async: bool = True) -> List[str]:
        """Evaluate all schedules against real wall-clock time; returns IDs triggered on this tick."""
        cur = now or self._now_fn()
        today_iso = cur.date().isoformat()
        day_code = WEEKDAY_TO_DAY[cur.weekday()]
        cfg = self.config_store.load()
        triggered: List[str] = []

        for sched in cfg.get("schedules", []):
            if not sched.get("enabled", True):
                continue
            sid = str(sched.get("id") or "")
            if not sid:
                continue
            days = {d for d in (sched.get("days") or []) if d in VALID_DAYS}
            if day_code not in days:
                continue
            hm = _parse_hhmm(sched.get("time", ""))
            if hm is None:
                continue
            hour, minute = hm

            # Already fired today?
            if self._fired_today.get(sid) == today_iso or sched.get("last_fired_date") == today_iso:
                self._fired_today[sid] = today_iso
                continue

            scheduled_dt = cur.replace(hour=hour, minute=minute, second=0, microsecond=0)
            delta_sec = (cur - scheduled_dt).total_seconds()
            if delta_sec < 0:
                continue

            # Never fire retroactively for a schedule created AFTER today's target minute
            created_ts = sched.get("created_at")
            if isinstance(created_ts, (int, float)) and created_ts > scheduled_dt.timestamp():
                continue

            if delta_sec <= self.catchup_grace_sec:
                self._mark_fired(sid, today_iso)
                triggered.append(sid)
                if run_async:
                    threading.Thread(
                        target=self._execute_schedule,
                        args=(sid, sched["device_id"], sched.get("suction")),
                        name=f"sched-{sid}",
                        daemon=True,
                    ).start()
                else:
                    self._execute_schedule(sid, sched["device_id"], sched.get("suction"))
            else:
                # Log once if server was already up before scheduled_dt (i.e. machine slept across it)
                if (
                    self._started_at is not None
                    and self._started_at <= scheduled_dt
                    and self._missed_logged.get(sid) != today_iso
                ):
                    self._missed_logged[sid] = today_iso
                    dev = self.controller.devices.get(sched.get("device_id", ""))
                    if dev:
                        self.controller.append_event(
                            "warn",
                            dev.name,
                            dev.id,
                            f"Пропущен график {sched['time']} ({sid}): компьютер/сервер спал дольше {int(self.catchup_grace_sec // 60)} мин",
                        )

        return triggered

    def list_schedules(self) -> List[Dict[str, Any]]:
        cfg = self.config_store.load()
        now = self._now_fn()
        out: List[Dict[str, Any]] = []
        for s in cfg.get("schedules", []):
            item = dict(s)
            nxt = compute_next_run(s, now=now) if self.running else None
            item["next_run"] = nxt.isoformat(timespec="seconds") if nxt else None
            out.append(item)
        return out

    def add_schedule(
        self,
        device_id: str,
        time_str: str,
        days: List[str],
        suction: Optional[str] = "",
        label: str = "",
    ) -> Dict[str, Any]:
        clean_days = [d for d in days if d in VALID_DAYS] or ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
        sched = {
            "id": uuid.uuid4().hex[:8],
            "device_id": device_id,
            "time": time_str,
            "days": clean_days,
            "suction": suction or "",
            "label": label.strip(),
            "enabled": True,
            "created_at": time.time(),
            "last_fired_date": "",
        }
        self.config_store.update(lambda c: c.setdefault("schedules", []).append(sched))
        return sched

    def toggle_schedule(self, schedule_id: str, enabled: bool) -> bool:
        found = {"ok": False}

        def _mut(cfg: Dict[str, Any]) -> None:
            for s in cfg.get("schedules", []):
                if s["id"] == schedule_id:
                    s["enabled"] = bool(enabled)
                    found["ok"] = True
                    return

        self.config_store.update(_mut)
        return found["ok"]

    def delete_schedule(self, schedule_id: str) -> bool:
        removed = {"ok": False}

        def _mut(cfg: Dict[str, Any]) -> None:
            before = len(cfg.get("schedules", []))
            cfg["schedules"] = [s for s in cfg.get("schedules", []) if s["id"] != schedule_id]
            removed["ok"] = len(cfg["schedules"]) != before

        self.config_store.update(_mut)
        if removed["ok"]:
            self._fired_today.pop(schedule_id, None)
            self._missed_logged.pop(schedule_id, None)
        return removed["ok"]

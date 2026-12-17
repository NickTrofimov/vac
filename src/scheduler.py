"""Persistent cleaning schedule engine backed by APScheduler."""
from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from src.config import ConfigStore
from src.controller import VacuumController

VALID_DAYS = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}


class CleaningScheduler:
    def __init__(self, config_store: ConfigStore, controller: VacuumController):
        self.config_store = config_store
        self.controller = controller
        self.scheduler = BackgroundScheduler()

    def start(self) -> None:
        if not self.scheduler.running:
            self.scheduler.start()
        self.reload_jobs()

    def stop(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)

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

    def reload_jobs(self) -> None:
        if not self.scheduler.running:
            return
        self.scheduler.remove_all_jobs()
        cfg = self.config_store.load()
        for sched in cfg.get("schedules", []):
            if not sched.get("enabled", True):
                continue
            days = [d for d in (sched.get("days") or []) if d in VALID_DAYS]
            if not days:
                continue
            try:
                h_s, m_s = str(sched["time"]).split(":")
                hour, minute = int(h_s), int(m_s)
                if not (0 <= hour <= 23 and 0 <= minute <= 59):
                    continue
            except Exception:
                continue

            trigger = CronTrigger(day_of_week=",".join(days), hour=hour, minute=minute)
            self.scheduler.add_job(
                self._execute_schedule,
                trigger=trigger,
                id=sched["id"],
                args=[sched["id"], sched["device_id"], sched.get("suction")],
                replace_existing=True,
                misfire_grace_time=300,
            )

    def list_schedules(self) -> List[Dict[str, Any]]:
        cfg = self.config_store.load()
        jobs = {j.id: j for j in self.scheduler.get_jobs()} if self.scheduler.running else {}
        out: List[Dict[str, Any]] = []
        for s in cfg.get("schedules", []):
            item = dict(s)
            job = jobs.get(s["id"])
            item["next_run"] = (
                job.next_run_time.isoformat(timespec="seconds") if job and job.next_run_time else None
            )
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
        }
        self.config_store.update(lambda c: c.setdefault("schedules", []).append(sched))
        self.reload_jobs()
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
        if found["ok"]:
            self.reload_jobs()
        return found["ok"]

    def delete_schedule(self, schedule_id: str) -> bool:
        removed = {"ok": False}

        def _mut(cfg: Dict[str, Any]) -> None:
            before = len(cfg.get("schedules", []))
            cfg["schedules"] = [s for s in cfg.get("schedules", []) if s["id"] != schedule_id]
            removed["ok"] = len(cfg["schedules"]) != before

        self.config_store.update(_mut)
        if removed["ok"]:
            self.reload_jobs()
        return removed["ok"]

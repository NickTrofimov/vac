"""Tests for wall-clock sleep-proof CleaningScheduler CRUD, execution, and macOS sleep survival."""
from __future__ import annotations

from datetime import datetime, timezone, timedelta

from src.config import ConfigStore, Settings
from src.controller import VacuumController
from src.media.player import MediaOrchestrator
from src.media.spotify import SpotifyClient
from src.scheduler import CleaningScheduler, compute_next_run
from tests.conftest import FakeTransport


def test_schedule_crud_and_next_run(tmp_settings: Settings, config_store: ConfigStore, fake_transport: FakeTransport):
    sp = SpotifyClient("", "", "", tmp_settings.spotify_tokens_file)
    media = MediaOrchestrator(tmp_settings, config_store, sp)
    ctrl = VacuumController(tmp_settings, config_store, fake_transport, media)
    sched = CleaningScheduler(config_store, ctrl)
    sched.start()
    try:
        created = sched.add_schedule("dev_d60s", "10:30", ["mon", "wed", "fri"], suction="strong")
        items = sched.list_schedules()
        assert len(items) == 1
        assert items[0]["id"] == created["id"]
        assert items[0]["next_run"] is not None

        # Toggle off -> next_run becomes None
        assert sched.toggle_schedule(created["id"], False) is True
        items_off = sched.list_schedules()
        assert items_off[0]["enabled"] is False
        assert items_off[0]["next_run"] is None

        # Delete
        assert sched.delete_schedule(created["id"]) is True
        assert sched.list_schedules() == []
    finally:
        sched.stop()


def test_scheduler_survives_macos_sleep_wall_clock_jump_and_no_double_fire(
    tmp_settings: Settings, config_store: ConfigStore, fake_transport: FakeTransport
):
    """Regression: after macOS sleep freezes monotonic clock, wall-clock ticker still fires at 07:25 (and within 15m grace)."""
    cst = timezone(timedelta(hours=-6))
    sp = SpotifyClient("", "", "", tmp_settings.spotify_tokens_file)
    media = MediaOrchestrator(tmp_settings, config_store, sp)
    ctrl = VacuumController(tmp_settings, config_store, fake_transport, media)
    ctrl.discover()

    # Started Thursday 07:20
    t_start = datetime(2026, 12, 17, 7, 20, 0, tzinfo=cst)
    sched = CleaningScheduler(config_store, ctrl, catchup_grace_sec=900.0, now_fn=lambda: t_start)
    sched._started_at = t_start
    s = sched.add_schedule("dev_d60s", "07:25", ["mon", "tue", "wed", "thu", "fri"])
    # Backdate created_at to Thursday 07:20 so Friday 07:25 is eligible
    config_store.update(lambda c: c["schedules"][0].__setitem__("created_at", t_start.timestamp()))

    # 1) Thursday 07:25 -> fires once
    t_thu = datetime(2026, 12, 17, 7, 25, 4, tzinfo=cst)
    assert sched.tick_once(now=t_thu, run_async=False) == [s["id"]]
    # Second tick 10s later -> must NOT double-fire
    assert sched.tick_once(now=datetime(2026, 12, 17, 7, 25, 14, tzinfo=cst), run_async=False) == []

    # 2) Simulate overnight sleep -> wake Friday 07:28 (within 15-min catchup grace) -> MUST fire!
    t_fri = datetime(2026, 12, 18, 7, 28, 0, tzinfo=cst)
    assert sched.tick_once(now=t_fri, run_async=False) == [s["id"]]
    assert sched.tick_once(now=datetime(2026, 12, 18, 7, 29, 0, tzinfo=cst), run_async=False) == []

    # 3) Next run on Friday 08:35 must advance to Monday 07:25 (never stuck in the past!)
    nxt = compute_next_run(config_store.load()["schedules"][0], now=datetime(2026, 12, 18, 8, 35, 0, tzinfo=cst))
    assert nxt is not None
    assert nxt.strftime("%Y-%m-%d %H:%M") == "2026-12-21 07:25"

    # 4) Creating a schedule at 08:35 for 08:30 must NOT retroactively fire today
    t_late = datetime(2026, 12, 18, 8, 35, 0, tzinfo=cst)
    s2 = sched.add_schedule("dev_d60s", "08:30", ["fri"])
    config_store.update(lambda c: c["schedules"][-1].__setitem__("created_at", t_late.timestamp()))
    assert sched.tick_once(now=t_late, run_async=False) == []


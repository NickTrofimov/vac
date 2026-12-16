"""Tests for CleaningScheduler CRUD and persistence."""
from __future__ import annotations

from src.config import ConfigStore, Settings
from src.controller import VacuumController
from src.media.player import MediaOrchestrator
from src.media.spotify import SpotifyClient
from src.scheduler import CleaningScheduler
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

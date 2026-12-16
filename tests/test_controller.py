"""Tests for VacuumController state machine, reset_map, retries, and R2-D2 + Rock triggers."""
from __future__ import annotations

from typing import List

from src.config import ConfigStore, Settings
from src.controller import VacuumController
from src.media.player import MediaOrchestrator
from src.media.spotify import SpotifyClient
from tests.conftest import FakeTransport


class SpyMedia(MediaOrchestrator):
    def __init__(self, settings: Settings, store: ConfigStore):
        sp = SpotifyClient("", "", "", settings.spotify_tokens_file)
        super().__init__(settings, store, sp)
        self.calls: List[str] = []

    def on_cleaning_started(self, device_id: str) -> None:
        self.calls.append(f"start:{device_id}")

    def on_cleaning_stopped(self, device_id: str, play_finish_r2d2: bool = True) -> None:
        self.calls.append(f"stop:{device_id}:r2={play_finish_r2d2}")

    def on_device_error(self, device_id: str) -> None:
        self.calls.append(f"error:{device_id}")


def test_start_retries_and_reset_map(tmp_settings: Settings, config_store: ConfigStore, fake_transport: FakeTransport):
    media = SpyMedia(tmp_settings, config_store)
    ctrl = VacuumController(tmp_settings, config_store, fake_transport, media)
    ctrl.discover()

    # Transient first failure should recover automatically on attempt 2
    fake_transport.fail_next_sends = 1
    res = ctrl.perform_action("dev_d60s", "start", value="strong", verify_delay_sec=0)
    assert res["ok"] is True
    assert ctrl.devices["dev_d60s"].status_code == "cleaning"
    assert "start:dev_d60s" in media.calls

    # Reset map works on D60S MAX, rejected on S1
    rm_d60 = ctrl.perform_action("dev_d60s", "reset_map")
    assert rm_d60["ok"] is True
    assert ("dev_d60s", {"reset_map": True}) in fake_transport.sent_commands

    rm_s1 = ctrl.perform_action("dev_s1", "reset_map")
    assert rm_s1["ok"] is False


def test_watchdog_triggers_r2d2_rock_and_fault_transitions(
    tmp_settings: Settings, config_store: ConfigStore, fake_transport: FakeTransport
):
    media = SpyMedia(tmp_settings, config_store)
    ctrl = VacuumController(tmp_settings, config_store, fake_transport, media)
    ctrl.discover()

    # Robot starts cleaning externally (e.g. button press on robot)
    fake_transport.dps_state["dev_d60s"]["5"] = "cleaning"
    ctrl.step_watchdog_once()
    assert "start:dev_d60s" in media.calls

    # Robot finishes cleaning and heads to dock -> R2-D2 finish + stop rock
    fake_transport.dps_state["dev_d60s"]["5"] = "goto_charge"
    ctrl.step_watchdog_once()
    assert "stop:dev_d60s:r2=True" in media.calls

    # Robot hits wheel_sus fault (bit 6 = 64) -> R2-D2 error + stop rock
    fake_transport.dps_state["dev_d60s"]["28"] = 64
    ctrl.step_watchdog_once()
    assert "error:dev_d60s" in media.calls
    assert any("Колёса оторваны" in e["message"] for e in ctrl.recent_events())


def test_offline_schedule_retry_executes_when_robot_returns(
    tmp_settings: Settings, config_store: ConfigStore, fake_transport: FakeTransport
):
    media = SpyMedia(tmp_settings, config_store)
    ctrl = VacuumController(tmp_settings, config_store, fake_transport, media)
    ctrl.discover()

    # Take D60S MAX offline (2 consecutive failed polls)
    fake_transport.online_map["dev_d60s"] = False
    ctrl.step_watchdog_once()
    ctrl.step_watchdog_once()
    assert ctrl.devices["dev_d60s"].online is False

    # Scheduled clean queues a retry
    res = ctrl.start_cleaning_reliable(
        ctrl.devices["dev_d60s"], suction="normal", source="schedule:test", allow_queue=True, verify_delay_sec=0
    )
    assert res["ok"] is False
    assert ctrl.devices["dev_d60s"].pending_retry is not None

    # Robot comes back online with 85% battery -> watchdog automatically launches queued clean
    fake_transport.online_map["dev_d60s"] = True
    fake_transport.dps_state["dev_d60s"]["5"] = "charging"
    fake_transport.dps_state["dev_d60s"]["8"] = 85
    ctrl.step_watchdog_once()
    assert ctrl.devices["dev_d60s"].pending_retry is None
    assert ctrl.devices["dev_d60s"].status_code == "cleaning"

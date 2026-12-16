"""Tests for VacuumDevice DP mapping and fault bitmap decoding."""
from __future__ import annotations

from src.models import VacuumDevice, decode_fault_bitmap
from tests.conftest import SAMPLE_DEVICES


def test_d60s_capabilities_and_dp_map():
    dev = VacuumDevice.from_tuya_record(SAMPLE_DEVICES[0])
    assert dev.code_to_dp["power_go"] == "1"
    assert dev.code_to_dp["reset_map"] == "13"
    assert dev.code_to_dp["dust_collection_switch"] == "38"
    d = dev.to_dict()
    assert d["capabilities"]["has_reset_map"] is True
    assert d["capabilities"]["has_dust_collection"] is True
    assert d["capabilities"]["has_switch_charge"] is True
    assert d["capabilities"]["suction_options"] == ["gentle", "normal", "strong"]


def test_s1_capabilities_differ_from_d60s():
    dev = VacuumDevice.from_tuya_record(SAMPLE_DEVICES[1])
    d = dev.to_dict()
    assert d["capabilities"]["has_reset_map"] is False
    assert d["capabilities"]["has_dust_collection"] is False
    assert d["capabilities"]["has_chargego_mode"] is True
    assert d["capabilities"]["suction_options"] == ["quiet", "normal", "strong"]


def test_fault_bitmap_decoding():
    dev = VacuumDevice.from_tuya_record(SAMPLE_DEVICES[0])
    # Bit 6 = 64 -> wheel_sus
    dev.apply_dps({"28": 64})
    assert [f["code"] for f in dev.faults] == ["wheel_sus"]

    # Bit 12 = 4096 -> anti_falling
    dev.apply_dps({"28": 4096})
    assert [f["code"] for f in dev.faults] == ["anti_falling"]

    # Combined bitmask (64 | 4096 = 4160)
    dev.apply_dps({"28": 64 | 4096})
    assert {f["code"] for f in dev.faults} == {"wheel_sus", "anti_falling"}

    # Zero means no faults
    dev.apply_dps({"28": 0})
    assert dev.faults == []

    # Unknown bit falls back cleanly
    assert decode_fault_bitmap(1 << 25, ["a", "b"])[0]["code"] == f"bitmask_{1 << 25}"

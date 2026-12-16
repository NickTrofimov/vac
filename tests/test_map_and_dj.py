"""Tests for Tuya laser map binary decoder (LZ4 + rooms), local LAN DP 15 zone/room/spot encoders, and DJ randomizer."""
from __future__ import annotations

import base64
import struct

from fastapi.testclient import TestClient

from src.api import create_app
from src.config import Settings
from src.map_engine import (
    decode_tuya_map,
    encode_room_clean_0x14,
    encode_spot_clean_0x16,
    encode_virtual_area_0x1a,
    encode_virtual_wall_0x12,
    encode_zone_clean_0x28,
    lz4_uncompress_block,
)
from tests.conftest import FakeTransport


def _make_sample_v1_map_bytes(width: int = 8, height: int = 6) -> bytes:
    """Build a valid uncompressed Tuya laser map v1 binary with 2 rooms + walls + dock."""
    # Grid: 8x6 pixels (v1: low 2 bits = type 00 sweep, 01 wall, 11 unknown; top 6 bits = room_id)
    pixels = bytearray()
    for y in range(height):
        for x in range(width):
            if x == 0 or y == 0 or x == width - 1 or y == height - 1:
                pixels.append(0x01)  # wall (type 01)
            elif x < width // 2:
                pixels.append((1 << 2) | 0x00)  # room 1 sweepable
            else:
                pixels.append((2 << 2) | 0x00)  # room 2 sweepable
    # Repeat pixels to guarantee >=10 pixels per room? Wait: 6x4 interior = 12 px per room!
    header = struct.pack(
        ">BHBHHHHHHHIH",
        1,        # version 1
        42,       # map_id
        1,        # stable
        width,
        height,
        100,      # origin_x = 10.0
        200,      # origin_y = 20.0
        5,        # resolution = 0.05 m/px
        120,      # charge_x = 12.0
        230,      # charge_y = 23.0
        len(pixels),
        0,        # uncompressed
    )
    return header + bytes(pixels)


def test_lz4_block_decompression_and_v1_map_decode():
    # Literal "ABCD" (token 0x40), then match offset=4, len=4 (token 0x00 + offset 0x04 0x00) -> "ABCDABCD"
    lz4_sample = bytes([0x40]) + b"ABCD" + bytes([0x04, 0x00])
    assert lz4_uncompress_block(lz4_sample) == b"ABCDABCD"

    raw = _make_sample_v1_map_bytes(8, 6)
    decoded = decode_tuya_map(raw)
    assert decoded["version"] == 1
    assert decoded["width"] == 8
    assert decoded["height"] == 6
    assert decoded["origin_x"] == 10.0
    assert decoded["origin_y"] == 20.0
    assert decoded["charge"]["grid_x"] == 12.0
    assert decoded["charge"]["grid_y"] == 23.0
    room_ids = sorted(r["id"] for r in decoded["rooms"])
    assert room_ids == [1, 2]
    grid = base64.b64decode(decoded["grid_b64"])
    assert len(grid) == 48
    assert grid[0] == 1  # border wall
    assert grid[1 * 8 + 1] == 11  # room 1 -> 10 + 1
    assert grid[1 * 8 + 5] == 12  # room 2 -> 10 + 2


def test_local_dp15_v0_command_trans_encoders():
    # Room clean: clean_times=2, rooms=[1, 3] -> cmd=0x14, data=02 02 01 03
    b64_room = encode_room_clean_0x14([1, 3], clean_times=2, version="0")
    raw_room = base64.b64decode(b64_room)
    assert raw_room[:3] == bytes([0xAA, 0x00, 5])
    assert raw_room[3:8] == bytes([0x14, 2, 2, 1, 3])
    assert raw_room[8] == (sum(raw_room[3:8]) & 0xFF)

    # Zone clean 0x28
    b64_zone = encode_zone_clean_0x28([[(10, 10), (20, 10), (20, 20), (10, 20)]], origin=(10, 20), clean_times=1, version="0")
    raw_zone = base64.b64decode(b64_zone)
    assert raw_zone[0] == 0xAA and raw_zone[1] == 0x00 and raw_zone[3] == 0x28
    assert raw_zone[-1] == (sum(raw_zone[3:-1]) & 0xFF)

    # Spot clean 0x16
    b64_spot = encode_spot_clean_0x16((15.0, 25.0), origin=(10.0, 20.0), version="0")
    raw_spot = base64.b64decode(b64_spot)
    assert raw_spot[:4] == bytes([0xAA, 0x00, 5, 0x16])
    assert raw_spot[-1] == (sum(raw_spot[3:-1]) & 0xFF)

    # Virtual wall 0x12 & virtual area 0x1a
    raw_wall = base64.b64decode(encode_virtual_wall_0x12([[(1, 2), (3, 4)]], version="0"))
    assert raw_wall[3] == 0x12 and raw_wall[-1] == (sum(raw_wall[3:-1]) & 0xFF)

    raw_area = base64.b64decode(
        encode_virtual_area_0x1a([{"mode": 0, "points": [(1, 1), (5, 1), (5, 5), (1, 5)]}], version="0")
    )
    assert raw_area[3] == 0x1A and raw_area[-1] == (sum(raw_area[3:-1]) & 0xFF)


def test_map_api_import_and_local_zone_room_spot_commands(tmp_settings: Settings, fake_transport: FakeTransport):
    app = create_app(settings=tmp_settings, transport=fake_transport, start_background=False)
    d60 = app.state.controller.devices["dev_d60s"]
    d60.code_to_dp["command_trans"] = "15"
    d60.dp_to_code["15"] = "command_trans"

    with TestClient(app) as client:
        # Import binary map
        raw_map = _make_sample_v1_map_bytes(10, 8)
        imp = client.post("/api/map/dev_d60s/import", files={"file": ("layout.bin", raw_map, "application/octet-stream")})
        assert imp.status_code == 200
        assert imp.json()["ok"] is True

        # Fetch cached map
        got = client.get("/api/map/dev_d60s").json()
        assert got["has_map"] is True
        assert got["map"]["width"] == 10

        # Room clean via local DP 15
        rc = client.post("/api/map/dev_d60s/clean_rooms", json={"room_ids": [1, 2], "clean_times": 1})
        assert rc.status_code == 200 and rc.json()["ok"] is True
        assert any("command_trans" in cmd for _, cmd in fake_transport.sent_commands)

        # Zone clean via local DP 15
        zc = client.post(
            "/api/map/dev_d60s/clean_zones",
            json={"zones": [[[1, 1], [4, 1], [4, 4], [1, 4]]], "clean_times": 2},
        )
        assert zc.status_code == 200 and zc.json()["ok"] is True

        # Pin-and-go via local DP 15
        sp = client.post("/api/map/dev_d60s/goto_spot", json={"x": 3.0, "y": 4.0})
        assert sp.status_code == 200 and sp.json()["ok"] is True

        # No-go area via local DP 15
        ng = client.post(
            "/api/map/dev_d60s/virtual_areas",
            json={"areas": [{"mode": 0, "points": [[2, 2], [5, 2], [5, 5], [2, 5]]}]},
        )
        assert ng.status_code == 200 and ng.json()["ok"] is True

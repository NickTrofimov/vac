"""Tuya LiDAR map decoder (LZ4 + v0/v1/v2/v3), 100% local LAN DP 15 zone/room/spot/wall encoders, and cache."""
from __future__ import annotations

import base64
import json
import struct
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOM_COLORS: List[str] = [
    "#3b82f6",
    "#10b981",
    "#f59e0b",
    "#a855f7",
    "#ec4899",
    "#06b6d4",
    "#84cc16",
    "#f97316",
    "#6366f1",
    "#14b8a6",
    "#eab308",
    "#ef4444",
    "#0ea5e9",
    "#22c55e",
    "#d946ef",
    "#64748b",
]


# ---------- Pure-Python LZ4 Raw Block Decompressor (matches @ray-js/robot-protocol) ----------


def lz4_uncompress_block(src: bytes, max_output: int = 4 * 1024 * 1024) -> bytes:
    """Decompress a raw LZ4 block (as used in Tuya laser vacuum layout.bin / route.bin)."""
    out = bytearray()
    i = 0
    n = len(src)
    while i < n:
        token = src[i]
        i += 1
        lit_len = token >> 4
        if lit_len == 15:
            while i < n:
                b = src[i]
                i += 1
                lit_len += b
                if b != 255:
                    break
        if i + lit_len > n:
            raise ValueError("Truncated LZ4 literal block")
        out.extend(src[i : i + lit_len])
        i += lit_len
        if len(out) > max_output:
            raise ValueError("LZ4 output exceeded max_output")
        if i >= n:
            break
        if i + 2 > n:
            raise ValueError("Truncated LZ4 match offset")
        offset = src[i] | (src[i + 1] << 8)
        i += 2
        if offset == 0 or offset > len(out):
            raise ValueError(f"Invalid LZ4 offset {offset} at out_len={len(out)}")
        match_len = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while i < n:
                b = src[i]
                i += 1
                match_len += b
                if b != 255:
                    break
        # Handle overlapping copy byte-by-byte when offset < match_len
        start = len(out) - offset
        for k in range(match_len):
            out.append(out[start + k])
        if len(out) > max_output:
            raise ValueError("LZ4 output exceeded max_output")
    return bytes(out)


# ---------- Official Tuya Laser Map Binary Decoder (v0 / v1 / v2 / v3) ----------


def decode_tuya_map(raw: bytes) -> Dict[str, Any]:
    """Decode Tuya laser vacuum binary layout.bin into grid + rooms + dock + coordinate origin."""
    # Allow hex-encoded ASCII input as well as raw bytes
    if len(raw) >= 48:
        try:
            txt = raw.strip().decode("ascii")
            if len(txt) % 2 == 0 and all(c in "0123456789abcdefABCDEF" for c in txt[:64]):
                raw = bytes.fromhex(txt)
        except Exception:
            pass

    if len(raw) < 24:
        raise ValueError(f"Map binary too short ({len(raw)} bytes)")

    version = raw[0]
    header_len = 26 if version == 3 else 24
    if len(raw) < header_len:
        raise ValueError(f"Map header truncated for version {version}")

    map_id = struct.unpack(">H", raw[1:3])[0]
    map_stable = raw[3] == 1
    width = struct.unpack(">H", raw[4:6])[0]
    height = struct.unpack(">H", raw[6:8])[0]
    origin_x = round(struct.unpack(">H", raw[8:10])[0] / 10.0, 1)
    origin_y = round(struct.unpack(">H", raw[10:12])[0] / 10.0, 1)
    resolution = round(struct.unpack(">H", raw[12:14])[0] / 100.0, 2)
    charge_x_raw = round(struct.unpack(">H", raw[14:16])[0] / 10.0, 1)
    charge_y_raw = round(struct.unpack(">H", raw[16:18])[0] / 10.0, 1)

    off = 18
    charge_dir = 0
    if version == 3:
        charge_dir = struct.unpack(">H", raw[off : off + 2])[0]
        off += 2

    len_before = struct.unpack(">I", raw[off : off + 4])[0]
    len_after = struct.unpack(">H", raw[off + 4 : off + 6])[0]

    payload = raw[header_len:]
    if len_after > 0:
        comp = payload[:len_after]
        data = lz4_uncompress_block(comp, max_output=max(1024 * 1024, len_before * 2))
    else:
        data = payload

    points_total = width * height
    if points_total <= 0 or points_total > 2_000_000:
        raise ValueError(f"Invalid map dimensions {width}x{height}")

    # Decode grid cells into compact byte codes:
    #   0 = unknown/background, 1 = wall/barrier, 2 = carpet, 10 + room_id = sweepable floor in room_id
    grid = bytearray(points_total)
    seen_rooms: Dict[int, int] = {}

    if version == 0:
        # 2 bits per pixel (4 pixels per byte)
        for idx in range(points_total):
            b = data[idx // 4] if (idx // 4) < len(data) else 0xFF
            shift = 6 - 2 * (idx % 4)
            bits = (b >> shift) & 0x03
            if bits == 0:
                grid[idx] = 10  # room 0 sweepable
                seen_rooms[0] = seen_rooms.get(0, 0) + 1
            elif bits == 1:
                grid[idx] = 1  # wall
            else:
                grid[idx] = 0  # unknown
        room_bytes = b""
    else:
        # 1 byte per pixel
        pixel_slice = data[:points_total]
        for idx, b in enumerate(pixel_slice):
            if version == 1:
                ptype = b & 0x03
                rid = (b >> 2) & 0x3F
                if ptype == 0:  # sweep
                    if rid in (60, 61, 62, 63):
                        grid[idx] = 10
                        seen_rooms[0] = seen_rooms.get(0, 0) + 1
                    else:
                        grid[idx] = min(255, 10 + rid)
                        seen_rooms[rid] = seen_rooms.get(rid, 0) + 1
                elif ptype == 1:
                    grid[idx] = 1  # wall
                else:
                    grid[idx] = 0  # unknown
            else:
                # version 2 & 3 (5-bit room_id + 3-bit type)
                ptype = b & 0x07
                rid = (b >> 3) & 0x1F
                if ptype == 7:  # 111 = sweep
                    if rid in (28, 29, 30, 31):
                        grid[idx] = 10
                        seen_rooms[0] = seen_rooms.get(0, 0) + 1
                    else:
                        grid[idx] = min(255, 10 + rid)
                        seen_rooms[rid] = seen_rooms.get(rid, 0) + 1
                elif ptype == 1:  # 001 = wall
                    grid[idx] = 1
                elif ptype == 2:  # 010 = carpet
                    grid[idx] = 2
                else:
                    grid[idx] = 0
        room_bytes = data[points_total:]

    rooms = _parse_room_metadata(room_bytes, seen_rooms)

    charge_pos = None
    if charge_x_raw > 0 or charge_y_raw > 0:
        charge_pos = {
            "x": round(charge_x_raw - origin_x, 1),
            "y": round(charge_y_raw - origin_y, 1),
            "grid_x": round(charge_x_raw, 1),
            "grid_y": round(charge_y_raw, 1),
            "direction": charge_dir,
        }

    return {
        "version": version,
        "map_id": map_id,
        "stable": map_stable,
        "width": width,
        "height": height,
        "origin_x": origin_x,
        "origin_y": origin_y,
        "resolution": resolution,
        "charge": charge_pos,
        "rooms": rooms,
        "grid_b64": base64.b64encode(bytes(grid)).decode("ascii"),
        "updated_at": time.time(),
    }


def _parse_room_metadata(room_bytes: bytes, seen_rooms: Dict[int, int]) -> List[Dict[str, Any]]:
    """Parse trailing Tuya room metadata block (46B compact or 47B+vertices) and merge with observed room IDs."""
    parsed: Dict[int, Dict[str, Any]] = {}
    if len(room_bytes) >= 2:
        try:
            count = room_bytes[1]
            off = 2
            for _ in range(min(count, 32)):
                if off + 28 > len(room_bytes):
                    break
                rid = struct.unpack(">H", room_bytes[off : off + 2])[0]
                name_len = room_bytes[off + 26]
                name = ""
                if 0 < name_len <= 19 and off + 27 + name_len <= len(room_bytes):
                    raw_name = room_bytes[off + 27 : off + 27 + name_len]
                    name = raw_name.decode("utf-8", errors="ignore").strip("\x00 ")
                parsed[rid] = {"id": rid, "name": name or f"Комната {rid}"}
                v_cnt = room_bytes[off + 46] if (off + 46) < len(room_bytes) else 0
                off += 47 + v_cnt * 4
        except Exception:
            pass

    all_ids = sorted(set(seen_rooms.keys()) | set(parsed.keys()))
    out: List[Dict[str, Any]] = []
    for i, rid in enumerate(all_ids):
        px = seen_rooms.get(rid, 0)
        # Skip tiny unlabeled border artifacts when named rooms exist
        if rid not in parsed and ((parsed and px < 120) or px < 10):
            continue
        info = parsed.get(rid, {})
        out.append(
            {
                "id": rid,
                "name": info.get("name") or f"Комната {rid + 1}",
                "pixels": px,
                "color": ROOM_COLORS[i % len(ROOM_COLORS)],
            }
        )
    return out


# ---------- 100% Local LAN DP 15 (command_trans) Encoders (Verified V0 0xAA on D60S MAX) ----------


def _encode_coord_16(val: float, origin_val: float, invert: bool = False, map_scale: int = 1) -> bytes:
    """Convert map-grid coordinate to Tuya signed-mod-65535 16-bit big-endian (matches getHexXYFromXY)."""
    scale = 10 ** map_scale
    scaled_val = int(round(float(val) * scale))
    scaled_orig = int(round(float(origin_val) * scale))
    diff = (scaled_orig - scaled_val) if invert else (scaled_val - scaled_orig)
    enc = (65535 + diff) % 65535
    return struct.pack(">H", enc)


def _decode_coord_16(raw_u16: int, origin_val: float = 0.0, invert: bool = False, map_scale: int = 1) -> float:
    """Inverse of _encode_coord_16 (matches @ray-js/robot-protocol transformXY + dealPL)."""
    signed = (raw_u16 - 65535) if raw_u16 > 32767 else raw_u16
    delta = signed / (10 ** map_scale)
    return round((origin_val - delta) if invert else (origin_val + delta), map_scale)


def _encode_standard_frame(cmd_byte: int, payload: bytes, version: str = "0") -> str:
    """Build Tuya DP 15 standard feature frame (version='0' => 0xAA 0x00 <1B len> ...; '1' => 0xAA 0x01 <4B len>)."""
    cmd_and_data = bytes([cmd_byte]) + payload
    checksum = sum(cmd_and_data) & 0xFF
    if version == "1":
        frame = b"\xaa\x01" + struct.pack(">I", len(cmd_and_data)) + cmd_and_data + bytes([checksum])
    else:
        if len(cmd_and_data) > 255:
            raise ValueError("DP 15 v0 payload too large (>255 bytes)")
        frame = b"\xaa\x00" + bytes([len(cmd_and_data)]) + cmd_and_data + bytes([checksum])
    return base64.b64encode(frame).decode("ascii")


def encode_zone_clean_0x28(
    zones: List[List[Tuple[float, float]]],
    origin: Tuple[float, float] = (0.0, 0.0),
    clean_times: int = 1,
    map_scale: int = 1,
    version: str = "0",
) -> str:
    """Encode rectangular zone cleaning command (0x28) for local LAN DP 15."""
    ox, oy = origin
    if not zones:
        raise ValueError("zones must not be empty")
    buf = bytearray([max(1, min(3, int(clean_times))), len(zones)])
    for poly in zones:
        if len(poly) < 3:
            raise ValueError("Each zone polygon must have at least 3 vertices")
        buf.append(len(poly))
        for x, y in poly:
            buf.extend(_encode_coord_16(x, ox, invert=False, map_scale=map_scale))
            buf.extend(_encode_coord_16(y, oy, invert=True, map_scale=map_scale))
    return _encode_standard_frame(0x28, bytes(buf), version=version)


def encode_room_clean_0x14(
    room_ids: List[int],
    clean_times: int = 1,
    version: str = "0",
) -> str:
    """Encode selected room cleaning command (0x14) for local LAN DP 15."""
    if not room_ids:
        raise ValueError("room_ids must not be empty")
    clean_ids = [int(r) & 0xFF for r in room_ids]
    buf = bytearray([max(1, min(3, int(clean_times))), len(clean_ids)])
    buf.extend(clean_ids)
    return _encode_standard_frame(0x14, bytes(buf), version=version)


def encode_spot_clean_0x16(
    point: Tuple[float, float],
    origin: Tuple[float, float] = (0.0, 0.0),
    map_scale: int = 1,
    version: str = "0",
) -> str:
    """Encode Pin-and-Go / spot clean command (0x16) for local LAN DP 15."""
    ox, oy = origin
    x, y = point
    buf = _encode_coord_16(x, ox, invert=False, map_scale=map_scale) + _encode_coord_16(
        y, oy, invert=True, map_scale=map_scale
    )
    return _encode_standard_frame(0x16, buf, version=version)


def encode_virtual_wall_0x12(
    walls: List[List[Tuple[float, float]]],
    origin: Tuple[float, float] = (0.0, 0.0),
    map_scale: int = 1,
    version: str = "0",
) -> str:
    """Encode virtual walls (0x12) for local LAN DP 15."""
    ox, oy = origin
    buf = bytearray([len(walls)])
    for seg in walls:
        if len(seg) < 2:
            raise ValueError("Each virtual wall must have 2 endpoints")
        for x, y in seg[:2]:
            buf.extend(_encode_coord_16(x, ox, invert=False, map_scale=map_scale))
            buf.extend(_encode_coord_16(y, oy, invert=True, map_scale=map_scale))
    return _encode_standard_frame(0x12, bytes(buf), version=version)


def encode_virtual_area_0x1a(
    areas: List[Dict[str, Any]],
    origin: Tuple[float, float] = (0.0, 0.0),
    map_scale: int = 1,
    version: str = "0",
) -> str:
    """Encode No-Go / No-Mop rectangular areas (0x1A) for local LAN DP 15."""
    ox, oy = origin
    buf = bytearray([len(areas)])
    for area in areas:
        mode = int(area.get("mode", 0)) & 0xFF  # 0 = all forbidden, 1 = sweep forbidden, 2 = mop forbidden
        pts = area.get("points") or []
        if len(pts) < 3:
            raise ValueError("Each virtual area must have at least 3 vertices")
        buf.append(mode)
        buf.append(len(pts))
        for pt in pts:
            if len(pt) < 2:
                raise ValueError("Each vertex must have (x, y)")
            x, y = float(pt[0]), float(pt[1])
            buf.extend(_encode_coord_16(x, ox, invert=False, map_scale=map_scale))
            buf.extend(_encode_coord_16(y, oy, invert=True, map_scale=map_scale))
    return _encode_standard_frame(0x1A, bytes(buf), version=version)


# ---------- Local Map Cache & 1-Time Tuya Cloud Fetcher ----------


class MapManager:
    """Caches decoded apartment floorplans locally and fetches map binaries on demand."""

    def __init__(self, data_dir: Path, region: str = "us", client_id: str = "", secret: str = ""):
        self.data_dir = data_dir
        self.region = region
        self.client_id = client_id
        self.secret = secret

    @property
    def cloud_configured(self) -> bool:
        return bool(self.client_id and self.secret)

    def _cache_file(self, dev_id: str) -> Path:
        return self.data_dir / f"map_cache_{dev_id}.json"

    def load_cached_map(self, dev_id: str) -> Optional[Dict[str, Any]]:
        p = self._cache_file(dev_id)
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None

    def save_cached_map(self, dev_id: str, decoded: Dict[str, Any]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._cache_file(dev_id).with_suffix(".tmp")
        tmp.write_text(json.dumps(decoded, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._cache_file(dev_id))

    def import_raw_map(self, dev_id: str, raw_bytes: bytes) -> Dict[str, Any]:
        decoded = decode_tuya_map(raw_bytes)
        self.save_cached_map(dev_id, decoded)
        return decoded

    def fetch_from_tuya_cloud(self, dev_id: str) -> Tuple[bool, Optional[Dict[str, Any]], Optional[str]]:
        """Pull latest layout.bin from Tuya Cloud OpenAPI (one-time sync) and cache locally."""
        if not self.cloud_configured:
            return (
                False,
                None,
                "Для разовой выгрузки плана квартиры пропиши TUYA_CLOUD_CLIENT_ID и TUYA_CLOUD_SECRET в .env (бесплатный проект на iot.tuya.com с сервисом Sweeping Robot Open Service).",
            )
        try:
            import tinytuya

            cloud = tinytuya.Cloud(apiRegion=self.region, apiKey=self.client_id, apiSecret=self.secret)
            map_url: Optional[str] = None
            last_resp: Any = None

            # 1) Try live realtime-map first (populated while robot is actively cleaning)
            rt = cloud.cloudrequest(f"/v1.0/users/sweepers/file/{dev_id}/realtime-map", action="GET")
            last_resp = rt
            if isinstance(rt, dict) and rt.get("success"):
                res_list = rt.get("result")
                if isinstance(res_list, list):
                    for item in res_list:
                        if isinstance(item, dict) and (item.get("map_url") or item.get("url")):
                            if item.get("map_type", 0) == 0:
                                map_url = item.get("map_url") or item.get("url")
                                break
                elif isinstance(res_list, dict):
                    map_url = res_list.get("map_url") or res_list.get("app_map") or res_list.get("url")

            # 2) Fall back to latest saved map via Sweeping Robot Open Service (/list -> /download)
            if not map_url:
                for ftype in ("pic", "collect_recode"):
                    lst = cloud.cloudrequest(
                        f"/v1.0/users/sweepers/file/{dev_id}/list?file_type={ftype}&page_no=1&page_size=5",
                        action="GET",
                    )
                    last_resp = lst
                    datas = ((lst or {}).get("result") or {}).get("datas") if isinstance(lst, dict) else None
                    if isinstance(datas, list) and datas:
                        file_id = datas[0].get("id")
                        if file_id:
                            dl = cloud.cloudrequest(
                                f"/v1.0/users/sweepers/file/{dev_id}/download?id={file_id}",
                                action="GET",
                            )
                            last_resp = dl
                            dl_res = (dl or {}).get("result") if isinstance(dl, dict) else None
                            if isinstance(dl_res, dict):
                                map_url = dl_res.get("app_map") or dl_res.get("robot_map") or dl_res.get("map_url")
                            if map_url:
                                break

            if not map_url:
                return False, None, f"Tuya Cloud не вернул map_url (проверь, что включён Sweeping Robot API): {last_resp}"

            with urllib.request.urlopen(map_url, timeout=15) as resp:
                raw_bytes = resp.read()

            decoded = self.import_raw_map(dev_id, raw_bytes)
            return True, decoded, None
        except Exception as exc:
            return False, None, str(exc)

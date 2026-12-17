"""Local LAN Tuya transport (TCP 6668, v3.3/v3.4/v3.5) with thread-safe per-device locking."""
from __future__ import annotations

import concurrent.futures
import ipaddress
import json
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import tinytuya

from src.models import VacuumDevice
from src.transport.base import VacuumTransport


def get_local_ip() -> Optional[str]:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


class TuyaLanTransport(VacuumTransport):
    """Direct LAN protocol over port 6668 — zero dependency on Tuya cloud."""

    name = "lan"

    def __init__(self, cache_file: Optional[Path] = None):
        self.cache_file = cache_file
        self._locks: Dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._scan_lock = threading.Lock()

    def _lock_for(self, dev_id: str) -> threading.Lock:
        with self._locks_guard:
            if dev_id not in self._locks:
                self._locks[dev_id] = threading.Lock()
            return self._locks[dev_id]

    def load_cache(self) -> Dict[str, Any]:
        if self.cache_file and self.cache_file.exists():
            try:
                return json.loads(self.cache_file.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def save_cache(self, devices: Dict[str, VacuumDevice]) -> None:
        if not self.cache_file:
            return
        data = {
            dev_id: {"ip": dev.ip, "version": dev.version, "mac": dev.mac}
            for dev_id, dev in devices.items()
            if dev.ip
        }
        self.cache_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cache_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(self.cache_file)

    @staticmethod
    def _make_client(device: VacuumDevice, ip: str, version: float, timeout: float = 2.0) -> tinytuya.Device:
        cli = tinytuya.Device(device.id, ip, device.local_key, version=version)
        cli.set_socketTimeout(timeout)
        cli.set_socketRetryLimit(1)
        return cli

    @staticmethod
    def _read_arp_map() -> Dict[str, str]:
        macs: Dict[str, str] = {}
        try:
            out = subprocess.run(["arp", "-a"], capture_output=True, text=True, timeout=3).stdout
            for line in out.splitlines():
                if "(" in line and ")" in line and " at " in line:
                    ip = line.split("(")[1].split(")")[0]
                    mac = line.split(" at ")[1].split()[0]
                    if mac != "(incomplete)":
                        macs[ip] = mac
        except Exception:
            pass
        return macs

    def _probe(self, device: VacuumDevice, ip: str) -> Optional[Tuple[float, Dict[str, Any]]]:
        versions = [device.version] + [v for v in (3.5, 3.4, 3.3, 3.1) if v != device.version]
        for ver in versions:
            try:
                cli = self._make_client(device, ip, ver, timeout=1.3)
                res = cli.status()
                if isinstance(res, dict) and "dps" in res:
                    return ver, res["dps"]
            except Exception:
                continue
        return None

    def discover(self, devices: Dict[str, VacuumDevice]) -> Dict[str, Any]:
        with self._scan_lock:
            local_ip = get_local_ip()
            if not local_ip:
                return {"ok": False, "error": "Нет активной локальной сети", "matched": []}

            net = ipaddress.ip_network(f"{local_ip}/24", strict=False)
            hosts = [str(h) for h in net.hosts()]

            def check_6668(ip: str) -> Optional[str]:
                try:
                    with socket.create_connection((ip, 6668), timeout=0.45):
                        return ip
                except OSError:
                    return None

            open_ips: List[str] = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=64) as ex:
                for res in ex.map(check_6668, hosts):
                    if res:
                        open_ips.append(res)

            arp_map = self._read_arp_map()
            matched: List[Dict[str, Any]] = []
            for ip in open_ips:
                for dev in devices.values():
                    with self._lock_for(dev.id):
                        probed = self._probe(dev, ip)
                        if probed:
                            ver, dps = probed
                            dev.ip = ip
                            dev.version = ver
                            dev.mac = arp_map.get(ip) or dev.mac
                            dev.apply_dps(dps)
                            dev.online = True
                            dev.transport_used = self.name
                            dev.last_seen = time.time()
                            dev.last_error = None
                            dev.consecutive_failures = 0
                            matched.append({"id": dev.id, "name": dev.name, "ip": ip, "version": ver})
                            break

            self.save_cache(devices)
            return {"ok": True, "subnet": str(net), "open_6668_ips": open_ips, "matched": matched}

    def poll_status(self, device: VacuumDevice) -> Tuple[bool, Optional[Dict[str, Any]], Optional[str]]:
        with self._lock_for(device.id):
            if not device.ip:
                return False, None, "IP не найден в локальной сети"

            versions = [device.version] + [v for v in (3.5, 3.4, 3.3) if v != device.version]
            last_err = "Нет ответа по LAN (порт 6668)"
            for ver in versions:
                try:
                    cli = self._make_client(device, device.ip, ver, timeout=2.2)
                    res = cli.status()
                    if isinstance(res, dict) and "dps" in res:
                        device.version = ver
                        return True, res["dps"], None
                    if isinstance(res, dict) and res.get("Error"):
                        last_err = str(res["Error"])
                except Exception as exc:
                    last_err = str(exc)
            return False, None, last_err

    def send_codes(self, device: VacuumDevice, code_values: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
        dps_payload = device.codes_to_dps(code_values)
        if not dps_payload:
            return False, f"Команда не поддерживается: {list(code_values.keys())}"

        with self._lock_for(device.id):
            if not device.ip:
                return False, "IP робота не найден в локальной сети"
            try:
                cli = self._make_client(device, device.ip, device.version, timeout=2.5)
                res = cli.set_multiple_values(dps_payload)
                if isinstance(res, dict) and res.get("Error"):
                    return False, str(res["Error"])
                time.sleep(0.35)
                st = cli.status()
                if isinstance(st, dict) and "dps" in st:
                    device.apply_dps(st["dps"])
                    device.online = True
                    device.last_seen = time.time()
                return True, None
            except Exception as exc:
                return False, str(exc)

    def flash_voice_pack(
        self,
        device: VacuumDevice,
        voice_id: int,
        payload_b64: str,
        timeout_sec: float = 45.0,
    ) -> Tuple[bool, Optional[str]]:
        """Send DP 35 voice_data over persistent LAN socket and wait for status=3 (active)."""
        from src.voicepack import VOICE_STATUS_LABELS, decode_voice_0x35

        dp_id = device.code_to_dp.get("voice_data")
        if not dp_id:
            return False, "Устройство не поддерживает DP voice_data"

        with self._lock_for(device.id):
            if not device.ip:
                return False, "IP робота не найден в локальной сети"
            cli = self._make_client(device, device.ip, device.version, timeout=4.0)
            cli.set_socketPersistent(True)
            try:
                res = cli.set_value(dp_id, payload_b64, nowait=False)
                if isinstance(res, dict) and res.get("Error"):
                    return False, str(res["Error"])

                # Check immediate reply in case robot already pushed status
                def _check_pkt(pkt: Any) -> Optional[Tuple[bool, Optional[str]]]:
                    if not isinstance(pkt, dict):
                        return None
                    dps = pkt.get("dps") or (pkt.get("data") or {}).get("dps") or {}
                    if dp_id not in dps:
                        return None
                    dec = decode_voice_0x35(str(dps[dp_id]))
                    if not dec or dec[0] != voice_id:
                        return None
                    _, st_code, prog = dec
                    if st_code == 3:
                        device.online = True
                        device.last_seen = time.time()
                        return True, None
                    if st_code in (0, 4):
                        return False, f"Робот отклонил пакет (status={st_code}: {VOICE_STATUS_LABELS.get(st_code, '?')}, prog={prog})"
                    return None

                immediate = _check_pkt(res)
                if immediate is not None:
                    return immediate

                deadline = time.time() + max(5.0, timeout_sec)
                while time.time() < deadline:
                    pkt = cli.receive()
                    checked = _check_pkt(pkt)
                    if checked is not None:
                        return checked
                    time.sleep(0.15)
                return False, f"Таймаут активации голосового пакета ({int(timeout_sec)}с)"
            except Exception as exc:
                return False, str(exc)
            finally:
                try:
                    cli.close()
                except Exception:
                    pass

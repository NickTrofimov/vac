"""Tuya Cloud OpenAPI transport (for deploying on an external VPS without home LAN)."""
from __future__ import annotations

import time
from typing import Any, Dict, Optional, Tuple

import tinytuya

from src.models import VacuumDevice
from src.transport.base import VacuumTransport


class TuyaCloudTransport(VacuumTransport):
    """Cloud API transport via tinytuya.Cloud (works from any external server 24/7)."""

    name = "cloud"

    def __init__(self, region: str, client_id: str, secret: str):
        self.region = region
        self.client_id = client_id
        self.secret = secret
        self._cloud: Optional[tinytuya.Cloud] = None

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.secret)

    def _client(self) -> tinytuya.Cloud:
        if self._cloud is None:
            self._cloud = tinytuya.Cloud(
                apiRegion=self.region,
                apiKey=self.client_id,
                apiSecret=self.secret,
            )
        return self._cloud

    def discover(self, devices: Dict[str, VacuumDevice]) -> Dict[str, Any]:
        if not self.configured:
            return {"ok": False, "error": "TUYA_CLOUD_CLIENT_ID / TUYA_CLOUD_SECRET не заданы в .env", "matched": []}
        matched = []
        for dev in devices.values():
            ok, data, _ = self.poll_status(dev)
            if ok and data:
                dev.online = True
                dev.transport_used = self.name
                dev.last_seen = time.time()
                matched.append({"id": dev.id, "name": dev.name})
        return {"ok": True, "matched": matched}

    def poll_status(self, device: VacuumDevice) -> Tuple[bool, Optional[Dict[str, Any]], Optional[str]]:
        if not self.configured:
            return False, None, "Tuya Cloud не настроен"
        try:
            res = self._client().getstatus(device.id)
            if not isinstance(res, dict) or not res.get("success"):
                return False, None, str(res)
            dps: Dict[str, Any] = {}
            for item in res.get("result") or []:
                code = item.get("code")
                dp = device.code_to_dp.get(code)
                if dp is not None:
                    dps[dp] = item.get("value")
                elif code:
                    device.state[code] = item.get("value")
            return True, dps, None
        except Exception as exc:
            return False, None, str(exc)

    def send_codes(self, device: VacuumDevice, code_values: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
        if not self.configured:
            return False, "Tuya Cloud не настроен"
        try:
            commands = [{"code": k, "value": v} for k, v in code_values.items()]
            res = self._client().sendcommand(device.id, {"commands": commands})
            if isinstance(res, dict) and res.get("success"):
                return True, None
            return False, str(res)
        except Exception as exc:
            return False, str(exc)


class HybridTransport(VacuumTransport):
    """Prefer local LAN when reachable, fall back to Tuya Cloud automatically."""

    name = "hybrid"

    def __init__(self, lan: TuyaLanTransport, cloud: TuyaCloudTransport):
        self.lan = lan
        self.cloud = cloud

    def discover(self, devices: Dict[str, VacuumDevice]) -> Dict[str, Any]:
        lan_res = self.lan.discover(devices)
        if self.cloud.configured:
            offline_devs = {k: v for k, v in devices.items() if not v.online}
            if offline_devs:
                self.cloud.discover(offline_devs)
        return lan_res

    def poll_status(self, device: VacuumDevice) -> Tuple[bool, Optional[Dict[str, Any]], Optional[str]]:
        ok, dps, err = self.lan.poll_status(device)
        if ok:
            device.transport_used = "lan"
            return True, dps, None
        if self.cloud.configured:
            ok_c, dps_c, err_c = self.cloud.poll_status(device)
            if ok_c:
                device.transport_used = "cloud"
                return True, dps_c, None
            return False, None, f"LAN: {err}; Cloud: {err_c}"
        return False, None, err

    def send_codes(self, device: VacuumDevice, code_values: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
        if device.ip:
            ok, err = self.lan.send_codes(device, code_values)
            if ok:
                device.transport_used = "lan"
                return True, None
        if self.cloud.configured:
            ok_c, err_c = self.cloud.send_codes(device, code_values)
            if ok_c:
                device.transport_used = "cloud"
                return True, None
            return False, err_c
        return False, "Робот недоступен по LAN и Cloud не настроен"

    def flash_voice_pack(
        self,
        device: VacuumDevice,
        voice_id: int,
        payload_b64: str,
        timeout_sec: float = 45.0,
    ) -> Tuple[bool, Optional[str]]:
        if device.ip:
            ok, err = self.lan.flash_voice_pack(device, voice_id, payload_b64, timeout_sec=timeout_sec)
            if ok:
                device.transport_used = "lan"
                return True, None
        if self.cloud.configured:
            ok_c, err_c = self.cloud.send_codes(device, {"voice_data": payload_b64})
            if ok_c:
                device.transport_used = "cloud"
                return True, None
            return False, err_c
        return False, "Не удалось загрузить голосовой пакет по LAN и Cloud не настроен"

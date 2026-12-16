"""Abstract transport interface for communicating with Tuya vacuums."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Tuple

from src.models import VacuumDevice


class VacuumTransport(ABC):
    """Pluggable transport backend (Local LAN TCP 6668 or Tuya Cloud OpenAPI)."""

    name: str = "base"

    @abstractmethod
    def discover(self, devices: Dict[str, VacuumDevice]) -> Dict[str, Any]:
        """Discover/refresh device addresses or connectivity."""

    @abstractmethod
    def poll_status(self, device: VacuumDevice) -> Tuple[bool, Optional[Dict[str, Any]], Optional[str]]:
        """Return (ok, raw_dps_or_codes_dict, error_message)."""

    @abstractmethod
    def send_codes(self, device: VacuumDevice, code_values: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
        """Send high-level Tuya DP code values (e.g. {'power_go': True})."""


from typing import Optional  # noqa: E402

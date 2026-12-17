"""Environment configuration and persistent JSON state storage."""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict

BASE_DIR = Path(__file__).resolve().parent.parent


def load_dotenv(env_path: Path | None = None) -> None:
    """Minimal zero-dependency .env loader (does not override existing OS env vars)."""
    target = env_path or (BASE_DIR / ".env")
    if not target.exists():
        return
    for raw_line in target.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


load_dotenv()


@dataclass
class Settings:
    host: str
    port: int
    transport_mode: str  # "lan" | "cloud" | "hybrid"
    data_dir: Path
    media_dir: Path
    app_pin: str
    poll_interval_idle_sec: int
    poll_interval_active_sec: int
    auto_rescan_sec: int
    # Spotify Web API OAuth2
    spotify_client_id: str
    spotify_client_secret: str
    spotify_redirect_uri: str
    # Optional Tuya Cloud OpenAPI (for VPS deployment without LAN)
    tuya_cloud_region: str
    tuya_cloud_client_id: str
    tuya_cloud_secret: str
    # On-robot D60S MAX voice packs (DP 35)
    voice_packs_dir: Path = BASE_DIR / "voice_packs"
    public_base_url: str = ""

    @classmethod
    def from_env(
        cls,
        data_dir: Path | None = None,
        media_dir: Path | None = None,
        voice_packs_dir: Path | None = None,
    ) -> "Settings":
        d_dir = data_dir or Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
        m_dir = media_dir or Path(os.getenv("MEDIA_DIR", str(BASE_DIR / "media")))
        vp_dir = voice_packs_dir or Path(os.getenv("VOICE_PACKS_DIR", str(BASE_DIR / "voice_packs")))
        d_dir.mkdir(parents=True, exist_ok=True)
        (m_dir / "music").mkdir(parents=True, exist_ok=True)
        (m_dir / "r2d2").mkdir(parents=True, exist_ok=True)
        vp_dir.mkdir(parents=True, exist_ok=True)
        port = int(os.getenv("PORT", "8799"))
        return cls(
            host=os.getenv("HOST", "0.0.0.0"),
            port=port,
            transport_mode=os.getenv("TRANSPORT_MODE", "lan").lower(),
            data_dir=d_dir,
            media_dir=m_dir,
            app_pin=os.getenv("APP_PIN", "").strip(),
            poll_interval_idle_sec=max(10, int(os.getenv("POLL_INTERVAL_IDLE_SEC", "30"))),
            poll_interval_active_sec=max(2, int(os.getenv("POLL_INTERVAL_ACTIVE_SEC", "2"))),
            auto_rescan_sec=max(30, int(os.getenv("AUTO_RESCAN_SEC", "180"))),
            spotify_client_id=os.getenv("SPOTIFY_CLIENT_ID", "").strip(),
            spotify_client_secret=os.getenv("SPOTIFY_CLIENT_SECRET", "").strip(),
            spotify_redirect_uri=os.getenv(
                "SPOTIFY_REDIRECT_URI", f"http://127.0.0.1:{port}/api/spotify/callback"
            ).strip(),
            tuya_cloud_region=os.getenv("TUYA_CLOUD_REGION", "us").strip(),
            tuya_cloud_client_id=os.getenv("TUYA_CLOUD_CLIENT_ID", "").strip(),
            tuya_cloud_secret=os.getenv("TUYA_CLOUD_SECRET", "").strip(),
            voice_packs_dir=vp_dir,
            public_base_url=os.getenv("PUBLIC_BASE_URL", "").strip(),
        )

    @property
    def devices_file(self) -> Path:
        return self.data_dir / "devices.json"

    @property
    def state_file(self) -> Path:
        return self.data_dir / "app_config.json"

    @property
    def network_cache_file(self) -> Path:
        return self.data_dir / "network_cache.json"

    @property
    def events_file(self) -> Path:
        return self.data_dir / "events.jsonl"

    @property
    def spotify_tokens_file(self) -> Path:
        return self.data_dir / "spotify_tokens.json"

    @property
    def music_dir(self) -> Path:
        return self.media_dir / "music"

    @property
    def r2d2_dir(self) -> Path:
        return self.media_dir / "r2d2"


def default_app_config() -> Dict[str, Any]:
    return {
        "schedules": [],
        "voicepack": {
            "enabled": True,
            "selected_pack_id": "__random_dj__",  # "__random_dj__" | "__rotate__" | specific pack id
            "dj_continuous": True,
            "last_pack_id": "",
            "last_voice_id": 6,
            "robot_volume": 100,
        },
        "unjam": {
            "enabled": True,
            "max_attempts": 3,
            "cooldown_sec": 12,
            "reverse_pulses": 3,
            "resume_after": True,
        },
        "media": {
            "r2d2_enabled": False,
            "r2d2_on_start": True,
            "r2d2_on_finish": True,
            "r2d2_on_error": True,
            "r2d2_volume": 0.9,
            "music_enabled": False,
            "music_backend": "local",  # "spotify" | "local" | "browser"
            "music_volume": 0.55,
            "local_track": "__shuffle__",
            "spotify_device_id": "",
            "spotify_playlist_url": "https://open.spotify.com/playlist/37i9dQZF1DXcF6B6QPhFDv",  # Classic Rock
            "server_audio_enabled": False,
            "browser_audio_enabled": False,
        },
        "notifications": {
            "macos_enabled": False,
            "telegram_enabled": False,
            "telegram_bot_token": "",
            "telegram_chat_id": "",
        },
        "room_names": {},
    }


class ConfigStore:
    """Thread-safe persistent JSON store for schedules, media, and notification settings."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.save(default_app_config())

    def _load_unlocked(self) -> Dict[str, Any]:
        base = default_app_config()
        if not self.path.exists():
            return base
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            for section in ("voicepack", "unjam", "media", "notifications", "room_names"):
                if isinstance(saved.get(section), dict):
                    base[section].update(saved[section])
            if isinstance(saved.get("schedules"), list):
                base["schedules"] = saved["schedules"]
        except Exception:
            pass
        return base

    def _save_unlocked(self, cfg: Dict[str, Any]) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def load(self) -> Dict[str, Any]:
        with self._lock:
            return self._load_unlocked()

    def save(self, cfg: Dict[str, Any]) -> None:
        with self._lock:
            self._save_unlocked(cfg)

    def update(self, mutator: Any) -> Dict[str, Any]:
        """Atomically load, mutate, and persist config under a single lock."""
        with self._lock:
            cfg = self._load_unlocked()
            mutator(cfg)
            self._save_unlocked(cfg)
            return cfg

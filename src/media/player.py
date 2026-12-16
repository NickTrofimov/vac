"""Media orchestrator: plays R2-D2 effects and American rock music during cleaning."""
from __future__ import annotations

import random
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from src.config import ConfigStore, Settings
from src.media.r2d2 import generate_r2d2_pack
from src.media.spotify import SpotifyClient

AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac", ".aiff"}


def _detect_local_player_cmd(file_path: Path, volume: float) -> Optional[List[str]]:
    """Pick cross-platform CLI audio player (macOS afplay or Linux mpv/ffplay/aplay)."""
    vol = max(0.05, min(1.5, float(volume)))
    if shutil.which("afplay"):
        return ["afplay", "-v", str(vol), str(file_path)]
    if shutil.which("mpv"):
        return ["mpv", "--no-video", "--really-quiet", f"--volume={int(vol * 100)}", str(file_path)]
    if shutil.which("ffplay"):
        return ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", "-volume", str(int(vol * 100)), str(file_path)]
    if shutil.which("aplay") and file_path.suffix.lower() == ".wav":
        return ["aplay", "-q", str(file_path)]
    return None


class MediaOrchestrator:
    """Coordinates R2-D2 sound effects and rock music across Spotify Connect, local audio, and browser WS."""

    def __init__(
        self,
        settings: Settings,
        config_store: ConfigStore,
        spotify: SpotifyClient,
        ws_broadcast: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        self.settings = settings
        self.config_store = config_store
        self.spotify = spotify
        self.ws_broadcast = ws_broadcast
        self.r2d2_files = generate_r2d2_pack(settings.r2d2_dir)

        self._music_lock = threading.Lock()
        self._music_proc: Optional[subprocess.Popen] = None
        self._music_stop_ev = threading.Event()
        self._music_thread: Optional[threading.Thread] = None
        self.music_playing: bool = False
        self.current_track: Optional[str] = None
        self.last_media_error: Optional[str] = None
        self.active_cleaners: set[str] = set()
        self._started_by_cleaning: bool = False

    def list_music_files(self) -> List[str]:
        if not self.settings.music_dir.exists():
            return []
        return sorted(
            p.name
            for p in self.settings.music_dir.iterdir()
            if p.is_file() and p.suffix.lower() in AUDIO_EXTS
        )

    def _emit_ws(self, payload: Dict[str, Any]) -> None:
        if self.ws_broadcast:
            try:
                self.ws_broadcast(payload)
            except Exception:
                pass

    def play_r2d2(self, kind: str) -> Dict[str, Any]:
        """Play one of: 'start', 'finish', 'error'."""
        path = self.r2d2_files.get(kind)
        if not path or not path.exists():
            return {"ok": False, "error": f"Неизвестный эффект R2-D2: {kind}"}

        cfg = self.config_store.load()["media"]
        vol = float(cfg.get("r2d2_volume", 0.9))

        if cfg.get("browser_audio_enabled", True):
            self._emit_ws(
                {
                    "type": "audio",
                    "action": "r2d2",
                    "kind": kind,
                    "url": f"/api/media/r2d2/{path.name}",
                    "volume": vol,
                }
            )

        if cfg.get("server_audio_enabled", True):
            cmd = _detect_local_player_cmd(path, vol)
            if cmd:
                threading.Thread(
                    target=lambda: subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL),
                    daemon=True,
                ).start()

        return {"ok": True, "kind": kind, "file": path.name}

    def start_music(self) -> Dict[str, Any]:
        cfg = self.config_store.load()["media"]
        backend = cfg.get("music_backend", "spotify")
        self.last_media_error = None

        with self._music_lock:
            if backend == "spotify":
                ok, msg = self.spotify.play(
                    playlist_or_track_url=cfg.get("spotify_playlist_url", ""),
                    device_id=cfg.get("spotify_device_id", ""),
                )
                if ok:
                    self.music_playing = True
                    self.current_track = "Spotify Connect"
                    return {"ok": True, "backend": "spotify", "message": msg}
                self.last_media_error = msg
                return {"ok": False, "backend": "spotify", "error": msg}

            files = self.list_music_files()
            if not files:
                err = "Нет MP3/WAV треков в папке media/music — загрузи рок-треки в разделе Медиа"
                self.last_media_error = err
                return {"ok": False, "backend": backend, "error": err}

            pref = cfg.get("local_track", "__shuffle__")
            chosen = random.choice(files) if pref == "__shuffle__" or pref not in files else pref

            if backend == "browser":
                self.music_playing = True
                self.current_track = chosen
                self._emit_ws(
                    {
                        "type": "audio",
                        "action": "music_start",
                        "url": f"/api/media/music/{chosen}",
                        "track": chosen,
                        "volume": float(cfg.get("music_volume", 0.55)),
                    }
                )
                return {"ok": True, "backend": "browser", "track": chosen}

            # Local server audio loop
            if self.music_playing and self._music_thread and self._music_thread.is_alive():
                return {"ok": True, "backend": "local", "track": self.current_track}

            self._music_stop_ev.clear()
            self.music_playing = True
            self.current_track = chosen
            self._music_thread = threading.Thread(target=self._local_music_loop, daemon=True)
            self._music_thread.start()
            return {"ok": True, "backend": "local", "track": chosen}

    def _local_music_loop(self) -> None:
        while not self._music_stop_ev.is_set():
            cfg = self.config_store.load()["media"]
            files = self.list_music_files()
            if not files:
                break
            pref = cfg.get("local_track", "__shuffle__")
            chosen = random.choice(files) if pref == "__shuffle__" or pref not in files else pref
            self.current_track = chosen
            cmd = _detect_local_player_cmd(self.settings.music_dir / chosen, float(cfg.get("music_volume", 0.55)))
            if not cmd:
                self.last_media_error = "На сервере не найден аудиоплеер (afplay/mpv/ffplay)"
                break
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self._music_proc = proc
                while proc.poll() is None:
                    if self._music_stop_ev.is_set():
                        proc.terminate()
                        try:
                            proc.wait(timeout=1.5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                        break
                    time.sleep(0.25)
            except Exception as exc:
                self.last_media_error = str(exc)
                time.sleep(1.0)
        self._music_proc = None
        self.music_playing = False
        self.current_track = None

    def stop_music(self) -> Dict[str, Any]:
        cfg = self.config_store.load()["media"]
        backend = cfg.get("music_backend", "spotify")

        with self._music_lock:
            self._music_stop_ev.set()
            if self._music_proc and self._music_proc.poll() is None:
                self._music_proc.terminate()
            if backend == "spotify" and self.spotify.connected and self.music_playing:
                self.spotify.pause(cfg.get("spotify_device_id", ""))
            self._emit_ws({"type": "audio", "action": "music_stop"})
            self.music_playing = False
            self.current_track = None
            return {"ok": True}

    # ---------- High-level vacuum event hooks ----------

    def on_cleaning_started(self, device_id: str) -> None:
        cfg = self.config_store.load()["media"]
        was_empty = len(self.active_cleaners) == 0
        self.active_cleaners.add(device_id)
        if not was_empty:
            return

        if cfg.get("r2d2_enabled", True) and cfg.get("r2d2_on_start", True):
            self.play_r2d2("start")

        if cfg.get("music_enabled", True):
            self._started_by_cleaning = True

            def _delayed_rock():
                # Let R2-D2 chirp finish cleanly before rock kicks in
                time.sleep(0.9)
                if device_id in self.active_cleaners:
                    self.start_music()

            threading.Thread(target=_delayed_rock, daemon=True).start()

    def on_cleaning_stopped(self, device_id: str, play_finish_r2d2: bool = True) -> None:
        cfg = self.config_store.load()["media"]
        was_cleaning = device_id in self.active_cleaners
        self.active_cleaners.discard(device_id)
        if not was_cleaning:
            return

        if len(self.active_cleaners) == 0 and self._started_by_cleaning:
            self.stop_music()
            self._started_by_cleaning = False

        if play_finish_r2d2 and cfg.get("r2d2_enabled", True) and cfg.get("r2d2_on_finish", True):
            self.play_r2d2("finish")

    def on_device_error(self, device_id: str) -> None:
        cfg = self.config_store.load()["media"]
        self.active_cleaners.discard(device_id)
        if len(self.active_cleaners) == 0 and self._started_by_cleaning:
            self.stop_music()
            self._started_by_cleaning = False
        if cfg.get("r2d2_enabled", True) and cfg.get("r2d2_on_error", True):
            self.play_r2d2("error")

    def status_dict(self) -> Dict[str, Any]:
        return {
            "config": self.config_store.load()["media"],
            "music_playing": self.music_playing,
            "current_track": self.current_track,
            "last_error": self.last_media_error,
            "music_files": self.list_music_files(),
            "spotify": self.spotify.status_summary(),
        }

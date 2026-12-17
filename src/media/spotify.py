"""Spotify Web API OAuth2 + Spotify Connect controller (works 24/7 on any server)."""
from __future__ import annotations

import base64
import json
import secrets
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

SPOTIFY_AUTH_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_API_BASE = "https://api.spotify.com/v1"
SPOTIFY_SCOPES = " ".join(
    [
        "user-read-playback-state",
        "user-modify-playback-state",
        "user-read-currently-playing",
        "playlist-read-private",
    ]
)


def parse_spotify_uri(raw: str) -> Tuple[Optional[str], Optional[str]]:
    """Parse open.spotify.com URL or spotify: URI -> (kind, uri).

    Examples:
      https://open.spotify.com/playlist/37i9dQZF1DXcF6B6QPhFDv?si=abc
        -> ("playlist", "spotify:playlist:37i9dQZF1DXcF6B6QPhFDv")
      spotify:track:4uLU6hMCjMI75M1A2tKUQC
        -> ("track", "spotify:track:4uLU6hMCjMI75M1A2tKUQC")
    """
    val = (raw or "").strip()
    if not val:
        return None, None
    if val.startswith("spotify:"):
        parts = val.split(":")
        if len(parts) >= 3 and parts[1] in ("track", "playlist", "album", "artist"):
            return parts[1], f"spotify:{parts[1]}:{parts[2]}"
        return None, None
    if "open.spotify.com/" in val:
        tail = val.split("open.spotify.com/", 1)[1].split("?", 1)[0].strip("/")
        parts = [p for p in tail.split("/") if p and not p.startswith("intl-")]
        if len(parts) >= 2 and parts[0] in ("track", "playlist", "album", "artist"):
            return parts[0], f"spotify:{parts[0]}:{parts[1]}"
    return None, None


class SpotifyClient:
    """Handles Spotify OAuth2 login, token refresh, and Spotify Connect playback control."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        tokens_file: Path,
        http_session: Optional[requests.Session] = None,
    ):
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self.redirect_uri = redirect_uri.strip()
        self.tokens_file = tokens_file
        self.session = http_session or requests.Session()
        self._lock = threading.Lock()
        self._pending_states: Dict[str, float] = {}
        self._tokens: Dict[str, Any] = self._load_tokens()

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    @property
    def connected(self) -> bool:
        return bool(self._tokens.get("refresh_token") or self._tokens.get("access_token"))

    def _load_tokens(self) -> Dict[str, Any]:
        if self.tokens_file.exists():
            try:
                return json.loads(self.tokens_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {}

    def _save_tokens(self) -> None:
        self.tokens_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.tokens_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._tokens, indent=2), encoding="utf-8")
        tmp.replace(self.tokens_file)

    def _basic_auth_header(self) -> Dict[str, str]:
        raw = f"{self.client_id}:{self.client_secret}".encode("utf-8")
        return {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii")}

    def build_auth_url(self) -> Tuple[Optional[str], Optional[str]]:
        if not self.configured:
            return None, "SPOTIFY_CLIENT_ID и SPOTIFY_CLIENT_SECRET не заданы в .env"
        state = secrets.token_urlsafe(16)
        with self._lock:
            # Prune old states
            now = time.time()
            self._pending_states = {k: v for k, v in self._pending_states.items() if now - v < 600}
            self._pending_states[state] = now
        params = {
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "scope": SPOTIFY_SCOPES,
            "state": state,
            "show_dialog": "true",
        }
        return f"{SPOTIFY_AUTH_URL}?{urllib.parse.urlencode(params)}", None

    def exchange_code(self, code: str, state: str) -> Tuple[bool, str]:
        if not self.configured:
            return False, "Spotify не настроен в .env"
        with self._lock:
            if state not in self._pending_states:
                return False, "Неверный или устаревший OAuth state"
            self._pending_states.pop(state, None)

        resp = self.session.post(
            SPOTIFY_TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect_uri,
            },
            headers=self._basic_auth_header(),
            timeout=10,
        )
        if resp.status_code != 200:
            return False, f"Spotify OAuth error ({resp.status_code}): {resp.text[:200]}"
        payload = resp.json()
        with self._lock:
            self._tokens = {
                "access_token": payload["access_token"],
                "refresh_token": payload.get("refresh_token", self._tokens.get("refresh_token", "")),
                "expires_at": time.time() + int(payload.get("expires_in", 3600)) - 60,
            }
            self._save_tokens()
        return True, "Spotify подключён!"

    def disconnect(self) -> None:
        with self._lock:
            self._tokens = {}
            if self.tokens_file.exists():
                self.tokens_file.unlink()

    def ensure_access_token(self) -> Tuple[Optional[str], Optional[str]]:
        if not self.configured:
            return None, "Spotify не настроен в .env"
        with self._lock:
            tok = self._tokens.get("access_token")
            exp = float(self._tokens.get("expires_at", 0))
            refresh = self._tokens.get("refresh_token")

        if tok and time.time() < exp:
            return tok, None
        if not refresh:
            return None, "Нужно войти в Spotify через кнопку «Войти в Spotify»"

        resp = self.session.post(
            SPOTIFY_TOKEN_URL,
            data={"grant_type": "refresh_token", "refresh_token": refresh},
            headers=self._basic_auth_header(),
            timeout=10,
        )
        if resp.status_code != 200:
            return None, f"Не удалось обновить токен Spotify ({resp.status_code}): {resp.text[:160]}"
        payload = resp.json()
        with self._lock:
            self._tokens["access_token"] = payload["access_token"]
            if payload.get("refresh_token"):
                self._tokens["refresh_token"] = payload["refresh_token"]
            self._tokens["expires_at"] = time.time() + int(payload.get("expires_in", 3600)) - 60
            self._save_tokens()
            return self._tokens["access_token"], None

    def list_devices(self) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        token, err = self.ensure_access_token()
        if err:
            return [], err
        resp = self.session.get(
            f"{SPOTIFY_API_BASE}/me/player/devices",
            headers={"Authorization": f"Bearer {token}"},
            timeout=8,
        )
        if resp.status_code != 200:
            return [], f"Spotify devices error ({resp.status_code}): {resp.text[:160]}"
        return resp.json().get("devices", []), None

    def play(self, playlist_or_track_url: str = "", device_id: str = "") -> Tuple[bool, str]:
        token, err = self.ensure_access_token()
        if err:
            return False, err

        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        params = {"device_id": device_id} if device_id else {}
        kind, uri = parse_spotify_uri(playlist_or_track_url)

        body: Dict[str, Any] = {}
        if kind == "track" and uri:
            body["uris"] = [uri]
        elif uri:
            body["context_uri"] = uri

        resp = self.session.put(
            f"{SPOTIFY_API_BASE}/me/player/play",
            headers=headers,
            params=params,
            json=body if body else None,
            timeout=10,
        )
        if resp.status_code in (200, 202, 204):
            # Enable shuffle for playlists so rock doesn't always start on track 1
            if kind == "playlist":
                try:
                    self.session.put(
                        f"{SPOTIFY_API_BASE}/me/player/shuffle",
                        headers={"Authorization": f"Bearer {token}"},
                        params={**params, "state": "true"},
                        timeout=5,
                    )
                except Exception:
                    pass
            return True, "Spotify играет"
        if resp.status_code == 404:
            return False, "Нет активного устройства Spotify Connect — открой Spotify на колонке/телефоне/ПК и выбери устройство"
        if resp.status_code == 403:
            return False, "Spotify Connect требует Spotify Premium аккаунт (или выбери режим «Свои MP3 треки»)"
        return False, f"Spotify play error ({resp.status_code}): {resp.text[:180]}"

    def pause(self, device_id: str = "") -> Tuple[bool, str]:
        token, err = self.ensure_access_token()
        if err:
            return False, err
        params = {"device_id": device_id} if device_id else {}
        resp = self.session.put(
            f"{SPOTIFY_API_BASE}/me/player/pause",
            headers={"Authorization": f"Bearer {token}"},
            params=params,
            timeout=8,
        )
        if resp.status_code in (200, 202, 204):
            return True, "Spotify на паузе"
        return False, f"Spotify pause ({resp.status_code}): {resp.text[:160]}"

    def status_summary(self) -> Dict[str, Any]:
        return {
            "configured": self.configured,
            "connected": self.connected,
            "redirect_uri": self.redirect_uri,
        }

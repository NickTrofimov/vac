"""Tests for Spotify Web API OAuth2 client, URL parser, and Connect playback."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import parse_qs, urlparse

from src.media.spotify import SpotifyClient, parse_spotify_uri


class DummyResponse:
    def __init__(self, status_code: int, payload: Dict[str, Any] | None = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text or str(self._payload)

    def json(self) -> Dict[str, Any]:
        return self._payload


class FakeHttpSession:
    def __init__(self):
        self.calls: List[Dict[str, Any]] = []
        self.next_responses: List[DummyResponse] = []

    def queue(self, *responses: DummyResponse) -> None:
        self.next_responses.extend(responses)

    def _pop(self, method: str, url: str, **kwargs) -> DummyResponse:
        self.calls.append({"method": method, "url": url, **kwargs})
        return self.next_responses.pop(0) if self.next_responses else DummyResponse(204)

    def post(self, url: str, **kwargs) -> DummyResponse:
        return self._pop("POST", url, **kwargs)

    def get(self, url: str, **kwargs) -> DummyResponse:
        return self._pop("GET", url, **kwargs)

    def put(self, url: str, **kwargs) -> DummyResponse:
        return self._pop("PUT", url, **kwargs)


def test_parse_spotify_uri_variants():
    assert parse_spotify_uri("https://open.spotify.com/playlist/37i9dQZF1DXcF6B6QPhFDv?si=xyz") == (
        "playlist",
        "spotify:playlist:37i9dQZF1DXcF6B6QPhFDv",
    )
    assert parse_spotify_uri("https://open.spotify.com/intl-ru/track/4uLU6hMCjMI75M1A2tKUQC") == (
        "track",
        "spotify:track:4uLU6hMCjMI75M1A2tKUQC",
    )
    assert parse_spotify_uri("spotify:album:1DFixLWuPkv3KT3TnV35m3") == (
        "album",
        "spotify:album:1DFixLWuPkv3KT3TnV35m3",
    )
    assert parse_spotify_uri("not a spotify link") == (None, None)


def test_oauth_flow_token_refresh_and_connect_play_pause(tmp_path: Path):
    http = FakeHttpSession()
    sp = SpotifyClient(
        client_id="cid",
        client_secret="csec",
        redirect_uri="http://127.0.0.1:8799/api/spotify/callback",
        tokens_file=tmp_path / "tokens.json",
        http_session=http,
    )

    auth_url, err = sp.build_auth_url()
    assert err is None and auth_url is not None
    qs = parse_qs(urlparse(auth_url).query)
    state = qs["state"][0]
    assert qs["client_id"][0] == "cid"

    # Exchange code for tokens
    http.queue(DummyResponse(200, {"access_token": "tok1", "refresh_token": "ref1", "expires_in": 3600}))
    ok, _ = sp.exchange_code("auth_code_123", state)
    assert ok is True
    assert sp.connected is True

    # Invalid state rejected
    ok_bad, _ = sp.exchange_code("auth_code_123", "wrong_state")
    assert ok_bad is False

    # List Spotify Connect devices
    http.queue(DummyResponse(200, {"devices": [{"id": "dev1", "name": "Living Room Speaker", "type": "Speaker"}]}))
    devs, derr = sp.list_devices()
    assert derr is None
    assert devs[0]["name"] == "Living Room Speaker"

    # Play American rock playlist -> calls play + shuffle
    http.queue(DummyResponse(204), DummyResponse(204))
    ok_p, _ = sp.play("https://open.spotify.com/playlist/37i9dQZF1DXcF6B6QPhFDv", device_id="dev1")
    assert ok_p is True
    play_call = [c for c in http.calls if c["url"].endswith("/me/player/play")][0]
    assert play_call["json"] == {"context_uri": "spotify:playlist:37i9dQZF1DXcF6B6QPhFDv"}
    assert play_call["params"] == {"device_id": "dev1"}

    # Force expiry -> auto refresh via refresh_token on pause
    sp._tokens["expires_at"] = time.time() - 10
    http.queue(
        DummyResponse(200, {"access_token": "tok2", "expires_in": 3600}),
        DummyResponse(204),
    )
    ok_pause, _ = sp.pause(device_id="dev1")
    assert ok_pause is True
    assert sp._tokens["access_token"] == "tok2"

    # Handle 404 (no active device) gracefully
    http.queue(DummyResponse(404, {"error": {"message": "No active device"}}))
    ok_404, msg_404 = sp.play()
    assert ok_404 is False
    assert "устройства" in msg_404

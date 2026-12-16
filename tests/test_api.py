"""End-to-end FastAPI integration tests (REST, media upload, R2-D2, Spotify OAuth, APP_PIN)."""
from __future__ import annotations

from fastapi.testclient import TestClient

from src.api import create_app
from src.config import Settings
from src.media.spotify import SpotifyClient
from tests.conftest import FakeTransport
from tests.test_spotify import DummyResponse, FakeHttpSession


def test_api_full_lifecycle_and_pin_protection(tmp_settings: Settings, fake_transport: FakeTransport):
    tmp_settings.app_pin = "4242"
    http = FakeHttpSession()
    sp = SpotifyClient(
        client_id="cid",
        client_secret="csec",
        redirect_uri="http://127.0.0.1:8799/api/spotify/callback",
        tokens_file=tmp_settings.spotify_tokens_file,
        http_session=http,
    )
    app = create_app(settings=tmp_settings, transport=fake_transport, spotify=sp, start_background=False)
    # Disable actual local afplay in test environment
    cfg = app.state.store.load()
    cfg["media"]["server_audio_enabled"] = False
    app.state.store.save(cfg)

    with TestClient(app) as client:
        # Health is always public (for Docker healthcheck)
        h = client.get("/api/health")
        assert h.status_code == 200
        assert h.json()["ok"] is True

        # Protected endpoints reject without PIN
        assert client.get("/api/state").status_code == 401

        # Login with wrong PIN fails, right PIN sets cookie
        assert client.post("/api/auth/login", json={"pin": "0000"}).status_code == 401
        assert client.post("/api/auth/login", json={"pin": "4242"}).status_code == 200

        # Scan + State
        scan = client.post("/api/scan")
        assert scan.status_code == 200
        assert len(scan.json()["matched"]) == 2

        st = client.get("/api/state").json()
        assert len(st["devices"]) == 2

        # Actions: reset_map, start, dock
        rm = client.post("/api/devices/dev_d60s/action", json={"action": "reset_map"})
        assert rm.status_code == 200 and rm.json()["ok"] is True

        dock = client.post("/api/devices/dev_s1/action", json={"action": "dock"})
        assert dock.status_code == 200 and dock.json()["ok"] is True

        # Schedule CRUD
        sc = client.post(
            "/api/schedules",
            json={"device_id": "dev_d60s", "time": "14:15", "days": ["mon", "fri"], "suction": "strong"},
        )
        assert sc.status_code == 200
        sid = sc.json()["schedule"]["id"]
        assert client.patch(f"/api/schedules/{sid}", json={"enabled": False}).status_code == 200
        assert client.delete(f"/api/schedules/{sid}").status_code == 200

        # R2-D2 effect trigger & WAV download
        r2 = client.post("/api/media/r2d2/start")
        assert r2.status_code == 200
        wav_resp = client.get("/api/media/r2d2/r2d2_start.wav")
        assert wav_resp.status_code == 200
        assert wav_resp.content[:4] == b"RIFF"

        # Upload American rock track & verify serving + deletion
        up = client.post(
            "/api/media/music/upload",
            files={"file": ("acdc_thunderstruck.mp3", b"ID3dummyrockbytes", "audio/mpeg")},
        )
        assert up.status_code == 200
        assert "acdc_thunderstruck.mp3" in up.json()["music_files"]
        dl = client.get("/api/media/music/acdc_thunderstruck.mp3")
        assert dl.status_code == 200 and dl.content == b"ID3dummyrockbytes"
        assert client.delete("/api/media/music/acdc_thunderstruck.mp3").status_code == 200

        # Spotify login redirect + OAuth callback + devices
        login_r = client.get("/api/spotify/login", follow_redirects=False)
        assert login_r.status_code in (302, 307)
        assert "accounts.spotify.com/authorize" in login_r.headers["location"]

        # Extract state from redirect URL
        from urllib.parse import parse_qs, urlparse

        oauth_state = parse_qs(urlparse(login_r.headers["location"]).query)["state"][0]
        http.queue(DummyResponse(200, {"access_token": "tokA", "refresh_token": "refA", "expires_in": 3600}))
        cb = client.get(f"/api/spotify/callback?code=mycode&state={oauth_state}", follow_redirects=False)
        assert cb.status_code in (302, 307)
        assert "spotify_ok=1" in cb.headers["location"]

        http.queue(DummyResponse(200, {"devices": [{"id": "sp1", "name": "Sonos Rock", "type": "Speaker"}]}))
        devs_r = client.get("/api/spotify/devices")
        assert devs_r.status_code == 200
        assert devs_r.json()["devices"][0]["name"] == "Sonos Rock"

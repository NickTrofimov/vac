"""FastAPI REST + WebSocket backend for Sheliki Control v2."""
from __future__ import annotations

import asyncio
import json
import re
import urllib.parse
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional, Set

from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response

from src.config import BASE_DIR, ConfigStore, Settings
from src.controller import VacuumController
from src.map_engine import MapManager
from src.media.player import AUDIO_EXTS, MediaOrchestrator
from src.media.r2d2 import R2D2_EMOTION_CATALOG, synth_r2d2_emotion
from src.media.spotify import SpotifyClient
from src.models import (
    ActionRequest,
    DanceStartRequest,
    MediaSettingsRequest,
    NotificationSettingsRequest,
    PinLoginRequest,
    RoomCleanRequest,
    RoomNamesRequest,
    ScheduleCreateRequest,
    ScheduleToggleRequest,
    SpotCleanRequest,
    UnjamSettingsRequest,
    VirtualAreasRequest,
    VirtualWallsRequest,
    VoicePackFlashRequest,
    VoicePackSettingsRequest,
    ZoneCleanRequest,
)
from src.scheduler import CleaningScheduler
from src.transport.base import VacuumTransport
from src.transport.tuya_cloud import HybridTransport, TuyaCloudTransport
from src.transport.tuya_lan import TuyaLanTransport, get_local_ip
from src.voicepack import VOICE_SAMPLE_RATE, VoicePackManager, floats_to_wav_bytes

WEB_INDEX = BASE_DIR / "web" / "index.html"
FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<circle cx="32" cy="32" r="28" fill="#0f172a" stroke="#38bdf8" stroke-width="5"/>'
    '<circle cx="32" cy="32" r="10" fill="#38bdf8"/>'
    "</svg>"
)
MAX_MAP_IMPORT_BYTES = 5 * 1024 * 1024


def _safe_filename(name: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9а-яА-ЯёЁ._-]", "_", Path(name).name)
    return clean[:120] or "track.mp3"


class WsHub:
    """Thread-safe WebSocket broadcaster bridged into FastAPI's asyncio event loop."""

    def __init__(self):
        self.clients: Set[WebSocket] = set()
        self.loop: Optional[asyncio.AbstractEventLoop] = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.clients.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self.clients.discard(ws)

    async def _send_all(self, payload: Dict[str, Any]) -> None:
        dead = []
        txt = json.dumps(payload, ensure_ascii=False)
        for ws in list(self.clients):
            try:
                await ws.send_text(txt)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)

    def broadcast(self, payload: Dict[str, Any]) -> None:
        if not self.clients or not self.loop or self.loop.is_closed():
            return
        try:
            asyncio.run_coroutine_threadsafe(self._send_all(payload), self.loop)
        except Exception:
            pass


def build_transport(settings: Settings) -> VacuumTransport:
    lan = TuyaLanTransport(cache_file=settings.network_cache_file)
    cloud = TuyaCloudTransport(
        region=settings.tuya_cloud_region,
        client_id=settings.tuya_cloud_client_id,
        secret=settings.tuya_cloud_secret,
    )
    if settings.transport_mode == "cloud":
        return cloud
    if settings.transport_mode == "hybrid":
        return HybridTransport(lan, cloud)
    return lan


def create_app(
    settings: Optional[Settings] = None,
    transport: Optional[VacuumTransport] = None,
    spotify: Optional[SpotifyClient] = None,
    start_background: bool = True,
) -> FastAPI:
    cfg_settings = settings or Settings.from_env()
    store = ConfigStore(cfg_settings.state_file)
    ws_hub = WsHub()

    sp_client = spotify or SpotifyClient(
        client_id=cfg_settings.spotify_client_id,
        client_secret=cfg_settings.spotify_client_secret,
        redirect_uri=cfg_settings.spotify_redirect_uri,
        tokens_file=cfg_settings.spotify_tokens_file,
    )
    media = MediaOrchestrator(cfg_settings, store, sp_client, ws_broadcast=ws_hub.broadcast)
    voicepack = VoicePackManager(cfg_settings, store)
    map_mgr = MapManager(
        data_dir=cfg_settings.data_dir,
        region=cfg_settings.tuya_cloud_region,
        client_id=cfg_settings.tuya_cloud_client_id,
        secret=cfg_settings.tuya_cloud_secret,
    )
    tr = transport or build_transport(cfg_settings)

    def build_state_payload() -> Dict[str, Any]:
        app_cfg = store.load()
        return {
            "server_ip": get_local_ip(),
            "port": cfg_settings.port,
            "transport_mode": cfg_settings.transport_mode,
            "auth_required": bool(cfg_settings.app_pin),
            "devices": [d.to_dict() for d in controller.devices.values()],
            "schedules": scheduler.list_schedules(),
            "events": controller.recent_events(60),
            "media": media.status_dict(),
            "voicepack": voicepack.status_dict(),
            "dance": controller.dance.status_dict(),
            "dance_presets": controller.dance.list_presets(),
            "unjam": app_cfg.get("unjam", {}),
            "map_cloud_configured": map_mgr.cloud_configured,
            "r2d2_catalog": R2D2_EMOTION_CATALOG,
            "notifications": app_cfg.get("notifications", {}),
        }

    def push_state() -> None:
        ws_hub.broadcast({"type": "state", "data": build_state_payload()})

    controller = VacuumController(
        settings=cfg_settings,
        config_store=store,
        transport=tr,
        media=media,
        on_state_change=push_state,
        voicepack=voicepack,
        map_manager=map_mgr,
    )
    scheduler = CleaningScheduler(store, controller)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        ws_hub.bind_loop(asyncio.get_running_loop())
        if start_background:
            controller.start_watchdog()
            scheduler.start()
        yield
        media.stop_music()
        if start_background:
            scheduler.stop()
            controller.stop_watchdog()

    app = FastAPI(title="Sheliki Control v2", lifespan=lifespan)

    # Expose internals for testing/introspection
    app.state.settings = cfg_settings
    app.state.store = store
    app.state.controller = controller
    app.state.scheduler = scheduler
    app.state.media = media
    app.state.voicepack = voicepack
    app.state.map_manager = map_mgr
    app.state.spotify = sp_client

    def require_pin(request: Request) -> None:
        if not cfg_settings.app_pin:
            return
        supplied = (
            request.headers.get("X-App-Pin")
            or request.query_params.get("pin")
            or request.cookies.get("sheliki_pin")
            or ""
        )
        if supplied != cfg_settings.app_pin:
            raise HTTPException(status_code=401, detail="Invalid or missing APP_PIN")

    @app.get("/api/health")
    def health():
        return {
            "ok": True,
            "transport": cfg_settings.transport_mode,
            "devices_count": len(controller.devices),
            "online_count": sum(1 for d in controller.devices.values() if d.online),
        }

    @app.post("/api/auth/login")
    def pin_login(req: PinLoginRequest):
        pin = req.pin.strip()
        if cfg_settings.app_pin and pin != cfg_settings.app_pin:
            raise HTTPException(status_code=401, detail="Неверный PIN")
        resp = JSONResponse({"ok": True})
        if cfg_settings.app_pin:
            resp.set_cookie("sheliki_pin", pin, httponly=True, samesite="lax", max_age=86400 * 30)
        return resp

    @app.get("/favicon.ico")
    def favicon():
        return Response(content=FAVICON_SVG, media_type="image/svg+xml")

    @app.get("/")
    def index():
        return FileResponse(WEB_INDEX)

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket):
        if cfg_settings.app_pin:
            pin = ws.query_params.get("pin") or ws.cookies.get("sheliki_pin") or ""
            if pin != cfg_settings.app_pin:
                await ws.close(code=4401)
                return
        await ws_hub.connect(ws)
        try:
            await ws.send_text(json.dumps({"type": "state", "data": build_state_payload()}, ensure_ascii=False))
            while True:
                await ws.receive_text()
        except WebSocketDisconnect:
            ws_hub.disconnect(ws)
        except Exception:
            ws_hub.disconnect(ws)

    @app.get("/api/state", dependencies=[Depends(require_pin)])
    def get_state():
        return build_state_payload()

    @app.post("/api/scan", dependencies=[Depends(require_pin)])
    def scan_devices():
        return controller.discover()

    @app.post("/api/devices/{dev_id}/action", dependencies=[Depends(require_pin)])
    def device_action(dev_id: str, req: ActionRequest):
        if dev_id not in controller.devices:
            raise HTTPException(status_code=404, detail="Device not found")
        return controller.perform_action(dev_id, req.action, req.value, source="web_ui")

    @app.post("/api/devices/{dev_id}/dance/start", dependencies=[Depends(require_pin)])
    def dance_start(dev_id: str, req: DanceStartRequest):
        dev = controller.devices.get(dev_id)
        if not dev:
            raise HTTPException(status_code=404, detail="Device not found")
        return controller.dance.start(
            dev,
            preset_id=req.preset,
            with_music=req.with_music,
            pack_id=req.pack_id,
            loops=req.loops,
            return_to_dock=req.return_to_dock,
        )

    @app.post("/api/devices/{dev_id}/dance/stop", dependencies=[Depends(require_pin)])
    def dance_stop(dev_id: str):
        dev = controller.devices.get(dev_id)
        if not dev:
            raise HTTPException(status_code=404, detail="Device not found")
        return controller.dance.stop(dev, silence_music=True)

    # ---------- Schedules ----------

    @app.post("/api/schedules", dependencies=[Depends(require_pin)])
    def create_schedule(req: ScheduleCreateRequest):
        if req.device_id not in controller.devices:
            raise HTTPException(status_code=404, detail="Device not found")
        sched = scheduler.add_schedule(req.device_id, req.time, req.days, req.suction, req.label)
        push_state()
        return {"ok": True, "schedule": sched}

    @app.patch("/api/schedules/{schedule_id}", dependencies=[Depends(require_pin)])
    def toggle_schedule(schedule_id: str, req: ScheduleToggleRequest):
        if not scheduler.toggle_schedule(schedule_id, req.enabled):
            raise HTTPException(status_code=404, detail="Schedule not found")
        push_state()
        return {"ok": True}

    @app.delete("/api/schedules/{schedule_id}", dependencies=[Depends(require_pin)])
    def delete_schedule(schedule_id: str):
        if not scheduler.delete_schedule(schedule_id):
            raise HTTPException(status_code=404, detail="Schedule not found")
        push_state()
        return {"ok": True}

    # ---------- On-Robot Speaker Voice Packs (D60S MAX DP 35) ----------

    @app.get("/api/voicepacks", dependencies=[Depends(require_pin)])
    def list_voicepacks():
        return {"ok": True, "voicepack": voicepack.status_dict()}

    @app.post("/api/voicepacks/settings", dependencies=[Depends(require_pin)])
    def update_voicepack_settings(req: VoicePackSettingsRequest):
        voicepack.update_config(req.model_dump())
        push_state()
        return {"ok": True, "voicepack": voicepack.status_dict()}

    @app.post("/api/voicepacks/flash", dependencies=[Depends(require_pin)])
    def flash_voicepack(req: VoicePackFlashRequest):
        dev = controller.devices.get(req.device_id)
        if not dev:
            raise HTTPException(status_code=404, detail="Device not found")
        pack_id = req.pack_id
        if pack_id in ("__rotate__", "__random_dj__"):
            picked = voicepack.pick_next_pack()
            if not picked:
                raise HTTPException(status_code=400, detail="Нет доступных голосовых пакетов")
            pack_id = picked["id"]
        res = voicepack.flash_pack(dev, tr, pack_id)
        controller.append_event(
            "info" if res.get("ok") else "error",
            dev.name,
            dev.id,
            f"Заливка трека «{res.get('pack_name', pack_id)}»: {'OK' if res.get('ok') else res.get('error')}",
        )
        if res.get("ok") and req.start_after:
            start_res = controller.start_cleaning_reliable(dev, source="voicepack_flash")
            res["start_result"] = start_res
        push_state()
        return res

    @app.get("/api/voicepacks/files/{filename}")
    def serve_voicepack_file(filename: str):
        target = cfg_settings.voice_packs_dir / Path(filename).name
        if not target.exists() or target.suffix != ".gz":
            raise HTTPException(status_code=404, detail="Voice pack file not found")
        return FileResponse(target, media_type="application/gzip")

    @app.get("/api/media/r2d2/emotion/{kind}.wav")
    def serve_r2d2_emotion(kind: str):
        if kind not in R2D2_EMOTION_CATALOG:
            raise HTTPException(status_code=404, detail=f"Unknown emotion: {kind}")
        wav_bytes = floats_to_wav_bytes(synth_r2d2_emotion(kind, sr=VOICE_SAMPLE_RATE), sr=VOICE_SAMPLE_RATE)
        return Response(content=wav_bytes, media_type="audio/wav")

    @app.post("/api/unjam/settings", dependencies=[Depends(require_pin)])
    def update_unjam_settings(req: UnjamSettingsRequest):
        cfg = store.update(lambda c: c["unjam"].update(req.model_dump()))
        push_state()
        return {"ok": True, "unjam": cfg["unjam"]}

    # ---------- Apartment Map & Local LAN Zone/Room/Spot Cleaning (DP 15) ----------

    def _apply_room_names(dev_id: str, decoded: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not decoded:
            return None
        custom = (store.load().get("room_names") or {}).get(dev_id) or {}
        if custom and isinstance(decoded.get("rooms"), list):
            for r in decoded["rooms"]:
                override = custom.get(str(r.get("id")))
                if override:
                    r["name"] = override
        return decoded

    @app.get("/api/map/{dev_id}", dependencies=[Depends(require_pin)])
    def get_cached_map(dev_id: str):
        if dev_id not in controller.devices:
            raise HTTPException(status_code=404, detail="Device not found")
        cached = _apply_room_names(dev_id, map_mgr.load_cached_map(dev_id))
        return {
            "ok": True,
            "has_map": cached is not None,
            "cloud_configured": map_mgr.cloud_configured,
            "map": cached,
        }

    @app.post("/api/map/{dev_id}/room_names", dependencies=[Depends(require_pin)])
    def save_room_names(dev_id: str, req: RoomNamesRequest):
        if dev_id not in controller.devices:
            raise HTTPException(status_code=404, detail="Device not found")
        cleaned = {str(k): str(v).strip()[:40] for k, v in req.names.items() if str(v).strip()}

        def _mut(cfg: Dict[str, Any]) -> None:
            rn = cfg.setdefault("room_names", {})
            rn.setdefault(dev_id, {}).update(cleaned)

        store.update(_mut)
        push_state()
        return {"ok": True, "names": cleaned}

    @app.post("/api/map/{dev_id}/sync", dependencies=[Depends(require_pin)])
    def sync_map_from_cloud(dev_id: str):
        if dev_id not in controller.devices:
            raise HTTPException(status_code=404, detail="Device not found")
        ok, decoded, err = map_mgr.fetch_from_tuya_cloud(dev_id)
        if not ok:
            return {"ok": False, "error": err}
        decoded = _apply_room_names(dev_id, decoded)
        dev = controller.devices[dev_id]
        controller.append_event("info", dev.name, dev.id, f"Карта квартиры загружена ({decoded['width']}×{decoded['height']}, комнат: {len(decoded['rooms'])})")
        push_state()
        return {"ok": True, "map": decoded}

    @app.post("/api/map/{dev_id}/import", dependencies=[Depends(require_pin)])
    async def import_map_binary(dev_id: str, file: UploadFile = File(...)):
        if dev_id not in controller.devices:
            raise HTTPException(status_code=404, detail="Device not found")
        raw = await file.read(MAX_MAP_IMPORT_BYTES + 1)
        if not raw:
            raise HTTPException(status_code=400, detail="Пустой файл карты")
        if len(raw) > MAX_MAP_IMPORT_BYTES:
            raise HTTPException(status_code=413, detail="Файл карты больше 5 МБ")
        try:
            decoded = _apply_room_names(dev_id, map_mgr.import_raw_map(dev_id, raw))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Не удалось разобрать карту: {exc}")
        push_state()
        return {"ok": True, "map": decoded}

    @app.post("/api/map/{dev_id}/clean_zones", dependencies=[Depends(require_pin)])
    def api_clean_zones(dev_id: str, req: ZoneCleanRequest):
        if dev_id not in controller.devices:
            raise HTTPException(status_code=404, detail="Device not found")
        return controller.clean_zones(dev_id, req.zones, clean_times=req.clean_times)

    @app.post("/api/map/{dev_id}/clean_rooms", dependencies=[Depends(require_pin)])
    def api_clean_rooms(dev_id: str, req: RoomCleanRequest):
        if dev_id not in controller.devices:
            raise HTTPException(status_code=404, detail="Device not found")
        return controller.clean_rooms(dev_id, req.room_ids, clean_times=req.clean_times)

    @app.post("/api/map/{dev_id}/goto_spot", dependencies=[Depends(require_pin)])
    def api_goto_spot(dev_id: str, req: SpotCleanRequest):
        if dev_id not in controller.devices:
            raise HTTPException(status_code=404, detail="Device not found")
        return controller.goto_spot(dev_id, req.x, req.y)

    @app.post("/api/map/{dev_id}/virtual_areas", dependencies=[Depends(require_pin)])
    def api_virtual_areas(dev_id: str, req: VirtualAreasRequest):
        if dev_id not in controller.devices:
            raise HTTPException(status_code=404, detail="Device not found")
        return controller.set_virtual_areas(dev_id, req.areas)

    @app.post("/api/map/{dev_id}/virtual_walls", dependencies=[Depends(require_pin)])
    def api_virtual_walls(dev_id: str, req: VirtualWallsRequest):
        if dev_id not in controller.devices:
            raise HTTPException(status_code=404, detail="Device not found")
        return controller.set_virtual_walls(dev_id, req.walls)

    # ---------- Media: R2-D2 + Rock + Spotify OAuth ----------

    @app.post("/api/media/settings", dependencies=[Depends(require_pin)])
    def update_media_settings(req: MediaSettingsRequest):
        store.update(lambda c: c["media"].update(req.model_dump()))
        push_state()
        return {"ok": True, "media": media.status_dict()}

    @app.post("/api/media/r2d2/{kind}", dependencies=[Depends(require_pin)])
    def trigger_r2d2(kind: str):
        res = media.play_r2d2(kind)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("error"))
        return res

    @app.get("/api/media/r2d2/{filename}")
    def serve_r2d2_file(filename: str):
        target = cfg_settings.r2d2_dir / Path(filename).name
        if not target.is_file() or target.suffix.lower() != ".wav":
            raise HTTPException(status_code=404, detail="Not found")
        return FileResponse(target, media_type="audio/wav")

    @app.get("/api/media/music/{filename}")
    def serve_music_file(filename: str):
        target = cfg_settings.music_dir / Path(filename).name
        if not target.is_file() or target.suffix.lower() not in AUDIO_EXTS:
            raise HTTPException(status_code=404, detail="Not found")
        return FileResponse(target)

    @app.post("/api/media/music/start", dependencies=[Depends(require_pin)])
    def music_start():
        res = media.start_music()
        push_state()
        return res

    @app.post("/api/media/music/stop", dependencies=[Depends(require_pin)])
    def music_stop():
        res = media.stop_music()
        push_state()
        return res

    @app.post("/api/media/music/upload", dependencies=[Depends(require_pin)])
    async def upload_music(file: UploadFile = File(...)):
        fname = _safe_filename(file.filename or "rock_track.mp3")
        if Path(fname).suffix.lower() not in AUDIO_EXTS:
            raise HTTPException(status_code=400, detail=f"Поддерживаемые форматы: {sorted(AUDIO_EXTS)}")
        content = await file.read()
        if len(content) > 60 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Файл больше 60 МБ")
        (cfg_settings.music_dir / fname).write_bytes(content)
        store.update(lambda c: c["media"].__setitem__("local_track", fname))
        push_state()
        return {"ok": True, "filename": fname, "music_files": media.list_music_files()}

    @app.delete("/api/media/music/{filename}", dependencies=[Depends(require_pin)])
    def delete_music(filename: str):
        target = cfg_settings.music_dir / Path(filename).name
        if target.exists():
            target.unlink()
        push_state()
        return {"ok": True, "music_files": media.list_music_files()}

    @app.get("/api/spotify/login", dependencies=[Depends(require_pin)])
    def spotify_login():
        url, err = sp_client.build_auth_url()
        if err or not url:
            raise HTTPException(status_code=400, detail=err or "Spotify не настроен")
        return RedirectResponse(url)

    @app.get("/api/spotify/callback")
    def spotify_callback(code: Optional[str] = None, state: Optional[str] = None, error: Optional[str] = None):
        if error:
            return RedirectResponse(f"/?spotify_error={urllib.parse.quote(error, safe='')}#media")
        if not code or not state:
            raise HTTPException(status_code=400, detail="Missing code or state")
        ok, msg = sp_client.exchange_code(code, state)
        if not ok:
            return RedirectResponse(f"/?spotify_error={urllib.parse.quote(msg, safe='')}#media")
        push_state()
        return RedirectResponse("/?spotify_ok=1#media")

    @app.post("/api/spotify/disconnect", dependencies=[Depends(require_pin)])
    def spotify_disconnect():
        sp_client.disconnect()
        push_state()
        return {"ok": True}

    @app.get("/api/spotify/devices", dependencies=[Depends(require_pin)])
    def spotify_devices():
        devs, err = sp_client.list_devices()
        if err:
            return {"ok": False, "error": err, "devices": []}
        return {"ok": True, "devices": devs}

    # ---------- Notifications ----------

    @app.post("/api/notifications", dependencies=[Depends(require_pin)])
    def update_notifications(req: NotificationSettingsRequest):
        store.update(lambda c: c["notifications"].update(req.model_dump()))
        push_state()
        return {"ok": True}

    @app.post("/api/notifications/test", dependencies=[Depends(require_pin)])
    def test_notifications():
        controller.send_alert("Sheliki Control", "Тестовое уведомление работает!")
        return {"ok": True}

    return app


app = create_app()

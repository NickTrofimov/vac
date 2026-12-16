"""D60S MAX on-robot speaker voice pack builder, protocol codec (DP 35), and track rotation manager."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import shutil
import struct
import subprocess
import tarfile
import tempfile
import threading
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.config import ConfigStore, Settings
from src.models import VacuumDevice

VOICE_SAMPLE_RATE = 16000

# Verified root WAV filename groups for Tuya LiDAR D60S MAX firmware.
# Using POSIX hardlinks (LNKTYPE) keeps unpacked flash usage at 1x per group.
START_CLEAN_NAMES: List[str] = [
    "start_clean.wav",
    "clean_start.wav",
    "cleaning_start.wav",
    "start_cleaning.wav",
    "start_sweep.wav",
    "sweep_start.wav",
    "clean.wav",
    "auto_clean.wav",
    "start_auto_clean.wav",
    "smart_clean.wav",
    "start_smart_clean.wav",
    "global_clean.wav",
    "start_global_clean.wav",
    "start_work.wav",
    "start_mop.wav",
    "start_sweep_mop.wav",
]

FINISH_DOCK_NAMES: List[str] = [
    "back_dock.wav",
    "goto_charge.wav",
    "go_charge.wav",
    "start_recharge.wav",
    "recharge.wav",
    "return_charge.wav",
    "back_charge.wav",
    "back_to_charge.wav",
    "go_home.wav",
    "return_home.wav",
    "dock.wav",
    "clean_finish.wav",
    "finish_clean.wav",
    "clean_done.wav",
    "clean_complete.wav",
    "sweep_finish.wav",
    "charging.wav",
    "charge_start.wav",
    "start_charge.wav",
    "charge_done.wav",
    "charge_complete.wav",
    "pause.wav",
    "paused.wav",
    "pause_clean.wav",
    "clean_pause.wav",
    "stop_clean.wav",
    "clean_stop.wav",
    "stop.wav",
]

SEEK_VOLUME_NAMES: List[str] = [
    "find_me.wav",
    "findme.wav",
    "find_robot.wav",
    "locate.wav",
    "seek.wav",
    "here.wav",
    "im_here.wav",
    "i_am_here.wav",
    "volume.wav",
    "vol.wav",
    "volume_change.wav",
    "volume_set.wav",
    "set_volume.wav",
    "beep.wav",
    "ding.wav",
    "di.wav",
    "power_on.wav",
    "boot.wav",
    "standby.wav",
]

ERROR_FAULT_NAMES: List[str] = [
    "error.wav",
    "fault.wav",
    "robot_trap.wav",
    "stuck.wav",
    "wheel_sus.wav",
    "low_power.wav",
    "lower_power.wav",
]

VOICE_STATUS_LABELS: Dict[int, str] = {
    0: "ошибка/сброс",
    1: "скачивается",
    2: "скачан",
    3: "активен",
    4: "ошибка проверки",
}


# ---------- Tuya DP 35 (0x34 / 0x35) Wire Codec ----------


def encode_voice_0x34(voice_id: int, md5_hex: str, url: str) -> str:
    """Encode a Tuya robot voice pack download command (DP 35, cmd 0x34) into base64."""
    if not (1 <= voice_id <= 255):
        raise ValueError("voice_id must be in 1..255 (D60S MAX recommends 1..7)")
    md5_b = md5_hex.strip().lower().encode("utf-8")
    url_b = url.strip().encode("utf-8")
    if len(md5_b) != 32:
        raise ValueError("md5_hex must be a 32-char hex digest")
    body = (
        b"\x34"
        + struct.pack(">I", voice_id)
        + bytes([len(md5_b)])
        + md5_b
        + struct.pack(">I", len(url_b))
        + url_b
    )
    frame = b"\xab\x00" + struct.pack(">I", len(body)) + body + bytes([sum(body) & 0xFF])
    return base64.b64encode(frame).decode("ascii")


def decode_voice_0x35(b64_val: str) -> Optional[Tuple[int, int, int]]:
    """Decode robot voice pack status push (DP 35, cmd 0x35) -> (voice_id, status, progress)."""
    try:
        raw = base64.b64decode(b64_val)
    except Exception:
        return None
    if len(raw) < 13 or raw[0] != 0xAB or raw[6] != 0x35:
        return None
    length = struct.unpack(">I", raw[2:6])[0]
    if len(raw) < 6 + length + 1:
        return None
    body = raw[6 : 6 + length]
    if (sum(body) & 0xFF) != raw[6 + length]:
        return None
    voice_id = struct.unpack(">I", raw[7:11])[0]
    status = raw[11]
    progress = raw[12]
    return voice_id, status, progress


# ---------- 16kHz R2-D2 Synth & Audio Conditioning ----------


def _synth_chirp(
    f_start: float,
    f_end: float,
    dur: float,
    amp: float = 0.76,
    fm_rate: float = 0.0,
    fm_depth: float = 0.0,
    sr: int = VOICE_SAMPLE_RATE,
) -> List[float]:
    n = max(1, int(sr * dur))
    out: List[float] = []
    phase = 0.0
    for i in range(n):
        t = i / sr
        u = i / n
        fade = min(0.012, dur * 0.2)
        if t < fade:
            env = t / fade
        elif t > dur - fade:
            env = max(0.0, (dur - t) / fade)
        else:
            env = 1.0
        freq = f_start * ((f_end / max(1.0, f_start)) ** u)
        if fm_rate > 0.0 and fm_depth > 0.0:
            freq += math.sin(2.0 * math.pi * fm_rate * t) * fm_depth
        phase += 2.0 * math.pi * max(40.0, freq) / sr
        val = 0.72 * math.sin(phase) + 0.20 * math.sin(2.0 * phase) + 0.08 * math.sin(3.0 * phase)
        out.append(val * env * amp)
    return out


def _silence(dur: float, sr: int = VOICE_SAMPLE_RATE) -> List[float]:
    return [0.0] * max(1, int(sr * dur))


def r2d2_start_samples(sr: int = VOICE_SAMPLE_RATE) -> List[float]:
    s: List[float] = []
    s += _synth_chirp(1150, 2400, 0.09, 0.78, sr=sr)
    s += _silence(0.03, sr=sr)
    s += _synth_chirp(2600, 1750, 0.08, 0.72, sr=sr)
    s += _silence(0.025, sr=sr)
    s += _synth_chirp(1400, 3100, 0.14, 0.80, fm_rate=38, fm_depth=140, sr=sr)
    s += _silence(0.035, sr=sr)
    s += _synth_chirp(2200, 2900, 0.07, 0.72, sr=sr)
    s += _silence(0.02, sr=sr)
    s += _synth_chirp(1800, 3550, 0.20, 0.82, fm_rate=26, fm_depth=90, sr=sr)
    return s


def r2d2_finish_samples(sr: int = VOICE_SAMPLE_RATE) -> List[float]:
    s: List[float] = []
    s += _synth_chirp(2800, 2100, 0.10, 0.75, sr=sr)
    s += _silence(0.03, sr=sr)
    s += _synth_chirp(1950, 2650, 0.11, 0.75, fm_rate=30, fm_depth=80, sr=sr)
    s += _silence(0.03, sr=sr)
    s += _synth_chirp(2450, 1650, 0.12, 0.72, sr=sr)
    s += _silence(0.025, sr=sr)
    s += _synth_chirp(1500, 2250, 0.20, 0.78, fm_rate=20, fm_depth=55, sr=sr)
    return s


def r2d2_seek_samples(sr: int = VOICE_SAMPLE_RATE) -> List[float]:
    s: List[float] = []
    s += _synth_chirp(1600, 2800, 0.11, 0.78, fm_rate=25, fm_depth=70, sr=sr)
    s += _silence(0.04, sr=sr)
    s += _synth_chirp(2500, 1900, 0.09, 0.72, sr=sr)
    s += _silence(0.03, sr=sr)
    s += _synth_chirp(1900, 3300, 0.16, 0.80, fm_rate=32, fm_depth=110, sr=sr)
    return s


def r2d2_error_samples(sr: int = VOICE_SAMPLE_RATE) -> List[float]:
    s: List[float] = []
    s += _synth_chirp(3200, 2900, 0.09, 0.80, fm_rate=42, fm_depth=180, sr=sr)
    s += _silence(0.03, sr=sr)
    s += _synth_chirp(2950, 920, 0.42, 0.84, fm_rate=28, fm_depth=110, sr=sr)
    s += _silence(0.04, sr=sr)
    s += _synth_chirp(1100, 620, 0.22, 0.78, sr=sr)
    return s


def floats_to_wav_bytes(samples: List[float], sr: int = VOICE_SAMPLE_RATE) -> bytes:
    buf = io.BytesIO()
    packed = struct.pack(
        f"<{len(samples)}h",
        *[max(-32767, min(32767, int(s * 32767))) for s in samples],
    )
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(packed)
    return buf.getvalue()


def decode_audio_to_pcm_floats(
    audio_path: Path,
    start_sec: float = 0.0,
    duration_sec: float = 82.0,
    sr: int = VOICE_SAMPLE_RATE,
) -> List[float]:
    """Decode any audio file (m4a/mp3/wav/ogg/flac) to conditioned 16kHz mono float samples."""
    with tempfile.TemporaryDirectory() as tmp:
        wav_out = Path(tmp) / "decoded.wav"
        ffmpeg = shutil.which("ffmpeg")
        afconvert = shutil.which("afconvert")

        if audio_path.suffix.lower() == ".wav" and _is_16k_mono_pcm(audio_path, sr):
            wav_out = audio_path
        elif ffmpeg:
            cmd = [
                ffmpeg,
                "-y",
                "-ss",
                str(max(0.0, start_sec)),
                "-t",
                str(max(1.0, duration_sec)),
                "-i",
                str(audio_path),
                "-ac",
                "1",
                "-ar",
                str(sr),
                "-sample_fmt",
                "s16",
                str(wav_out),
            ]
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            start_sec = 0.0  # already trimmed by ffmpeg
        elif afconvert:
            subprocess.run(
                [
                    afconvert,
                    "-f",
                    "WAVE",
                    "-d",
                    f"LEI16@{sr}",
                    "-c",
                    "1",
                    str(audio_path),
                    str(wav_out),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            raise RuntimeError("Neither ffmpeg nor afconvert is available to decode audio")

        with wave.open(str(wav_out), "rb") as wf:
            total = wf.getnframes()
            start_frame = min(total, max(0, int(start_sec * sr)))
            wf.setpos(start_frame)
            n_frames = min(total - start_frame, max(1, int(duration_sec * sr)))
            raw = wf.readframes(n_frames)

    if not raw:
        return []
    ints = struct.unpack(f"<{len(raw) // 2}h", raw)

    # 1st-order high-pass filter (~180 Hz) so the small robot speaker stays loud and crisp
    rc = 1.0 / (2.0 * math.pi * 180.0)
    dt = 1.0 / sr
    alpha = rc / (rc + dt)
    hp: List[float] = []
    prev_y = 0.0
    prev_x = 0.0
    for x_int in ints:
        x = x_int / 32768.0
        y = alpha * (prev_y + x - prev_x)
        prev_x = x
        prev_y = y
        hp.append(y)

    # Gentle fade-in (0.05s) and fade-out (1.5s)
    fi = min(len(hp), int(sr * 0.05))
    for i in range(fi):
        hp[i] *= i / max(1, fi)
    fo = min(len(hp), int(sr * 1.5))
    for i in range(fo):
        hp[len(hp) - fo + i] *= (fo - i) / max(1, fo)

    peak = max((abs(v) for v in hp), default=1.0) or 1.0
    gain = 0.94 / peak
    return [max(-0.96, min(0.96, v * gain)) for v in hp]


def _is_16k_mono_pcm(path: Path, sr: int) -> bool:
    try:
        with wave.open(str(path), "rb") as wf:
            return wf.getnchannels() == 1 and wf.getsampwidth() == 2 and wf.getframerate() == sr
    except Exception:
        return False


def _add_hardlink_group(tar: tarfile.TarFile, names: List[str], wav_bytes: bytes) -> None:
    primary = names[0]
    info = tarfile.TarInfo(name=primary)
    info.size = len(wav_bytes)
    info.mtime = 1700000000
    tar.addfile(info, io.BytesIO(wav_bytes))
    for alias in names[1:]:
        linfo = tarfile.TarInfo(name=alias)
        linfo.type = tarfile.LNKTYPE
        linfo.linkname = primary
        linfo.size = 0
        linfo.mtime = 1700000000
        tar.addfile(linfo)


def build_voice_pack_tarball(
    out_path: Path,
    music_path: Optional[Path] = None,
    start_sec: float = 0.0,
    duration_sec: float = 82.0,
    include_r2d2_intro: bool = True,
    sr: int = VOICE_SAMPLE_RATE,
) -> Dict[str, Any]:
    """Build a D60S MAX-compatible .tar.gz voice pack (16kHz 16-bit mono PCM WAV + hardlinks)."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    start_samples: List[float] = []
    if include_r2d2_intro or music_path is None:
        start_samples.extend(r2d2_start_samples(sr=sr))
    if music_path is not None:
        if start_samples:
            start_samples.extend(_silence(0.15, sr=sr))
        start_samples.extend(
            decode_audio_to_pcm_floats(music_path, start_sec=start_sec, duration_sec=duration_sec, sr=sr)
        )

    start_wav = floats_to_wav_bytes(start_samples, sr=sr)
    finish_wav = floats_to_wav_bytes(r2d2_finish_samples(sr=sr), sr=sr)
    seek_wav = floats_to_wav_bytes(r2d2_seek_samples(sr=sr), sr=sr)
    error_wav = floats_to_wav_bytes(r2d2_error_samples(sr=sr), sr=sr)

    with tarfile.open(out_path, "w:gz", compresslevel=6) as tar:
        _add_hardlink_group(tar, START_CLEAN_NAMES, start_wav)
        _add_hardlink_group(tar, FINISH_DOCK_NAMES, finish_wav)
        _add_hardlink_group(tar, SEEK_VOLUME_NAMES, seek_wav)
        _add_hardlink_group(tar, ERROR_FAULT_NAMES, error_wav)

    raw = out_path.read_bytes()
    return {
        "path": str(out_path),
        "filename": out_path.name,
        "size_bytes": len(raw),
        "md5": hashlib.md5(raw).hexdigest(),
        "duration_sec": round(len(start_samples) / sr, 1),
    }


# ---------- VoicePackManager (Catalog, Rotation & Flashing) ----------


class VoicePackManager:
    """Manages on-robot D60S MAX voice packs, track rotation, and DP 35 flashing."""

    def __init__(self, settings: Settings, store: ConfigStore):
        self.settings = settings
        self.store = store
        self._flash_lock = threading.Lock()
        self._flashing: bool = False
        self._last_flash_result: Optional[Dict[str, Any]] = None

    @property
    def manifest_file(self) -> Path:
        return self.settings.voice_packs_dir / "manifest.json"

    def list_packs(self) -> List[Dict[str, Any]]:
        if not self.manifest_file.exists():
            return []
        try:
            data = json.loads(self.manifest_file.read_text(encoding="utf-8"))
            packs = data.get("packs", []) if isinstance(data, dict) else []
        except Exception:
            return []
        out: List[Dict[str, Any]] = []
        for p in packs:
            item = dict(p)
            item["download_url"] = self._resolve_url(item)
            out.append(item)
        return out

    def get_pack(self, pack_id: str) -> Optional[Dict[str, Any]]:
        for p in self.list_packs():
            if p.get("id") == pack_id:
                return p
        return None

    def _resolve_url(self, pack: Dict[str, Any]) -> str:
        # Prefer self-hosted HTTPS URL when deployed on a VPS with PUBLIC_BASE_URL
        if self.settings.public_base_url:
            base = self.settings.public_base_url.rstrip("/")
            return f"{base}/api/voicepacks/files/{pack['filename']}"
        return str(pack.get("cdn_url") or "")

    def get_config(self) -> Dict[str, Any]:
        return dict(self.store.load().get("voicepack", {}))

    def update_config(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self.store.load()
        cfg.setdefault("voicepack", {}).update(updates)
        self.store.save(cfg)
        return dict(cfg["voicepack"])

    def status_dict(self) -> Dict[str, Any]:
        vp = self.get_config()
        return {
            **vp,
            "packs": self.list_packs(),
            "flashing": self._flashing,
            "last_flash_result": self._last_flash_result,
            "public_base_url": self.settings.public_base_url,
        }

    def pick_next_pack(self) -> Optional[Dict[str, Any]]:
        """Choose target voice pack according to user setting (pinned or round-robin music rotation)."""
        packs = self.list_packs()
        if not packs:
            return None
        vp = self.get_config()
        selected = vp.get("selected_pack_id", "__rotate__")

        if selected and selected != "__rotate__":
            found = next((p for p in packs if p["id"] == selected), None)
            if found:
                return found

        music_packs = [p for p in packs if p.get("has_music", True)]
        pool = music_packs or packs
        last_id = vp.get("last_pack_id", "")
        ids = [p["id"] for p in pool]
        if last_id in ids:
            idx = (ids.index(last_id) + 1) % len(pool)
            return pool[idx]
        return pool[0]

    def flash_pack(
        self,
        device: VacuumDevice,
        transport: Any,
        pack_id: str,
        timeout_sec: float = 45.0,
    ) -> Dict[str, Any]:
        """Flash a specific voice pack onto a Tuya vacuum via DP 35 and wait for activation."""
        if "voice_data" not in device.code_to_dp:
            return {"ok": False, "error": f"{device.name} не поддерживает голосовые пакеты (DP 35)"}

        pack = self.get_pack(pack_id)
        if not pack:
            return {"ok": False, "error": f"Голосовой пакет '{pack_id}' не найден"}

        url = pack.get("download_url") or self._resolve_url(pack)
        md5_hex = str(pack.get("md5") or "")
        if not url or len(md5_hex) != 32:
            return {"ok": False, "error": "У пакета отсутствует URL или MD5"}

        with self._flash_lock:
            self._flashing = True
            try:
                vp = self.get_config()
                prev_vid = int(vp.get("last_voice_id") or 0)
                # Cycle 1..7 so robot always treats it as a new voice pack and activates cleanly
                voice_id = (prev_vid % 7) + 1
                payload_b64 = encode_voice_0x34(voice_id, md5_hex, url)

                if hasattr(transport, "flash_voice_pack"):
                    ok, err = transport.flash_voice_pack(
                        device,
                        voice_id=voice_id,
                        payload_b64=payload_b64,
                        timeout_sec=timeout_sec,
                    )
                else:
                    ok, err = transport.send_codes(device, {"voice_data": payload_b64})

                result: Dict[str, Any] = {
                    "ok": ok,
                    "pack_id": pack_id,
                    "pack_name": pack.get("name", pack_id),
                    "voice_id": voice_id,
                    "error": err,
                }
                if ok:
                    self.update_config({"last_pack_id": pack_id, "last_voice_id": voice_id})
                self._last_flash_result = result
                return result
            finally:
                self._flashing = False

    def prepare_for_cleaning(self, device: VacuumDevice, transport: Any) -> Dict[str, Any]:
        """Auto-rotate/flash voice pack and set speaker volume before cleaning starts."""
        vp = self.get_config()
        if not vp.get("enabled", True):
            return {"ok": True, "skipped": True, "reason": "voicepack disabled"}
        if "voice_data" not in device.code_to_dp:
            return {"ok": True, "skipped": True, "reason": "device has no DP 35"}

        pack = self.pick_next_pack()
        if not pack:
            return {"ok": True, "skipped": True, "reason": "no packs in manifest"}

        need_flash = (pack["id"] != vp.get("last_pack_id")) or (vp.get("selected_pack_id") == "__rotate__")
        flash_res: Dict[str, Any] = {"ok": True, "pack_id": pack["id"], "pack_name": pack.get("name", pack["id"]), "reused": True}
        if need_flash:
            flash_res = self.flash_pack(device, transport, pack["id"])

        # Ensure robot's built-in speaker volume is set as configured
        target_vol = int(vp.get("robot_volume", 100))
        if "volume_set" in device.code_to_dp and device.state.get("volume_set") != target_vol:
            transport.send_codes(device, {"volume_set": max(0, min(100, target_vol))})

        return flash_res

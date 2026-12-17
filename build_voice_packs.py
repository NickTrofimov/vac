#!/usr/bin/env python3
"""Build full-length 8kHz R2-D2 + Music .tar.gz voice packs for D60S MAX.

Automatically compiles curated tracks PLUS any extra .mp3/.m4a/.wav/.ogg/.flac files
dropped into media/music/ (supports 30+ tracks for Randomizer DJ mode!).
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from src.voicepack import VOICE_SAMPLE_RATE, build_voice_pack_tarball

MUSIC_DIR = BASE_DIR / "media" / "music"
OUT_DIR = BASE_DIR / "voice_packs"
AUDIO_EXTS = {".mp3", ".m4a", ".wav", ".ogg", ".flac", ".aac"}

# Curated starter metadata (full-length ~3:20-3:35 at 8kHz, <= 3.0 MiB compressed)
CURATED_BY_FILENAME: Dict[str, Dict[str, Any]] = {
    "01_drowning_pool_bodies.m4a": {
        "id": "01_bodies",
        "name": "R2-D2 + Drowning Pool — Bodies",
        "start_sec": 0.0,
        "duration_sec": 202.0,
    },
    "02_prodigy_firestarter.m4a": {
        "id": "02_firestarter",
        "name": "R2-D2 + The Prodigy — Firestarter",
        "start_sec": 0.0,
        "duration_sec": 212.0,
    },
    "03_sektor_gaza_tuman.m4a": {
        "id": "03_tuman",
        "name": "R2-D2 + Сектор Газа — Туман",
        "start_sec": 5.0,
        "duration_sec": 206.0,
    },
    "04_eminem_rap_god.m4a": {
        "id": "04_rap_god",
        "name": "R2-D2 + Eminem — Rap God",
        "start_sec": 0.0,
        "duration_sec": 210.0,
    },
    "05_meladze_krasivo_remix.m4a": {
        "id": "05_meladze_krasivo",
        "name": "R2-D2 + Меладзе — Красиво (Remix)",
        "start_sec": 0.0,
        "duration_sec": 210.0,
    },
}


def _slugify(stem: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "_", stem.lower()).strip("_")
    return clean[:48] or "track"


def discover_specs() -> List[Dict[str, Any]]:
    specs: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    if MUSIC_DIR.exists():
        for p in sorted(MUSIC_DIR.iterdir()):
            if not p.is_file() or p.suffix.lower() not in AUDIO_EXTS:
                continue
            if p.name == "builtin_clean_groove.wav":
                continue
            cur = CURATED_BY_FILENAME.get(p.name)
            if cur:
                pid = cur["id"]
                specs.append(
                    {
                        "id": pid,
                        "name": cur["name"],
                        "source": p.name,
                        "start_sec": cur["start_sec"],
                        "duration_sec": cur["duration_sec"],
                        "has_music": True,
                    }
                )
            else:
                pid = _slugify(p.stem)
                if pid in seen_ids:
                    pid = f"{pid}_{len(specs)+1}"
                pretty = p.stem.replace("_", " ").replace("-", " — ").strip()
                specs.append(
                    {
                        "id": pid,
                        "name": f"R2-D2 + {pretty}",
                        "source": p.name,
                        "start_sec": 0.0,
                        "duration_sec": 205.0,
                        "has_music": True,
                    }
                )
            seen_ids.add(pid)

    specs.append(
        {
            "id": "00_r2d2_only",
            "name": "Только R2-D2 (без музыки)",
            "source": None,
            "start_sec": 0.0,
            "duration_sec": 0.0,
            "has_music": False,
        }
    )
    return specs


MAX_PACK_BYTES = 3_350_000  # D60S MAX safe flash ceiling (~3.2 MiB)


def build_all(cdn_ref: str = "main", repo_slug: str = "NickTrofimov/vac", sr: int = VOICE_SAMPLE_RATE) -> Dict[str, Any]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    specs = discover_specs()
    packs: List[Dict[str, Any]] = []
    for spec in specs:
        src_name: Optional[str] = spec["source"]
        src_path = (MUSIC_DIR / src_name) if src_name else None
        out_file = OUT_DIR / f"{spec['id']}.tar.gz"
        dur = float(spec["duration_sec"])
        meta = build_voice_pack_tarball(
            out_path=out_file,
            music_path=src_path,
            start_sec=float(spec["start_sec"]),
            duration_sec=dur,
            include_r2d2_intro=True,
            link_volume_to_music=True,
            sr=sr,
        )
        # Auto-trim if compressed tarball exceeds robot flash ceiling
        while src_path is not None and meta["size_bytes"] > MAX_PACK_BYTES and dur > 60.0:
            dur = max(60.0, dur * (MAX_PACK_BYTES / meta["size_bytes"]) * 0.96)
            meta = build_voice_pack_tarball(
                out_path=out_file,
                music_path=src_path,
                start_sec=float(spec["start_sec"]),
                duration_sec=dur,
                include_r2d2_intro=True,
                link_volume_to_music=True,
                sr=sr,
            )
        entry = {
            "id": spec["id"],
            "name": spec["name"],
            "filename": meta["filename"],
            "md5": meta["md5"],
            "size_bytes": meta["size_bytes"],
            "duration_sec": meta["duration_sec"],
            "sample_rate": sr,
            "has_music": bool(spec["has_music"]),
            "cdn_url": f"https://cdn.jsdelivr.net/gh/{repo_slug}@{cdn_ref}/voice_packs/{meta['filename']}",
        }
        packs.append(entry)
        print(
            f"Built {entry['filename']:28s} | {entry['size_bytes']/1024/1024:.2f} MiB | "
            f"{entry['duration_sec']:5.1f}s @ {sr}Hz | md5={entry['md5']}",
            flush=True,
        )

    manifest = {"repo": repo_slug, "cdn_ref": cdn_ref, "sample_rate": sr, "packs": packs}
    (OUT_DIR / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return manifest


if __name__ == "__main__":
    ref = sys.argv[1] if len(sys.argv) > 1 else "main"
    build_all(cdn_ref=ref)

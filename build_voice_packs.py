#!/usr/bin/env python3
"""Build production R2-D2 + Music .tar.gz voice packs for D60S MAX and update voice_packs/manifest.json."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from src.voicepack import build_voice_pack_tarball

MUSIC_DIR = BASE_DIR / "media" / "music"
OUT_DIR = BASE_DIR / "voice_packs"

TRACK_SPECS: List[Dict[str, Any]] = [
    {
        "id": "01_bodies",
        "name": "R2-D2 + Drowning Pool — Bodies",
        "source": "01_drowning_pool_bodies.m4a",
        "start_sec": 0.0,
        "duration_sec": 82.0,
        "has_music": True,
    },
    {
        "id": "02_firestarter",
        "name": "R2-D2 + The Prodigy — Firestarter",
        "source": "02_prodigy_firestarter.m4a",
        "start_sec": 0.0,
        "duration_sec": 82.0,
        "has_music": True,
    },
    {
        "id": "03_tuman",
        "name": "R2-D2 + Сектор Газа — Туман",
        "source": "03_sektor_gaza_tuman.m4a",
        "start_sec": 5.5,
        "duration_sec": 82.0,
        "has_music": True,
    },
    {
        "id": "04_rap_god",
        "name": "R2-D2 + Eminem — Rap God",
        "source": "04_eminem_rap_god.m4a",
        "start_sec": 0.0,
        "duration_sec": 82.0,
        "has_music": True,
    },
    {
        "id": "05_meladze_krasivo",
        "name": "R2-D2 + Меладзе — Красиво (Remix)",
        "source": "05_meladze_krasivo_remix.m4a",
        "start_sec": 40.0,
        "duration_sec": 82.0,
        "has_music": True,
    },
    {
        "id": "00_r2d2_only",
        "name": "Только R2-D2 (без музыки)",
        "source": None,
        "start_sec": 0.0,
        "duration_sec": 0.0,
        "has_music": False,
    },
]


def build_all(cdn_ref: str = "main", repo_slug: str = "NickTrofimov/vac") -> Dict[str, Any]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    packs: List[Dict[str, Any]] = []
    for spec in TRACK_SPECS:
        src_name: Optional[str] = spec["source"]
        src_path = (MUSIC_DIR / src_name) if src_name else None
        if src_path is not None and not src_path.exists():
            raise FileNotFoundError(f"Missing track: {src_path}")
        out_file = OUT_DIR / f"{spec['id']}.tar.gz"
        meta = build_voice_pack_tarball(
            out_path=out_file,
            music_path=src_path,
            start_sec=float(spec["start_sec"]),
            duration_sec=float(spec["duration_sec"]),
            include_r2d2_intro=True,
        )
        entry = {
            "id": spec["id"],
            "name": spec["name"],
            "filename": meta["filename"],
            "md5": meta["md5"],
            "size_bytes": meta["size_bytes"],
            "duration_sec": meta["duration_sec"],
            "has_music": bool(spec["has_music"]),
            "cdn_url": f"https://cdn.jsdelivr.net/gh/{repo_slug}@{cdn_ref}/voice_packs/{meta['filename']}",
        }
        packs.append(entry)
        print(
            f"Built {entry['filename']:28s} | {entry['size_bytes']/1024/1024:.2f} MiB | "
            f"{entry['duration_sec']:5.1f}s | md5={entry['md5']}",
            flush=True,
        )

    manifest = {"repo": repo_slug, "cdn_ref": cdn_ref, "packs": packs}
    (OUT_DIR / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return manifest


if __name__ == "__main__":
    ref = sys.argv[1] if len(sys.argv) > 1 else "main"
    build_all(cdn_ref=ref)

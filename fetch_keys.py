#!/usr/bin/env python3
"""Fetch Tuya device IDs, local_keys, and DP specs via Smart Life QR login."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import qrcode
from tuya_sharing import LoginControl, Manager

CLIENT_ID = "HA_3y9q4ak7g4ephrvke"
SCHEMA = "haauthorize"

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / ".qr_state.json"
DEVICES_FILE = BASE_DIR / "devices.json"
QR_PNG_PROJECT = BASE_DIR / "tuya_qr.png"


def start_qr(user_code: str, artifact_qr_path: str | None = None) -> None:
    lc = LoginControl()
    resp = lc.qr_code(CLIENT_ID, SCHEMA, user_code)
    if not resp.get("success"):
        print(f"ERROR getting QR token: {json.dumps(resp, ensure_ascii=False)}", file=sys.stderr)
        sys.exit(1)

    token = resp["result"]["qrcode"]
    qr_uri = f"tuyaSmart--qrLogin?token={token}"

    STATE_FILE.write_text(
        json.dumps({"user_code": user_code, "token": token, "qr_uri": qr_uri, "created_at": time.time()}, indent=2)
    )

    qr = qrcode.QRCode(border=4, box_size=10)
    qr.add_data(qr_uri)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    img.save(QR_PNG_PROJECT)
    if artifact_qr_path:
        Path(artifact_qr_path).parent.mkdir(parents=True, exist_ok=True)
        img.save(artifact_qr_path)

    print(f"QR_URI={qr_uri}")
    print(f"QR_PNG={QR_PNG_PROJECT}")


def serialize_device(dev) -> dict:
    def ns_to_dict(obj):
        if hasattr(obj, "__dict__"):
            return {k: ns_to_dict(v) for k, v in vars(obj).items()}
        if isinstance(obj, dict):
            return {str(k): ns_to_dict(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [ns_to_dict(x) for x in obj]
        return obj

    return ns_to_dict(dev)


def poll_qr(timeout_seconds: int = 180) -> None:
    if not STATE_FILE.exists():
        print("ERROR: No QR state found. Run --start first.", file=sys.stderr)
        sys.exit(1)

    state = json.loads(STATE_FILE.read_text())
    user_code = state["user_code"]
    token = state["token"]

    lc = LoginControl()
    deadline = time.time() + timeout_seconds
    print("Waiting for Smart Life QR scan and confirmation...", flush=True)
    while time.time() < deadline:
        ok, info = lc.login_result(token, CLIENT_ID, user_code)
        if ok:
            print("Login confirmed! Fetching devices...", flush=True)
            manager = Manager(
                client_id=CLIENT_ID,
                user_code=user_code,
                terminal_id=info["terminal_id"],
                end_point=info["endpoint"],
                token_response=info,
            )
            manager.update_device_cache()
            devices = [serialize_device(d) for d in manager.device_map.values()]
            DEVICES_FILE.write_text(json.dumps(devices, indent=2, ensure_ascii=False))
            print(f"Saved {len(devices)} device(s) to {DEVICES_FILE}")
            for d in devices:
                print(
                    f"  - {d.get('name')} | id={d.get('id')} | category={d.get('category')} | "
                    f"online={d.get('online')} | local_key={'YES' if d.get('local_key') else 'NO'}"
                )
            return
        msg = info.get("msg", "") if isinstance(info, dict) else str(info)
        code = info.get("code", "") if isinstance(info, dict) else ""
        # Continue polling while waiting for scan
        if code and str(code) not in ("1010", "1106", ""):
            pass
        time.sleep(2.5)

    print("TIMEOUT: QR code was not confirmed in time.", file=sys.stderr)
    sys.exit(2)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", metavar="USER_CODE", help="Generate QR code for Smart Life user_code")
    parser.add_argument("--artifact-qr", help="Optional path to also save QR PNG")
    parser.add_argument("--poll", action="store_true", help="Poll until QR login completes and save devices.json")
    parser.add_argument("--timeout", type=int, default=180)
    args = parser.parse_args()

    if args.start:
        start_qr(args.start, args.artifact_qr)
    if args.poll:
        poll_qr(args.timeout)


if __name__ == "__main__":
    main()

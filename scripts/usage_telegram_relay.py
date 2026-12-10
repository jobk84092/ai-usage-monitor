#!/usr/bin/env python3
"""Local relay & direct API collector for AI Usage Monitor.

Listens on 127.0.0.1:8792.
- GET  /health  → service status
- GET  /latest  → latest merged usage snapshot JSON
- GET/POST /collect → collect Cursor, ChatGPT #1/#2, and Nous directly via local auth APIs
- POST /export  → receive browser-extension sync payload, merge, save, publish to Contabo + Telegram

Also runs a periodic background collector while serving so readings stay fresh
even when Chrome is closed or idle.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import direct_collectors  # noqa: E402

FORMATTER = ROOT / "scripts" / "format_usage_telegram.py"
DEFAULT_DIR = Path.home() / ".local" / "share" / "ai-usage-monitor"
DEFAULT_PORT = 8792
DEFAULT_COLLECT_INTERVAL = 3600
DIRECT_CACHE_SECONDS = 15
STATE_NAME = "relay-state.json"

_DATA_LOCK = threading.Lock()
_COLLECT_LOCK = threading.Lock()
_LAST_DIRECT_COLLECT: tuple[float, dict[str, Any]] | None = None


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_host() -> str:
    return "hp" if platform.system() == "Linux" else "mac"


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _load_state(path: Path) -> dict[str, Any]:
    return _load_json(path)


def _save_state(path: Path, state: dict[str, Any]) -> None:
    _save_json(path, state)


def format_message(payload: dict[str, Any]) -> str:
    proc = subprocess.run(
        [sys.executable, str(FORMATTER)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "formatter failed")
    return proc.stdout.strip()


def notify_telegram(message: str) -> None:
    env = os.environ.copy()
    candidates = [
        Path.home() / "Projects" / "agent-office" / "scripts" / "notify_phone.sh",
        Path("/opt/agent-office/scripts/notify_phone.sh"),
    ]
    for script in candidates:
        if script.is_file() and os.access(script, os.X_OK):
            subprocess.run(["bash", str(script), message], check=False, env=env)
            return
    try:
        subprocess.run(
            ["hermes", "send", "--to", "telegram", "-q", "--", message],
            check=False,
            env={**env, "PATH": f"{Path.home() / '.local' / 'bin'}:{env.get('PATH', '')}"},
        )
        return
    except FileNotFoundError:
        pass
    subprocess.run(
        [
            "ssh",
            "-o",
            "ConnectTimeout=12",
            "-o",
            "BatchMode=yes",
            "contabo",
            f"export PATH=\"$HOME/.local/bin:$PATH\"; hermes send --to telegram -q -- {json.dumps(message)}",
        ],
        check=False,
    )


def publish_to_contabo(local_json: Path) -> None:
    remote = "/opt/agent-office/data/ai-usage/latest.json"
    mkdir = subprocess.run(
        ["ssh", "-o", "ConnectTimeout=12", "-o", "BatchMode=yes", "contabo",
         "mkdir -p /opt/agent-office/data/ai-usage"],
        capture_output=True, text=True, check=False,
    )
    if mkdir.returncode != 0:
        sys.stderr.write(f"contabo mkdir failed: {mkdir.stderr or mkdir.stdout}\n")
    scp = subprocess.run(
        ["scp", "-o", "ConnectTimeout=12", "-o", "BatchMode=yes",
         str(local_json), f"contabo:{remote}"],
        capture_output=True, text=True, check=False,
    )
    if scp.returncode != 0:
        piped = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=12", "-o", "BatchMode=yes", "contabo",
             f"cat > {remote}"],
            input=local_json.read_bytes(),
            capture_output=True, check=False,
        )
        if piped.returncode != 0:
            sys.stderr.write(f"contabo publish failed: {scp.stderr or piped.stderr}\n")


def should_notify(payload: dict[str, Any], state: dict[str, Any], force: bool) -> bool:
    if force:
        return True
    if os.environ.get("AI_USAGE_TELEGRAM_ENABLED", "1").strip().lower() in {"0", "false", "no"}:
        return False
    trigger = str(payload.get("lastSyncTrigger") or "")
    if trigger not in {"hourly", "wake", "startup", "recovery", "install", "relay_hourly"}:
        return False
    sync_key = str(payload.get("lastSyncAt") or payload.get("exportedAt") or "")
    if not sync_key or sync_key == state.get("lastNotifiedSyncAt"):
        return False
    # Avoid double-notifying if another trigger already notified within the last 45 minutes.
    last_notified_at = str(state.get("lastNotifiedAt") or "")
    if last_notified_at and trigger == "relay_hourly":
        try:
            prev_dt = datetime.fromisoformat(last_notified_at.replace("Z", "+00:00"))
            if (datetime.now(timezone.utc) - prev_dt).total_seconds() < 45 * 60:
                return False
        except ValueError:
            pass
    return True


def _merge_payloads(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Merge provider readings so newer snapshots win and absent providers stay preserved."""
    if not existing:
        return dict(incoming)
    merged = dict(existing)
    merged.update(incoming)

    merged_latest = dict(existing.get("latest") or {})
    for provider, snap in (incoming.get("latest") or {}).items():
        if not isinstance(snap, dict):
            continue
        prev = merged_latest.get(provider)
        if not isinstance(prev, dict) or str(snap.get("capturedAt") or "") >= str(prev.get("capturedAt") or ""):
            merged_latest[provider] = snap
    merged["latest"] = merged_latest

    merged_status = dict(existing.get("sourceStatus") or {})
    for provider, status in (incoming.get("sourceStatus") or {}).items():
        if not isinstance(status, dict):
            continue
        prev = merged_status.get(provider)
        if not isinstance(prev, dict) or str(status.get("attemptedAt") or "") >= str(prev.get("attemptedAt") or ""):
            merged_status[provider] = status
    merged["sourceStatus"] = merged_status
    return merged


def _run_background_delivery(latest_path: Path, payload: dict[str, Any], do_notify: bool) -> None:
    try:
        publish_to_contabo(latest_path)
    except Exception as exc:
        sys.stderr.write(f"background contabo publish error: {exc}\n")
    if do_notify:
        try:
            message = format_message(payload)
            notify_telegram(message)
        except Exception as exc:
            sys.stderr.write(f"background telegram notify error: {exc}\n")


def handle_payload(
    payload: dict[str, Any],
    data_dir: Path,
    force_notify: bool = False,
    *,
    async_publish: bool = False,
) -> dict[str, Any]:
    data_dir.mkdir(parents=True, exist_ok=True)
    latest = data_dir / "latest.json"
    state_path = data_dir / STATE_NAME
    with _DATA_LOCK:
        existing = _load_json(latest)
        merged = _merge_payloads(existing, payload)
        state = _load_state(state_path)
        _save_json(latest, merged)
        do_notify = should_notify(merged, state, force_notify)
        if do_notify:
            state["lastNotifiedSyncAt"] = merged.get("lastSyncAt") or merged.get("exportedAt")
            state["lastNotifiedAt"] = _now()
        state["lastReceivedAt"] = _now()
        state["lastSyncAt"] = merged.get("lastSyncAt")
        state["lastSyncTrigger"] = merged.get("lastSyncTrigger")
        _save_state(state_path, state)

    if async_publish:
        threading.Thread(
            target=_run_background_delivery,
            args=(latest, merged, do_notify),
            daemon=True,
        ).start()
    else:
        publish_to_contabo(latest)
        if do_notify:
            message = format_message(merged)
            notify_telegram(message)

    return {"ok": True, "saved": str(latest), "notified": do_notify}


def collect_direct_and_persist(
    data_dir: Path,
    *,
    trigger: str = "direct_api",
    force: bool = False,
    async_publish: bool = True,
) -> dict[str, Any]:
    global _LAST_DIRECT_COLLECT
    with _COLLECT_LOCK:
        now_mono = time.monotonic()
        if not force and _LAST_DIRECT_COLLECT is not None and (now_mono - _LAST_DIRECT_COLLECT[0]) < DIRECT_CACHE_SECONDS:
            return dict(_LAST_DIRECT_COLLECT[1])

        accounts_cfg = data_dir / "accounts.json"
        results = direct_collectors.collect_all_direct(accounts_config_path=accounts_cfg)
        collected_at = _now()

        latest_map: dict[str, Any] = {}
        status_map: dict[str, Any] = {}
        for provider, res in results.items():
            snap = res.get("snapshot")
            status_map[provider] = {
                "status": res.get("status", "unavailable"),
                "attemptedAt": res.get("attemptedAt") or collected_at,
                "message": res.get("message") or "",
                "via": res.get("via") or "direct_api",
                "lastSuccessAt": snap.get("capturedAt") if isinstance(snap, dict) else None,
            }
            if isinstance(snap, dict):
                latest_map[provider] = snap

        existing = _load_json(data_dir / "latest.json")
        # Preserve prior lastSuccessAt on transient failure
        for provider, st in status_map.items():
            if not st.get("lastSuccessAt"):
                prev_st = (existing.get("sourceStatus") or {}).get(provider) or {}
                if prev_st.get("lastSuccessAt"):
                    st["lastSuccessAt"] = prev_st["lastSuccessAt"]

        payload = {
            "schema": "ai-usage-monitor/v1",
            "exportedAt": collected_at,
            "host": existing.get("host") or _default_host(),
            "lastSyncAt": collected_at,
            "lastSyncTrigger": trigger,
            "sourceStatus": status_map,
            "latest": latest_map,
            "snapshotCount": max(int(existing.get("snapshotCount") or 0), len(latest_map)),
        }
        handle_payload(payload, data_dir, async_publish=async_publish)
        merged = _load_json(data_dir / "latest.json")
        response = {
            "ok": True,
            "collectedAt": collected_at,
            "results": results,
            "latest": merged.get("latest") or {},
            "sourceStatus": merged.get("sourceStatus") or {},
        }
        _LAST_DIRECT_COLLECT = (time.monotonic(), response)
        return response


def _allowed_cors_origin(origin: str | None) -> str | None:
    if not origin:
        return None
    if origin.startswith(("chrome-extension://", "moz-extension://", "http://127.0.0.1", "http://localhost")):
        return origin
    return None


class Handler(BaseHTTPRequestHandler):
    data_dir = DEFAULT_DIR

    def log_message(self, fmt: str, *args) -> None:  # quieter
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    def _write_cors(self) -> None:
        allowed = _allowed_cors_origin(self.headers.get("Origin"))
        if allowed:
            self.send_header("Access-Control-Allow-Origin", allowed)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _send(self, code: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self._write_cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._write_cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/")
        if route in {"", "/health"}:
            self._send(200, {
                "ok": True,
                "service": "ai-usage-telegram-relay",
                "directCollect": True,
            })
            return
        if route == "/latest":
            path = self.data_dir / "latest.json"
            if not path.exists():
                self._send(404, {"ok": False, "error": "no latest.json yet"})
                return
            self._send(200, _load_json(path))
            return
        if route == "/collect":
            qs = parse_qs(parsed.query)
            force = qs.get("force", ["0"])[0] in {"1", "true", "yes"}
            try:
                result = collect_direct_and_persist(self.data_dir, trigger="direct_api", force=force, async_publish=True)
                self._send(200, result)
            except Exception as exc:  # noqa: BLE001
                self._send(500, {"ok": False, "error": str(exc)})
            return
        self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/")
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            self._send(400, {"ok": False, "error": "invalid json"})
            return

        if route == "/collect":
            force = bool(payload.get("force")) if isinstance(payload, dict) else False
            trigger = str((payload.get("trigger") if isinstance(payload, dict) else None) or "direct_api")
            try:
                result = collect_direct_and_persist(self.data_dir, trigger=trigger, force=force, async_publish=True)
                self._send(200, result)
            except Exception as exc:  # noqa: BLE001
                self._send(500, {"ok": False, "error": str(exc)})
            return

        if route != "/export":
            self._send(404, {"ok": False, "error": "not found"})
            return
        try:
            result = handle_payload(payload, self.data_dir, async_publish=True)
            self._send(200, result)
        except Exception as exc:  # noqa: BLE001
            self._send(500, {"ok": False, "error": str(exc)})


def _start_periodic_collector(data_dir: Path, interval_seconds: int) -> None:
    if interval_seconds <= 0:
        return

    def _loop() -> None:
        time.sleep(5)
        while True:
            try:
                collect_direct_and_persist(data_dir, trigger="relay_hourly", force=True, async_publish=True)
            except Exception as exc:
                sys.stderr.write(f"periodic direct collect failed: {exc}\n")
            time.sleep(interval_seconds)

    threading.Thread(target=_loop, daemon=True).start()


def serve(port: int, data_dir: Path, collect_interval: int = DEFAULT_COLLECT_INTERVAL) -> None:
    Handler.data_dir = data_dir
    _start_periodic_collector(data_dir, collect_interval)
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"ai-usage telegram relay on http://127.0.0.1:{port}/export → {data_dir}", flush=True)
    server.serve_forever()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["serve", "publish", "show", "collect"], help="serve | publish FILE | show [FILE] | collect")
    parser.add_argument("path", nargs="?", help="latest.json for publish/show")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DIR)
    parser.add_argument("--collect-interval", type=int, default=DEFAULT_COLLECT_INTERVAL)
    parser.add_argument("--notify", action="store_true", help="force Telegram on publish")
    args = parser.parse_args(argv)

    if args.command == "serve":
        serve(args.port, args.data_dir, collect_interval=args.collect_interval)
        return 0

    if args.command == "collect":
        result = collect_direct_and_persist(args.data_dir, trigger="manual_cli", force=True, async_publish=False)
        print(json.dumps(result, indent=2))
        return 0

    path = Path(args.path) if args.path else args.data_dir / "latest.json"
    if args.command == "show":
        payload = json.loads(path.read_text(encoding="utf-8"))
        print(format_message(payload))
        return 0

    payload = json.loads(path.read_text(encoding="utf-8"))
    result = handle_payload(payload, args.data_dir, force_notify=args.notify)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Local relay, web dashboard & direct API collector for AI Usage Monitor.

Listens on 127.0.0.1:8792.
- GET  / or /dashboard → standalone web dashboard (no Chrome extension needed)
- GET  /health         → service & Contabo upload status
- GET  /latest         → latest merged usage snapshot JSON (including upload metadata)
- GET  /history        → recent snapshot history stored by the relay
- GET/POST /routes     → read/save model routes for the standalone dashboard
- GET/POST /collect    → collect direct-API providers locally (auto-refreshing OAuth tokens)
- POST /sync           → collect locally + bidirectional conflict-free merge with Contabo
- POST /export         → receive browser-extension sync payload, merge, save, publish to Contabo + Telegram

Also runs a wake-aware periodic background collector and upload retry loop so
readings stay fresh and automatically uploaded across Mac, HP, and Contabo.
"""
from __future__ import annotations

import argparse
import base64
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
DEFAULT_COLLECT_INTERVAL = 1800
REMOTE_PULL_INTERVAL = 900
PENDING_RETRY_INTERVAL = 90
DIRECT_CACHE_SECONDS = 15
CROSS_HOST_OK_PROTECT_SECONDS = 6 * 3600
MAX_HISTORY_SNAPSHOTS = 600
STATE_NAME = "relay-state.json"
HISTORY_NAME = "history.json"
ROUTES_NAME = "routes.json"
SETTINGS_NAME = "settings.json"
CONTABO_HOSTS = ("contabo", "contabo-public")
CONTABO_REMOTE_PATH = "/opt/agent-office/data/ai-usage/latest.json"

STATIC_WHITELIST: dict[str, tuple[Path, str]] = {
    "/": (ROOT / "chrome-extension" / "dashboard.html", "text/html; charset=utf-8"),
    "/dashboard": (ROOT / "chrome-extension" / "dashboard.html", "text/html; charset=utf-8"),
    "/dashboard.html": (ROOT / "chrome-extension" / "dashboard.html", "text/html; charset=utf-8"),
    "/dashboard.js": (ROOT / "chrome-extension" / "dashboard.js", "application/javascript; charset=utf-8"),
    "/chrome-extension/dashboard.html": (ROOT / "chrome-extension" / "dashboard.html", "text/html; charset=utf-8"),
    "/chrome-extension/dashboard.js": (ROOT / "chrome-extension" / "dashboard.js", "application/javascript; charset=utf-8"),
    "/src/extension-api.mjs": (ROOT / "src" / "extension-api.mjs", "application/javascript; charset=utf-8"),
    "/src/recommend.mjs": (ROOT / "src" / "recommend.mjs", "application/javascript; charset=utf-8"),
    "/src/export-latest.mjs": (ROOT / "src" / "export-latest.mjs", "application/javascript; charset=utf-8"),
    "/src/telegram-summary.mjs": (ROOT / "src" / "telegram-summary.mjs", "application/javascript; charset=utf-8"),
    "/manifest.json": (ROOT / "manifest.json", "application/json; charset=utf-8"),
}

_DATA_LOCK = threading.Lock()
_COLLECT_LOCK = threading.Lock()
_PUBLISH_LOCK = threading.Lock()
_LAST_DIRECT_COLLECT: tuple[float, dict[str, Any]] | None = None


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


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


def _load_json_list(path: Path) -> list[Any]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _load_state(path: Path) -> dict[str, Any]:
    return _load_json(path)


def _save_state(path: Path, state: dict[str, Any]) -> None:
    _save_json(path, state)


def _append_history(data_dir: Path, snapshots_by_provider: dict[str, Any]) -> None:
    if not snapshots_by_provider:
        return
    history_path = data_dir / HISTORY_NAME
    history = _load_json_list(history_path)
    seen = {
        (item.get("provider"), item.get("capturedAt"))
        for item in history
        if isinstance(item, dict)
    }
    added = False
    for provider, snap in snapshots_by_provider.items():
        if not isinstance(snap, dict) or not snap.get("capturedAt"):
            continue
        key = (snap.get("provider") or provider, snap.get("capturedAt"))
        if key in seen:
            continue
        seen.add(key)
        history.append(snap)
        added = True
    if added:
        history.sort(key=lambda item: str(item.get("capturedAt") or ""))
        _save_json(history_path, history[-MAX_HISTORY_SNAPSHOTS:])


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
    for ssh_host in CONTABO_HOSTS:
        proc = subprocess.run(
            [
                "ssh",
                "-o",
                "ConnectTimeout=8",
                "-o",
                "BatchMode=yes",
                ssh_host,
                f"export PATH=\"$HOME/.local/bin:$PATH\"; hermes send --to telegram -q -- {json.dumps(message)}",
            ],
            check=False,
        )
        if proc.returncode == 0:
            return


def _should_keep_existing_status(
    prev: dict[str, Any] | None,
    incoming: dict[str, Any],
) -> bool:
    """Protect a fresh healthy reading from being clobbered by a stale or cross-host failure."""
    if not isinstance(prev, dict):
        return False

    prev_status = str(prev.get("status") or "")
    inc_status = str(incoming.get("status") or "")
    prev_at = str(prev.get("attemptedAt") or "")
    inc_at = str(incoming.get("attemptedAt") or "")

    # Never replace a newer status with an older status, EXCEPT when an incoming
    # fresh (<6h) healthy reading from another host supersedes a local failure.
    if prev_at and inc_at and inc_at < prev_at:
        if inc_status == "ok" and prev_status != "ok":
            inc_dt = _parse_iso(incoming.get("lastSuccessAt") or inc_at)
            prev_dt = _parse_iso(prev_at) or datetime.now(timezone.utc)
            if inc_dt and (prev_dt - inc_dt).total_seconds() <= CROSS_HOST_OK_PROTECT_SECONDS:
                return False
        return True

    # Cross-host protection: if another host has a recent healthy reading,
    # do NOT clobber it with unavailable/auth_required from a host that lacks that tool or token.
    if prev_status == "ok" and inc_status != "ok":
        prev_host = str(prev.get("host") or "")
        inc_host = str(incoming.get("host") or "")
        if prev_host and inc_host and prev_host != inc_host:
            prev_dt = _parse_iso(prev.get("lastSuccessAt") or prev_at)
            inc_dt = _parse_iso(inc_at) or datetime.now(timezone.utc)
            if prev_dt and (inc_dt - prev_dt).total_seconds() <= CROSS_HOST_OK_PROTECT_SECONDS:
                return True
    return False


def _merge_payloads(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Merge provider readings so newer snapshots win and cross-host healthy readings survive."""
    if not existing:
        merged = dict(incoming)
        inc_host = str(incoming.get("host") or "")
        if inc_host:
            for snap in (merged.get("latest") or {}).values():
                if isinstance(snap, dict) and not snap.get("host"):
                    snap["host"] = inc_host
            for st in (merged.get("sourceStatus") or {}).values():
                if isinstance(st, dict) and not st.get("host"):
                    st["host"] = inc_host
            sync_at = str(incoming.get("lastSyncAt") or incoming.get("exportedAt") or "")
            if sync_at:
                hosts = dict(merged.get("hosts") or {})
                hosts[inc_host] = max(str(hosts.get(inc_host) or ""), sync_at)
                merged["hosts"] = hosts
        return merged

    merged = dict(existing)
    merged.update(incoming)

    existing_sync = str(existing.get("lastSyncAt") or existing.get("exportedAt") or "")
    incoming_sync = str(incoming.get("lastSyncAt") or incoming.get("exportedAt") or "")
    if existing_sync and incoming_sync and existing_sync > incoming_sync:
        merged["lastSyncAt"] = existing.get("lastSyncAt")
        merged["exportedAt"] = existing.get("exportedAt")
        merged["lastSyncTrigger"] = existing.get("lastSyncTrigger")
        merged["host"] = existing.get("host")

    inc_host = str(incoming.get("host") or "")
    ext_host = str(existing.get("host") or "")

    merged_hosts: dict[str, str] = {}
    for src in (existing.get("hosts") or {}, incoming.get("hosts") or {}):
        if isinstance(src, dict):
            for h, ts in src.items():
                if h and ts:
                    merged_hosts[str(h)] = max(str(merged_hosts.get(str(h)) or ""), str(ts))
    if ext_host and existing_sync:
        merged_hosts[ext_host] = max(str(merged_hosts.get(ext_host) or ""), existing_sync)
    if inc_host and incoming_sync:
        merged_hosts[inc_host] = max(str(merged_hosts.get(inc_host) or ""), incoming_sync)
    if merged_hosts:
        merged["hosts"] = merged_hosts

    merged_latest: dict[str, Any] = {}
    for provider, snap in (existing.get("latest") or {}).items():
        if isinstance(snap, dict):
            copy = dict(snap)
            if ext_host and not copy.get("host"):
                copy["host"] = ext_host
            merged_latest[provider] = copy
    for provider, snap in (incoming.get("latest") or {}).items():
        if not isinstance(snap, dict):
            continue
        copy = dict(snap)
        if inc_host and not copy.get("host"):
            copy["host"] = inc_host
        prev = merged_latest.get(provider)
        if not isinstance(prev, dict) or str(copy.get("capturedAt") or "") >= str(prev.get("capturedAt") or ""):
            merged_latest[provider] = copy
    merged["latest"] = merged_latest

    merged_status: dict[str, Any] = {}
    for provider, status in (existing.get("sourceStatus") or {}).items():
        if isinstance(status, dict):
            copy = dict(status)
            if ext_host and not copy.get("host"):
                copy["host"] = ext_host
            merged_status[provider] = copy
    for provider, status in (incoming.get("sourceStatus") or {}).items():
        if not isinstance(status, dict):
            continue
        copy = dict(status)
        if inc_host and not copy.get("host"):
            copy["host"] = inc_host
        prev = merged_status.get(provider)
        if _should_keep_existing_status(prev, copy):
            continue
        if isinstance(prev, dict) and not copy.get("lastSuccessAt") and prev.get("lastSuccessAt"):
            copy["lastSuccessAt"] = prev["lastSuccessAt"]
        merged_status[provider] = copy

    # Ensure status aligns with a fresher ok snapshot (e.g., if a peer supplied a newer ok snapshot).
    for provider, snap in merged_latest.items():
        snap_ts = str(snap.get("capturedAt") or "")
        st = merged_status.get(provider)
        if snap_ts and isinstance(st, dict) and st.get("status") != "ok":
            st_ts = str(st.get("attemptedAt") or "")
            if snap_ts > st_ts:
                merged_status[provider] = {
                    "status": "ok",
                    "via": snap.get("via") or st.get("via") or "direct_api",
                    "attemptedAt": snap_ts,
                    "message": "",
                    "lastSuccessAt": snap_ts,
                    "host": snap.get("host") or st.get("host") or "",
                }

    merged["sourceStatus"] = merged_status
    merged["snapshotCount"] = max(
        int(existing.get("snapshotCount") or 0),
        int(incoming.get("snapshotCount") or 0),
        len(merged_latest),
    )
    return merged


# Self-contained remote merge script executed over SSH on Contabo in a single round-trip.
_REMOTE_MERGE_PY = r"""
import json, os, sys
from datetime import datetime, timezone
from pathlib import Path

PROTECT_SECONDS = 6 * 3600
target = Path(sys.argv[2])
target.parent.mkdir(parents=True, exist_ok=True)
raw_in = sys.stdin.read().strip()
incoming = json.loads(raw_in) if raw_in else {}
existing = {}
if target.is_file():
    try:
        existing = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(existing, dict):
            existing = {}
    except Exception:
        existing = {}

def parse_iso(val):
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None

def keep_existing_status(prev, inc):
    if not isinstance(prev, dict):
        return False
    ps, ins = str(prev.get("status") or ""), str(inc.get("status") or "")
    pa, ia = str(prev.get("attemptedAt") or ""), str(inc.get("attemptedAt") or "")
    if pa and ia and ia < pa:
        if ins == "ok" and ps != "ok":
            idt = parse_iso(inc.get("lastSuccessAt") or ia)
            pdt = parse_iso(pa) or datetime.now(timezone.utc)
            if idt and (pdt - idt).total_seconds() <= PROTECT_SECONDS:
                return False
        return True
    if ps == "ok" and ins != "ok":
        ph, ih = str(prev.get("host") or ""), str(inc.get("host") or "")
        if ph and ih and ph != ih:
            pdt = parse_iso(prev.get("lastSuccessAt") or pa)
            idt = parse_iso(ia) or datetime.now(timezone.utc)
            if pdt and (idt - pdt).total_seconds() <= PROTECT_SECONDS:
                return True
    return False

if not incoming:
    merged = existing
elif not existing:
    merged = dict(incoming)
else:
    merged = dict(existing)
    merged.update(incoming)
    es = str(existing.get("lastSyncAt") or existing.get("exportedAt") or "")
    ins = str(incoming.get("lastSyncAt") or incoming.get("exportedAt") or "")
    if es and ins and es > ins:
        for k in ("lastSyncAt", "exportedAt", "lastSyncTrigger", "host"):
            merged[k] = existing.get(k)
    eh, ih = str(existing.get("host") or ""), str(incoming.get("host") or "")
    hosts = {}
    for src in (existing.get("hosts") or {}, incoming.get("hosts") or {}):
        if isinstance(src, dict):
            for h, ts in src.items():
                if h and ts:
                    hosts[str(h)] = max(str(hosts.get(str(h)) or ""), str(ts))
    if eh and es:
        hosts[eh] = max(str(hosts.get(eh) or ""), es)
    if ih and ins:
        hosts[ih] = max(str(hosts.get(ih) or ""), ins)
    if hosts:
        merged["hosts"] = hosts

    ml = {}
    for p, s in (existing.get("latest") or {}).items():
        if isinstance(s, dict):
            c = dict(s)
            if eh and not c.get("host"):
                c["host"] = eh
            ml[p] = c
    for p, s in (incoming.get("latest") or {}).items():
        if isinstance(s, dict):
            c = dict(s)
            if ih and not c.get("host"):
                c["host"] = ih
            prev = ml.get(p)
            if not isinstance(prev, dict) or str(c.get("capturedAt") or "") >= str(prev.get("capturedAt") or ""):
                ml[p] = c
    merged["latest"] = ml

    ms = {}
    for p, st in (existing.get("sourceStatus") or {}).items():
        if isinstance(st, dict):
            c = dict(st)
            if eh and not c.get("host"):
                c["host"] = eh
            ms[p] = c
    for p, st in (incoming.get("sourceStatus") or {}).items():
        if isinstance(st, dict):
            c = dict(st)
            if ih and not c.get("host"):
                c["host"] = ih
            prev = ms.get(p)
            if keep_existing_status(prev, c):
                continue
            if isinstance(prev, dict) and not c.get("lastSuccessAt") and prev.get("lastSuccessAt"):
                c["lastSuccessAt"] = prev["lastSuccessAt"]
            ms[p] = c
    for p, s in ml.items():
        sts = str(s.get("capturedAt") or "")
        st = ms.get(p)
        if sts and isinstance(st, dict) and st.get("status") != "ok" and sts > str(st.get("attemptedAt") or ""):
            ms[p] = {
                "status": "ok",
                "via": s.get("via") or st.get("via") or "direct_api",
                "attemptedAt": sts,
                "message": "",
                "lastSuccessAt": sts,
                "host": s.get("host") or st.get("host") or "",
            }
    merged["sourceStatus"] = ms
    merged["snapshotCount"] = max(int(existing.get("snapshotCount") or 0), int(incoming.get("snapshotCount") or 0), len(ml))

if incoming:
    tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    tmp.replace(target)
sys.stdout.write(json.dumps(merged))
"""


def _sync_remote_contabo(
    payload_bytes: bytes,
    *,
    hosts: tuple[str, ...] = CONTABO_HOSTS,
    remote_path: str = CONTABO_REMOTE_PATH,
    timeout: float = 12.0,
) -> tuple[bool, str | None, str | None, dict[str, Any] | None]:
    """Merge local payload into Contabo latest.json atomically and return the merged view."""
    errors: list[str] = []
    script_b64 = base64.b64encode(_REMOTE_MERGE_PY.encode("utf-8")).decode("ascii")
    remote_cmd = (
        f"python3 -c 'import base64,sys; exec(base64.b64decode(sys.argv[1]).decode())' "
        f"{script_b64} {remote_path}"
    )
    for ssh_host in hosts:
        try:
            proc = subprocess.run(
                [
                    "ssh",
                    "-o",
                    "ConnectTimeout=7",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ServerAliveInterval=5",
                    "-o",
                    "ServerAliveCountMax=2",
                    ssh_host,
                    remote_cmd,
                ],
                input=payload_bytes,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            errors.append(f"{ssh_host}: timeout")
            continue
        except Exception as exc:
            errors.append(f"{ssh_host}: {type(exc).__name__}")
            continue
        if proc.returncode == 0:
            merged_remote: dict[str, Any] | None = None
            try:
                parsed = json.loads(proc.stdout.decode("utf-8"))
                if isinstance(parsed, dict):
                    merged_remote = parsed
            except Exception:
                pass
            return True, ssh_host, None, merged_remote
        err_text = (proc.stderr or proc.stdout or b"").decode("utf-8", errors="ignore").strip().splitlines()
        errors.append(f"{ssh_host}: {err_text[-1] if err_text else f'exit {proc.returncode}'}")
    return False, None, "; ".join(errors) or "unreachable", None


def publish_to_contabo(local_json: Path) -> bool:
    """Upload + conflict-free merge local_json to Contabo and pull peer updates back locally."""
    data_dir = local_json.parent
    state_path = data_dir / STATE_NAME
    with _PUBLISH_LOCK:
        if not local_json.is_file():
            return False
        raw_bytes = local_json.read_bytes()
        ok, used_host, err, merged_remote = _sync_remote_contabo(raw_bytes)
        with _DATA_LOCK:
            state = _load_state(state_path)
            if ok:
                state["lastContaboPublishAt"] = _now()
                state["lastContaboHost"] = used_host
                state["contaboPublishPending"] = False
                state["lastContaboError"] = ""
                if isinstance(merged_remote, dict) and merged_remote.get("latest"):
                    current_local = _load_json(local_json)
                    reconciled = _merge_payloads(current_local, merged_remote)
                    _save_json(local_json, reconciled)
                    _append_history(data_dir, reconciled.get("latest") or {})
            else:
                state["contaboPublishPending"] = True
                state["lastContaboError"] = err or "publish failed"
                sys.stderr.write(f"contabo publish failed ({err})\n")
            _save_state(state_path, state)
        return ok


def pull_from_contabo(data_dir: Path) -> bool:
    """Pull fresher peer readings from Contabo without overwriting remote state."""
    latest = data_dir / "latest.json"
    state_path = data_dir / STATE_NAME
    with _PUBLISH_LOCK:
        ok, used_host, err, merged_remote = _sync_remote_contabo(b"")
        if not ok or not isinstance(merged_remote, dict) or not merged_remote.get("latest"):
            return False
        with _DATA_LOCK:
            current_local = _load_json(latest)
            reconciled = _merge_payloads(current_local, merged_remote)
            _save_json(latest, reconciled)
            _append_history(data_dir, reconciled.get("latest") or {})
            state = _load_state(state_path)
            state["lastRemotePullAt"] = _now()
            if used_host:
                state["lastContaboHost"] = used_host
            _save_state(state_path, state)
        return True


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
        prev_dt = _parse_iso(last_notified_at)
        if prev_dt and (datetime.now(timezone.utc) - prev_dt).total_seconds() < 45 * 60:
            return False
    return True


def _run_background_delivery(latest_path: Path, payload: dict[str, Any], do_notify: bool) -> None:
    try:
        publish_to_contabo(latest_path)
    except Exception as exc:
        sys.stderr.write(f"background contabo publish error: {exc}\n")
    if do_notify:
        try:
            fresh = _load_json(latest_path) or payload
            fresh["ollamaCloudEnabled"] = _load_json(latest_path.parent / SETTINGS_NAME).get("ollamaCloudEnabled") is True
            message = format_message(fresh)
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
        _append_history(data_dir, merged.get("latest") or {})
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
            fresh = _load_json(latest) or merged
            fresh["ollamaCloudEnabled"] = _load_json(latest.parent / SETTINGS_NAME).get("ollamaCloudEnabled") is True
            message = format_message(fresh)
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

        host = _default_host()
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
                "host": host,
            }
            if isinstance(snap, dict):
                snap_copy = dict(snap)
                snap_copy["host"] = host
                latest_map[provider] = snap_copy

        existing = _load_json(data_dir / "latest.json")
        for provider, st in status_map.items():
            if not st.get("lastSuccessAt"):
                prev_st = (existing.get("sourceStatus") or {}).get(provider) or {}
                if prev_st.get("lastSuccessAt"):
                    st["lastSuccessAt"] = prev_st["lastSuccessAt"]

        payload = {
            "schema": "ai-usage-monitor/v1",
            "exportedAt": collected_at,
            "host": host,
            "lastSyncAt": collected_at,
            "lastSyncTrigger": trigger,
            "sourceStatus": status_map,
            "latest": latest_map,
            "snapshotCount": max(int(existing.get("snapshotCount") or 0), len(latest_map)),
        }
        handle_payload(payload, data_dir, async_publish=async_publish)
        merged = _load_json(data_dir / "latest.json")
        state = _load_state(data_dir / STATE_NAME)
        response = {
            "ok": True,
            "collectedAt": collected_at,
            "host": host,
            "results": results,
            "latest": merged.get("latest") or {},
            "sourceStatus": merged.get("sourceStatus") or {},
            "hosts": merged.get("hosts") or {},
            "upload": _upload_summary(state),
        }
        _LAST_DIRECT_COLLECT = (time.monotonic(), response)
        return response


def _upload_summary(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": bool(state.get("lastContaboPublishAt")) and not bool(state.get("contaboPublishPending")),
        "lastPublishedAt": state.get("lastContaboPublishAt"),
        "lastRemotePullAt": state.get("lastRemotePullAt"),
        "host": state.get("lastContaboHost"),
        "pending": bool(state.get("contaboPublishPending")),
        "lastError": state.get("lastContaboError") or "",
    }


def _allowed_cors_origin(origin: str | None) -> str | None:
    if not origin:
        return None
    if origin.startswith(("chrome-extension://", "moz-extension://", "http://127.0.0.1", "http://localhost")):
        return origin
    return None


class Handler(BaseHTTPRequestHandler):
    data_dir = DEFAULT_DIR

    def log_message(self, fmt: str, *args) -> None:  # quiet routine polling
        try:
            rendered = fmt % args
        except Exception:
            rendered = fmt
        if any(
            token in rendered
            for token in (
                '"GET /latest ',
                '"GET /health ',
                '"GET /history ',
                '"GET /routes ',
                '"GET / ',
                '"GET /dashboard',
                '"GET /src/',
                '"GET /manifest.json ',
            )
        ) and " 200 " in rendered:
            return
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), rendered))

    def _write_cors(self) -> None:
        allowed = _allowed_cors_origin(self.headers.get("Origin"))
        if allowed:
            self.send_header("Access-Control-Allow-Origin", allowed)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _send(self, code: int, body: Any) -> None:
        raw = json.dumps(body).encode("utf-8")
        try:
            self.send_response(code)
            self._write_cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except BrokenPipeError:
            pass

    def _send_file(self, path: Path, content_type: str) -> None:
        if not path.is_file():
            self._send(404, {"ok": False, "error": "file not found"})
            return
        raw = path.read_bytes()
        try:
            self.send_response(200)
            self._write_cors()
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except BrokenPipeError:
            pass

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._write_cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        raw_path = parsed.path or "/"
        route = raw_path.rstrip("/") or "/"

        if route in STATIC_WHITELIST:
            file_path, content_type = STATIC_WHITELIST[route]
            self._send_file(file_path, content_type)
            return

        if route == "/health":
            state = _load_state(self.data_dir / STATE_NAME)
            self._send(200, {
                "ok": True,
                "service": "ai-usage-telegram-relay",
                "host": _default_host(),
                "directCollect": True,
                "dashboardUrl": f"http://127.0.0.1:{self.server.server_port}/",
                "upload": _upload_summary(state),
            })
            return

        if route == "/latest":
            path = self.data_dir / "latest.json"
            if not path.exists():
                self._send(404, {"ok": False, "error": "no latest.json yet"})
                return
            data = _load_json(path)
            state = _load_state(self.data_dir / STATE_NAME)
            data["upload"] = _upload_summary(state)
            self._send(200, data)
            return

        if route == "/history":
            self._send(200, {"ok": True, "snapshots": _load_json_list(self.data_dir / HISTORY_NAME)})
            return

        if route == "/settings":
            self._send(200, {"ollamaCloudEnabled": _load_json(self.data_dir / SETTINGS_NAME).get("ollamaCloudEnabled") is True})
            return

        if route == "/routes":
            self._send(200, {"ok": True, "routes": _load_json_list(self.data_dir / ROUTES_NAME)})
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

        if route == "/settings":
            if not isinstance(payload, dict) or not isinstance(payload.get("ollamaCloudEnabled"), bool):
                self._send(400, {"ok": False, "error": "ollamaCloudEnabled must be a boolean"})
                return
            settings = {"ollamaCloudEnabled": payload["ollamaCloudEnabled"]}
            with _DATA_LOCK:
                _save_json(self.data_dir / SETTINGS_NAME, settings)
            self._send(200, {"ok": True, **settings})
            return

        if route == "/routes":
            routes = payload.get("routes") if isinstance(payload, dict) else None
            if not isinstance(routes, list):
                self._send(400, {"ok": False, "error": "routes must be a list"})
                return
            with _DATA_LOCK:
                _save_json(self.data_dir / ROUTES_NAME, routes)
            self._send(200, {"ok": True, "routes": routes})
            return

        if route == "/sync":
            trigger = str((payload.get("trigger") if isinstance(payload, dict) else None) or "dashboard")
            try:
                result = collect_direct_and_persist(self.data_dir, trigger=trigger, force=True, async_publish=False)
                self._send(200, result)
            except Exception as exc:  # noqa: BLE001
                self._send(500, {"ok": False, "error": str(exc)})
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
        time.sleep(4)
        last_collect_wall = 0.0
        last_pull_wall = 0.0
        last_retry_wall = 0.0
        while True:
            now_wall = time.time()
            try:
                if (now_wall - last_collect_wall) >= interval_seconds:
                    collect_direct_and_persist(data_dir, trigger="relay_hourly", force=True, async_publish=False)
                    last_collect_wall = time.time()
                    last_pull_wall = last_collect_wall
                else:
                    state = _load_state(data_dir / STATE_NAME)
                    if state.get("contaboPublishPending") and (now_wall - last_retry_wall) >= PENDING_RETRY_INTERVAL:
                        last_retry_wall = now_wall
                        publish_to_contabo(data_dir / "latest.json")
                    elif (now_wall - last_pull_wall) >= REMOTE_PULL_INTERVAL:
                        last_pull_wall = now_wall
                        pull_from_contabo(data_dir)
            except Exception as exc:
                sys.stderr.write(f"periodic collector error: {exc}\n")
            time.sleep(60)

    threading.Thread(target=_loop, daemon=True).start()


def serve(port: int, data_dir: Path, collect_interval: int = DEFAULT_COLLECT_INTERVAL) -> None:
    Handler.data_dir = data_dir
    _start_periodic_collector(data_dir, collect_interval)
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"ai-usage relay + dashboard on http://127.0.0.1:{port}/ → {data_dir}", flush=True)
    server.serve_forever()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["serve", "publish", "show", "collect", "pull"], help="serve | publish FILE | show [FILE] | collect | pull")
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

    if args.command == "pull":
        ok = pull_from_contabo(args.data_dir)
        print(json.dumps({"ok": ok, "latest": str(args.data_dir / "latest.json")}))
        return 0 if ok else 1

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

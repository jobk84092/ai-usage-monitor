#!/usr/bin/env python3
"""Direct local API usage collectors for AI Usage Monitor.

Reads usage meters directly from local authenticated tooling (CLIProxy / Codex,
Nous Hermes Portal via Hermes CLI runtime, and Cursor local auth) so monitoring
does not depend on opening browser tabs or keeping Chrome windows alive.
"""
from __future__ import annotations

import base64
import concurrent.futures
import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DATA_DIR = Path.home() / ".local" / "share" / "ai-usage-monitor"
DEFAULT_ACCOUNTS_CONFIG = DEFAULT_DATA_DIR / "accounts.json"
DEFAULT_CLIPROXY_DIR = Path.home() / ".cli-proxy-api"
DEFAULT_CODEX_AUTH = Path.home() / ".codex" / "auth.json"
DEFAULT_HERMES_ROOT = Path.home() / ".hermes" / "hermes-agent"
DEFAULT_HERMES_BIN = DEFAULT_HERMES_ROOT / ".hermes" / "bin" / "hermes"

CHATGPT_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CURSOR_USAGE_URL = "https://api2.cursor.sh/aiserver.v1.DashboardService/GetCurrentPeriodUsage"
CURSOR_PLAN_URL = "https://api2.cursor.sh/aiserver.v1.DashboardService/GetPlanInfo"


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _fmt_duration_seconds(seconds: float | int | None) -> str | None:
    if seconds is None:
        return None
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError):
        return None
    if total <= 0:
        return "now"
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days >= 1:
        return f"{days}d {hours}h" if hours else f"{days}d"
    if hours >= 1:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    return f"{max(1, minutes)}m"


def _fmt_reset_from_iso(iso_str: str | None) -> str | None:
    if not iso_str:
        return None
    try:
        target = datetime.fromisoformat(str(iso_str).replace("Z", "+00:00"))
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        delta = (target - datetime.now(timezone.utc)).total_seconds()
        return _fmt_duration_seconds(delta)
    except ValueError:
        return None


def _fmt_date_with_days(epoch_ms: Any) -> str | None:
    try:
        ts = float(epoch_ms) / 1000.0
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    except (TypeError, ValueError, OSError):
        return None
    days_left = max(0, int((dt - datetime.now(timezone.utc)).total_seconds() // 86400))
    return f"{dt.strftime('%b')} {dt.day} ({days_left} days left)"


def _fmt_date_short(iso_str: str | None) -> str | None:
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(str(iso_str).replace("Z", "+00:00"))
        return f"{dt.strftime('%b')} {dt.day}, {dt.year}"
    except ValueError:
        return str(iso_str)


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    if not isinstance(token, str) or token.count(".") != 2:
        return {}
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part).decode("utf-8"))
    except Exception:
        return {}


def _load_accounts_config(path: Path | None = None) -> dict[str, dict[str, Any]]:
    target = path or DEFAULT_ACCOUNTS_CONFIG
    if not target.is_file():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _discover_codex_credentials(
    cliproxy_dir: Path | None = None,
    codex_auth_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Find available local ChatGPT/Codex OAuth entries without exposing secrets."""
    found: list[dict[str, Any]] = []
    seen_emails: set[str] = set()
    cdir = cliproxy_dir or DEFAULT_CLIPROXY_DIR
    if cdir.is_dir():
        for file_path in sorted(cdir.glob("codex-*.json")):
            if file_path.name.endswith(".lock"):
                continue
            try:
                raw = json.loads(file_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(raw, dict) or raw.get("disabled") is True:
                continue
            access_token = str(raw.get("access_token") or "").strip()
            if not access_token:
                continue
            claims = _decode_jwt_payload(raw.get("id_token") or access_token)
            auth_claims = claims.get("https://api.openai.com/auth") or {}
            profile_claims = claims.get("https://api.openai.com/profile") or {}
            email = str(raw.get("email") or profile_claims.get("email") or claims.get("email") or "").strip()
            account_id = str(raw.get("account_id") or auth_claims.get("chatgpt_account_id") or "").strip()
            plan_type = str(raw.get("plan_type") or auth_claims.get("chatgpt_plan_type") or "").strip()
            key = email.lower() or file_path.name
            if key in seen_emails:
                continue
            seen_emails.add(key)
            found.append({
                "email": email,
                "access_token": access_token,
                "account_id": account_id,
                "plan_type": plan_type,
                "source_file": file_path.name,
            })

    cpath = codex_auth_path or DEFAULT_CODEX_AUTH
    if cpath.is_file():
        try:
            raw = json.loads(cpath.read_text(encoding="utf-8"))
            tokens = raw.get("tokens") if isinstance(raw, dict) else None
            if isinstance(tokens, dict) and tokens.get("access_token"):
                access_token = str(tokens["access_token"]).strip()
                claims = _decode_jwt_payload(tokens.get("id_token") or access_token)
                auth_claims = claims.get("https://api.openai.com/auth") or {}
                profile_claims = claims.get("https://api.openai.com/profile") or {}
                email = str(profile_claims.get("email") or claims.get("email") or "").strip()
                account_id = str(tokens.get("account_id") or auth_claims.get("chatgpt_account_id") or "").strip()
                plan_type = str(auth_claims.get("chatgpt_plan_type") or "").strip()
                key = email.lower() or "codex-auth"
                if key not in seen_emails:
                    seen_emails.add(key)
                    found.append({
                        "email": email,
                        "access_token": access_token,
                        "account_id": account_id,
                        "plan_type": plan_type,
                        "source_file": cpath.name,
                    })
        except Exception:
            pass

    return found


def _assign_chatgpt_slots(
    creds: list[dict[str, Any]],
    accounts_config: dict[str, dict[str, Any]],
) -> list[tuple[str, dict[str, Any], str]]:
    """Map discovered Codex credentials deterministically to chatgpt and chatgpt2."""
    slots = ("chatgpt", "chatgpt2")
    assigned: dict[str, tuple[dict[str, Any], str]] = {}
    used_indices: set[int] = set()

    # Pass 1: honor explicit email match from accounts.json
    for slot in slots:
        cfg = accounts_config.get(slot)
        if not isinstance(cfg, dict):
            continue
        wanted = str(cfg.get("email") or "").strip().lower()
        if not wanted:
            continue
        for idx, cred in enumerate(creds):
            if idx in used_indices:
                continue
            email = cred.get("email", "").lower()
            if email == wanted or (wanted and wanted in email):
                label = str(cfg.get("label") or cred.get("email") or "").strip()
                assigned[slot] = (cred, label)
                used_indices.add(idx)
                break

    # Pass 2: fill remaining slots deterministically (gmail/personal first if unconfigured)
    remaining = [
        (idx, cred)
        for idx, cred in enumerate(creds)
        if idx not in used_indices
    ]
    remaining.sort(key=lambda pair: (0 if "gmail.com" in pair[1].get("email", "").lower() else 1, pair[1].get("email", "").lower()))
    for slot in slots:
        if slot in assigned or not remaining:
            continue
        idx, cred = remaining.pop(0)
        used_indices.add(idx)
        cfg = accounts_config.get(slot) if isinstance(accounts_config.get(slot), dict) else {}
        label = str((cfg or {}).get("label") or cred.get("email") or "").strip()
        assigned[slot] = (cred, label)

    return [(slot, assigned[slot][0], assigned[slot][1]) for slot in slots if slot in assigned]


def _parse_chatgpt_wham_response(
    provider: str,
    body: dict[str, Any],
    *,
    account_label: str = "",
    fallback_plan: str = "",
    captured_at: str | None = None,
) -> dict[str, Any]:
    rate = body.get("rate_limit") if isinstance(body.get("rate_limit"), dict) else {}
    primary = rate.get("primary_window") if isinstance(rate.get("primary_window"), dict) else {}
    secondary = rate.get("secondary_window") if isinstance(rate.get("secondary_window"), dict) else {}

    def _remaining(win: dict[str, Any]) -> float | None:
        used = win.get("used_percent")
        if isinstance(used, bool) or not isinstance(used, (int, float)):
            return None
        return round(max(0.0, min(100.0, 100.0 - float(used))), 1)

    five_hr = _remaining(primary)
    weekly = _remaining(secondary)
    if five_hr is None and weekly is None:
        return {
            "source": provider,
            "status": "unrecognized",
            "via": "direct_api",
            "attemptedAt": captured_at or _iso_now(),
            "message": "ChatGPT usage API returned no rate-limit windows.",
        }

    plan_raw = str(body.get("plan_type") or fallback_plan or "").strip()
    plan = plan_raw.replace("_", " ").title() if plan_raw else None
    ts = captured_at or _iso_now()
    snapshot: dict[str, Any] = {
        "provider": provider,
        "status": "ok",
        "plan": plan,
        "period": None,
        "via": "direct_api",
        "metrics": {
            "fiveHourRemainingPercent": five_hr,
            "weeklyRemainingPercent": weekly,
        },
        "resets": {
            "fiveHour": _fmt_duration_seconds(primary.get("reset_after_seconds")),
            "weekly": _fmt_duration_seconds(secondary.get("reset_after_seconds")),
        },
        "capturedAt": ts,
    }
    if account_label:
        snapshot["account"] = account_label
    return {
        "source": provider,
        "status": "ok",
        "via": "direct_api",
        "attemptedAt": ts,
        "message": "",
        "snapshot": snapshot,
    }


def _fetch_chatgpt_slot(slot: str, cred: dict[str, Any], label: str, timeout: float = 12.0) -> dict[str, Any]:
    attempted_at = _iso_now()
    headers = {
        "Authorization": f"Bearer {cred['access_token']}",
        "Accept": "application/json",
        "User-Agent": "codex-cli",
    }
    if cred.get("account_id"):
        headers["ChatGPT-Account-Id"] = cred["account_id"]
    req = urllib.request.Request(CHATGPT_USAGE_URL, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        return _parse_chatgpt_wham_response(
            slot,
            body if isinstance(body, dict) else {},
            account_label=label,
            fallback_plan=cred.get("plan_type", ""),
            captured_at=_iso_now(),
        )
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return {
                "source": slot,
                "status": "auth_required",
                "via": "direct_api",
                "attemptedAt": attempted_at,
                "message": f"ChatGPT token expired for {label or slot} (HTTP {exc.code}). Refresh CLIProxy/Codex login.",
            }
        return {
            "source": slot,
            "status": "unavailable",
            "via": "direct_api",
            "attemptedAt": attempted_at,
            "message": f"ChatGPT usage API returned HTTP {exc.code}.",
        }
    except Exception as exc:
        return {
            "source": slot,
            "status": "unavailable",
            "via": "direct_api",
            "attemptedAt": attempted_at,
            "message": f"ChatGPT usage API unreachable: {type(exc).__name__}.",
        }


def collect_chatgpt_accounts(
    *,
    accounts_config_path: Path | None = None,
    cliproxy_dir: Path | None = None,
    codex_auth_path: Path | None = None,
) -> dict[str, dict[str, Any]]:
    creds = _discover_codex_credentials(cliproxy_dir=cliproxy_dir, codex_auth_path=codex_auth_path)
    if not creds:
        return {}
    cfg = _load_accounts_config(accounts_config_path)
    assigned = _assign_chatgpt_slots(creds, cfg)
    results: dict[str, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(assigned))) as pool:
        futures = {
            pool.submit(_fetch_chatgpt_slot, slot, cred, label): slot
            for slot, cred, label in assigned
        }
        for fut in concurrent.futures.as_completed(futures):
            slot = futures[fut]
            try:
                results[slot] = fut.result()
            except Exception as exc:
                results[slot] = {
                    "source": slot,
                    "status": "unavailable",
                    "via": "direct_api",
                    "attemptedAt": _iso_now(),
                    "message": f"ChatGPT check failed: {type(exc).__name__}.",
                }
    return results


def _find_hermes_python() -> str | None:
    if DEFAULT_HERMES_BIN.is_file():
        try:
            text = DEFAULT_HERMES_BIN.read_text(encoding="utf-8", errors="ignore")
            m = re.search(r"exec\s+(\S+/python3?)\b", text)
            if m and Path(m.group(1)).is_file():
                return m.group(1)
        except Exception:
            pass
    tools_glob = sorted(
        glob.glob(str(Path.home() / ".hermes" / "tools" / "python-*" / "bin" / "python3")),
        reverse=True,
    )
    for candidate in tools_glob:
        if Path(candidate).is_file():
            return candidate
    return None


def _parse_nous_helper_payload(payload: dict[str, Any], captured_at: str | None = None) -> dict[str, Any]:
    ts = captured_at or _iso_now()
    if not payload.get("logged_in"):
        return {
            "source": "nous",
            "status": "auth_required",
            "via": "direct_api",
            "attemptedAt": ts,
            "message": str(payload.get("error") or "Nous Portal is not logged in. Run `hermes portal`."),
        }

    metrics: dict[str, Any] = {
        "dailyUsedPercent": None,
        "weeklyUsedPercent": None,
        "monthlyUsedPercent": None,
        "topupCredits": payload.get("topupCredits"),
    }
    resets: dict[str, Any] = {
        "daily": None,
        "weekly": None,
        "monthly": None,
        "renews": _fmt_date_short(payload.get("renews")),
    }
    label_map = {
        "today": ("dailyUsedPercent", "daily"),
        "this week": ("weeklyUsedPercent", "weekly"),
        "this month": ("monthlyUsedPercent", "monthly"),
    }
    for win in payload.get("windows") or []:
        if not isinstance(win, dict):
            continue
        label = str(win.get("label") or "").strip().lower()
        mapping = label_map.get(label)
        if not mapping:
            continue
        metric_key, reset_key = mapping
        used = win.get("usedPercent")
        if isinstance(used, (int, float)) and not isinstance(used, bool):
            metrics[metric_key] = round(max(0.0, min(100.0, float(used))), 1)
        resets[reset_key] = _fmt_reset_from_iso(win.get("resetAt"))

    if all(v is None for v in metrics.values()):
        return {
            "source": "nous",
            "status": "unrecognized",
            "via": "direct_api",
            "attemptedAt": ts,
            "message": "Nous Portal API returned no recognizable usage windows.",
        }

    snapshot = {
        "provider": "nous",
        "status": "ok",
        "plan": payload.get("plan") or None,
        "period": None,
        "via": "direct_api",
        "metrics": metrics,
        "resets": resets,
        "capturedAt": ts,
    }
    return {
        "source": "nous",
        "status": "ok",
        "via": "direct_api",
        "attemptedAt": ts,
        "message": "",
        "snapshot": snapshot,
    }


def collect_nous(timeout: float = 15.0) -> dict[str, Any] | None:
    """Query Nous Portal usage via Hermes CLI's official OAuth-aware account module."""
    hermes_python = _find_hermes_python()
    if not hermes_python or not DEFAULT_HERMES_ROOT.is_dir():
        return None
    attempted_at = _iso_now()
    helper = (
        "import json, os, sys; "
        f"sys.path.insert(0, {json.dumps(str(DEFAULT_HERMES_ROOT))}); "
        "import hermes_bootstrap; "
        "from hermes_cli.nous_account import get_nous_portal_account_info; "
        "from agent.account_usage_nous import build_nous_credits_snapshot; "
        "info = get_nous_portal_account_info(force_fresh=True); "
        "snap = build_nous_credits_snapshot(info, cta=False) if info and info.logged_in else None; "
        "access = getattr(info, 'paid_service_access_info', None); "
        "sub = getattr(info, 'subscription', None); "
        "out = {"
        "'logged_in': bool(info and info.logged_in), "
        "'error': getattr(info, 'error', None), "
        "'plan': (snap.plan if snap else None) or (getattr(sub, 'plan', None) if sub else None), "
        "'topupCredits': getattr(access, 'purchased_credits_remaining', None) if access else None, "
        "'renews': getattr(sub, 'current_period_end', None) if sub else None, "
        "'windows': [{'label': w.label, 'usedPercent': w.used_percent, 'resetAt': w.reset_at.isoformat() if w.reset_at else None} for w in (snap.windows if snap else [])]"
        "}; "
        "print(json.dumps(out))"
    )
    try:
        proc = subprocess.run(
            [hermes_python, "-I", "-c", helper],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            return {
                "source": "nous",
                "status": "unavailable",
                "via": "direct_api",
                "attemptedAt": attempted_at,
                "message": "Nous Portal check failed via Hermes runtime.",
            }
        lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        payload = json.loads(lines[-1]) if lines else {}
        return _parse_nous_helper_payload(payload if isinstance(payload, dict) else {}, captured_at=_iso_now())
    except subprocess.TimeoutExpired:
        return {
            "source": "nous",
            "status": "unavailable",
            "via": "direct_api",
            "attemptedAt": attempted_at,
            "message": "Nous Portal API timed out.",
        }
    except Exception as exc:
        return {
            "source": "nous",
            "status": "unavailable",
            "via": "direct_api",
            "attemptedAt": attempted_at,
            "message": f"Nous Portal check failed: {type(exc).__name__}.",
        }


def _find_cursor_state_db() -> Path | None:
    candidates = [
        Path.home() / ".config" / "Cursor" / "User" / "globalStorage" / "state.vscdb",
        Path.home() / "Library" / "Application Support" / "Cursor" / "User" / "globalStorage" / "state.vscdb",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def _parse_cursor_api_response(
    usage_body: dict[str, Any],
    plan_body: dict[str, Any] | None = None,
    *,
    captured_at: str | None = None,
) -> dict[str, Any]:
    ts = captured_at or _iso_now()
    plan_usage = usage_body.get("planUsage") if isinstance(usage_body.get("planUsage"), dict) else {}
    spend_usage = usage_body.get("spendLimitUsage") if isinstance(usage_body.get("spendLimitUsage"), dict) else {}

    def _pct(val: Any) -> float | None:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        return round(max(0.0, min(100.0, float(val))), 1)

    ind_limit = spend_usage.get("individualLimit")
    ind_rem = spend_usage.get("individualRemaining")
    on_demand_spent = None
    on_demand_limit = None
    if isinstance(ind_limit, (int, float)) and not isinstance(ind_limit, bool):
        on_demand_limit = round(float(ind_limit) / 100.0, 2)
        if isinstance(ind_rem, (int, float)) and not isinstance(ind_rem, bool):
            on_demand_spent = round(max(0.0, float(ind_limit) - float(ind_rem)) / 100.0, 2)

    metrics = {
        "cursorModelsUsedPercent": _pct(plan_usage.get("autoPercentUsed")),
        "otherModelsUsedPercent": _pct(plan_usage.get("apiPercentUsed")),
        "weeklyUsedPercent": _pct(plan_usage.get("weeklyPercentUsed")),
        "onDemandSpent": on_demand_spent,
        "onDemandLimit": on_demand_limit,
    }
    if all(v is None for v in metrics.values()):
        return {
            "source": "cursor",
            "status": "unrecognized",
            "via": "direct_api",
            "attemptedAt": ts,
            "message": "Cursor usage API returned no numeric meters.",
        }

    plan_info = (plan_body or {}).get("planInfo") if isinstance(plan_body, dict) else None
    plan_name = (plan_info or {}).get("planName") if isinstance(plan_info, dict) else None
    cycle_end = usage_body.get("billingCycleEnd") or ((plan_info or {}).get("billingCycleEnd") if isinstance(plan_info, dict) else None)

    snapshot = {
        "provider": "cursor",
        "status": "ok",
        "plan": str(plan_name).strip() if plan_name else None,
        "period": None,
        "via": "direct_api",
        "metrics": metrics,
        "resets": {
            "account": _fmt_date_with_days(cycle_end),
            "weekly": None,
        },
        "capturedAt": ts,
    }
    return {
        "source": "cursor",
        "status": "ok",
        "via": "direct_api",
        "attemptedAt": ts,
        "message": "",
        "snapshot": snapshot,
    }


def collect_cursor(timeout: float = 10.0) -> dict[str, Any] | None:
    db_path = _find_cursor_state_db()
    if not db_path:
        return None
    attempted_at = _iso_now()
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            row = conn.execute("SELECT value FROM ItemTable WHERE key = ?", ("cursorAuth/accessToken",)).fetchone()
        finally:
            conn.close()
        token = str(row[0]).strip() if row and row[0] else ""
        if not token:
            return None
    except Exception:
        return None

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
    }
    try:
        req_usage = urllib.request.Request(CURSOR_USAGE_URL, data=b"{}", headers=headers, method="POST")
        with urllib.request.urlopen(req_usage, timeout=timeout) as resp:
            usage_body = json.loads(resp.read().decode("utf-8"))
        plan_body = None
        try:
            req_plan = urllib.request.Request(CURSOR_PLAN_URL, data=b"{}", headers=headers, method="POST")
            with urllib.request.urlopen(req_plan, timeout=timeout) as resp:
                plan_body = json.loads(resp.read().decode("utf-8"))
        except Exception:
            plan_body = None
        return _parse_cursor_api_response(
            usage_body if isinstance(usage_body, dict) else {},
            plan_body if isinstance(plan_body, dict) else None,
            captured_at=_iso_now(),
        )
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return {
                "source": "cursor",
                "status": "auth_required",
                "via": "direct_api",
                "attemptedAt": attempted_at,
                "message": f"Cursor session expired (HTTP {exc.code}). Open Cursor to refresh auth.",
            }
        return {
            "source": "cursor",
            "status": "unavailable",
            "via": "direct_api",
            "attemptedAt": attempted_at,
            "message": f"Cursor usage API returned HTTP {exc.code}.",
        }
    except Exception as exc:
        return {
            "source": "cursor",
            "status": "unavailable",
            "via": "direct_api",
            "attemptedAt": attempted_at,
            "message": f"Cursor usage API unreachable: {type(exc).__name__}.",
        }


def _load_env_key(name: str, paths: list[Path] | None = None) -> str:
    if os.environ.get(name):
        return str(os.environ[name]).strip()
    for path in paths or [
        Path.home() / ".hermes" / ".env",
        Path.home() / "Projects" / "agent-office" / ".env",
    ]:
        if not path.is_file():
            continue
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.startswith(f"{name}="):
                    return line.split("=", 1)[1].strip().strip("'\"")
        except Exception:
            continue
    return ""


def _parse_agy_usage_text(text: str, *, captured_at: str | None = None) -> dict[str, Any]:
    """Parse `agy usage` TSV/tabular lines into Antigravity quota meters."""
    ts = captured_at or _iso_now()
    metrics: dict[str, Any] = {
        "geminiFiveHourRemainingPercent": None,
        "geminiWeeklyRemainingPercent": None,
        "claudeFiveHourRemainingPercent": None,
        "claudeWeeklyRemainingPercent": None,
    }
    resets: dict[str, Any] = {
        "geminiFiveHour": None,
        "geminiWeekly": None,
        "claudeFiveHour": None,
        "claudeWeekly": None,
    }
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.lower().startswith("fetching"):
            continue
        parts = re.split(r"\t+", line)
        if len(parts) < 3:
            parts = re.split(r"\s{2,}", line)
        if len(parts) < 3:
            continue
        bucket = parts[0].strip().lower()
        label = parts[1].strip().lower()
        pct_m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*%", parts[2])
        if not pct_m:
            continue
        pct = round(max(0.0, min(100.0, float(pct_m.group(1)))), 1)
        reset_iso = parts[3].strip() if len(parts) > 3 else ""
        reset_human = _fmt_reset_from_iso(reset_iso) if reset_iso else None
        is_claude = "claude" in bucket or "gpt" in bucket
        is_gemini = "gemini" in bucket
        if not (is_claude or is_gemini):
            continue
        if "five hour" in label or "5 hour" in label or "five-hour" in label:
            key = "claudeFiveHourRemainingPercent" if is_claude else "geminiFiveHourRemainingPercent"
            reset_key = "claudeFiveHour" if is_claude else "geminiFiveHour"
        elif "week" in label:
            key = "claudeWeeklyRemainingPercent" if is_claude else "geminiWeeklyRemainingPercent"
            reset_key = "claudeWeekly" if is_claude else "geminiWeekly"
        else:
            continue
        metrics[key] = pct
        resets[reset_key] = reset_human

    if all(v is None for v in metrics.values()):
        return {
            "source": "antigravity",
            "status": "unrecognized",
            "via": "direct_api",
            "attemptedAt": ts,
            "message": "agy usage returned no recognizable Antigravity meters.",
        }

    snapshot = {
        "provider": "antigravity",
        "status": "ok",
        "plan": "Google AI Pro / Antigravity",
        "account": "jobkimani@gmail.com",
        "period": None,
        "via": "direct_api",
        "metrics": metrics,
        "resets": resets,
        "capturedAt": ts,
    }
    return {
        "source": "antigravity",
        "status": "ok",
        "via": "direct_api",
        "attemptedAt": ts,
        "message": "",
        "snapshot": snapshot,
    }


def collect_antigravity(timeout: float = 20.0) -> dict[str, Any] | None:
    """Read Google Antigravity / Gemini Pro quotas via the official `agy usage` CLI."""
    agy = shutil.which("agy") or "/opt/homebrew/bin/agy"
    if not Path(agy).is_file():
        return None
    attempted_at = _iso_now()
    try:
        proc = subprocess.run(
            [agy, "usage"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env={**os.environ, "PATH": f"/opt/homebrew/bin:{os.environ.get('PATH', '')}"},
        )
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        if "sign in" in combined.lower() or "not logged" in combined.lower():
            return {
                "source": "antigravity",
                "status": "auth_required",
                "via": "direct_api",
                "attemptedAt": attempted_at,
                "message": "Antigravity CLI is not signed in. Run `agy models` or open Antigravity.app.",
            }
        if proc.returncode != 0 and "Weekly Limit Remaining" not in combined:
            return {
                "source": "antigravity",
                "status": "unavailable",
                "via": "direct_api",
                "attemptedAt": attempted_at,
                "message": "agy usage failed.",
            }
        return _parse_agy_usage_text(proc.stdout or combined, captured_at=_iso_now())
    except subprocess.TimeoutExpired:
        return {
            "source": "antigravity",
            "status": "unavailable",
            "via": "direct_api",
            "attemptedAt": attempted_at,
            "message": "agy usage timed out.",
        }
    except Exception as exc:
        return {
            "source": "antigravity",
            "status": "unavailable",
            "via": "direct_api",
            "attemptedAt": attempted_at,
            "message": f"agy usage failed: {type(exc).__name__}.",
        }


def collect_fikra(timeout: float = 10.0) -> dict[str, Any] | None:
    """Read Fikra prepaid wallet balance (cron-friendly OpenAI-compatible provider)."""
    key = _load_env_key("FIKRA_API_KEY")
    if not key.startswith("fk_live_"):
        return None
    attempted_at = _iso_now()
    req = urllib.request.Request(
        "https://api.fikraapi.co.ke/v1/balance",
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        if not isinstance(body, dict):
            return {
                "source": "fikra",
                "status": "unrecognized",
                "via": "direct_api",
                "attemptedAt": attempted_at,
                "message": "Fikra balance API returned a non-object payload.",
            }
        free = body.get("free_allocation") if isinstance(body.get("free_allocation"), dict) else {}
        paid = body.get("paid_credit")
        total = body.get("total")
        remaining_free = free.get("remaining")
        try:
            paid_f = float(paid) if paid is not None else None
        except (TypeError, ValueError):
            paid_f = None
        try:
            total_f = float(total) if total is not None else None
        except (TypeError, ValueError):
            total_f = None
        try:
            free_f = float(remaining_free) if remaining_free is not None else None
        except (TypeError, ValueError):
            free_f = None
        if paid_f is None and total_f is None and free_f is None:
            return {
                "source": "fikra",
                "status": "unrecognized",
                "via": "direct_api",
                "attemptedAt": attempted_at,
                "message": "Fikra balance API returned no numeric balance fields.",
            }
        exhausted = bool(body.get("exhausted"))
        snapshot = {
            "provider": "fikra",
            "status": "ok",
            "plan": body.get("plan") or body.get("tier") or "Fikra API",
            "period": None,
            "via": "direct_api",
            "metrics": {
                "walletUsd": round(total_f, 2) if total_f is not None else None,
                "paidCreditUsd": round(paid_f, 2) if paid_f is not None else None,
                "freeRemainingUsd": round(free_f, 2) if free_f is not None else None,
                "exhausted": exhausted,
            },
            "resets": {},
            "capturedAt": _iso_now(),
        }
        return {
            "source": "fikra",
            "status": "ok",
            "via": "direct_api",
            "attemptedAt": attempted_at,
            "message": "Wallet exhausted — waiting for Fikra credit." if exhausted else "",
            "snapshot": snapshot,
        }
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return {
                "source": "fikra",
                "status": "auth_required",
                "via": "direct_api",
                "attemptedAt": attempted_at,
                "message": f"Fikra API key rejected (HTTP {exc.code}).",
            }
        return {
            "source": "fikra",
            "status": "unavailable",
            "via": "direct_api",
            "attemptedAt": attempted_at,
            "message": f"Fikra balance API returned HTTP {exc.code}.",
        }
    except Exception as exc:
        return {
            "source": "fikra",
            "status": "unavailable",
            "via": "direct_api",
            "attemptedAt": attempted_at,
            "message": f"Fikra balance API unreachable: {type(exc).__name__}.",
        }


def collect_all_direct(*, accounts_config_path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Run all available local direct-API collectors concurrently."""
    results: dict[str, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        fut_chatgpt = pool.submit(collect_chatgpt_accounts, accounts_config_path=accounts_config_path)
        fut_nous = pool.submit(collect_nous)
        fut_cursor = pool.submit(collect_cursor)
        fut_antigravity = pool.submit(collect_antigravity)
        fut_fikra = pool.submit(collect_fikra)

        for fut in (fut_chatgpt, fut_nous, fut_cursor, fut_antigravity, fut_fikra):
            try:
                res = fut.result()
            except Exception:
                continue
            if not res:
                continue
            if "source" in res:
                results[res["source"]] = res
            elif isinstance(res, dict):
                results.update(res)
    return results

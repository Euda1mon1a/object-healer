"""Read model metadata from an explicitly configured local bridge.
Validate the model pin and local endpoint before reporting availability.
No inference request is made by these functions.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import stomata_workload

APP_ID = "com.aaronmontgomery.fettle"
DEFAULT_ROUTER_URL = "http://127.0.0.1:8090"
EXPECTED_SCHEMA = os.environ.get("FETTLE_BRIDGE_SCHEMA", "fettle.defaults.v1")
_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_LOOPBACK_URL_RE = re.compile(r"^http://127\.0\.0\.1:(\d{1,5})$")
_NO_PROXY_OPENER = stomata_workload.loopback_opener()


def resolve_router_url(router_url: str | None = None, env: dict[str, str] | None = None) -> str:
    if isinstance(router_url, str) and router_url.strip():
        return router_url.strip().rstrip("/")
    source = os.environ if env is None else env
    val = source.get("FETTLE_LOCAL_ROUTER_URL")
    if isinstance(val, str) and val.strip():
        return val.strip().rstrip("/")
    return DEFAULT_ROUTER_URL


def _get_json(url: str, timeout: float = 2.5) -> tuple[int, dict[str, Any] | None, str]:
    if not stomata_workload.local_endpoint(url):
        return 0, None, "A loopback service URL is required"
    req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with _NO_PROXY_OPENER.open(req, timeout=float(timeout)) as resp:
            raw = resp.read(2_000_000).decode("utf-8", errors="replace")
            data = json.loads(raw) if raw.strip() else {}
            return int(resp.status), (data if isinstance(data, dict) else None), ""
    except urllib.error.HTTPError as exc:
        return int(exc.code), None, f"HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return 0, None, str(exc)


def validate_pin(selection: dict[str, Any] | None) -> tuple[bool, str]:
    """Validate a CultivarBar model pin."""
    if not isinstance(selection, dict):
        return False, "missing selection object"
    if selection.get("installed") is False:
        return False, "selected model is not installed"
    mid = str(selection.get("id") or "").strip()
    model = str(selection.get("model") or "").strip()
    rev = str(selection.get("revision") or "").strip()
    url = str(selection.get("url") or "").strip()
    if not mid or not model:
        return False, "missing model id or checkpoint name"
    if not _HEX40_RE.fullmatch(rev):
        return False, "model revision is not a pinned 40-char hex digest"
    m = _LOOPBACK_URL_RE.fullmatch(url)
    if not m or not (1 <= int(m.group(1)) <= 65535):
        return False, f"model URL must be loopback http://127.0.0.1:<port> (got {url!r})"
    return True, ""


def verify_pin_health(selection: dict[str, Any], *, timeout: float = 2.0) -> tuple[bool, str]:
    """Verify the serving backend's /health matches the pinned model & 40-char revision."""
    ok, reason = validate_pin(selection)
    if not ok:
        return False, reason
    code, health, err = _get_json(f"{selection['url']}/health", timeout=timeout)
    if code != 200 or not isinstance(health, dict):
        return False, f"backend /health unavailable ({err or f'HTTP {code}'})"
    if health.get("loaded_model_verified") is not True:
        return False, "loaded_model_verified is not true"
    if str(health.get("model") or "") != str(selection.get("model") or ""):
        return False, f"loaded model {health.get('model')!r} != pinned {selection.get('model')!r}"
    if str(health.get("model_revision") or "") != str(selection.get("revision") or ""):
        return False, "loaded model_revision differs from pinned revision"
    return True, "verified"


def resolve_model_default(
    *,
    app: str = APP_ID,
    task: str = "",
    model: str = "",
    bridge_url: str | None = None,
    router_url: str | None = None,
    verify_health: bool = False,
    timeout: float = 2.0,
) -> dict[str, Any]:
    """Resolve Fettle's configured local model from the configured bridge."""
    burl = stomata_workload.resolve_bridge_url(bridge_url)
    rurl = resolve_router_url(router_url)
    app_router = f"{rurl}/apps/{urllib.parse.quote(app, safe='')}/v1"
    if reason := stomata_workload.bridge_disabled_reason(bridge_url):
        return {
            "reachable": False,
            "ok": False,
            "app": app,
            "task": task,
            "source": "",
            "selection": None,
            "health_verified": False,
            "router_url": app_router,
            "bridge_url": burl,
            "error": reason,
        }
    q = urllib.parse.urlencode({"app": app, "task": task, "model": "" if model == "auto" else model})
    code, doc, err = _get_json(f"{burl}/v1/model-defaults?{q}", timeout=timeout)
    if code != 200 or not isinstance(doc, dict):
        return {
            "reachable": False,
            "ok": False,
            "app": app,
            "task": task,
            "source": "",
            "selection": None,
            "health_verified": False,
            "router_url": app_router,
            "bridge_url": burl,
            "error": f"CultivarBar unreachable ({err or f'HTTP {code}'})",
        }
    if doc.get("schema") != EXPECTED_SCHEMA or doc.get("host") != os.environ.get("FETTLE_BRIDGE_HOST", "local"):
        return {
            "reachable": True,
            "ok": False,
            "app": app,
            "task": task,
            "source": str(doc.get("source") or ""),
            "selection": None,
            "health_verified": False,
            "router_url": app_router,
            "bridge_url": burl,
            "error": f"Unexpected CultivarBar schema/host ({doc.get('schema')!r}, {doc.get('host')!r})",
        }
    sel = doc.get("selection") if isinstance(doc.get("selection"), dict) else None
    pin_ok, pin_err = validate_pin(sel)
    health_ok, health_err = (False, "")
    if pin_ok and verify_health and sel is not None:
        health_ok, health_err = verify_pin_health(sel, timeout=timeout)
    return {
        "reachable": True,
        "ok": pin_ok and (health_ok if verify_health else True),
        "host": str(doc.get("host") or ""),
        "schema": str(doc.get("schema") or ""),
        "app": str(doc.get("app") or app),
        "task": str(doc.get("task") or task),
        "source": str(doc.get("source") or ""),
        "selection": sel,
        "pin_valid": pin_ok,
        "health_verified": health_ok,
        "router_url": app_router,
        "bridge_url": burl,
        "error": pin_err or ("" if (not verify_health or health_ok) else health_err),
    }


def list_model_choices(*, bridge_url: str | None = None, timeout: float = 2.0) -> dict[str, Any]:
    """List installed local models and Fettle's resolved default."""
    burl = stomata_workload.resolve_bridge_url(bridge_url)
    default_info = resolve_model_default(bridge_url=bridge_url, timeout=timeout)
    if reason := stomata_workload.bridge_disabled_reason(bridge_url):
        return {"ok": False, "app": APP_ID, "active": "", "fettle_default": default_info,
                "installed_choices": [], "error": reason}
    code, doc, err = _get_json(f"{burl}/v1/model-defaults", timeout=timeout)
    choices: list[dict[str, Any]] = []
    active = ""
    if code == 200 and isinstance(doc, dict):
        active = str(doc.get("active") or "")
        seen: set[str] = set()
        for item in doc.get("choices") or []:
            if not isinstance(item, dict) or item.get("installed") is False:
                continue
            svc = str(item.get("service") or item.get("id") or "")
            if svc and svc not in seen:
                seen.add(svc)
                choices.append({
                    "id": item.get("id"),
                    "label": item.get("label"),
                    "model": item.get("model"),
                    "service": item.get("service"),
                    "url": item.get("url"),
                    "revision": str(item.get("revision") or "")[:12],
                })
    return {
        "ok": bool(default_info.get("reachable")),
        "app": APP_ID,
        "active": active,
        "fettle_default": default_info,
        "installed_choices": choices,
        "error": "" if code == 200 else (err or f"HTTP {code}"),
    }

"""Optional local workload coordination for Fettle.

A standalone installation makes no workload requests. Configure a bridge URL
only on a machine running a compatible workload service.
"""
from __future__ import annotations

import atexit
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_BRIDGE_URL = "http://127.0.0.1:7423"
_PENDING_RELEASES: list[threading.Thread] = []
_PENDING_LOCK = threading.Lock()


def _drain_pending_releases() -> None:
    with _PENDING_LOCK:
        threads = list(_PENDING_RELEASES)
        _PENDING_RELEASES.clear()
    for t in threads:
        t.join(timeout=2.5)


atexit.register(_drain_pending_releases)
PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "SSL_CERT_FILE",
)


def local_endpoint(url: str) -> bool:
    try:
        u = urllib.parse.urlsplit(url)
        return bool(u.scheme == "http" and u.hostname == "127.0.0.1" and u.port
                    and u.netloc == f"127.0.0.1:{u.port}")
    except ValueError:
        return False


class _LocalOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def loopback_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _LocalOnly())


_NO_PROXY_OPENER = loopback_opener()
_LOCAL_STATE = threading.local()


def resolve_bridge_url(bridge_url: str | None = None, env: dict[str, str] | None = None) -> str:
    """Resolve the Stomata / Cultivar bridge base URL.

    Precedence: explicit ``bridge_url`` > ``FETTLE_STOMATA_URL`` >
    ``FETTLE_BRIDGE_URL`` > ``DEFAULT_BRIDGE_URL``.
    """
    if isinstance(bridge_url, str) and bridge_url.strip():
        return bridge_url.strip().rstrip("/")
    source = os.environ if env is None else env
    for key in ("FETTLE_STOMATA_URL", "FETTLE_BRIDGE_URL"):
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().rstrip("/")
    return DEFAULT_BRIDGE_URL


def bridge_disabled_reason(bridge_url: str | None = None) -> str:
    """Require explicit configuration before contacting a local bridge."""
    if not local_endpoint(resolve_bridge_url(bridge_url)):
        return "A loopback bridge URL with a port is required"
    if bridge_url is not None and bridge_url.strip():
        return ""
    if os.environ.get("FETTLE_STOMATA_DISABLE") == "1":
        return "Disabled via FETTLE_STOMATA_DISABLE=1"
    if any(os.environ.get(k, "").strip() for k in
           ("FETTLE_STOMATA_URL", "FETTLE_BRIDGE_URL")):
        return ""
    return "No local bridge configured. Set FETTLE_STOMATA_URL to enable it."


def clean_subprocess_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Return a subprocess environment copy with proxy variables stripped."""
    env = dict(os.environ if base is None else base)
    for key in PROXY_ENV_KEYS:
        env.pop(key, None)
    return env


def probe_status(timeout: float = 0.5, *, bridge_url: str | None = None) -> dict:
    """Passively probe GET /v1/workloads without proxy interference.

    Never raises; returns ``{"reachable", "url", "active_count", "detail", "host", "schema"}``.
    """
    url = resolve_bridge_url(bridge_url)
    if reason := bridge_disabled_reason(bridge_url):
        return {
            "reachable": False,
            "url": url,
            "active_count": 0,
            "detail": reason,
            "host": "",
            "schema": "",
        }
    if not local_endpoint(url):
        raise ValueError("Use a loopback bridge URL")
    req = urllib.request.Request(f"{url}/v1/workloads", method="GET")
    try:
        with _NO_PROXY_OPENER.open(req, timeout=float(timeout)) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        return {
            "reachable": False,
            "url": url,
            "active_count": 0,
            "detail": f"HTTP {exc.code}",
            "host": "",
            "schema": "",
        }
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        reason = "Timed out" if isinstance(exc, TimeoutError) else "Unavailable"
        return {
            "reachable": False,
            "url": url,
            "active_count": 0,
            "detail": reason,
            "host": "",
            "schema": "",
        }
    if not isinstance(data, dict):
        return {
            "reachable": False,
            "url": url,
            "active_count": 0,
            "detail": "Unexpected response",
            "host": "",
            "schema": "",
        }
    host = str(data.get("host") or "")
    schema = str(data.get("schema") or "")
    if data.get("ok") is False:
        return {
            "reachable": False,
            "url": url,
            "active_count": 0,
            "detail": str(data.get("error") or "Bridge reported ok=false"),
            "host": host,
            "schema": schema,
        }
    if isinstance(data.get("count"), int) and not isinstance(data.get("count"), bool):
        active_count = data["count"]
    elif isinstance(data.get("app_workloads"), list):
        active_count = len(data["app_workloads"])
    elif isinstance(data.get("workloads"), list):
        active_count = len(data["workloads"])
    else:
        active_count = 0
    prefix = f"Connected · {host}" if host else "Connected"
    return {
        "reachable": True,
        "url": url,
        "active_count": active_count,
        "detail": f"{prefix} ({active_count} active)",
        "host": host,
        "schema": schema,
    }


def _post_json(url: str, payload: dict, timeout_s: float) -> dict | None:
    if not local_endpoint(url):
        return None
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with _NO_PROXY_OPENER.open(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw else {}
            return data if isinstance(data, dict) else None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None


class WorkloadLease:
    """Context manager holding a Stomata workload lease on ``127.0.0.1:7423``."""

    def __init__(
        self,
        app: str = "fettle",
        job: str = "blender-mesh",
        est_ram_gb: float = 2.5,
        *,
        ttl_s: int = 1800,
        port: int | None = None,
        clinical: bool = False,
        model_hint: str = "",
        pid: int | None = None,
        bridge_url: str | None = None,
        acquire_timeout_s: float = 25.0,
        release_timeout_s: float = 2.0,
        heartbeat_interval_s: float | None = None,
        async_release: bool = False,
    ):
        self.app = app
        self.job = job
        self.est_ram_gb = float(est_ram_gb)
        self.ttl_s = max(30, int(ttl_s))
        self.port = port
        self.clinical = bool(clinical)
        self.model_hint = model_hint
        self.pid = int(os.getpid() if pid is None else pid)
        self._explicit_url = bridge_url
        self.bridge_url = resolve_bridge_url(bridge_url)
        self.acquire_timeout_s = float(acquire_timeout_s)
        self.release_timeout_s = float(release_timeout_s)
        self.heartbeat_interval_s = (
            float(heartbeat_interval_s)
            if heartbeat_interval_s is not None
            else max(10.0, min(self.ttl_s / 3.0, 300.0))
        )
        self.async_release = bool(async_release)
        self.lease_id: str | None = None
        self.response: dict | None = None
        self._stop = threading.Event()
        self._hb_thread: threading.Thread | None = None
        self._acq_thread: threading.Thread | None = None
        self._reentrant_skip = False

    def _disabled(self) -> bool:
        return bool(bridge_disabled_reason(self._explicit_url))

    def acquire(self) -> str | None:
        if self._disabled() or self.pid <= 1:
            return None
        payload = {
            "app": self.app,
            "job": self.job,
            "est_ram_gb": self.est_ram_gb,
            "pid": self.pid,
            "ttl_s": self.ttl_s,
            "port": self.port,
            "clinical": self.clinical,
            "model_hint": self.model_hint,
        }
        res = _post_json(f"{self.bridge_url}/v1/workloads/acquire", payload, self.acquire_timeout_s)
        self.response = res
        lease_id = res.get("lease_id") if isinstance(res, dict) and res.get("ok") else None
        if isinstance(lease_id, str) and lease_id:
            self.lease_id = lease_id
            self._start_heartbeat()
        return self.lease_id

    def heartbeat(self) -> bool:
        if not self.lease_id:
            return False
        payload = {"lease_id": self.lease_id, "pid": self.pid, "ttl_s": self.ttl_s}
        res = _post_json(f"{self.bridge_url}/v1/workloads/heartbeat", payload, self.release_timeout_s)
        return bool(isinstance(res, dict) and res.get("ok"))

    def acquire_async(self) -> None:
        """Start lease acquisition in a background thread; call wait_acquired() before heavy work."""
        if self._disabled() or self.pid <= 1 or self._acq_thread is not None:
            return
        self._acq_thread = threading.Thread(target=self.acquire, name="fettle-stomata-acq", daemon=True)
        self._acq_thread.start()

    def wait_acquired(self) -> str | None:
        """Wait for an in-flight acquire_async() to complete before starting heavy work."""
        t = self._acq_thread
        if t is not None:
            t.join()
            self._acq_thread = None
        return self.lease_id

    def release(self, *, background: bool = False) -> bool:
        self.wait_acquired()
        self._stop.set()
        if self._hb_thread is not None and self._hb_thread.is_alive():
            self._hb_thread.join(timeout=1.0)
        self._hb_thread = None
        lease_id, self.lease_id = self.lease_id, None
        if not lease_id:
            return False
        if background:
            def _do_release():
                _post_json(f"{self.bridge_url}/v1/workloads/release", {"lease_id": lease_id}, self.release_timeout_s)
            t = threading.Thread(target=_do_release, name="fettle-stomata-rel", daemon=False)
            with _PENDING_LOCK:
                _PENDING_RELEASES[:] = [x for x in _PENDING_RELEASES if x.is_alive()]
                _PENDING_RELEASES.append(t)
            t.start()
            return True
        res = _post_json(f"{self.bridge_url}/v1/workloads/release", {"lease_id": lease_id}, self.release_timeout_s)
        return bool(isinstance(res, dict) and res.get("ok"))

    def _start_heartbeat(self) -> None:
        if self.heartbeat_interval_s <= 0:
            return
        self._stop.clear()

        def _loop() -> None:
            while not self._stop.wait(self.heartbeat_interval_s):
                if not self.lease_id:
                    return
                self.heartbeat()

        self._hb_thread = threading.Thread(target=_loop, name="fettle-stomata-hb", daemon=True)
        self._hb_thread.start()

    def __enter__(self) -> "WorkloadLease":
        depth = getattr(_LOCAL_STATE, "depth", 0)
        _LOCAL_STATE.depth = depth + 1
        if depth > 0:
            self._reentrant_skip = True
            return self
        self._reentrant_skip = False
        if self._acq_thread is not None:
            self.wait_acquired()
        elif self.lease_id is None:
            self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        depth = getattr(_LOCAL_STATE, "depth", 1)
        _LOCAL_STATE.depth = max(0, depth - 1)
        if not self._reentrant_skip:
            self.release(background=self.async_release)
        return False


def workload_lease(
    job: str = "blender-mesh",
    est_ram_gb: float = 2.5,
    *,
    app: str = "fettle",
    ttl_s: int = 1800,
    model_hint: str = "",
    bridge_url: str | None = None,
    async_release: bool = False,
) -> WorkloadLease:
    """Create a fail-open Stomata workload lease for a heavy Fettle operation."""
    return WorkloadLease(
        app=app,
        job=job,
        est_ram_gb=est_ram_gb,
        ttl_s=ttl_s,
        model_hint=model_hint,
        bridge_url=bridge_url,
        async_release=async_release,
    )

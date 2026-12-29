"""Unit tests for Stomata :7423/v1/workloads lease helper and heavy-op wiring."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import socket
import subprocess
import threading

import pytest

from object_healer import assemble, bambu_prepare, blender as b, manifold_repair, plate_fill as pf
from object_healer import stomata_workload as sw


class _MockBridge:
    def __init__(self, *, fail_status: int | None = None, active_workloads: list[dict] | None = None):
        self.events: list[tuple[str, dict, dict]] = []
        self.fail_status = fail_status
        self.active_workloads = list(active_workloads or [])
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                headers = {k.lower(): v for k, v in self.headers.items()}
                parent.events.append((f"GET {self.path}", {}, headers))
                if parent.fail_status is not None:
                    self.send_response(parent.fail_status)
                    self.end_headers()
                    self.wfile.write(b'{"ok": false}')
                    return
                if self.path == "/v1/workloads":
                    resp = {
                        "ok": True,
                        "host": "local",
                        "schema": "fettle.app_workloads.v1",
                        "count": len(parent.active_workloads),
                        "app_workloads": parent.active_workloads,
                    }
                    encoded = json.dumps(resp).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8") if length else "{}"
                body = json.loads(raw)
                headers = {k.lower(): v for k, v in self.headers.items()}
                parent.events.append((self.path, body, headers))
                if parent.fail_status is not None:
                    self.send_response(parent.fail_status)
                    self.end_headers()
                    self.wfile.write(b'{"ok": false}')
                    return
                if self.path == "/v1/workloads/acquire":
                    resp = {"ok": True, "admitted": True, "lease_id": "wl_test123", "shed_lanes": []}
                elif self.path == "/v1/workloads/heartbeat":
                    resp = {"ok": True, "lease_id": body.get("lease_id"), "ttl_s": body.get("ttl_s", 1800)}
                elif self.path == "/v1/workloads/release":
                    resp = {"ok": True, "released": True, "lease_id": body.get("lease_id")}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                encoded = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def mock_bridge():
    bridge = _MockBridge()
    try:
        yield bridge
    finally:
        bridge.close()


def test_acquire_heartbeat_release_contract_and_proxy_bypass(mock_bridge, monkeypatch):
    # Ensure Deck-style HTTP_PROXY in env is bypassed via ProxyHandler({}).
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.delenv("FETTLE_STOMATA_DISABLE", raising=False)

    with sw.WorkloadLease(
        app="fettle",
        job="blender-mesh",
        est_ram_gb=2.5,
        bridge_url=mock_bridge.url,
        heartbeat_interval_s=0,
    ) as lease:
        assert lease.lease_id == "wl_test123"
        assert lease.heartbeat() is True

    paths = [e[0] for e in mock_bridge.events]
    assert paths == ["/v1/workloads/acquire", "/v1/workloads/heartbeat", "/v1/workloads/release"]

    acq_body, acq_headers = mock_bridge.events[0][1], mock_bridge.events[0][2]
    assert acq_body == {
        "app": "fettle",
        "job": "blender-mesh",
        "est_ram_gb": 2.5,
        "pid": os.getpid(),
        "ttl_s": 1800,
        "port": None,
        "clinical": False,
        "model_hint": "",
    }
    assert "origin" not in acq_headers

    hb_body = mock_bridge.events[1][1]
    assert hb_body == {"lease_id": "wl_test123", "pid": os.getpid(), "ttl_s": 1800}

    rel_body = mock_bridge.events[2][1]
    assert rel_body == {"lease_id": "wl_test123"}


def test_fail_open_when_bridge_unreachable():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    closed_port = sock.getsockname()[1]
    sock.close()

    entered = False
    with sw.workload_lease(bridge_url=f"http://127.0.0.1:{closed_port}") as lease:
        entered = True
        assert lease.lease_id is None
    assert entered


def test_fail_open_on_http_500():
    bridge = _MockBridge(fail_status=500)
    try:
        with sw.workload_lease(bridge_url=bridge.url) as lease:
            assert lease.lease_id is None
        assert [e[0] for e in bridge.events] == ["/v1/workloads/acquire"]
    finally:
        bridge.close()


def test_release_runs_on_exception_and_reentrant_skips_nested(mock_bridge):
    with pytest.raises(RuntimeError, match="boom"):
        with sw.workload_lease(bridge_url=mock_bridge.url) as outer:
            assert outer.lease_id == "wl_test123"
            with sw.workload_lease(bridge_url=mock_bridge.url) as inner:
                assert inner.lease_id is None
            raise RuntimeError("boom")
    assert [e[0] for e in mock_bridge.events] == ["/v1/workloads/acquire", "/v1/workloads/release"]


def test_blender_run_wraps_with_stomata_lease(tmp_path, monkeypatch):
    seen = []

    class Recorder:
        def __init__(self, **kw):
            self.kw = kw

        def __enter__(self):
            seen.append(("enter", self.kw))
            return self

        def __exit__(self, *args):
            seen.append(("exit", self.kw))
            return False

    monkeypatch.setattr(b, "workload_lease", lambda **kw: Recorder(**kw))
    out = tmp_path / "out.stl"
    rec = {
        "status": "ok", "input": "/in.stl", "output": str(out), "vertices": 8, "faces": 12,
        "validation": {
            "saved_and_reloaded": True, "closed_manifold": True, "consistent_winding": True,
            "positive_volume": True, "degenerate_faces": 0, "duplicate_faces": 0, "self_intersections": 0,
        },
    }

    def fake_run(cmd, **kw):
        out.write_text("mesh")
        return subprocess.CompletedProcess(cmd, 0, b.RESULT_PREFIX + json.dumps(rec) + "\n", "")

    res = b.run_blender("/in.stl", str(out), "/bin/blender", run=fake_run, cwd=str(tmp_path))
    assert res.ok
    assert seen == [
        ("enter", {"app": "fettle", "job": "blender-mesh", "est_ram_gb": 2.5}),
        ("exit", {"app": "fettle", "job": "blender-mesh", "est_ram_gb": 2.5}),
    ]


def test_blender_mesh_json_and_prepare_and_assemble_enter_lease(tmp_path, monkeypatch):
    seen = []

    class Recorder:
        def __init__(self, **kw):
            self.kw = kw

        def __enter__(self):
            seen.append(("enter", self.kw))
            return self

        def __exit__(self, *args):
            seen.append(("exit", self.kw))
            return False

    monkeypatch.setattr(b, "workload_lease", lambda **kw: Recorder(**kw))
    monkeypatch.setattr(bambu_prepare, "workload_lease", lambda **kw: Recorder(**kw))
    monkeypatch.setattr(assemble, "workload_lease", lambda **kw: Recorder(**kw))

    # 1. run_blender_mesh_json
    with pytest.raises(RuntimeError):
        b.run_blender_mesh_json(
            {"vertices": [], "triangles": []},
            "mesh_1",
            "/bin/blender",
            5,
            lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "err"),
            cwd=str(tmp_path),
        )
    assert seen[-2:] == [
        ("enter", {"app": "fettle", "job": "blender-mesh", "est_ram_gb": 2.5}),
        ("exit", {"app": "fettle", "job": "blender-mesh", "est_ram_gb": 2.5}),
    ]

    # 2. prepare_project (enters lease before raising on invalid archive content)
    src = tmp_path / "empty.3mf"
    src.write_bytes(b"not-a-zip")
    with pytest.raises(ValueError):
        bambu_prepare.prepare_project(
            src, tmp_path / "out.3mf", machine="M", process="P", binary=os.sys.executable
        )
    assert seen[-2:] == [
        ("enter", {"app": "fettle", "job": "prepare-bambu", "est_ram_gb": 2.5}),
        ("exit", {"app": "fettle", "job": "prepare-bambu", "est_ram_gb": 2.5}),
    ]

    # 3. MultiPlan.write (enters lease before calling _write_assembled)
    plan = object.__new__(assemble.MultiPlan)
    plan.path = src
    plan.default_output = lambda mode, count: tmp_path / "asm.3mf"
    monkeypatch.setattr(plan, "_write_assembled", lambda layout, out: out)
    layout = assemble.MultiLayout(
        mode="assemble", count=1, part_count=1, omitted_pegs=0, gap=4.0,
        part=(10.0, 10.0), height=10.0, area=(0, 0, 250, 250), free=1, tower=None,
        xfs=[[1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]],
    )
    assert plan.write(layout, tmp_path / "asm.3mf") == tmp_path / "asm.3mf"
    assert seen[-2:] == [
        ("enter", {"app": "fettle", "job": "assemble", "est_ram_gb": 2.5}),
        ("exit", {"app": "fettle", "job": "assemble", "est_ram_gb": 2.5}),
    ]


def test_resolve_bridge_url_env_precedence(monkeypatch):
    monkeypatch.delenv("FETTLE_STOMATA_URL", raising=False)
    monkeypatch.delenv("FETTLE_BRIDGE_URL", raising=False)
    assert sw.resolve_bridge_url() == sw.DEFAULT_BRIDGE_URL

    monkeypatch.setenv("FETTLE_BRIDGE_URL", "http://127.0.0.1:7499/")
    assert sw.resolve_bridge_url() == "http://127.0.0.1:7499"
    assert sw.WorkloadLease().bridge_url == "http://127.0.0.1:7499"

    monkeypatch.setenv("FETTLE_STOMATA_URL", "http://127.0.0.1:7488/")
    assert sw.resolve_bridge_url() == "http://127.0.0.1:7488"
    assert sw.WorkloadLease().bridge_url == "http://127.0.0.1:7488"

    assert sw.resolve_bridge_url("http://127.0.0.1:7477/") == "http://127.0.0.1:7477"


def test_probe_status_success_unreachable_http_error_and_disabled(monkeypatch):
    bridge = _MockBridge(active_workloads=[{"app": "fettle", "job": "plate-fill"}])
    try:
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
        monkeypatch.delenv("FETTLE_STOMATA_DISABLE", raising=False)
        monkeypatch.delenv("FETTLE_STOMATA_URL", raising=False)
        monkeypatch.setenv("FETTLE_BRIDGE_URL", bridge.url)

        status = sw.probe_status(timeout=1.0)
        assert status == {
            "reachable": True,
            "url": bridge.url,
            "active_count": 1,
            "detail": "Connected · local (1 active)",
            "host": "local",
            "schema": "fettle.app_workloads.v1",
        }
        assert [e[0] for e in bridge.events] == ["GET /v1/workloads"]

        monkeypatch.setenv("FETTLE_STOMATA_DISABLE", "1")
        disabled = sw.probe_status(timeout=1.0)
        assert disabled["reachable"] is False
        assert disabled["url"] == bridge.url
        assert "FETTLE_STOMATA_DISABLE" in disabled["detail"]
    finally:
        bridge.close()

    err_bridge = _MockBridge(fail_status=503)
    try:
        err_status = sw.probe_status(timeout=1.0, bridge_url=err_bridge.url)
        assert err_status["reachable"] is False
        assert err_status["active_count"] == 0
        assert err_status["detail"] == "HTTP 503"
    finally:
        err_bridge.close()

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    closed_port = sock.getsockname()[1]
    sock.close()
    down = sw.probe_status(timeout=0.5, bridge_url=f"http://127.0.0.1:{closed_port}")
    assert down["reachable"] is False
    assert down["active_count"] == 0
    assert down["url"] == f"http://127.0.0.1:{closed_port}"


def test_clean_subprocess_env_and_child_calls_strip_proxy_vars(tmp_path, monkeypatch):
    base = {
        "PATH": "/usr/bin",
        "KEEP_ME": "1",
        "HTTP_PROXY": "http://127.0.0.1:8899",
        "HTTPS_PROXY": "http://127.0.0.1:8899",
        "ALL_PROXY": "socks5://127.0.0.1:8899",
        "http_proxy": "http://127.0.0.1:8899",
        "https_proxy": "http://127.0.0.1:8899",
        "all_proxy": "socks5://127.0.0.1:8899",
        "SSL_CERT_FILE": "/tmp/deck-ca.pem",
    }
    cleaned = sw.clean_subprocess_env(base)
    assert cleaned == {"PATH": "/usr/bin", "KEEP_ME": "1"}
    assert "HTTP_PROXY" in base  # original dict not mutated

    for key in sw.PROXY_ENV_KEYS:
        monkeypatch.setenv(key, "http://127.0.0.1:8899")

    # Blender child call receives proxy-stripped env
    captured_envs = []

    def fake_blender_run(cmd, **kw):
        captured_envs.append(kw.get("env"))
        return subprocess.CompletedProcess(cmd, 1, "", "stop")

    monkeypatch.setattr(b, "workload_lease", lambda **kw: sw.WorkloadLease(bridge_url="http://127.0.0.1:1"))
    b.run_blender("/in.stl", str(tmp_path / "o.stl"), "/bin/blender", run=fake_blender_run, cwd=str(tmp_path))
    with pytest.raises(RuntimeError):
        b.run_blender_mesh_json({"vertices": [], "triangles": []}, "m", "/bin/blender", 5,
                                fake_blender_run, cwd=str(tmp_path))
    with pytest.raises(RuntimeError):
        b.strip_in_subprocess("/in.ply", str(tmp_path / "s.ply"), 5, fake_blender_run, cwd=str(tmp_path))

    # Bambu Studio _native child call receives proxy-stripped env
    def fake_studio_run(cmd, *, cwd, **kw):
        captured_envs.append(kw.get("env"))
        (cwd / "result.json").write_text(json.dumps({"return_code": 0}))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(bambu_prepare.subprocess, "run", fake_studio_run)
    bambu_prepare._native(os.sys.executable, tmp_path, "export", [])

    assert len(captured_envs) == 4
    for env in captured_envs:
        assert isinstance(env, dict)
        for key in sw.PROXY_ENV_KEYS:
            assert key not in env


def test_plan_write_and_manifold_repair_enter_stomata_leases(tmp_path, monkeypatch):
    seen = []

    class Recorder:
        def __init__(self, **kw):
            self.kw = kw

        def __enter__(self):
            seen.append(("enter", self.kw))
            return self

        def __exit__(self, *args):
            seen.append(("exit", self.kw))
            return False

    monkeypatch.setattr(pf, "workload_lease", lambda **kw: Recorder(**kw))
    monkeypatch.setattr(manifold_repair, "workload_lease", lambda **kw: Recorder(**kw))

    # 1. Plan.write enters job="plate-fill"
    plan = object.__new__(pf.Plan)
    plan.path = tmp_path / "src.3mf"
    plan.path.write_bytes(b"")
    monkeypatch.setattr(plan, "_write_filled", lambda layout, out: out)
    layout = pf.Layout(
        count=1, gap=4.0, part=(10.0, 10.0), area=(0, 0, 250, 250), grid=(1, 1),
        free=1, tower=None, xfs=[[1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]],
    )
    out = tmp_path / "filled.3mf"
    assert plan.write(layout, out) == out
    assert seen[-2:] == [
        ("enter", {"app": "fettle", "job": "plate-fill", "est_ram_gb": 2.0}),
        ("exit", {"app": "fettle", "job": "plate-fill", "est_ram_gb": 2.0}),
    ]

    # 2. manifold_repair.repair_mesh_payload enters job="manifold-repair"
    with pytest.raises(manifold_repair.ManifoldRepairError):
        manifold_repair.repair_mesh_payload({"vertices": [], "triangles": []}, label="empty")
    assert seen[-2:] == [
        ("enter", {"app": "fettle", "job": "manifold-repair", "est_ram_gb": 2.5}),
        ("exit", {"app": "fettle", "job": "manifold-repair", "est_ram_gb": 2.5}),
    ]


def test_no_bridge_access_on_an_unconfigured_machine(monkeypatch):
    from object_healer import local_model

    for name in ("FETTLE_STOMATA_DISABLE", "FETTLE_STOMATA_URL", "FETTLE_BRIDGE_URL"):
        monkeypatch.delenv(name, raising=False)

    def unexpected(*args, **kwargs):
        pytest.fail("Standalone installation attempted to contact a bridge")

    monkeypatch.setattr(sw._NO_PROXY_OPENER, "open", unexpected)
    monkeypatch.setattr(local_model, "_get_json", unexpected)
    assert not sw.probe_status()["reachable"]
    assert sw.WorkloadLease().acquire() is None
    assert not local_model.resolve_model_default()["reachable"]
    choices = local_model.list_model_choices()
    assert not choices["ok"] and "No local bridge" in choices["error"]
    monkeypatch.setenv("FETTLE_STOMATA_URL", "http://127.0.0.1:7423")
    monkeypatch.setenv("FETTLE_STOMATA_DISABLE", "1")
    assert "DISABLE" in local_model.list_model_choices()["error"]


def test_optional_services_accept_only_a_local_endpoint(monkeypatch):
    from object_healer import local_model

    assert sw.local_endpoint("http://127.0.0.1:7423/v1/workloads")
    assert not sw.local_endpoint("https://example.invalid")
    monkeypatch.delenv("FETTLE_STOMATA_DISABLE", raising=False)
    monkeypatch.setenv("FETTLE_STOMATA_URL", "https://example.invalid")

    def unexpected(*args, **kwargs):
        pytest.fail("External request attempted")

    monkeypatch.setattr(sw._NO_PROXY_OPENER, "open", unexpected)
    monkeypatch.setattr(local_model._NO_PROXY_OPENER, "open", unexpected)
    assert not sw.probe_status()["reachable"]
    assert not local_model.list_model_choices()["ok"]
    assert sw.WorkloadLease().acquire() is None

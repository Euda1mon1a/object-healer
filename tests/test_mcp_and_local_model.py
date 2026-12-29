"""Tests for the optional local model resolver and dual-slice MCP server."""
import io
import json
import os
import zipfile
from pathlib import Path

import pytest

from object_healer import cli, local_model, mcp_server, plate_fill as pf


def _make_sample_3mf(path: Path) -> Path:
    verts = [
        (0, 0, 0), (10, 0, 0), (10, 10, 0), (0, 10, 0),
        (0, 0, 10), (10, 0, 10), (10, 10, 10), (0, 10, 10),
    ]
    tris = [
        (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
        (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
        (1, 2, 6), (1, 6, 5), (0, 4, 7), (0, 7, 3),
    ]
    v_xml = "\n".join(f'     <vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in verts)
    t_xml = "\n".join(f'     <triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in tris)
    sub = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">\n'
        f' <resources><object id="1" type="model"><mesh><vertices>\n{v_xml}\n</vertices>'
        f'<triangles>\n{t_xml}\n</triangles></mesh></object></resources></model>\n'
    )
    root = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">\n'
        ' <resources><object id="2" type="model"><components>'
        '<component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>'
        '</components></object></resources>\n'
        ' <build><item objectid="2" transform="1 0 0 0 1 0 0 0 1 128 128 0" printable="1"/></build></model>\n'
    )
    mset = (
        '<config><object id="2"><metadata key="name" value="Cube"/><metadata key="extruder" value="1"/></object>'
        '<plate><metadata key="plater_id" value="1"/><model_instance>'
        '<metadata key="object_id" value="2"/><metadata key="instance_id" value="0"/>'
        '<metadata key="identify_id" value="100"/></model_instance></plate></config>'
    )
    cfg = {
        "printer_model": "Bambu Lab A1",
        "printer_settings_id": "Bambu Lab A1 0.4 nozzle",
        "print_settings_id": "0.20mm Standard @BBL A1",
        "filament_settings_id": ["Bambu PLA Basic @BBL A1"],
        "filament_colour": ["#FFFFFF"],
        "printable_area": ["0x0", "256x0", "256x256", "0x256"],
        "printable_height": "256",
        "physical_extruder_map": ["0"],
        "nozzle_diameter": ["0.4"],
        "different_settings_to_system": ["", "", ""],
    }
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(pf.MODEL, root)
        z.writestr("3D/Objects/object_1.model", sub)
        z.writestr(pf.MSET, mset)
        z.writestr(pf.PSET, json.dumps(cfg))
    return path


def test_slm_mcp_schema_within_budget_and_tool_split():
    size = mcp_server.slm_schema_bytes()
    assert 0 < size <= mcp_server.SLM_SCHEMA_BYTE_BUDGET
    slm_names = [t["name"] for t in mcp_server.get_mcp_tools("slm")]
    full_names = [t["name"] for t in mcp_server.get_mcp_tools("full")]
    assert slm_names == ["fettle_status", "fettle_what_is_this", "fettle_inspect", "fettle_fix",
                         "fettle_count_fit", "fettle_fill"]
    assert full_names[:4] == slm_names[:4]
    assert {"fettle_fill_plate", "fettle_prepare_bambu", "fettle_preview_render"} <= set(full_names)
    with pytest.raises(ValueError, match="Unsupported MCP slice"):
        mcp_server.normalize_mcp_slice("bogus")


def test_local_model_pin_validation_and_cultivar_resolution(monkeypatch):
    valid_pin = {
        "id": "example-local-model",
        "label": "Example model",
        "model": "example/local-model",
        "service": "test_service",
        "revision": "a" * 40,
        "url": "http://127.0.0.1:8095",
        "installed": True,
    }
    assert local_model.validate_pin(valid_pin) == (True, "")
    # Reject non-loopback URL, bad revision, uninstalled model
    assert not local_model.validate_pin({**valid_pin, "url": "http://192.168.1.5:8095"})[0]
    assert not local_model.validate_pin({**valid_pin, "revision": "short"})[0]
    assert not local_model.validate_pin({**valid_pin, "installed": False})[0]

    def fake_get(url, timeout=2.5):
        if "/v1/model-defaults" in url:
            return 200, {
                "host": "local",
                "schema": local_model.EXPECTED_SCHEMA,
                "app": local_model.APP_ID,
                "task": "",
                "source": "active",
                "selection": valid_pin,
                "active": "example-local-model",
                "choices": [valid_pin],
            }, ""
        if url.endswith("/health"):
            return 200, {
                "loaded_model_verified": True,
                "model": valid_pin["model"],
                "model_revision": valid_pin["revision"],
            }, ""
        return 404, None, "not found"

    monkeypatch.setattr(local_model, "_get_json", fake_get)
    res = local_model.resolve_model_default(verify_health=True, bridge_url="http://127.0.0.1:7423")
    assert res["ok"] is True
    assert res["pin_valid"] is True
    assert res["health_verified"] is True
    assert res["router_url"] == "http://127.0.0.1:8090/apps/com.aaronmontgomery.fettle/v1"

    # Mismatched revision on /health fails closed
    def bad_health(url, timeout=2.5):
        if url.endswith("/health"):
            return 200, {"loaded_model_verified": True, "model": valid_pin["model"], "model_revision": "b" * 40}, ""
        return fake_get(url, timeout=timeout)

    monkeypatch.setattr(local_model, "_get_json", bad_health)
    res_bad = local_model.resolve_model_default(verify_health=True, bridge_url="http://127.0.0.1:7423")
    assert res_bad["ok"] is False
    assert res_bad["health_verified"] is False


def test_full_slice_keeps_both_framings_and_its_own_tools(tmp_path):
    sample = _make_sample_3mf(tmp_path / "sample.3mf")
    # 1. Content-Length framed handshake + tools/list + an unknown tool
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "fettle_fill", "arguments": {"path": str(sample)}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "fettle_inspect", "arguments": {"path": str(sample)}}},
    ]
    framed_in = bytearray()
    for r in reqs:
        body = json.dumps(r).encode("utf-8")
        framed_in.extend(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii"))
        framed_in.extend(body)
    out_buf = io.BytesIO()
    assert mcp_server.serve_mcp_stdio(in_stream=io.BytesIO(bytes(framed_in)), out_stream=out_buf) == 0

    # Parse Content-Length framed responses
    raw = out_buf.getvalue()
    responses = []
    pos = 0
    while pos < len(raw):
        hdr_end = raw.index(b"\r\n\r\n", pos)
        length = int(raw[pos:hdr_end].split(b":", 1)[1].strip())
        pos = hdr_end + 4
        responses.append(json.loads(raw[pos:pos + length].decode("utf-8")))
        pos += length

    assert [r["id"] for r in responses] == [1, 2, 3, 4]
    assert responses[0]["result"]["serverInfo"]["name"] == "fettle-mcp-full"
    assert len(responses[1]["result"]["tools"]) == 7
    # A small-set name is refused in the full slice
    assert responses[2]["error"]["code"] == -32602
    # fettle_inspect returns compact JSON with geometry & 3MF info
    insp = json.loads(responses[3]["result"]["content"][0]["text"])
    assert insp["ok"] is True
    assert insp["printer"] == "Bambu Lab A1 0.4 nozzle"
    assert insp["geometry"]["faces"] == 12

    # 2. Newline-delimited JSON-RPC in full slice with dry-run fill & offscreen PNG preview
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    nl_reqs = [
        {"jsonrpc": "2.0", "id": 10, "method": "tools/call",
         "params": {"name": "fettle_fill_plate", "arguments": {"path": str(sample), "count": 4, "dry_run": True}}},
        {"jsonrpc": "2.0", "id": 11, "method": "tools/call",
         "params": {"name": "fettle_preview_render", "arguments": {"path": str(sample), "view": "2d"}}},
    ]
    nl_out = io.BytesIO()
    mcp_server.serve_mcp_stdio(
        in_stream=io.BytesIO(b"".join((json.dumps(r) + "\n").encode() for r in nl_reqs)),
        out_stream=nl_out,
    )
    nl_resps = [json.loads(ln) for ln in nl_out.getvalue().decode().splitlines() if ln.strip()]
    fill_res = json.loads(nl_resps[0]["result"]["content"][0]["text"])
    assert fill_res["ok"] is True and fill_res["fits"] is True and fill_res["placed"] == 4
    prev_res = json.loads(nl_resps[1]["result"]["content"][0]["text"])
    assert prev_res["ok"] is True
    png = Path(prev_res["png_path"])
    assert png.is_file() and png.stat().st_size > 100
    assert (png.stat().st_mode & 0o777) == 0o600
    png.unlink()


def test_cli_tool_and_mcp_print_config(tmp_path, capsys):
    sample = _make_sample_3mf(tmp_path / "cli_sample.3mf")
    assert cli.main(["mcp", "--print-config"]) == 0
    cfg_doc = json.loads(capsys.readouterr().out)
    assert cfg_doc["slm_schema_bytes"] <= cfg_doc["slm_budget_bytes"]
    assert "mcp_servers.fettle" in cfg_doc["codex_toml"]

    assert cli.main(["tool", "inspect", str(sample)]) == 0
    insp = json.loads(capsys.readouterr().out)
    assert insp["ok"] is True and insp["geometry"]["faces"] == 12

    assert cli.main(["tool", "fill", str(sample), "-n", "2"]) == 0
    fill = json.loads(capsys.readouterr().out)
    assert fill["ok"] is True and fill["dry_run"] is True and fill["placed"] == 2

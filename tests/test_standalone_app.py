"""Verify standalone macOS Fettle.app self-contained bundle, linkage, UTIs, receipt, signature, and smoke launch."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
BUILD_SCRIPT = ROOT / "scripts" / "build_app.sh"
PACKAGER_SCRIPT = ROOT / "scripts" / "build_macos_app.py"

MACHO_MAGICS = (b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca")
ALLOWED_DYLIB_PREFIXES = (
    "/System/Library/",
    "/usr/lib/",
    "@rpath/",
    "@loader_path/",
    "@executable_path/",
)
EXPECTED_MESH_EXTS = {"3mf", "stl", "obj", "ply", "glb", "gltf"}

from test_plate_fill import box3mf  # noqa: E402,F401  (fixture)


def _load_packager():
    spec = importlib.util.spec_from_file_location("build_macos_app", PACKAGER_SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _iter_macho_files(bundle: Path):
    for p in sorted(bundle.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        try:
            with p.open("rb") as fh:
                magic = fh.read(4)
        except OSError:
            continue
        if magic in MACHO_MAGICS:
            yield p


def _scan_framework(tmp_path):
    fw = tmp_path / "pymeshlab/Frameworks/QtCore.framework"
    for root in (fw, fw / "Versions/Current", fw / "Versions/5"):
        (root / "Resources").mkdir(parents=True)
        (root / "Resources/Info.plist").write_bytes(b"metadata")
        (root / "QtCore").write_bytes(b"library")
    return fw


def test_restore_flattened_qt_in_stage_only(tmp_path):
    mod = _load_packager()
    source, stage = tmp_path / "source", tmp_path / "stage"
    fw = _scan_framework(source)
    mod.copy_site_packages(source, stage)
    mod._restore_scan_frameworks(stage)
    dest = stage / fw.relative_to(source)
    assert (dest / "Versions/Current").readlink() == Path("5")
    for name in ("QtCore", "Resources"):
        assert (dest / name).readlink() == Path("Versions/Current") / name
        assert (dest / name).samefile(dest / "Versions/5" / name)
        assert not (fw / name).is_symlink()
    assert (dest / "Resources/Info.plist").read_bytes() == b"metadata"
    assert (dest / "QtCore").read_bytes() == b"library"
    assert not (fw / "Versions/Current").is_symlink()


@pytest.mark.parametrize("item", ["QtCore", "Resources/Info.plist", "Versions/Current/QtCore"])
def test_refuse_divergent_framework_copies(tmp_path, item):
    mod = _load_packager()
    fw = _scan_framework(tmp_path)
    (fw / item).write_bytes(b"different")
    with pytest.raises(ValueError, match="Divergent framework copies"):
        mod._restore_scan_frameworks(tmp_path)
    assert not any(p.is_symlink() for p in fw.rglob("*"))
    assert (fw / item).read_bytes() == b"different"


def test_packager_pruning_preserves_threading_and_runtime_deps():
    mod = _load_packager()

    # CRITICAL: thread[0-9]* must prune Tcl's thread extension without touching Python threading modules.
    ignored_stdlib = mod.STDLIB_IGNORE(
        "/fake/lib/python3.12",
        ["threading.py", "threads.py", "thread.py", "thread3.0.4", "tcl9.0", "tk9.0", "libtcl9.0.dylib", "_tkinter.so", "idlelib", "tkinter"],
    )
    assert "threading.py" not in ignored_stdlib
    assert "threads.py" not in ignored_stdlib
    assert "thread.py" not in ignored_stdlib
    assert {"thread3.0.4", "tcl9.0", "tk9.0", "libtcl9.0.dylib", "_tkinter.so", "idlelib", "tkinter"} <= ignored_stdlib

    for skip in (
        "pytest",
        "pytest-9.1.1.dist-info",
        "_pytest",
        "pluggy",
        "iniconfig",
        "pip",
        "setuptools",
        "wheel",
        "PyObjCTest",
        "_editable_impl_object_healer.pth",
        "object_healer-0.1.0.dist-info",
        "py.py",
        "__pycache__",
    ):
        assert mod.should_skip_site_entry(skip), f"Expected site entry {skip!r} to be skipped"

    for keep in ("PyQt6", "manifold3d.cpython-312-darwin.so", "shapely", "numpy", "pyqt6-6.11.0.dist-info"):
        assert not mod.should_skip_site_entry(keep), f"Expected runtime entry {keep!r} to be kept"

    # Dead Swift launcher must remain deleted.
    assert not (ROOT / "macos" / "FettleLauncher.swift").exists()


@pytest.fixture(scope="module")
def signed_app(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("signed-app")
    dest_app = tmp_path / "Fettle.app"
    stage_dir = tmp_path / "stage"

    build = subprocess.run(
        [
            "bash",
            str(BUILD_SCRIPT),
            "--dest",
            str(dest_app),
            "--stage-dir",
            str(stage_dir),
            "--python",
            str(Path(sys.executable).absolute()),
        ],
        cwd=str(ROOT),
        env={**os.environ, "HOME": str(tmp_path / "home")},
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert build.returncode == 0, f"build_app.sh failed:\n{build.stdout}\n{build.stderr}"

    return dest_app


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS standalone .app test")
def test_build_standalone_app_bundle_and_smoke_launch(signed_app, box3mf):  # noqa: F811
    dest_app = signed_app
    contents = dest_app / "Contents"
    resources = contents / "Resources"
    plist_path = contents / "Info.plist"
    launcher = contents / "MacOS" / "Fettle"
    icns = resources / "Fettle.icns"
    receipt_path = resources / "bundle-receipt.json"
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}"
    py_home = resources / "python"
    py_bin = py_home / "bin" / f"python{py_ver}"
    py_stdlib = py_home / "lib" / f"python{py_ver}"
    site_packages = py_stdlib / "site-packages"
    bundled_stomata = site_packages / "object_healer" / "stomata_workload.py"

    assert plist_path.is_file()
    assert launcher.is_file() and os.access(launcher, os.X_OK)
    assert icns.is_file() and icns.stat().st_size > 1000
    assert py_home.is_dir()
    assert py_bin.is_file() and os.access(py_bin, os.X_OK)
    assert (py_home / "lib" / f"libpython{py_ver}.dylib").is_file()
    assert (py_stdlib / "threading.py").is_file()
    assert (py_stdlib / "asyncio" / "threads.py").is_file()
    assert (py_stdlib / "concurrent" / "futures" / "thread.py").is_file()
    assert bundled_stomata.is_file()
    assert receipt_path.is_file()
    assert (resources / "local-app.json").read_bytes() == (ROOT / "local-app.json").read_bytes()

    # Pruned test/build/Tcl/Tk/optional SQL artifacts must not be shipped.
    for unwanted in ("pytest", "_pytest", "pluggy", "iniconfig", "pip", "setuptools", "wheel", "py.py"):
        assert not (site_packages / unwanted).exists(), f"Unexpected dev/build package in bundle: {unwanted}"
    sqldrivers = site_packages / "PyQt6" / "Qt6" / "plugins" / "sqldrivers"
    for driver in ("libqsqlodbc.dylib", "libqsqlpsql.dylib", "libqsqlmimer.dylib"):
        assert not (sqldrivers / driver).exists(), f"Unexpected optional Qt SQL driver: {driver}"
    assert not list(resources.rglob("*.dSYM"))
    assert not list(resources.rglob("__pycache__"))
    assert not list((py_home / "lib").glob("libtcl*"))
    assert not list((py_home / "lib").glob("libtk*"))
    assert not list((py_home / "lib").glob("thread[0-9]*"))

    # Info.plist metadata, UTIs, and zero hardcoded worktree/venv paths.
    plist_raw = plist_path.read_text(encoding="utf-8")
    for forbidden in ("workspace/", "/Users/", "worktrees/", ".venv"):
        assert forbidden not in plist_raw, f"Forbidden external reference {forbidden!r} in Info.plist"

    info = plistlib.loads(plist_path.read_bytes())
    assert info["CFBundleIdentifier"] == "com.aaronmontgomery.fettle"
    assert info["CFBundleName"] == "Fettle"
    assert info["CFBundleDisplayName"] == "Fettle"
    assert info["CFBundleExecutable"] == "Fettle"
    assert info["CFBundleIconFile"] == "Fettle.icns"
    assert info["CFBundlePackageType"] == "APPL"
    assert info["NSHighResolutionCapable"] is True
    for legacy_key in ("FettlePython", "FettlePythonHome", "FettleSitePackages"):
        assert legacy_key not in info, f"Legacy external key {legacy_key} must not exist in Info.plist"

    doc_types = info.get("CFBundleDocumentTypes") or []
    assert doc_types, "CFBundleDocumentTypes missing"
    exts = {ext.lower() for dt in doc_types for ext in dt.get("CFBundleTypeExtensions", [])}
    assert EXPECTED_MESH_EXTS <= exts
    content_types = {t for dt in doc_types for t in dt.get("LSItemContentTypes", [])}
    assert {
        "org.3mf.3mf",
        "public.standard-tesselated-geometry-format",
        "public.geometry-definition-format",
        "public.polygon-file-format",
        "org.khronos.glb",
        "org.khronos.gltf",
    } <= content_types

    imported_utis = info.get("UTImportedTypeDeclarations") or []
    uti_exts = {
        ext.lower()
        for decl in imported_utis
        for ext in (decl.get("UTTypeTagSpecification") or {}).get("public.filename-extension", [])
    }
    assert EXPECTED_MESH_EXTS <= uti_exts, f"Missing UTImportedTypeDeclarations for {EXPECTED_MESH_EXTS - uti_exts}"

    # Zero external worktree/venv/rogue references in fettle_gui.py.
    gui_wrapper = (resources / "fettle_gui.py").read_text(encoding="utf-8")
    for forbidden in ("workspace/", "/Users/", "worktrees/", ".venv", "bambu-watch", "mlx_lm"):
        assert forbidden not in gui_wrapper, f"Forbidden reference {forbidden!r} in fettle_gui.py"

    # Fettle binary must embed @rpath/libpython and use @executable_path/../Resources/python/lib rpath.
    launcher_cmds = subprocess.check_output(["otool", "-l", str(launcher)], text=True)
    rpaths = re.findall(r"cmd LC_RPATH\n\s+cmdsize \d+\n\s+path (.+) \(offset ", launcher_cmds)
    assert "@executable_path/../Resources/python/lib" in rpaths, f"Missing self-contained LC_RPATH: {rpaths}"
    assert all(rp.startswith("@executable_path") for rp in rpaths), f"External LC_RPATH found: {rpaths}"
    linked = subprocess.check_output(["otool", "-L", str(launcher)], text=True)
    assert f"@rpath/libpython{py_ver}.dylib" in linked, f"Expected @rpath/libpython in:\n{linked}"

    # Full Mach-O audit across the entire bundle: zero external dylib links.
    audited_machos = 0
    external_links: list[tuple[str, str]] = []
    for macho in _iter_macho_files(dest_app):
        audited_machos += 1
        out = subprocess.check_output(["otool", "-l", str(macho)], text=True)
        for cmd in out.split("Load command "):
            if not re.search(r"cmd LC_(?:LOAD|LOAD_WEAK|REEXPORT|LAZY_LOAD)_DYLIB\b", cmd):
                continue
            m = re.search(r"\n\s+name (.+) \(offset ", cmd)
            if m and not m.group(1).startswith(ALLOWED_DYLIB_PREFIXES):
                external_links.append((str(macho.relative_to(dest_app)), m.group(1)))
    assert not external_links, f"External Mach-O dependencies found: {external_links}"

    # Verify full bundle-receipt.json.
    receipt_raw = receipt_path.read_text(encoding="utf-8")
    for forbidden in ("workspace/", "/Users/"):
        assert forbidden not in receipt_raw, f"Forbidden external path {forbidden!r} in bundle-receipt.json"
    receipt = json.loads(receipt_raw)
    assert receipt["bundle_id"] == "com.aaronmontgomery.fettle"
    chosen_identity = _load_packager().default_signing_identity()
    expected_signing = (
        "local ad-hoc; inside-out Mach-O verified"
        if chosen_identity == "-"
        else f"Developer ID Hardened Runtime ({chosen_identity}); inside-out Mach-O verified"
    )
    assert receipt["signing"] == expected_signing
    assert isinstance(receipt["version"], str) and receipt["version"]
    assert isinstance(receipt["built_at"], str) and receipt["built_at"].endswith("Z")
    if (ROOT / ".git").exists():
        assert re.fullmatch(r"[0-9a-f]{40}", receipt["source_commit"])
        assert receipt["source_commit"] == subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True
        ).strip()
        assert isinstance(receipt["source_dirty"], bool)
    else:
        assert receipt["source_commit"] is None and receipt["source_dirty"] is None
    assert receipt["source_sha256"] == _load_packager().collect_source_hashes()
    assert receipt["python_version"].startswith(py_ver)
    assert isinstance(receipt["packages"], dict) and "PyQt6" in receipt["packages"]
    assert "object-healer" in receipt["packages"]
    for pruned_pkg in ("pytest", "pluggy", "iniconfig", "pip", "setuptools", "wheel"):
        assert pruned_pkg not in receipt["packages"]
    assert receipt["macho_count"] == audited_machos and audited_machos > 50
    assert receipt["external_links_audited"] is True
    assert "src/object_healer/stomata_workload.py" in receipt["source_sha256"]
    assert "macos/FettleMain.m" in receipt["source_sha256"]
    assert "macos/RepairReport.swift" in receipt["source_sha256"]
    assert "macos/RepairIntent.swift" in receipt["source_sha256"]
    assert "macos/Fettle.skillsbundle/Skills/fettle-repair/SKILL.md" in receipt["source_sha256"]
    metadata = resources / "Metadata.appintents"
    assert "FettleRepairReportIntent" in json.loads((metadata / "extract.actionsdata").read_bytes())["actions"]
    if subprocess.run(["xcrun", "-f", "appintentsskillsprocessor"], capture_output=True).returncode == 0:
        _load_packager().check_repair_metadata(metadata)


    # Strict deep signature verification before launch.
    verify = subprocess.run(
        ["codesign", "--verify", "--strict", "--deep", str(dest_app)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert verify.returncode == 0, verify.stderr

    # Exercise the compiled Obj-C launcher + self-contained PyQt6 Fettle GUI offscreen
    # without PYTHONPATH so the bundle must resolve everything internally, both bare
    # and with an explicit single-object .3mf (ensuring PlateStage.paintEvent runs).
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["FETTLE_STOMATA_DISABLE"] = "1"
    for extra_args in ([], [str(box3mf)]):
        smoke = subprocess.run(
            [str(launcher), "--smoke-exit", *extra_args],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert smoke.returncode == 0, f"Fettle smoke launch failed ({extra_args}):\n{smoke.stdout}\n{smoke.stderr}"

    # Launching the bundle must NOT write __pycache__ into Contents/Resources or break codesign.
    assert not list(resources.rglob("__pycache__"))
    verify_after = subprocess.run(
        ["codesign", "--verify", "--strict", "--deep", str(dest_app)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert verify_after.returncode == 0, f"Bundle signature broken after launch:\n{verify_after.stderr}"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS standalone .app test")
def test_blender_repair_preserves_app_signature(blender, broken_cube, signed_app, monkeypatch):
    from object_healer import blender as repair

    # Use the packaged scripts in a real Blender process. It has a separate
    # Python interpreter from the GUI and can cache imported helper modules.
    resources = signed_app / "Contents" / "Resources"
    script, = resources.glob("python/lib/python*/site-packages/object_healer/heal.py")
    monkeypatch.setattr(repair, "heal_script", lambda: str(script))
    verify = ["codesign", "--verify", "--strict", "--deep", str(signed_app)]
    subprocess.run(verify, check=True, timeout=30)
    result = repair.heal_file(str(broken_cube), blender=blender, timeout=60)
    assert result.ok, result.reason
    assert result.validation["saved_and_reloaded"] is True
    assert result.validation["self_intersections"] == 0
    assert Path(result.output).is_file()
    after = subprocess.run(verify, capture_output=True, text=True, timeout=30)
    assert after.returncode == 0, after.stderr
    assert not list(resources.rglob("__pycache__"))


def test_archive_inside_another_checkout_has_no_git_revision(tmp_path):
    root = tmp_path / "download"
    root.mkdir()
    (tmp_path / ".git").mkdir()
    assert _load_packager().source_revision(root) == (None, None)


def test_output_cannot_replace_another_app(tmp_path):
    unrelated = tmp_path / "Fettle.app"
    (unrelated / "Contents").mkdir(parents=True)
    info = unrelated / "Contents/Info.plist"
    original = plistlib.dumps({"CFBundleIdentifier": "org.example.other"})
    info.write_bytes(original)
    with pytest.raises(ValueError, match="unrelated"):
        _load_packager().build_portable_app(unrelated, Path(sys.executable), tmp_path, replace=True)
    assert info.read_bytes() == original


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS standalone .app test")
def test_bundled_scan_preserves_signature(blender, scan_with_floaters, signed_app):
    if not importlib.util.find_spec("pymeshlab"):
        pytest.skip("needs the scan extra")
    import trimesh

    runtime = signed_app / "Contents/Resources/python"
    out = scan_with_floaters.with_name("clean.stl")
    exercise = """
import object_healer, sys
from pathlib import Path
from object_healer.blender import heal_file
assert Path(object_healer.__file__).resolve().is_relative_to(Path(sys.argv[4]))
result = heal_file(sys.argv[1], sys.argv[2], blender=sys.argv[3], strip_floaters=True, timeout=60)
assert result.ok, result.reason
assert result.floaters_removed == 3
assert result.validation["saved_and_reloaded"] is True
"""
    subprocess.run(
        [runtime / "bin/python3", "-IB", "-c", exercise, scan_with_floaters, out, blender, runtime],
        cwd=out.parent, check=True, timeout=90,
    )
    mesh = trimesh.load(out, force="mesh")
    assert mesh.is_watertight and len(mesh.split(only_watertight=False)) == 1
    assert mesh.volume == pytest.approx(1000, rel=1e-6)
    assert not list(runtime.rglob("__pycache__"))
    subprocess.run(["codesign", "--verify", "--strict", "--deep", signed_app], check=True, timeout=30)


def test_unrecognized_build_option_cannot_select_install():
    result = subprocess.run(["bash", str(BUILD_SCRIPT), "--no-instal"], capture_output=True, text=True)
    assert result.returncode == 2 and "Unrecognized argument" in result.stderr

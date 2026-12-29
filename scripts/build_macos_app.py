#!/usr/bin/env python3
"""Build a self-contained, locally signed standalone Fettle.app bundle.

Bundles a pruned standalone CPython 3.12 runtime and locked site-packages into
Contents/Resources/python/, installs object_healer into the bundled
site-packages, compiles the native Objective-C in-process launcher with
@executable_path/../Resources/python/lib rpath, audits all Mach-O external
links, writes Contents/Resources/bundle-receipt.json, and signs inside-out.
"""
from __future__ import annotations

import argparse
import ast
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
BUNDLE_ID = "com.aaronmontgomery.fettle"
MACHO_MAGICS = (b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca")
ALLOWED_DYLIB_PREFIXES = (
    "/System/Library/",
    "/usr/lib/",
    "@rpath/",
    "@loader_path/",
    "@executable_path/",
)
OMIT_QT_SQL_DRIVERS = (
    "libqsqlodbc.dylib",
    "libqsqlpsql.dylib",
    "libqsqlmimer.dylib",
)
SKIP_SITE_PACKAGES = (
    "pytest",
    "_pytest",
    "pluggy",
    "iniconfig",
    "pip",
    "setuptools",
    "wheel",
    "pyobjctest",
    "object_healer",
    "object-healer",
)
# CRITICAL: never use "thread*" here — it would strip threading.py,
# asyncio/threads.py, and concurrent/futures/thread.py. Use "thread[0-9]*"
# to prune only Tcl's thread extension directory (e.g. thread3.0.4).
STDLIB_IGNORE = shutil.ignore_patterns(
    "__pycache__",
    "*.pyc",
    "*.pyo",
    ".DS_Store",
    "*.dSYM",
    "test",
    "tests",
    "idlelib",
    "tkinter",
    "turtledemo",
    "ensurepip",
    "venv",
    "lib2to3",
    "pkgconfig",
    "site-packages",
    "*.a",
    "libtcl*",
    "libtk*",
    "tcl*",
    "tk*",
    "itcl*",
    "thread[0-9]*",
    "_tkinter*",
)
SITE_IGNORE = shutil.ignore_patterns(
    "__pycache__",
    "*.pyc",
    "*.pyo",
    ".DS_Store",
    "*.dSYM",
    "PyObjCTest",
)


def run(args: list[str | Path], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run([str(a) for a in args], check=True, **kwargs)


def read_version() -> str:
    tree = ast.parse((ROOT / "src" / "object_healer" / "__init__.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__version__":
                    return str(ast.literal_eval(node.value))
    raise RuntimeError("Missing package version in __init__.py")


def probe_python(python_exe: Path) -> dict:
    script = (
        "import importlib.util, json, pathlib, sys, sysconfig\n"
        "def has(mod): return importlib.util.find_spec(mod) is not None\n"
        "print(json.dumps({\n"
        "  'base': sys.base_prefix,\n"
        "  'ver': f'{sys.version_info.major}.{sys.version_info.minor}',\n"
        "  'full_ver': f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}',\n"
        "  'inc': sysconfig.get_path('include'),\n"
        "  'site': sysconfig.get_path('purelib'),\n"
        "  'lib': str(pathlib.Path(sys.base_prefix) / 'lib'),\n"
        "  'has_pyqt6': has('PyQt6.QtWidgets'),\n"
        "  'has_manifold': has('manifold3d') and has('shapely') and has('numpy'),\n"
        "}))\n"
    )
    info = json.loads(subprocess.check_output([str(python_exe), "-I", "-c", script], text=True))
    base = Path(info["base"])
    py_ver = info["ver"]
    if not info.get("has_pyqt6"):
        raise ValueError(f"Source Python at {python_exe} is missing PyQt6.QtWidgets")
    if not (base / "lib" / f"libpython{py_ver}.dylib").is_file():
        raise ValueError(f"Python runtime at {base} is missing libpython{py_ver}.dylib")
    if not (Path(info["inc"]) / "Python.h").is_file():
        raise ValueError(f"Python runtime at {base} is missing Python.h")
    if not (base / "lib" / f"python{py_ver}").is_dir():
        raise ValueError(f"Python runtime at {base} is missing lib/python{py_ver}")
    return info


def should_skip_site_entry(name: str) -> bool:
    if name in ("__pycache__", ".DS_Store", "py.py"):
        return True
    if name.endswith((".pth", ".pyc", ".pyo", ".dSYM")):
        return True
    if name.startswith(("_virtualenv", "_editable", "__editable__")):
        return True
    lower = name.lower()
    return any(
        lower == pkg
        or lower.startswith(pkg + "-")
        or lower.startswith(pkg + "_")
        or lower.startswith(pkg + ".")
        for pkg in SKIP_SITE_PACKAGES
    )


def copy_pruned_python_runtime(base: Path, runtime: Path, py_ver: str) -> None:
    runtime_bin = runtime / "bin"
    runtime_bin.mkdir(parents=True, exist_ok=True)
    src_py = base / "bin" / f"python{py_ver}"
    if not src_py.is_file():
        src_py = base / "bin" / "python3"
    dest_py = runtime_bin / f"python{py_ver}"
    shutil.copyfile(src_py, dest_py)
    dest_py.chmod(0o755)
    os.symlink(f"python{py_ver}", runtime_bin / "python3")
    os.symlink(f"python{py_ver}", runtime_bin / "python")

    if (base / "BUILD").is_file():
        shutil.copyfile(base / "BUILD", runtime / "BUILD")

    shutil.copytree(base / "lib", runtime / "lib", symlinks=False, ignore=STDLIB_IGNORE)

    bundled_dylib = runtime / "lib" / f"libpython{py_ver}.dylib"
    bundled_dylib.chmod(bundled_dylib.stat().st_mode | 0o200)
    run(["install_name_tool", "-id", f"@rpath/libpython{py_ver}.dylib", bundled_dylib])


def _restore_scan_frameworks(site: Path) -> None:
    """Restore flattened Qt 5 links only in the fresh, disposable app stage.

    Some PyMeshLab wheels store each library three times. Signing the top-level
    copy treats the directory as both an app and a framework. Never pick one of
    two differing copies or rewrite the build environment.
    """
    def fingerprint(entry: Path):
        if entry.is_symlink():
            raise ValueError(f"Unexpected nested framework link: {entry}")
        if entry.is_file():
            digest = hashlib.sha256()
            with entry.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            return digest.digest()
        if entry.is_dir():
            return {p.name: fingerprint(p) for p in entry.iterdir()}
        raise ValueError(f"Missing framework entry: {entry}")

    for framework in (site / "pymeshlab" / "Frameworks").glob("Qt*.framework"):
        versions = framework / "Versions"
        actual = versions / "5"
        if not actual.is_dir():
            continue
        links = {
            versions / "Current": Path("5"),
            framework / framework.stem: Path("Versions/Current") / framework.stem,
            framework / "Resources": Path("Versions/Current/Resources"),
        }
        # Check every alias first. The staging copy used symlinks=False.
        for alias, target in links.items():
            if fingerprint(alias) != fingerprint(alias.parent / target):
                raise ValueError(f"Divergent framework copies in {framework}: {alias.name}")
        for alias, target in links.items():
            if alias.is_dir():
                shutil.rmtree(alias)
            else:
                alias.unlink()
            alias.symlink_to(target, target_is_directory=(alias.parent / target).is_dir())


def copy_site_packages(src_site: Path, dst_site: Path) -> list[str]:
    dst_site.mkdir(parents=True, exist_ok=True)
    for src in sorted(src_site.iterdir(), key=lambda p: p.name):
        if should_skip_site_entry(src.name):
            continue
        target = dst_site / src.name
        if src.is_dir():
            shutil.copytree(src, target, symlinks=False, dirs_exist_ok=True, ignore=SITE_IGNORE)
        else:
            shutil.copyfile(src, target)

    omitted: list[str] = []
    sqldrivers = dst_site / "PyQt6" / "Qt6" / "plugins" / "sqldrivers"
    for name in OMIT_QT_SQL_DRIVERS:
        driver = sqldrivers / name
        if driver.exists():
            driver.unlink()
            omitted.append(name)
    return omitted


def stage_application(resources: Path, site_dest: Path) -> None:
    pkg_dest = site_dest / "object_healer"
    if pkg_dest.exists():
        shutil.rmtree(pkg_dest)
    shutil.copytree(
        ROOT / "src" / "object_healer",
        pkg_dest,
        symlinks=False,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store"),
    )
    for name in ("LICENSE", "README.md"):
        src = ROOT / name
        if src.is_file():
            shutil.copyfile(src, resources / name)
    # A local assistant finds the app's small tool set through this one file.
    manifest = ROOT / "local-app.json"
    if not manifest.is_file():
        raise RuntimeError("local-app.json is missing, so the bundle could not announce its tools")
    shutil.copyfile(manifest, resources / "local-app.json")

    (resources / "fettle_gui.py").write_text(
        '"""Native bundle entry point for self-contained Fettle.app."""\n'
        "import os\n"
        "import sys\n"
        "from pathlib import Path\n\n"
        "sys.dont_write_bytecode = True\n"
        "for _key in ('PYTHONPATH', 'PYTHONHOME', 'PYTHONSTARTUP', 'QT_PLUGIN_PATH', 'QT_QPA_PLATFORM_PLUGIN_PATH'):\n"
        "    os.environ.pop(_key, None)\n"
        "os.environ['PYTHONDONTWRITEBYTECODE'] = '1'\n"
        "os.environ['PYTHONNOUSERSITE'] = '1'\n"
        "os.environ['PYTHONSAFEPATH'] = '1'\n\n"
        "_res = Path(__file__).resolve().parent\n"
        "_py_ver = f'{sys.version_info.major}.{sys.version_info.minor}'\n"
        "_site = _res / 'python' / 'lib' / f'python{_py_ver}' / 'site-packages'\n"
        "if _site.is_dir() and str(_site) not in sys.path:\n"
        "    sys.path.insert(0, str(_site))\n"
        "_plugins = _site / 'PyQt6' / 'Qt6' / 'plugins'\n"
        "if _plugins.is_dir():\n"
        "    os.environ['QT_PLUGIN_PATH'] = str(_plugins)\n"
        "    os.environ['QT_QPA_PLATFORM_PLUGIN_PATH'] = str(_plugins / 'platforms')\n\n"
        "from object_healer import repair_report\n"
        "if repair_report._publish is None:\n"
        "    raise RuntimeError('The Fettle native repair report bridge is missing')\n"
        "from object_healer.gui import run_gui\n\n"
        "raise SystemExit(run_gui(sys.argv[1:]))\n",
        encoding="utf-8",
    )


def make_icon(stage_dir: Path, resources: Path) -> None:
    stage_dir.mkdir(parents=True, exist_ok=True)
    icon_png = stage_dir / "icon-1024.png"
    iconset = stage_dir / "Fettle.iconset"
    icns = stage_dir / "Fettle.icns"
    if iconset.exists():
        shutil.rmtree(iconset)
    iconset.mkdir(parents=True)

    svg_src = ROOT / "docs" / "icon" / "icon-mac.svg"
    if shutil.which("rsvg-convert") and svg_src.is_file():
        run(["rsvg-convert", "-w", "1024", "-h", "1024", svg_src, "-o", icon_png])
    else:
        run(["sips", "-z", "1024", "1024", ROOT / "src" / "object_healer" / "icons" / "icon-512.png", "--out", icon_png],
            stdout=subprocess.DEVNULL)

    for sz in (16, 32, 128, 256, 512):
        run(["sips", "-z", str(sz), str(sz), icon_png, "--out", iconset / f"icon_{sz}x{sz}.png"],
            stdout=subprocess.DEVNULL)
        sz2 = sz * 2
        run(["sips", "-z", str(sz2), str(sz2), icon_png, "--out", iconset / f"icon_{sz}x{sz}@2x.png"],
            stdout=subprocess.DEVNULL)

    run(["iconutil", "-c", "icns", iconset, "-o", icns])
    shutil.copyfile(icns, resources / "Fettle.icns")


def make_info_plist(version: str) -> dict:
    return {
        "CFBundleIdentifier": BUNDLE_ID,
        "CFBundleName": "Fettle",
        "CFBundleDisplayName": "Fettle",
        "CFBundleExecutable": "Fettle",
        "CFBundleIconFile": "Fettle.icns",
        "CFBundleVersion": version,
        "CFBundleShortVersionString": version,
        "CFBundlePackageType": "APPL",
        "LSApplicationCategoryType": "public.app-category.utilities",
        "LSMinimumSystemVersion": "13.0",
        "NSHighResolutionCapable": True,
        "NSPrincipalClass": "NSApplication",
        "CFBundleURLTypes": [
            {
                "CFBundleURLName": BUNDLE_ID,
                "CFBundleURLSchemes": ["fettle"],
            }
        ],
        "CFBundleDocumentTypes": [
            {
                "CFBundleTypeName": "3MF Project or Model",
                "CFBundleTypeRole": "Editor",
                "LSHandlerRank": "Alternate",
                "LSItemContentTypes": ["org.3mf.3mf", "com.bambulab.3mf"],
                "CFBundleTypeExtensions": ["3mf"],
            },
            {
                "CFBundleTypeName": "3D Mesh",
                "CFBundleTypeRole": "Editor",
                "LSHandlerRank": "Alternate",
                "LSItemContentTypes": [
                    "public.standard-tesselated-geometry-format",
                    "public.geometry-definition-format",
                    "public.polygon-file-format",
                    "org.khronos.glb",
                    "org.khronos.gltf",
                ],
                "CFBundleTypeExtensions": ["stl", "obj", "ply", "glb", "gltf"],
            },
        ],
        "UTImportedTypeDeclarations": [
            {
                "UTTypeIdentifier": "org.3mf.3mf",
                "UTTypeDescription": "3MF 3D Manufacturing Format",
                "UTTypeConformsTo": ["public.data", "public.3d-content", "public.zip-archive"],
                "UTTypeTagSpecification": {
                    "public.filename-extension": ["3mf"],
                    "public.mime-type": ["model/3mf"],
                },
            },
            {
                "UTTypeIdentifier": "public.standard-tesselated-geometry-format",
                "UTTypeDescription": "STL 3D Mesh",
                "UTTypeConformsTo": ["public.data", "public.3d-content"],
                "UTTypeTagSpecification": {
                    "public.filename-extension": ["stl"],
                    "public.mime-type": ["model/stl"],
                },
            },
            {
                "UTTypeIdentifier": "public.geometry-definition-format",
                "UTTypeDescription": "Wavefront OBJ 3D Mesh",
                "UTTypeConformsTo": ["public.data", "public.3d-content", "public.text"],
                "UTTypeTagSpecification": {
                    "public.filename-extension": ["obj"],
                    "public.mime-type": ["model/obj"],
                },
            },
            {
                "UTTypeIdentifier": "public.polygon-file-format",
                "UTTypeDescription": "PLY Polygon Mesh",
                "UTTypeConformsTo": ["public.data", "public.3d-content"],
                "UTTypeTagSpecification": {
                    "public.filename-extension": ["ply"],
                },
            },
            {
                "UTTypeIdentifier": "org.khronos.glb",
                "UTTypeDescription": "glTF Binary 3D Model",
                "UTTypeConformsTo": ["public.data", "public.3d-content"],
                "UTTypeTagSpecification": {
                    "public.filename-extension": ["glb"],
                    "public.mime-type": ["model/gltf-binary"],
                },
            },
            {
                "UTTypeIdentifier": "org.khronos.gltf",
                "UTTypeDescription": "glTF 3D Model",
                "UTTypeConformsTo": ["public.data", "public.3d-content", "public.json"],
                "UTTypeTagSpecification": {
                    "public.filename-extension": ["gltf"],
                    "public.mime-type": ["model/gltf+json"],
                },
            },
        ],
    }


def check_repair_metadata(metadata: Path) -> None:
    action = "FettleRepairReportIntent"
    actions = json.loads((metadata / "extract.actionsdata").read_bytes())["actions"]
    tools = {name for name, row in actions.items()
             if "com.apple.link.systemProtocol.ToolIntent" in row.get("systemProtocols", [])}
    if tools != {action}:
        raise ValueError("Expected only the selected repair report tool")
    row = actions[action]
    if row.get("authenticationPolicy") != 2 or not row.get("isAuthPolExplicit") or row.get("parameters"):
        raise ValueError("The repair report must require local unlock and take no input")
    skills = plistlib.loads((metadata / "Skills.skillsc").read_bytes())["SKILLS"]
    source = ROOT / "macos/Fettle.skillsbundle/Skills/fettle-repair/SKILL.md"
    if set(skills) != {"fettle-repair"} or (
        skills["fettle-repair"]["content"].strip() != source.read_text().split("---", 2)[2].strip()
    ):
        raise ValueError("Fettle has a stale Siri skill")


def compile_launcher(bundle: Path, py_inc: Path, bundled_lib: Path, py_ver: str) -> Path:
    binary = bundle / "Contents" / "MacOS" / "Fettle"
    binary.parent.mkdir(parents=True, exist_ok=True)
    dylib_name = f"libpython{py_ver}.dylib"
    platform = "arm64-apple-macos13.0"
    sources = [ROOT / "macos/RepairReport.swift", ROOT / "macos/RepairIntent.swift"]
    with tempfile.TemporaryDirectory(prefix="fettle-intent-") as name:
        tmp = Path(name)
        (tmp / "sources").write_text("".join(f"{source}\n" for source in sources))
        (tmp / "protocols.json").write_text('["AppIntent","ToolIntent"]\n')
        values = tmp / "Fettle.swiftconstvalues"
        (tmp / "values").write_text(f"{values}\n")
        # The Objective-C launcher still owns main and embeds the bundled interpreter.
        run(["xcrun", "clang", "-O2", "-arch", "arm64", "-mmacosx-version-min=13.0",
             f'-DFETTLE_PYTHON_VERSION="{py_ver}"', f"-I{py_inc}",
             "-c", ROOT / "macos/FettleMain.m", "-o", tmp / "main.o"])
        run(["xcrun", "swiftc", "-O", "-whole-module-optimization", "-parse-as-library",
             "-module-name", "Fettle", "-target", platform, "-framework", "AppKit",
             "-no-stdlib-rpath", "-Xlinker", "-rpath", "-Xlinker", "@executable_path/../Resources/python/lib",
             "-Xlinker", "-headerpad_max_install_names", "-Xlinker", "-export_dynamic",
             "-const-gather-protocols-list", tmp / "protocols.json", "-emit-const-values-path", values,
             *sources, tmp / "main.o", f"-L{bundled_lib}", f"-lpython{py_ver}", "-o", binary])
        symbols = subprocess.check_output(["xcrun", "nm", "-gU", str(binary)], text=True)
        if "_FettleSetRepairReport" not in symbols:
            raise ValueError("Missing the Swift repair report bridge")
        swift = Path(subprocess.check_output(["xcrun", "-f", "swiftc"], text=True).strip())
        sdk = subprocess.check_output(["xcrun", "--sdk", "macosx", "--show-sdk-path"], text=True).strip()
        version = subprocess.check_output(["xcodebuild", "-version"], text=True).split()[-1]
        run(["xcrun", "appintentsmetadataprocessor", "--toolchain-dir", swift.parents[2],
             "--module-name", "Fettle", "--sdk-root", sdk, "--xcode-version", version,
             "--platform-family", "macOS", "--deployment-target", "13.0", "--target-triple", platform,
             "--bundle-identifier", BUNDLE_ID, "--binary-file", binary,
             "--source-file-list", tmp / "sources", "--swift-const-vals-list", tmp / "values",
             "--compile-time-extraction", "--deployment-aware-processing", "--output", tmp])
        metadata = tmp / "Metadata.appintents"
        actions = metadata / "extract.actionsdata"
        if "FettleRepairReportIntent" not in json.loads(actions.read_bytes())["actions"]:
            raise ValueError("Missing the repair report Shortcut")
        if subprocess.run(["xcrun", "-f", "appintentsskillsprocessor"], capture_output=True).returncode == 0:
            run(["xcrun", "appintentsskillsprocessor", "--skillsbundle", ROOT / "macos/Fettle.skillsbundle",
                 "--metadata-file", actions, "--output", metadata])
            check_repair_metadata(metadata)
        else:
            print("This SDK produced a Shortcut only. Use Xcode 27.3 for Siri.")
        shutil.copytree(metadata, bundle / "Contents/Resources/Metadata.appintents")
    linked = subprocess.check_output(["otool", "-L", str(binary)], text=True)
    for line in linked.splitlines()[1:]:
        dep = line.strip().split(" (compatibility", 1)[0]
        if dep.endswith("/" + dylib_name) and dep.startswith("/"):
            run(["install_name_tool", "-change", dep, "@rpath/" + dylib_name, binary])
    binary.chmod(0o755)
    return binary


def macho_files(bundle: Path):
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


def audit_macho_links(bundle: Path, py_ver: str) -> int:
    resources = bundle / "Contents" / "Resources"
    for stray_pattern in ("*.dSYM", "__pycache__", "*.pyc", "libtcl*", "libtk*", "_tkinter*"):
        stray = list(resources.rglob(stray_pattern))
        if stray:
            raise ValueError(f"Unwanted artifact(s) matching {stray_pattern}: {stray[:3]}")

    main_binary = bundle / "Contents" / "MacOS" / "Fettle"
    expected_rpath = "@executable_path/../Resources/python/lib"
    expected_libpython = f"@rpath/libpython{py_ver}.dylib"
    found_rpath = False
    found_libpython = False
    checked = 0

    for p in macho_files(bundle):
        checked += 1
        commands = subprocess.check_output(["otool", "-l", str(p)], text=True)
        for cmd in commands.split("Load command "):
            if re.search(r"cmd LC_(?:LOAD|LOAD_WEAK|REEXPORT|LAZY_LOAD)_DYLIB\b", cmd):
                m = re.search(r"\n\s+name (.+) \(offset ", cmd)
                if not m:
                    continue
                dep = m.group(1)
                if not dep.startswith(ALLOWED_DYLIB_PREFIXES):
                    raise ValueError(f"External Mach-O dependency in {p.relative_to(bundle)}: {dep}")
                if p == main_binary and dep == expected_libpython:
                    found_libpython = True
            elif p == main_binary and "cmd LC_RPATH" in cmd:
                m = re.search(r"\n\s+path (.+) \(offset ", cmd)
                if m:
                    rpath = m.group(1)
                    if rpath == expected_rpath:
                        found_rpath = True
                    elif not rpath.startswith("@executable_path"):
                        raise ValueError(f"Unexpected LC_RPATH on Fettle binary: {rpath}")

    if not found_rpath:
        raise ValueError(f"Fettle binary missing expected LC_RPATH {expected_rpath}")
    if not found_libpython:
        raise ValueError(f"Fettle binary missing expected {expected_libpython} link")
    return checked


def verify_bundled_runtime(runtime: Path, py_ver: str, expect_manifold: bool) -> dict[str, str]:
    bundled_py = runtime / "bin" / f"python{py_ver}"
    clean_env = {
        "HOME": os.path.expanduser("~"),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "LANG": "en_US.UTF-8",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONSAFEPATH": "1",
    }
    required_mods = [
        "threading",
        "asyncio.threads",
        "concurrent.futures.thread",
        "PyQt6.QtWidgets",
        "object_healer",
        "object_healer.floaters",
    ]
    if expect_manifold:
        required_mods.extend(["manifold3d", "shapely", "numpy"])
    check_code = (
        "import importlib, importlib.metadata as m, json, sys\n"
        f"for mod in {required_mods!r}:\n"
        "    importlib.import_module(mod)\n"
        "pkgs = dict(sorted((d.metadata['Name'], d.version) for d in m.distributions() if d.metadata.get('Name')))\n"
        "print(json.dumps({'executable': sys.executable, 'prefix': sys.prefix, 'packages': pkgs}))\n"
    )
    proc = subprocess.run(
        [str(bundled_py), "-I", "-B", "-c", check_code],
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Bundled Python verification failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return json.loads(proc.stdout)["packages"]


def collect_source_hashes() -> dict[str, str]:
    hashes: dict[str, str] = {}
    pkg = ROOT / "src" / "object_healer"
    for src in sorted(pkg.rglob("*")):
        if "__pycache__" in src.parts or not src.is_file():
            continue
        if src.suffix == ".py" or src.parent.name == "icons":
            hashes[str(src.relative_to(ROOT))] = hashlib.sha256(src.read_bytes()).hexdigest()
    for rel in ("macos/FettleMain.m", "macos/RepairReport.swift", "macos/RepairIntent.swift",
                "macos/Fettle.skillsbundle/Skills/fettle-repair/SKILL.md",
                "scripts/build_app.sh", "scripts/build_macos_app.py", "local-app.json"):
        p = ROOT / rel
        if p.is_file():
            hashes[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return dict(sorted(hashes.items()))


def source_revision(root: Path) -> tuple[str | None, bool | None]:
    """An extracted source archive has no revision, even inside another checkout."""
    if not (root / ".git").exists():
        return None, None
    git = ["git", "--no-optional-locks", "-C", str(root)]
    if Path(subprocess.check_output(git + ["rev-parse", "--show-toplevel"], text=True).strip()).resolve() != root.resolve():
        raise ValueError("The Git checkout does not match the app source")
    commit = subprocess.check_output(git + ["rev-parse", "--verify", "HEAD"], text=True).strip()
    dirty = bool(subprocess.check_output(git + ["status", "--porcelain"], text=True))
    return commit, dirty


def default_signing_identity() -> str:
    env_id = os.environ.get("FETTLE_SIGN_IDENTITY", "").strip()
    if env_id:
        return env_id
    # Sign locally unless the builder explicitly chose their own identity.
    return "-"


def macho_kind(file_path: Path) -> str | None:
    if not file_path.is_file() or file_path.is_symlink():
        return None
    try:
        with file_path.open("rb") as f:
            hdr = f.read(16)
    except OSError:
        return None
    if len(hdr) < 16:
        return None
    if hdr[:4] == b"\xcf\xfa\xed\xfe":
        ft = int.from_bytes(hdr[12:16], "little")
        return "exec" if ft == 2 else ("lib" if ft in (6, 8) else None)
    if hdr[:4] in (b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca"):
        return "exec" if file_path.parent.name == "bin" else "lib"
    return None


def sign_bundle_inside_out(bundle: Path) -> str:
    os.chmod(bundle, 0o755)
    run(["chmod", "-R", "a+rX", bundle])
    identity = default_signing_identity()
    main_binary = bundle / "Contents" / "MacOS" / "Fettle"
    if identity == "-":
        nested = sorted((p for p in macho_files(bundle) if p != main_binary), key=lambda p: len(p.parts), reverse=True)
        for p in nested:
            run(["codesign", "--force", "--sign", "-", p], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        run(["codesign", "--force", "--deep", "--timestamp=none", "--sign", "-", bundle], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        run(["codesign", "--verify", "--strict", "--deep", bundle])
        return identity

    with tempfile.TemporaryDirectory(prefix="fettle-ent-") as ent_dir:
        py_ent = Path(ent_dir) / "py.plist"
        py_ent.write_bytes(plistlib.dumps({
            "com.apple.security.cs.allow-unsigned-executable-memory": True,
            "com.apple.security.cs.disable-library-validation": True,
        }))
        nested = [(p, macho_kind(p)) for p in macho_files(bundle) if p != main_binary]
        nested = [(p, k) for p, k in nested if k is not None]
        for p, k in sorted(nested, key=lambda pk: (pk[1] == "exec", -len(pk[0].parts))):
            cmd = ["codesign", "--force", "--options", "runtime", "--timestamp=none"]
            if k == "exec":
                cmd += ["--entitlements", str(py_ent)]
            cmd += ["--sign", identity, p]
            run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        run(["codesign", "--force", "--options", "runtime", "--timestamp=none",
             "--entitlements", str(py_ent), "--sign", identity, main_binary], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        run(["codesign", "--force", "--options", "runtime", "--timestamp=none",
             "--entitlements", str(py_ent), "--sign", identity, bundle], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    run(["codesign", "--verify", "--strict", "--deep", bundle])
    return identity


def build_portable_app(output: Path, python_exe: Path, stage_dir: Path, replace: bool = False) -> Path:
    output = output.expanduser().absolute()
    if output.suffix != ".app":
        raise ValueError("Output path must end with .app")
    if output.exists() or output.is_symlink():
        if not replace:
            raise ValueError(f"{output} already exists (pass --replace to rebuild)")
        info = output / "Contents" / "Info.plist"
        if output.is_symlink() or not info.is_file() or plistlib.loads(info.read_bytes()).get("CFBundleIdentifier") != BUNDLE_ID:
            raise ValueError(f"Refusing to replace an unrelated path: {output}")

    probe = probe_python(python_exe)
    base = Path(probe["base"])
    py_ver = probe["ver"]
    version = read_version()

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="fettle-build-", dir=output.parent) as tmp:
        bundle = Path(tmp) / output.name
        contents = bundle / "Contents"
        resources = contents / "Resources"
        resources.mkdir(parents=True)

        print("[1/5] Generating Fettle.icns...")
        make_icon(stage_dir, resources)

        print(f"[2/5] Bundling self-contained pruned Python {probe['full_ver']} runtime + site-packages...")
        runtime = resources / "python"
        copy_pruned_python_runtime(base, runtime, py_ver)
        site_dest = runtime / "lib" / f"python{py_ver}" / "site-packages"
        omitted_drivers = copy_site_packages(Path(probe["site"]), site_dest)
        _restore_scan_frameworks(site_dest)
        stage_application(resources, site_dest)

        bundled_packages = verify_bundled_runtime(runtime, py_ver, expect_manifold=bool(probe["has_manifold"]))
        bundled_packages["object-healer"] = version
        bundled_packages = dict(sorted(bundled_packages.items(), key=lambda kv: kv[0].lower()))

        print(f"[3/5] Compiling in-process native Fettle executable (@rpath/libpython{py_ver}.dylib)...")
        compile_launcher(bundle, Path(probe["inc"]), runtime / "lib", py_ver)

        print("[4/5] Writing Info.plist, auditing Mach-O links, emitting receipt & signing inside-out...")
        (contents / "Info.plist").write_bytes(plistlib.dumps(make_info_plist(version)))
        macho_count = audit_macho_links(bundle, py_ver)

        source_commit, source_dirty = source_revision(ROOT)
        chosen_identity = default_signing_identity()
        receipt = {
            "bundle_id": BUNDLE_ID,
            "version": version,
            "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source_commit": source_commit,
            "source_dirty": source_dirty,
            "python_version": probe["full_ver"],
            "packages": bundled_packages,
            "omitted_optional_sql_drivers": omitted_drivers,
            "macho_count": macho_count,
            "external_links_audited": True,
            "signing": (
                "local ad-hoc; inside-out Mach-O verified"
                if chosen_identity == "-"
                else f"Developer ID Hardened Runtime ({chosen_identity}); inside-out Mach-O verified"
            ),
            "source_sha256": collect_source_hashes(),
        }
        (resources / "bundle-receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")

        sign_bundle_inside_out(bundle)
        verify_bundled_runtime(runtime, py_ver, expect_manifold=bool(probe["has_manifold"]))

        if output.exists() or output.is_symlink():
            shutil.rmtree(output) if output.is_dir() and not output.is_symlink() else output.unlink()
        shutil.move(str(bundle), str(output))

    run(["codesign", "--verify", "--strict", "--deep", output])
    return output


def main() -> None:
    os.umask(0o022)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="Portable .app output path")
    parser.add_argument("--python", required=True, type=Path, help="Source Python venv interpreter")
    parser.add_argument("--stage-dir", type=Path, default=None, help="Staging directory for icon artifacts")
    parser.add_argument("--replace", action="store_true", help="Replace existing output .app if present")
    args = parser.parse_args()

    stage_dir = (args.stage_dir or args.output.parent.parent).expanduser().absolute()
    build_portable_app(
        output=args.output,
        python_exe=args.python.expanduser().absolute(),
        stage_dir=stage_dir,
        replace=args.replace,
    )


if __name__ == "__main__":
    main()

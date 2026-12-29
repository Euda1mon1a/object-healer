"""Run one of Fettle's read-only adapters in the checked Maquette environment."""
from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys

if __name__ != "__main__":
    from . import maquette_plate as plate
    from .stomata_workload import workload_lease

READERS = {
    "paint": ("painted_h2c.py", "maquette_reader.py", "map.json"),
    "geometry": ("parts.py", "maquette_static.py", "model.json"),
}


def environment(work):
    return {"HOME": str(Path.home()), "TMPDIR": str(work), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1", "CFFIXED_USER_HOME": str(work)}


def verify(app, work):
    signed = subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", app],
                            cwd=work, env=environment(work), capture_output=True, timeout=60)
    if signed.returncode:
        raise ValueError(f"Check the signature of {app.stem} in Applications.")


def read(kind, work, stack, *, small):
    app = plate.APP
    code = app/"Contents/Resources/Workbench/src"
    module, _, output = READERS[kind]
    if sys.platform != "darwin" or not (code/"maquette"/module).is_file():
        feature = "painted H2C support" if kind == "paint" else "the parts command"
        raise ValueError(f"Install Maquette with {feature} in Applications.")
    verify(app, work)
    info = plistlib.loads((app/"Contents/Info.plist").read_bytes())
    runtime, version = info.get("MaquetteRoot"), info.get("MaquetteRevision")
    if not isinstance(runtime, str) or not Path(runtime).is_absolute() or not isinstance(version, str):
        raise ValueError("This Maquette installation does not identify its local runtime and revision.")
    python = Path(runtime)/".venv/bin/python"
    if not python.is_file() or not os.access(python, os.X_OK):
        raise ValueError("The installed Maquette runtime is unavailable. Check Maquette setup.")

    def run(size):
        return subprocess.run([python, "-I", "-B", Path(__file__).resolve(), kind, size, code],
                              cwd=work, env=environment(work), capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=225)

    job = run("small") if small else None
    if job is None or job.returncode == 75:
        lease = stack.enter_context(workload_lease(f"maquette-{kind}-review", est_ram_gb=6, async_release=True))
        if (lease.response or {}).get("admitted") is False:
            raise ValueError(f"Stomata declined this {kind} review. Retry when resources are available.")
        job = run("full")
    if job.returncode:
        reason = (job.stderr or job.stdout).decode(errors="replace").strip().rsplit("Local runner exited 1. ", 1)[-1]
        raise ValueError("Maquette could not verify this source. " + reason[-480:])
    answer = work/output
    if not answer.is_file() or answer.stat().st_size > 128*1024:
        raise ValueError(f"Maquette did not return a readable {kind} report.")
    facts = json.loads(answer.read_text(encoding="utf-8"))
    facts["usage"] = json.loads((work/"usage.json").read_text())
    facts["maquette_revision"] = version
    return facts


def main():
    kind, size, code = sys.argv[1:]
    if size not in ("small", "full"):
        raise ValueError("Unknown memory limit.")
    driver = Path(__file__).with_name(READERS[kind][1])
    sys.path.insert(0, code)
    import maquette
    if Path(maquette.__file__).resolve().parent != Path(code)/"maquette":
        raise ValueError("The provider must come from the checked Maquette installation.")
    from maquette.local_tools import ToolError
    from maquette.specialists import _run
    folder = Path.cwd()
    command = [sys.executable, "-I", "-B", driver, code]
    limit = 512 if size == "small" else 6144
    try:
        peak = _run(command, folder, limit, 180, CFFIXED_USER_HOME=str(folder))
    except ToolError as exc:
        if size == "small" and "Stopped at the memory limit" in str(exc):
            sys.exit(75)
        raise
    (folder/"usage.json").write_text(json.dumps(dict(peak_mib=peak, limit_mib=limit)))


if __name__ == "__main__":
    try:
        main()
    except Exception as problem:
        sys.exit(str(problem)[:680] or "Could not check the saved model.")

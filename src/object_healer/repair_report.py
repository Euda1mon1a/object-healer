"""Small in-process bridge from the selected Heal row to the native App Intent."""
from __future__ import annotations

import ctypes
import json
import os

from .blender import _output_state, _validated


def completed(result):
    """Preserve the actual verifier result. UI labels and filenames never establish success."""
    if not result.ok or not result.output:
        return {"phase": "unverified"}
    validation = result.validation
    if not isinstance(validation, dict) or not all(
        type(value) is int and value > 0 for value in (result.vertices, result.faces)
    ):
        return {"phase": "unverified"}
    is_project = os.path.splitext(result.output)[1].lower() == ".3mf"
    checks = validation.get("resources") if is_project else [validation]
    if not isinstance(checks, list) or not checks or not all(_validated(row) for row in checks):
        return {"phase": "unverified"}
    path = os.path.abspath(result.output)
    signature = _output_state(path)
    if not signature or signature[2] <= 0 or os.path.islink(path):
        return {"phase": "changed"}
    # Only the in-process adapter receives the path. The spoken result
    # contains counts and state, never a filename, path, notes or error.
    device, inode, size, modified, changed = signature
    return {
        "phase": "validated", "vertices": result.vertices, "faces": result.faces,
        "resources": len(checks), "path": path, "device": device, "inode": inode,
        "bytes": size, "modified": modified, "changed": changed,
    }


def _publisher():
    try:
        publish = ctypes.CDLL(None).FettleSetRepairReport
    except AttributeError:
        # The standalone Python GUI and developer tests have no Swift launcher.
        return None
    publish.argtypes = [ctypes.c_char_p]
    publish.restype = None
    return publish


_publish = _publisher()


def select(report):
    if _publish is not None:
        _publish(json.dumps(report, ensure_ascii=True).encode("ascii"))

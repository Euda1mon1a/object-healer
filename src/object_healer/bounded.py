"""Run one small-set tool in a worker process that is stopped above a memory ceiling.

A mesh or project file is untrusted, and both Blender and this package's own readers can need
far more memory than the file's size suggests. A time limit is not enough: memory can run out in
seconds. So `small_set` hands each call that opens such a file to a short-lived Python process,
and this module adds up the kernel memory footprint (resident, compressed and swapped) of that
process and of everything it starts, every few milliseconds. Over the limit, or over time, all
of it is killed and the call becomes one plain line. If the footprint cannot be read, the work
is stopped as well: an unmeasured worker is not a bounded one.

The worker leads its own process group and holds the read end of a pipe from the server. Should
the server vanish without stopping it, that pipe closes and the group ends itself.

Standard library only. `work` is the worker's side.
"""
from __future__ import annotations

import ctypes
import json
import os
import select
import signal
import subprocess
import sys
import threading
import time
from typing import Any

MIB = 1 << 20
MEMORY_MB = 1024          # SPEC S14: the ceiling when local-app.json names no other figure
LOOK_EVERY_S = 0.005
# The worker is isolated (-I): it takes no module from the current folder or PYTHONPATH. It loads
# this package from where the server found it, which may be a source checkout.
PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKER = ("import sys; sys.path.insert(0, sys.argv[1]); from object_healer import bounded; "
          "del sys.path[0]; sys.exit(bounded.work(int(sys.argv[2])))")
MAX_REPLY = 1 << 20       # bytes; local_tools refuses a result over 16 KiB anyway
EXIT_GRACE_S = 5.0        # a finished worker may still be handing back its Stomata lease


class Stopped(RuntimeError):
    """The worker was stopped, or ended without an answer. The message is one plain line."""


class Refused(ValueError):
    """The tool refused the call. The message is the tool's own line."""


def _libproc():
    lib = ctypes.CDLL("/usr/lib/libproc.dylib")
    lib.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    for call in (lib.proc_listchildpids, lib.proc_listpgrppids):
        call.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
        call.restype = ctypes.c_int
    return lib


def _usage(lib, pid: int) -> tuple[int, int]:
    """(memory footprint in bytes, start time) of a process, or (0, 0) when it cannot be read."""
    fields = (ctypes.c_uint64 * 32)()  # rusage_info_v0: a 16-byte id, then 64-bit numbers
    if lib.proc_pid_rusage(pid, 0, ctypes.byref(fields)) != 0:
        return 0, 0
    return int(fields[9]), int(fields[10])  # ri_phys_footprint, ri_proc_start_abstime


def _listed(call, pid: int) -> set[int]:
    pids = (ctypes.c_int * 4096)()
    count = call(pid, pids, ctypes.sizeof(pids))  # both calls answer with a count of pids
    return {found for found in pids[:max(0, min(count, 4096))] if found > 1}


class _Tree:
    """A worker, its process group and all descendants, with every process seen so far."""

    def __init__(self, root: int):
        self.lib, self.root, self.seen = _libproc(), root, {}

    def look(self) -> int:
        """Bytes in use by the whole tree now. A process that left the group still counts."""
        found = {self.root} | {pid for pid, start in self.seen.items() if _usage(self.lib, pid)[1] == start}
        waiting = found | _listed(self.lib.proc_listpgrppids, self.root)
        found = set()
        while waiting:
            pid = waiting.pop()
            found.add(pid)
            waiting |= _listed(self.lib.proc_listchildpids, pid) - found
        total = 0
        for pid in found:
            used, start = _usage(self.lib, pid)
            if start and self.seen.setdefault(pid, start) == start:
                total += used
        return total

    def measured(self) -> bool:
        return self.root in self.seen

    def kill(self) -> None:
        """Kill all of it, looking again until nothing new turns up."""
        if _listed(self.lib.proc_listpgrppids, self.root):
            try:
                os.killpg(self.root, signal.SIGKILL)  # reaches the worker even if it was never measured
            except OSError:
                pass
        for _ in range(20):
            self.look()
            alive = [pid for pid, start in self.seen.items() if _usage(self.lib, pid)[1] == start]
            for pid in alive:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            if not [pid for pid in alive if pid != self.root]:
                return
            time.sleep(0.01)


def call(name: str, arguments: dict[str, Any], *, scratch: str | None, timeout_s: float,
         memory_mb: int = MEMORY_MB, command: list[str] | None = None) -> dict[str, Any]:
    """The result of the small-set handler `name`, worked out by a worker held to the limits.

    Raises `Refused` with the tool's own line, or `Stopped` when a limit was passed.
    """
    if command is None:
        command = [sys.executable, "-I", "-B", "-c", WORKER, PACKAGE_ROOT]
    environment = dict(os.environ)
    if scratch:
        environment["TMPDIR"] = scratch  # what a killed worker leaves behind, the caller removes
    replies, reply_end = os.pipe()
    worker = None
    try:
        worker = subprocess.Popen([*command, str(reply_end)], stdin=subprocess.PIPE, stdout=2, env=environment,
                                  cwd=scratch or "/", pass_fds=(reply_end,), start_new_session=True)
        os.close(reply_end)
        reply_end = -1
        tree = _Tree(worker.pid)
        try:
            worker.stdin.write(json.dumps({"name": name, "arguments": arguments}).encode() + b"\n")
            worker.stdin.flush()  # and left open: it closes when the server is gone
        except BrokenPipeError:
            pass
        try:
            answer = _watch(worker, tree, replies, time.monotonic() + timeout_s, timeout_s, memory_mb)
        finally:
            tree.kill()
            worker.wait()
    finally:
        for end in (replies, reply_end):
            if end >= 0:
                os.close(end)
        if worker is not None:
            try:
                worker.stdin.close()
            except OSError:
                pass
    if "refused" in answer:
        raise Refused(str(answer["refused"]))
    return answer["result"]


def _watch(worker, tree: _Tree, replies: int, deadline: float, timeout_s: float, memory_mb: int) -> dict[str, Any]:
    data, closed, blind = b"", False, 0
    while True:
        used = tree.look()
        if used > memory_mb * MIB:
            raise Stopped(f"Stopped: this file needed more than {memory_mb:,} MB of memory, the limit for one call. "
                          "Use a smaller file or one with fewer triangles.")
        gone = worker.poll() is not None
        blind = 0 if tree.measured() or gone else blind + 1
        if blind > 3:
            raise Stopped("Stopped: Fettle could not measure how much memory this call uses, so it did not go on.")
        now = time.monotonic()
        if now > deadline and not closed:
            raise Stopped(f"Stopped: this file took longer than {timeout_s:g} seconds, the limit for one call. "
                          "Use a smaller file or one with fewer triangles.")
        if closed and (gone or now > deadline):
            break
        if closed:
            time.sleep(LOOK_EVERY_S)
        elif select.select([replies], [], [], LOOK_EVERY_S)[0]:
            chunk = os.read(replies, 65536)
            data += chunk
            if not chunk or len(data) > MAX_REPLY:
                closed, deadline = True, now + EXIT_GRACE_S
    try:
        answer = json.loads(data)
        if not isinstance(answer, dict) or not ({"result", "refused"} & set(answer)):
            raise ValueError
    except ValueError:
        raise Stopped("The engine ended without an answer, so nothing was made. The file may be damaged.") from None
    return answer


def _end_with_the_server(server: int) -> None:
    """Wait for the server's pipe to close, then end this process and everything it started."""
    try:
        while os.read(server, 4096):
            pass
    except OSError:
        pass
    os.killpg(os.getpgrp(), signal.SIGKILL)


def work(reply_end: int) -> int:
    """The worker: read one call from stdin, run it, write one JSON answer to `reply_end`."""
    from . import small_set
    server, nothing = os.dup(0), os.open(os.devnull, os.O_RDONLY)
    os.dup2(nothing, 0)  # so that Blender does not inherit the server's pipe
    request = b""
    while not request.endswith(b"\n"):
        chunk = os.read(server, 65536)
        if not chunk:
            return 1
        request += chunk
    if os.getpgrp() == os.getpid():
        threading.Thread(target=_end_with_the_server, args=(server,), daemon=True).start()
    job = json.loads(request)
    try:
        answer = {"result": small_set.WORK[job["name"]](**job["arguments"])}
    except small_set.ToolError as error:
        answer = {"refused": str(error)}
    with os.fdopen(reply_end, "wb") as stream:
        stream.write(json.dumps(answer).encode())
    return 0

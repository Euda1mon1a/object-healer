"""local_tools.py: the stdio tool server an app of yours ships (SPEC.md, local-app.v1).

Copy this ONE file next to your own code: standard library only, Python 3.9 or
later, macOS. Fill a list of `Tool` and call `serve` from the main thread. S1 to
S4, S6 to S10 and S12 of SPEC section 2 are then kept for you.

    import local_tools as lt
    TOOLS = [lt.Tool("myapp_status", "Report whether MyApp is ready.", "read",
                     lambda args: {"ok": True})]
    lt.serve("myapp-mcp", "1.0", TOOLS)  # never returns

Yours to keep: S5 (status is fast, opens no window, loads no model), S11 (no
internet, no secret, resources found from __file__ and never from $HOME), S12
(text from a file goes back in a data field, never worded as an instruction)
and S13. Import anything heavy inside the handler that needs it, so the hello
stays fast. Open your own app with /usr/bin/open, not as a child process: the
processes a handler starts are killed when the server is told to stop.

Launcher note. Start Python with -B: ["/usr/bin/python3", "-B", "/path/to/app.py",
"mcp"], or a first line "#!/usr/bin/python3 -B". Without it some Pythons write a
__pycache__ beside this file, and inside a signed app bundle that breaks the
signature. This file cannot stop its own bytecode from being written; only -B
can. (PYTHONDONTWRITEBYTECODE is no help: clients do not pass it on.) `serve`
turns bytecode off for everything imported later, and refuses to start inside a
bundle that Python would have written into.
"""

import contextlib
import json
import os
import queue
import re
import select
import signal
import sys
import threading

PROTOCOL = "2024-11-05"  # S1
MAX_TOOLS, LIST_BYTES = 16, 8192  # S3
DESCRIPTION_CHARS, MAX_PROPERTIES = 160, 4  # S4
TYPE_WORDS = {"string": "text", "integer": "a whole number", "number": "a number",
              "boolean": "true or false"}  # S4: the four types a parameter may have
PARAM_KEYS = {"type", "required", "enum", "description"}
RESULT_BYTES, DEFAULT_LIMIT, MAX_LIMIT = 16 * 1024, 5, 25  # S8
ERROR_CHARS = 300  # S9
SUMMARY_CHARS = 200  # one item of a catalog
EOF_GRACE_S = 1.0  # S10: a running tool may finish this long after stdin closes
REQUEST_BYTES = 64 * 1024  # one request line; a longer one is refused
EFFECTS = ("read", "new-file", "app")  # device and outbound never go in the small set
TOOL_NAME = re.compile(r"[a-z][a-z0-9]{1,23}_[a-z0-9_]+")  # <id>_<what it does>
EXTENSION = re.compile(r"\.[a-z0-9][a-z0-9.]{0,14}")
ABBREVIATIONS = re.compile(r"\b(?:e\.g|i\.e|vs|approx)\.", re.IGNORECASE)  # these end no sentence
SENTENCE_BREAK = re.compile(r"[.!?][\"')\]]*\s+\S|[\x00-\x1f\x7f-\x9f\u2028\u2029]")
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
_partials = set()  # new_file() folders whose output is still being written
_gate = threading.Lock()  # held while an output appears, and for good once the server stops


class ToolError(Exception):
    """Raise this in a handler. Its text is the one line the model reads (S9)."""


class Tool:
    """One tool: name, one sentence, effect, handler, and a flat dict of parameters.

    `params` maps a name to {"type", "required", "enum", "description"}; only "type"
    is needed. `handler` takes the checked arguments as a dict and returns a dict.
    A parameter named `limit` is a whole number from 1 to 25 and arrives as 5 when
    a call leaves it out (S8). `timeout_s`, `loads_model`, `launches_app` and
    `apple_events` go into the manifest. Mark every tool that sends an Apple event
    to another app with `apple_events=True` (S13): `local-apps check` never calls
    such a tool, because a first Apple event raises a permission dialog.
    """

    def __init__(self, name, description, effect, handler, params=None, timeout_s=None,
                 loads_model=False, launches_app=False, apple_events=False):
        self.name, self.description, self.effect, self.handler = name, description, effect, handler
        self.params = dict(params or {})
        self.timeout_s, self.loads_model, self.launches_app = timeout_s, loads_model, launches_app
        self.apple_events = apple_events

    def entry(self):
        """This tool as tools/list shows it: a flat, closed schema (S4) and the hints (S6)."""
        properties = {}
        for name, spec in self.params.items():
            properties[name] = {key: value for key, value in spec.items() if key != "required"}
            if name == "limit":
                properties[name].update(default=DEFAULT_LIMIT, minimum=1, maximum=MAX_LIMIT)
        schema = {"type": "object", "properties": properties, "additionalProperties": False}
        required = [name for name, spec in self.params.items() if spec.get("required")]
        if required:
            schema["required"] = required
        hints = {"readOnlyHint": self.effect == "read", "destructiveHint": False,
                 "openWorldHint": False}
        return {"name": self.name, "description": self.description, "inputSchema": schema,
                "annotations": hints}


def _is(value, kind):
    """True when a JSON value has the schema type `kind`. true and false are not numbers."""
    if kind == "string":
        return isinstance(value, str)
    if kind == "boolean" or isinstance(value, bool):
        return kind == "boolean" and isinstance(value, bool)
    if kind == "integer":
        return isinstance(value, int)
    return isinstance(value, (int, float)) and value == value and abs(value) != float("inf")


def _compact(value):
    """Compact JSON as UTF-8, the form every size limit is measured in. NaN is refused."""
    try:
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False,
                          allow_nan=False).encode("utf-8")
    except UnicodeEncodeError:  # half a character, as in a damaged file name: use \u escapes
        return json.dumps(value, separators=(",", ":"), allow_nan=False).encode("ascii")


def _line(text):
    """S9: the last line that says something, at most 300 characters."""
    lines = [" ".join(part.split()) for part in str(text).splitlines() if part.strip()]
    line = lines[-1] if lines else "the call failed"
    return line if len(line) <= ERROR_CHARS else line[:ERROR_CHARS - 3] + "..."


def _shown(value):
    """A word the caller sent, quoted, and short enough to leave room for the valid choices."""
    text = json.dumps(value)
    return text if len(text) <= 60 else text[:57] + "..."


def _tool_problems(tool):
    """S4, S7 and S8 for one tool, one line each."""
    name, text, params = tool.name, tool.description, tool.params
    if not isinstance(name, str) or not TOOL_NAME.fullmatch(name):
        return ["S4: tool name {!r} must match ^<id>_[a-z0-9_]+$".format(name)]
    found = []
    if (not isinstance(text, str) or not text.strip() or len(text) > DESCRIPTION_CHARS
            or SENTENCE_BREAK.search(ABBREVIATIONS.sub("", text))):
        found.append("S4: {} description must be one sentence of at most {} characters".format(
            name, DESCRIPTION_CHARS))
    if tool.effect not in EFFECTS or not callable(tool.handler):
        found.append("S4: {} needs a handler and an effect, one of: {}".format(
            name, ", ".join(EFFECTS)))
    if len(params) > MAX_PROPERTIES:
        found.append("S4: {} has {} parameters; the limit is {}".format(
            name, len(params), MAX_PROPERTIES))
    for key, spec in params.items():
        enum = spec.get("enum") if isinstance(spec, dict) else None
        if (not isinstance(spec, dict) or spec.get("type") not in TYPE_WORDS
                or set(spec) - PARAM_KEYS):
            found.append("S4: {}.{} needs a type ({}) and may hold only: {}".format(
                name, key, ", ".join(TYPE_WORDS), ", ".join(sorted(PARAM_KEYS))))
        elif "enum" in spec and not (isinstance(enum, list) and enum
                                     and all(_is(value, spec["type"]) for value in enum)):
            found.append("S4: {}.{} enum must be a non-empty list of {} values".format(
                name, key, spec["type"]))
        elif key == "limit" and spec["type"] != "integer":
            found.append("S8: {} limit must be of type integer".format(name))
    output = params.get("output")
    if tool.effect == "new-file" and not (isinstance(output, dict) and output.get("required")
                                          and output.get("type") == "string"):
        found.append("S7: {} has effect new-file, so it needs a required string parameter "
                     "named output".format(name))
    return found


def problems(tools):
    """The startup self-check: every way `tools` breaks S3 to S8, one line each. [] is good."""
    found = [] if 1 <= len(tools) <= MAX_TOOLS else [
        "S3: {} tools; the small set holds 1 to {}".format(len(tools), MAX_TOOLS)]
    for tool in tools:
        found += _tool_problems(tool)
    if found:
        return found
    names = [tool.name for tool in tools]
    ids = sorted({name.split("_")[0] for name in names})
    status = [tool for tool in tools if tool.name == ids[0] + "_status"]
    if len(ids) > 1 or len(set(names)) < len(names):
        found.append("S4: tool names must differ and share one app id; got: " + ", ".join(names))
    elif not status or status[0].effect != "read" or any(
            spec.get("required") for spec in status[0].params.values()):
        found.append("S5: {}_status must exist, have effect read and need no arguments".format(
            ids[0]))
    nbytes = len(_compact({"tools": [tool.entry() for tool in tools]}))
    if nbytes > LIST_BYTES:
        found.append("S3: tools/list is {:,} bytes; the limit is {:,}".format(nbytes, LIST_BYTES))
    return found


def _checked(tool, given):
    """The arguments of one call, or a ToolError that names the valid choices (S9)."""
    params = tool.params
    names = ", ".join(params) or "none"
    if not isinstance(given, dict):
        raise ToolError("the arguments must be a JSON object")
    values = {"limit": DEFAULT_LIMIT} if "limit" in params else {}
    values.update(given)
    for key, value in given.items():
        if key not in params:
            raise ToolError("unknown argument {}; valid arguments: {}".format(
                _shown(key), names))
        if params[key]["type"] == "integer" and isinstance(value, float) and value.is_integer():
            value = values[key] = int(value)  # 5.0 is a whole number, and some models write it so
        if not _is(value, params[key]["type"]):
            raise ToolError("{} must be {}".format(key, TYPE_WORDS[params[key]["type"]]))
        if "enum" in params[key] and value not in params[key]["enum"]:
            raise ToolError("{} must be one of: {}".format(
                key, ", ".join(str(choice) for choice in params[key]["enum"])))
        if key == "limit" and not 1 <= value <= MAX_LIMIT:
            raise ToolError("limit must be from 1 to {}".format(MAX_LIMIT))
    for key, spec in params.items():
        if spec.get("required") and key not in given:
            raise ToolError("missing argument {}; arguments: {}".format(key, names))
    return values


def _call(tool, given):
    """One call of a known tool: check the arguments, run the handler, shape the result."""
    try:
        values = _checked(tool, {} if given is None else given)
        if tool.effect == "new-file":  # S7: refused before any work is done
            values["output"] = _fresh(values["output"])
        result = tool.handler(values)
        if not isinstance(result, dict):
            raise ToolError("{} did not return a JSON object".format(tool.name))
        data = _compact(result)
        if len(data) > RESULT_BYTES:  # S8
            raise ToolError("the result is {:,} bytes; the limit is {:,}, so ask for less".format(
                len(data), RESULT_BYTES))
        long_list = _long_list(result)
        if long_list:
            raise ToolError("the result holds {1} items in {0}; a list never has more than "
                            "{2}".format(*long_list, MAX_LIMIT))
        text = data.decode("utf-8")
        return {"content": [{"type": "text", "text": text}], "structuredContent": json.loads(text)}
    except ToolError as error:
        line = str(error)
    except (Exception, SystemExit) as error:  # S9: the trace goes to stderr only
        import traceback
        traceback.print_exc()
        line = "{}: {}".format(type(error).__name__, error)
    return {"content": [{"type": "text", "text": _line(line)}], "isError": True}


def _long_list(value, where=""):
    """S8: the first list of more than 25 items, at any depth, as (where, length). None is good."""
    found = None
    if isinstance(value, dict):
        for key, item in value.items():
            found = found or _long_list(item, "{}.{}".format(where, key) if where else str(key))
    elif isinstance(value, (list, tuple)):
        if len(value) > MAX_LIMIT:
            return where or "the result", len(value)
        for item in value:
            found = found or _long_list(item, where)
    return found


def absolute(path, name="path"):
    """A path argument made absolute. A leading ~/ is the owner's real home, never $HOME (S11)."""
    if path.startswith("~/"):
        import pwd
        path = os.path.join(pwd.getpwuid(os.getuid()).pw_dir, path[2:])
    if not path.startswith("/") or ".." in path.split("/"):
        raise ToolError("{} must be an absolute path without ..".format(name))
    return os.path.normpath(path)


def _fresh(path):
    """S7: an output path made absolute. It must not exist yet, and its folder must."""
    path = absolute(path, "output")
    if os.path.lexists(path):
        raise ToolError("output already exists; choose a new name: " + path)
    if not os.path.isdir(os.path.dirname(path)):
        raise ToolError("the folder of output does not exist: " + os.path.dirname(path))
    return path


@contextlib.contextmanager
def new_file(path):
    """For a new-file tool: write to the temporary path this yields; it then becomes `path`.

        with new_file(args["output"]) as partial:
            with open(partial, "xb") as handle:
                handle.write(all_of_it)

    Refuses a path that exists (S7). The temporary path is the output's own name inside a
    folder that this call has just made beside it: private to you (mode 0700) and named at
    random, so no other program can have put a file or a link where you are about to write.
    The folder goes when the block ends, and when the server is told to stop (S10).
    """
    path = _fresh(path)
    folder = os.path.join(os.path.dirname(path), "local-apps-partial-" + os.urandom(8).hex())
    try:
        os.mkdir(folder, 0o700)  # fails when the name is taken: never a folder someone else made
    except OSError as error:
        raise ToolError("cannot write in the folder of output: {}".format(error.strerror or error))
    with _gate:
        _partials.add(folder)  # only now, so that what a stop removes is this call's own
    partial = os.path.join(folder, os.path.basename(path))
    try:
        yield partial
        if os.path.islink(partial) or not os.path.isfile(partial):
            raise ToolError("nothing was written to output")
        with _gate:  # closed once the server stops: a killed child's half file never appears
            try:
                os.link(partial, path)  # unlike a rename, a link never replaces a file
            except FileExistsError:
                raise ToolError("output already exists; choose a new name: " + path)
            except OSError:  # a volume without hard links
                _claim_and_move(partial, path)
    finally:
        _remove(folder)
        _partials.discard(folder)


def _claim_and_move(partial, path):
    """Without hard links: create `path`, which fails if it exists, then move the file over it."""
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
    except FileExistsError:
        raise ToolError("output already exists; choose a new name: " + path)
    except OSError as error:
        raise ToolError("cannot write output: {}".format(error.strerror or error))
    try:  # from here the file at `path` is this call's own, and empty
        os.replace(partial, path)
    except OSError as error:
        os.unlink(path)
        raise ToolError("cannot write output: {}".format(error.strerror or error))


def _remove(folder):
    """Remove a new_file folder and whatever the tool left in it."""
    import shutil
    shutil.rmtree(folder, ignore_errors=True)


def catalog_result(total, items):
    """The result of a catalog tool (SPEC, "Catalog tools"), or a ToolError naming what is wrong.

    `items` are dicts with name, path (absolute, or "" without a file), summary, kind (a
    file extension, or "" for an item without a file) and sha256 ("" when unknown); extra
    keys are kept. `total` counts every match, not only the items returned. A long summary
    is cut to 200 characters and a kind is put in lower case. Raise ToolError yourself when
    the catalog cannot be reached.
    """
    items = [dict(item) for item in items]
    if not _is(total, "integer") or total < len(items) or (total and not items):
        raise ToolError("catalog: total is {} for {} items; it must count every match".format(
            total, len(items)))
    if len(items) > MAX_LIMIT:
        raise ToolError("catalog: {} items; the limit is {}".format(len(items), MAX_LIMIT))
    for item in items:
        for key in ("name", "path", "summary", "kind", "sha256"):
            if not isinstance(item.get(key), str):
                raise ToolError("catalog: an item needs {} as text".format(key))
        text = " ".join(item["summary"].split())
        item["summary"] = text if len(text) <= SUMMARY_CHARS else text[:SUMMARY_CHARS - 3] + "..."
        item["kind"] = item["kind"].lower()
        if not item["name"].strip():
            raise ToolError("catalog: an item has an empty name")
        if item["path"] and not item["path"].startswith("/"):
            raise ToolError("catalog: the path of {} must be absolute or empty".format(
                _shown(item["name"])))
        if item["kind"] == "" and item["path"]:
            raise ToolError("catalog: the kind of {} may be empty only when its path is".format(
                _shown(item["name"])))
        if item["kind"] and not EXTENSION.fullmatch(item["kind"]):
            raise ToolError("catalog: the kind of {} must be a file extension such as .stl".format(
                _shown(item["name"])))
        if item["sha256"] and not re.fullmatch(r"[0-9a-f]{64}", item["sha256"]):
            raise ToolError("catalog: the sha256 of {} must be 64 hex digits or empty".format(
                _shown(item["name"])))
    return {"total": total, "items": items}


def _catalog_problems(tool):
    """The arguments every catalog tool has: query, limit, kind and at most one of its own."""
    if tool is None or tool.effect != "read":
        return ["catalog.tool must name one of the tools, with effect read"]
    wanted = {"query": ("string", True), "limit": ("integer", False), "kind": ("string", False)}
    for name, (kind, required) in wanted.items():
        spec = tool.params.get(name)
        if spec is None or spec["type"] != kind or bool(spec.get("required")) != required:
            return ["catalog: {} needs {} ({}, {})".format(
                tool.name, name, kind, "required" if required else "optional")]
    if any(spec.get("required") for name, spec in tool.params.items() if name not in wanted):
        return ["catalog: {} may add one argument of its own, and it must be optional".format(
            tool.name)]
    return []


def manifest(id, name, summary, kind, data, launcher, tools, *, identity, **extra):
    """The manifest of SPEC section 1 as a dict, built from the list that serve() gets.

    Print it as JSON for `<app> mcp --manifest`. `identity` is the text serve() reports.
    Optional fields (accepts, makes, catalog, reads, writes, bundle, ...) go in as keywords.
    When this code lives under the home folder, `reads` must list its folder.
    """
    found = problems(tools) or ["S4: {} must start with {}_".format(tool.name, id)
                                for tool in tools if not tool.name.startswith(id + "_")]
    if not found and "catalog" in extra:
        named = extra["catalog"].get("tool")
        found = _catalog_problems(next((tool for tool in tools if tool.name == named), None))
    if found:
        raise ValueError("local_tools: " + found[0])
    entries = []
    for tool in tools:
        flags = {"timeout_s": tool.timeout_s, "loads_model": tool.loads_model or None,
                 "launches_app": tool.launches_app or None,
                 "apple_events": tool.apple_events or None}
        entries.append(dict({"name": tool.name, "effect": tool.effect},
                            **{key: value for key, value in flags.items() if value is not None}))
    return dict(schema="local-app.v1", id=id, name=name, summary=summary, kind=kind, data=data,
                launcher=list(launcher), identity=identity, tools=entries, **extra)


def serve(identity, version, tools):
    """Serve `tools` on stdin and stdout until stdin closes or a signal says stop. Never returns.

    Call it from the main thread. Exits 0 after stdin closes and 128 + the signal number
    after a signal. When the self-check fails nothing is served: one line on stderr, exit 2.
    """
    tools = list(tools)
    found = problems(tools)
    if (".app/Contents/" in os.path.realpath(__file__) and not sys.dont_write_bytecode
            and sys.pycache_prefix is None):
        found.insert(0, "Python would write bytecode into this app bundle; start it with -B")
    if found:
        more = " (and {} more)".format(len(found) - 1) if len(found) > 1 else ""
        sys.stderr.write("local_tools: not serving {}: {}{}\n".format(identity, found[0], more))
        raise SystemExit(2)
    sys.dont_write_bytecode = True  # for what the handlers import
    for name in [name for name in os.environ if name.lower().endswith("_proxy")]:
        del os.environ[name]  # S11
    raise SystemExit(_Server(identity, version, tools).run())


class _Server:
    """Newline-delimited JSON-RPC 2.0 on stdio (S1). The main thread answers. A side thread
    reads stdin and is the one that stops the server, so a busy handler cannot hold it up."""

    def __init__(self, identity, version, tools):
        self.tools = {tool.name: tool for tool in tools}
        self.listing = {"tools": [tool.entry() for tool in tools]}
        self.hello = {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                      "serverInfo": {"name": identity, "version": str(version)}}
        self.lines = queue.Queue()  # request lines; None once stdin has closed
        self.done = threading.Event()  # set when the main thread has answered them all

    def run(self):
        # The protocol moves to private descriptors, so that a stray print() or a child
        # process writes to stderr and reads nothing, instead of breaking the stream.
        self.inp, self.out, null = os.dup(0), os.dup(1), os.open(os.devnull, os.O_RDONLY)
        os.dup2(null, 0)
        os.dup2(2, 1)
        self.wake, wake_writer = os.pipe()  # a stop signal puts its number in this pipe
        os.set_blocking(wake_writer, False)
        signal.set_wakeup_fd(wake_writer)
        for number in STOP_SIGNALS:
            signal.signal(number, lambda number, frame: None)
        threading.Thread(target=self.read, daemon=True).start()
        with contextlib.suppress(OSError):  # the client stopped reading
            for line in iter(self.lines.get, None):
                reply = self.answer(line)
                data = _compact(reply) + b"\n" if reply else b""
                while data:
                    data = data[os.write(self.out, data):]
        self.done.set()
        return 0

    def read(self):
        """The side thread: stdin cut into lines, and every way of stopping (S10)."""
        buffer = b""
        while True:
            if self.wake in select.select([self.inp, self.wake], [], [])[0]:
                number = os.read(self.wake, 1)[0]
                if number in STOP_SIGNALS:
                    _stop(128 + number)
                continue  # a signal that a handler asked for itself
            try:
                chunk = os.read(self.inp, 65536)
            except OSError:  # a stdin that cannot be read is a stdin that closed
                chunk = b""
            if not chunk:
                break
            *lines, buffer = (buffer + chunk).split(b"\n")
            for line in lines:
                self.lines.put(line)
            buffer = buffer[:REQUEST_BYTES + 1]  # enough to see that the line is too long
        self.lines.put(buffer)  # a last line may come without its newline
        self.lines.put(None)
        if not self.done.wait(EOF_GRACE_S):  # stdin closed and a tool is still running
            _stop(0)

    def answer(self, line):
        """The reply to one request line, or None for a notification or an empty line."""
        def error(code, text):
            return {"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": code, "message": _line(text)}}
        request_id = None
        if not line.strip():
            return None
        if len(line) > REQUEST_BYTES:
            return error(-32600, "a request is over {:,} bytes".format(REQUEST_BYTES))
        try:
            message = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):
            return error(-32700, "a request is not valid JSON")
        given_id = message.get("id") if isinstance(message, dict) else None
        if isinstance(given_id, (str, int)) and not isinstance(given_id, bool):
            request_id = given_id
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or not isinstance(message.get("method"), str)):
            return error(-32600, 'a request needs "jsonrpc": "2.0" and a method')
        if "id" not in message:
            return None  # a notification
        if request_id is None:
            return error(-32600, "the id of a request must be text or a whole number")
        method, params = message["method"], message.get("params")
        params = {} if params is None else params
        if method not in ("initialize", "ping", "tools/list", "tools/call"):
            return error(-32601, "unknown method " + _shown(method))
        if not isinstance(params, dict):
            return error(-32602, "params must be an object")
        result = {"initialize": self.hello, "ping": {}, "tools/list": self.listing}.get(method)
        if method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or name not in self.tools:  # S9: not an isError result
                return error(-32602, "unknown tool {}; valid tools: {}".format(
                    _shown(name), ", ".join(self.tools)))
            result = _call(self.tools[name], params.get("arguments"))
        return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _kill_children():
    """Kill every process below this one. Asks libproc: a sandbox may refuse setuid /bin/ps."""
    import ctypes
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    waiting = [os.getpid()]
    while waiting:
        parent, pids = waiting.pop(), (ctypes.c_int * 4096)()
        if parent != os.getpid():
            with contextlib.suppress(OSError):
                os.kill(parent, signal.SIGSTOP)  # so that it starts nothing after we looked
        waiting += pids[:max(libproc.proc_listchildpids(parent, pids, ctypes.sizeof(pids)), 0)]
        if parent != os.getpid():
            with contextlib.suppress(OSError):
                os.kill(parent, signal.SIGKILL)


def _stop(code):
    """S10: stop now. Child processes are killed and a partly written output is removed."""
    _gate.acquire(timeout=0.5)  # never released: from here on no output appears
    with contextlib.suppress(Exception):
        _kill_children()
    for folder in list(_partials):
        with contextlib.suppress(Exception):
            _remove(folder)
    os._exit(code)

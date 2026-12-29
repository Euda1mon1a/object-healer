"""object-healer: with no command, open the window. `heal` repairs meshes from the shell;
`fill` puts N copies of a Bambu Studio project's object on plate 1.

Exit status: 0 when every file healed, 1 when any failed, 2 for a usage or setup error.
"""
import argparse
import json
import sys
import zipfile
from pathlib import Path

from . import __version__, floaters
from .blender import (DEFAULT_TIMEOUT, SUPPORTED, BlenderNotFound, HealResult, find_blender,
                      heal_file)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="fettle" if Path(sys.argv[0]).stem == "fettle" else "object-healer",
        description="Repair meshes for 3D printing in headless Blender. "
                    "With no command, opens the drag-and-drop window.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    sub.add_parser("gui", help="open the drag-and-drop window (the default)")
    model = sub.add_parser("maquette-mesh", help="measure a model or save a full-size STL before repair")
    model.add_argument("source", type=Path, help="saved .maquette.zip, static GLB or motion GLB")
    model.add_argument("--frame", type=int, help="freeze this frame at 30 fps with Repoussé and Blender")
    model.add_argument("--maquette-mm", action="store_true",
                       help="static Maquette Finder GLB in mm, Z up. Default is standard glTF in metres, Y up")
    model.add_argument("--source-sha256", help="require an exact source digest from a previous inspection")
    model.add_argument("-o", "--output", type=Path, help="new .stl path. Omit to inspect without saving")
    paint = sub.add_parser("paint-map", help="inspect a reduced Maquette project or whole-face 3MF paint")
    paint.add_argument("project", type=Path, help="a .maquette.zip after Reduce Colors, or a painted .3mf")
    paint.add_argument("--compare", type=Path, help="verify a centered H2C plate, or compare two 3MF meshes")
    plate = sub.add_parser("maquette-plate", help="run Maquette’s local H2C test slice and review the saved paint")
    plate.add_argument("project", type=Path, help="a .maquette.zip saved after Reduce Colors")
    plate.add_argument("-o", "--output", type=Path, required=True, help="new folder for the editable 3MF and reports")
    heal = sub.add_parser(
        "heal", help="heal files from the command line",
        description="Repair topology and normals, then validate the saved closed mesh. "
                    f"Formats: {' '.join(SUPPORTED)}. Each IN is written to <name>_healed.<ext> "
                    "next to it unless -o names the output.",
    )
    heal.add_argument("inputs", nargs="+", metavar="IN", help="mesh file(s) to heal")
    heal.add_argument("-o", "--output", metavar="OUT",
                      help="output path for a single IN; its extension picks the format")
    heal.add_argument("--strip-floaters", action="store_true",
                      help="first remove pieces smaller than 5%% of the biggest piece "
                           "(scan debris); needs object-healer[scan]")
    heal.add_argument("--reproject-paint", action="store_true",
                      help="opt-in spatial / height-range transfer of Bambu paint_color "
                           "when topology changes or subdivided paint breaks exact provenance")
    heal.add_argument("--fix-bambu", action="store_true",
                      help="for Bambu .3mf projects, also refresh stale templates (0 reverts) "
                           "and upgrade tight tree supports to tree_hybrid in the same pass")
    heal.add_argument("--blender", metavar="PATH",
                      help="Blender executable (default: $BLENDER, then Blender.app, then PATH)")
    heal.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, metavar="SECONDS",
                      help=f"limit per file (default {DEFAULT_TIMEOUT})")
    fill = sub.add_parser(
        "fill", help="put N copies of a Bambu Studio project's object on plate 1",
        description="Copies are instances of the one object, packed in a grid inside the area "
                    "every nozzle reaches, with the prime tower moved to the back-right corner. "
                    "Refuses instead of spilling onto a second plate.",
    )
    fill.add_argument("input", nargs="?", metavar="IN",
                      help="saved 3mf (default: the project Bambu Studio opened last)")
    fill.add_argument("-n", "--count", type=int, required=True, help="copies wanted on plate 1")
    fill.add_argument("-o", "--output", metavar="OUT", help="default: <name>_x<N>.3mf beside IN")
    fill.add_argument("--gap", type=float, default=4.0, help="mm between parts (default 4)")
    fill.add_argument("--rotate", type=float, default=0.0, help="turn every copy this many degrees")
    fill.add_argument("--settings-from", metavar="3MF",
                      help="printer, process and filament settings from another project")
    fill.add_argument("--tower", choices=["corner", "keep"], default="corner",
                      help="prime tower to the back-right corner (default) or where it is")
    fill.add_argument("--tower-depth", type=float, metavar="MM",
                      help="depth kept clear for the tower (default: its width)")
    fill.add_argument("--any-nozzle", action="store_true",
                      help="also use areas only one nozzle reaches")
    fill.add_argument("--edge", type=float, default=3.0, help="mm kept clear at the bed edge")
    fill.add_argument("--printer", choices=("source", "h2c", "a1"), default=None,
                      help="target printer bed preset (source, h2c, or a1)")
    fill.add_argument("--h2c", action="store_true",
                      help="upgrade settings to Bambu Lab H2C 0.4 nozzle (330x320 mm dual-nozzle zone)")
    fill.add_argument("--a1", action="store_true",
                      help="upgrade settings to Bambu Lab A1 0.4 nozzle (256x256 mm single-nozzle bed)")
    fill.add_argument("--black-core", action="store_true",
                      help="inset an inner Black core modifier leaving only an outer color veneer")
    fill.add_argument("--core-extruder", metavar="SLOT",
                      help="filament slot for the inner core modifier (e.g. 2 or 4 for Black)")
    fill.add_argument("--veneer-mm", type=float, default=0.8, metavar="MM",
                      help="outer color veneer thickness in mm (default 0.8)")
    fill.add_argument("--dry-run", action="store_true", help="report the layout, write nothing")
    fill.add_argument("--open", action="store_true", help="open the result in Bambu Studio")
    fill.add_argument("--force", action="store_true", help="overwrite OUT if it exists")
    asm = sub.add_parser(
        "assemble", help="merge multi-object 3MF parts into 1 object or pack all onto plate 1",
        description="Assemble separate 3MF objects into one multi-part object on plate 1 "
                    "(--mode assemble) or pack all objects flat onto plate 1 (--mode one-plate).",
    )
    asm.add_argument("input", nargs="?", metavar="IN",
                     help="saved 3mf (default: the project Bambu Studio opened last)")
    asm.add_argument("-m", "--mode", choices=["assemble", "one-plate"], default="assemble",
                     help="assemble into 1 multi-part object (default) or pack flat on plate 1")
    asm.add_argument("-n", "--count", type=int, default=1,
                     help="copies of the assembled object wanted on plate 1 (default 1)")
    asm.add_argument("-o", "--output", metavar="OUT",
                     help="default: <name>_assembled.3mf or <name>_one_plate.3mf beside IN")
    asm.add_argument("--gap", type=float, default=4.0, help="mm between parts (default 4)")
    asm.add_argument("--rotate", type=float, default=0.0, help="turn this many degrees")
    asm.add_argument("--settings-from", metavar="3MF",
                     help="printer, process and filament settings from another project")
    asm.add_argument("--tower", choices=["corner", "keep"], default="corner",
                     help="prime tower to the back-right corner (default) or where it is")
    asm.add_argument("--tower-depth", type=float, metavar="MM",
                     help="depth kept clear for the tower (default: its width)")
    asm.add_argument("--any-nozzle", action="store_true",
                     help="also use areas only one nozzle reaches")
    asm.add_argument("--edge", type=float, default=3.0, help="mm kept clear at the bed edge")
    asm.add_argument("--printer", choices=("source", "h2c", "a1"), default=None,
                     help="target printer bed preset (source, h2c, or a1)")
    asm.add_argument("--h2c", action="store_true",
                     help="upgrade settings to Bambu Lab H2C 0.4 nozzle (330x320 mm dual-nozzle zone)")
    asm.add_argument("--a1", action="store_true",
                     help="upgrade settings to Bambu Lab A1 0.4 nozzle (256x256 mm single-nozzle bed)")
    asm.add_argument("--base-extruder", metavar="SLOT",
                     help="set stepped base/tier sections to this filament slot (e.g. 3 for Red)")
    asm.add_argument("--black-core", action="store_true",
                     help="inset an inner Black core modifier leaving only an outer color veneer")
    asm.add_argument("--core-extruder", metavar="SLOT",
                     help="filament slot for the inner core modifier (e.g. 2 or 4 for Black)")
    asm.add_argument("--veneer-mm", type=float, default=0.8, metavar="MM",
                     help="outer color veneer thickness in mm (default 0.8)")
    asm.add_argument("--dry-run", action="store_true", help="report the layout, write nothing")
    asm.add_argument("--open", action="store_true", help="open the result in Bambu Studio")
    asm.add_argument("--force", action="store_true", help="overwrite OUT if it exists")
    audit = sub.add_parser("audit-bambu", help="check which saved settings Studio may revert")
    inspect = sub.add_parser("inspect-bambu", help="check startup and nozzle in a saved native slice")
    prepare = sub.add_parser("prepare-bambu", help="build and check a separate editable Bambu project")
    for command in (audit, inspect, prepare):
        command.add_argument("input", type=Path, help="saved Bambu Studio 3MF")
        command.add_argument("--plate", type=int, default=1, help="plate number (starts at 1)")
        command.add_argument("--system-dir", type=Path, help="installed BBL system profiles directory")
    for command in (inspect, prepare):
        command.add_argument("--head", choices=("left", "right", "single", "both"), default=None,
                             help="expected physical head used on the selected plate "
                                  "(auto-selected as 'single' for single-nozzle printers like A1)")
        command.add_argument("--nozzle", type=float, help="required diameter in mm for a single head "
                             "(auto-selected from machine preset on single-nozzle printers; "
                             "optional common diameter when both H2C heads are expected)")
    prepare.add_argument("-o", "--output", type=Path, required=True, help="new editable .3mf")
    prepare.add_argument("--printer", choices=("a1", "h2c"), default=None,
                         help="target printer shortcut (a1 or h2c; resolves machine and default process)")
    prepare.add_argument("--a1", action="store_true",
                         help="target Bambu Lab A1 (uses --nozzle, default 0.4, and A1 default process)")
    prepare.add_argument("--h2c", action="store_true",
                         help="target Bambu Lab H2C (uses --nozzle, default 0.4, and H2C default process)")
    prepare.add_argument("--machine", help="installed machine preset name (optional with --printer/--a1/--h2c)")
    prepare.add_argument("--process", help="installed process preset name (optional with --printer/--a1/--h2c)")
    prepare.add_argument("--filament", help="replace all filament slots with this system preset "
                         "(default: retain each slot’s preset)")
    prepare.add_argument("--set", action="append", metavar="KEY=VALUE", type=override_pair,
                         help="process setting override (repeatable)")
    prepare.add_argument("--filament-set", action="append", metavar="KEY=VALUE", type=override_pair,
                         help="filament setting override (repeatable, applies to all slots)")
    prepare.add_argument("--orient", choices=("keep", "auto", "strength", "resolution", "balanced"),
                         default="keep", help="optional auto-orientation mode before slicing (default: keep)")
    prepare.add_argument("--prefer-face", choices=("auto", "-x", "+x", "-y", "+y", "-z", "+z"),
                         default="auto", help="tie-break face to place on Z=0 when top orientations tie")
    p_orient = sub.add_parser(
        "orient", help="analyze or auto-orient a .3mf, .stl, or .obj for bed contact, strength, or resolution",
    )
    p_orient.add_argument("input", type=Path, help="source .3mf, .stl, or .obj file")
    p_orient.add_argument("-o", "--output", type=Path, default=None,
                          help="write rotated copy to a new .3mf or .stl (omit for read-only analysis)")
    p_orient.add_argument("--mode", choices=("keep", "auto", "strength", "resolution", "balanced"),
                          default="auto", help="orientation mode (default: auto)")
    p_orient.add_argument("--prefer-face", choices=("auto", "-x", "+x", "-y", "+y", "-z", "+z"),
                          default="auto", help="tie-break face to place on Z=0 when top orientations tie")
    p_orient.add_argument("--process", default="", help="process preset name hint for auto mode")
    p_orient.add_argument("--plate", type=int, default=1, help="plate number for .3mf files (default 1)")
    p_orient.add_argument("--dry-run", action="store_true", help="analyze only; do not write output")
    p_orient.add_argument("--include-fasteners", action="store_true",
                          help="do not skip small flat fasteners/pins already seated on the bed")
    p_mcp = sub.add_parser("mcp", help="run zero-dependency stdio MCP server (--slice slm|full)")
    p_mcp.add_argument("--slice", choices=("full", "slm"), default="full",
                       help="tool schema slice: 'slm' (small set for local models) or 'full' (default)")
    p_mcp.add_argument("--print-config", action="store_true",
                       help="show MCP client configuration and shell commands")
    p_mcp.add_argument("--manifest", action="store_true",
                       help="print local-app.json, the file that announces the 'slm' tools to a local assistant")
    p_models = sub.add_parser("models", help="show model metadata from a configured local bridge")
    p_models.add_argument("--verify", action="store_true",
                          help="also verify backend /health loaded_model_verified and 40-char revision")
    p_models.add_argument("--json", action="store_true", help="emit JSON output")
    p_tool = sub.add_parser("tool", help="run one local tool and return compact JSON")
    t_sub = p_tool.add_subparsers(dest="tool_cmd", required=True)
    t_st = t_sub.add_parser("status", help="check Fettle, Blender, Bambu, Stomata, and local model")
    t_st.add_argument("--verify-model", action="store_true")
    t_fc = t_sub.add_parser("focus", help="read live Fettle GUI shared-attention focus (ui-focus.json)")
    t_fc.add_argument("--since-revision", type=int, default=None, metavar="N",
                      help="mark unchanged=true when current focus revision equals N")
    t_in = t_sub.add_parser("inspect", help="inspect mesh/3MF geometry and Bambu reverting settings")
    t_in.add_argument("path", nargs="?", default="focused", help="mesh or .3mf path (default: focused GUI file)")
    t_in.add_argument("--plate", type=int, default=1)
    t_fx = t_sub.add_parser("fix", help="heal mesh and/or quick-fix Bambu presets & overhangs into new file")
    t_fx.add_argument("path", nargs="?", default="focused", help="mesh or .3mf path (default: focused GUI file)")
    t_fx.add_argument("-o", "--output", default=None)
    t_fx.add_argument("--no-heal", action="store_true", help="skip Blender mesh heal (presets/overhangs only)")
    t_fx.add_argument("--no-bambu", action="store_true", help="skip Bambu preset/overhang quick-fix")
    t_fx.add_argument("--printer", choices=("source", "a1", "h2c"), default="source")
    t_fx.add_argument("--nozzle", type=float, default=None)
    t_fl = t_sub.add_parser("fill", help="plan (default dry-run) or write N copies on Plate 1")
    t_fl.add_argument("path", help=".3mf path")
    t_fl.add_argument("-n", "--count", type=int, default=1)
    t_fl.add_argument("-o", "--output", default=None)
    t_fl.add_argument("--gap", type=float, default=4.0)
    t_fl.add_argument("--rotate", type=float, default=0.0)
    t_fl.add_argument("--printer", choices=("source", "a1", "h2c"), default="source")
    t_fl.add_argument("--write", action="store_true", help="write filled .3mf (default is dry-run)")
    t_pr = t_sub.add_parser("preview", help="render a 3D/2.5D/2D PNG preview to a private 0600 file")
    t_pr.add_argument("path", help="mesh or .3mf path")
    t_pr.add_argument("--view", choices=("3d", "2.5d", "2d"), default="3d")
    t_pr.add_argument("--no-plate", action="store_true")
    t_pr.add_argument("--printer", choices=("source", "a1", "h2c"), default="source")
    return parser


def override_pair(value):
    key, equals, setting = value.partition("=")
    if not (equals and key.strip() and setting.strip()):
        raise argparse.ArgumentTypeError("expected KEY=VALUE")
    return key.strip(), setting.strip()


def _resolve_target_printer(args):
    printer = getattr(args, "printer", None)
    h2c = bool(getattr(args, "h2c", False))
    a1 = bool(getattr(args, "a1", False))
    if h2c and a1:
        raise ValueError("Cannot combine --h2c and --a1")
    if printer is not None:
        if h2c and printer != "h2c":
            raise ValueError(f"Cannot combine --printer {printer} with --h2c")
        if a1 and printer != "a1":
            raise ValueError(f"Cannot combine --printer {printer} with --a1")
        return printer
    if a1:
        return "a1"
    if h2c:
        return "h2c"
    return None


def _inspect_physical_map(path):
    try:
        with zipfile.ZipFile(path) as archive:
            cfg = json.loads(archive.read("Metadata/project_settings.config"))
        return [int(v) for v in cfg.get("physical_extruder_map", [])]
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile):
        return []


def bambu_command(args):
    from .bambu_checks import DEFAULT_SYSTEM_DIR, audit_project, inspect_slice
    from .bambu_prepare import prepare_project
    from .bambu_profiles import a1_machine_name, h2c_machine_name, machine_info

    system = args.system_dir or DEFAULT_SYSTEM_DIR
    try:
        if args.plate < 1:
            raise ValueError("plate numbers start at 1")
        if args.command == "audit-bambu":
            report = audit_project(args.input, system, args.plate)
            passed = report["gui_parity_passed"]
        elif args.command == "inspect-bambu":
            head = args.head
            nozzle = args.nozzle
            if head is None:
                physical = _inspect_physical_map(args.input)
                if physical == [0]:
                    head = "single"
                elif physical:
                    raise ValueError("--head is required when inspecting a dual-head slice "
                                     "(choose left, right, or both)")
            if head in ("left", "right") and nozzle is None:
                raise ValueError("--nozzle is required when checking a single head")
            report = inspect_slice(args.input, system, args.plate, head, nozzle)
            passed = True
        else:
            printer = _resolve_target_printer(args)
            machine = args.machine
            if printer == "a1":
                if not machine:
                    machine = a1_machine_name(args.nozzle if args.nozzle is not None else "0.4")
            elif printer == "h2c":
                if not machine:
                    machine = h2c_machine_name(args.nozzle if args.nozzle is not None else "0.4")
            elif not machine:
                raise ValueError("Supply --machine or --printer/--a1/--h2c")

            info = None
            try:
                info = machine_info(system, machine)
            except ValueError:
                if printer is not None or not args.process:
                    raise
            if printer == "a1" and info is not None and info["printer_model"] != "Bambu Lab A1":
                raise ValueError(f"--a1 conflicts with --machine {machine!r}")
            if printer == "h2c" and info is not None and info["printer_model"] != "Bambu Lab H2C":
                raise ValueError(f"--h2c conflicts with --machine {machine!r}")

            process = args.process
            if not process:
                if printer is not None and info and info["default_print_profile"]:
                    process = info["default_print_profile"]
                else:
                    raise ValueError("--process is required")

            head = args.head
            nozzle = args.nozzle
            if info is not None and info["heads"] == ["single"]:
                if head is None:
                    head = "single"
                elif head != "single":
                    raise ValueError(f"{machine} is a single-nozzle printer; use --head single or omit --head")
                if nozzle is None and len(info["nozzle_diameters"]) == 1:
                    nozzle = info["nozzle_diameters"][0]
            else:
                if head is None:
                    raise ValueError("--head is required for dual-head printers (choose left, right, or both)")
                if head != "both" and nozzle is None:
                    raise ValueError("--nozzle is required when checking a single head")

            report = prepare_project(
                args.input, args.output, machine=machine, process=process,
                filament=args.filament, head=head, nozzle=nozzle, plate=args.plate,
                process_overrides=dict(args.set or []), filament_overrides=dict(args.filament_set or []),
                orient_mode=args.orient, prefer_bed_face=args.prefer_face,
                system_dir=system,
            )
            passed = True
    except Exception as exc:
        print(json.dumps({"file": str(args.input), "plate": args.plate, "error": str(exc)}),
              file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 0 if passed else 1


def mcp_command(args):
    from . import mcp_server
    if args.print_config:
        print(json.dumps(mcp_server.client_config_snippet(), indent=2))
        return 0
    if args.manifest:
        from . import small_set
        print(json.dumps(small_set.manifest(), indent=2))
        return 0
    if args.slice == "slm":
        from . import small_set
        small_set.serve()  # never returns
    return mcp_server.serve_mcp_stdio()


def models_command(args):
    from . import local_model
    doc = local_model.list_model_choices()
    if args.verify and doc["fettle_default"].get("reachable"):
        doc["fettle_default"] = local_model.resolve_model_default(verify_health=True)
    if args.json:
        print(json.dumps(doc, indent=2))
        return 0 if doc["ok"] else 1
    fd = doc["fettle_default"]
    sel = fd.get("selection") or {}
    if not fd.get("reachable"):
        print(f"Fettle local model: unavailable ({fd.get('error')})")
        return 1
    rev = str(sel.get("revision") or "")[:12]
    hv = f"  health={'verified' if fd.get('health_verified') else 'unverified'}" if args.verify else ""
    print(f"Fettle ({fd.get('app')}): {sel.get('label') or sel.get('model')} [{sel.get('id')}] "
          f"(source={fd.get('source')}, rev={rev}){hv}")
    print(f"Router URL: {fd.get('router_url')}")
    if doc["installed_choices"]:
        print("Installed local choices:")
        for c in doc["installed_choices"]:
            mark = "*" if c.get("id") == sel.get("id") else " "
            print(f"  {mark} {c.get('id')}: {c.get('label')} ({c.get('url')}, rev={c.get('revision')})")
    return 0


def tool_command(args):
    from . import mcp_server
    try:
        if args.tool_cmd == "status":
            res = mcp_server.call_tool("fettle_status", {"verify_model": args.verify_model})
        elif args.tool_cmd == "focus":
            call_args = {}
            if args.since_revision is not None:
                call_args["since_revision"] = args.since_revision
            res = mcp_server.call_tool("fettle_what_is_this", call_args)
        elif args.tool_cmd == "inspect":
            res = mcp_server.call_tool("fettle_inspect", {"path": args.path, "plate": args.plate})
        elif args.tool_cmd == "fix":
            res = mcp_server.call_tool("fettle_fix", {
                "path": args.path, "output": args.output,
                "heal_mesh": not args.no_heal, "fix_bambu": not args.no_bambu,
                "printer": args.printer, "nozzle": args.nozzle,
            })
        elif args.tool_cmd == "fill":
            res = mcp_server.call_tool("fettle_fill_plate", {
                "path": args.path, "count": args.count, "output": args.output,
                "gap": args.gap, "rotate": args.rotate, "printer": args.printer,
                "dry_run": not args.write,
            })
        elif args.tool_cmd == "preview":
            res = mcp_server.call_tool("fettle_preview_render", {
                "path": args.path, "view": args.view,
                "plate_mode": not args.no_plate, "printer": args.printer,
            })
        else:
            raise ValueError(f"Unknown tool subcommand: {args.tool_cmd}")
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2), file=sys.stderr)
        return 1
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok", True) else 1


def orient_command(args):
    from .orient import analyze_project_orientation, orient_3mf, orient_stl
    try:
        if args.plate < 1:
            raise ValueError("plate numbers start at 1")
        src = args.input.expanduser()
        skip_fasteners = not args.include_fasteners
        if args.dry_run or args.output is None:
            report = analyze_project_orientation(
                src, mode=args.mode, prefer_bed_face=args.prefer_face,
                process_name=args.process, plate=args.plate,
                skip_flat_fasteners=skip_fasteners,
            )
        elif src.suffix.lower() == ".3mf":
            report = orient_3mf(
                src, args.output, mode=args.mode, prefer_bed_face=args.prefer_face,
                process_name=args.process, plate=args.plate,
                skip_flat_fasteners=skip_fasteners,
            )
        elif src.suffix.lower() == ".stl":
            report = orient_stl(
                src, args.output, mode=args.mode, prefer_bed_face=args.prefer_face,
                process_name=args.process,
            )
        else:
            raise ValueError(f"Writing rotated output supports .3mf and .stl (got {src.suffix})")
    except Exception as exc:
        print(json.dumps({"file": str(args.input), "error": str(exc)}, indent=2), file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 0


def _normalize_signed_face_args(argv):
    """Rewrite `--prefer-face -x` -> `--prefer-face=-x` so argparse accepts negative faces."""
    items = list(sys.argv[1:] if argv is None else argv)
    out = []
    i = 0
    signed_faces = {"-x", "-y", "-z", "+x", "+y", "+z"}
    while i < len(items):
        tok = items[i]
        if tok == "--prefer-face" and i + 1 < len(items) and items[i + 1].strip().lower() in signed_faces:
            out.append(f"--prefer-face={items[i + 1].strip().lower()}")
            i += 2
            continue
        out.append(tok)
        i += 1
    return out


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(_normalize_signed_face_args(argv))
    if args.command in (None, "gui"):
        from .gui import run_gui
        return run_gui()
    if args.command == "maquette-mesh":
        from .maquette_mesh import convert
        try:
            result = convert(args.source, args.output, expected=args.source_sha256,
                             frame=args.frame, maquette_mm=args.maquette_mm)
        except (ValueError, OSError) as exc:
            print(f"Cannot import this model. {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, indent=2, allow_nan=False))
        return 0
    if args.command == "maquette-plate":
        import subprocess
        from .maquette_plate import prepare
        try:
            result = prepare(args.project, args.output)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"Cannot build the Maquette plate. {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, indent=2, allow_nan=False))
        return 0
    if args.command == "paint-map":
        from . import face_paint, three_mf
        try:
            report = face_paint.check(args.project, args.compare)
        except (OSError, ValueError, three_mf.Refused) as exc:
            print(f"Cannot inspect paint. {exc}", file=sys.stderr)
            return 2
        print(json.dumps(report, indent=2, allow_nan=False))
        return 0 if report.get("same_painted_geometry", report.get("complete")) else 1
    if args.command == "mcp":
        return mcp_command(args)
    if args.command == "models":
        return models_command(args)
    if args.command == "tool":
        return tool_command(args)
    if args.command == "orient":
        return orient_command(args)
    if args.command in ("prepare-bambu", "audit-bambu", "inspect-bambu"):
        return bambu_command(args)
    if args.command == "fill":
        return fill_command(args)
    if args.command == "assemble":
        return assemble_command(args)

    if args.output and len(args.inputs) > 1:
        parser.error("-o/--output takes a single IN")
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    if args.strip_floaters and not floaters.available():
        print(f"object-healer: error: {floaters.MISSING_EXTRA}", file=sys.stderr)
        return 2
    try:
        blender = find_blender({"BLENDER": args.blender} if args.blender else None)
    except BlenderNotFound as e:
        print(f"object-healer: error: {e}", file=sys.stderr)
        return 2

    failed = 0
    for src in args.inputs:
        try:
            heal_kwargs = dict(blender=blender, strip_floaters=args.strip_floaters,
                               timeout=args.timeout)
            if args.reproject_paint:
                heal_kwargs["reproject_paint"] = True
            if args.fix_bambu:
                heal_kwargs["fix_bambu"] = True
            r = heal_file(src, args.output, **heal_kwargs)
        except Exception as e:  # one bad file must not stop the rest of the batch
            r = HealResult(False, src, reason=f"unexpected error: {type(e).__name__}: {e}")
        if r.ok:
            extra = f"; removed {r.floaters_removed} floating piece(s)" if r.floaters_removed else ""
            print(f"healed {src} -> {r.output} ({r.vertices:,} vertices, {r.faces:,} faces{extra})")
            for note in r.notes or []:
                print(f"  {note}")
        else:
            failed += 1
            print(f"failed {src}: {r.reason}", file=sys.stderr)
    return 1 if failed else 0


def fill_command(args):
    from . import core_veneer as cv
    from . import plate_fill as pf
    try:
        printer = _resolve_target_printer(args)
    except ValueError as e:
        print(f"object-healer: error: {e}", file=sys.stderr)
        return 2
    src = Path(args.input).expanduser() if args.input else pf.recent_project()
    if src is None:
        print("object-healer: error: name a 3mf; Bambu Studio has no recent project",
              file=sys.stderr)
        return 2
    try:
        if src.suffix.lower() in (".stl", ".obj"):
            src = cv.wrap_mesh_as_3mf(src)
        settings = pf.read_settings(args.settings_from) if args.settings_from else None
        plan = pf.Plan(src, settings)
        core_ext = args.core_extruder or ("black" if args.black_core else None)
        layout_kwargs = dict(core_extruder=core_ext, veneer_mm=args.veneer_mm)
        if printer is not None:
            layout_kwargs["printer"] = printer
        lay = plan.layout(args.count, args.gap, args.rotate, args.edge, args.tower,
                          args.tower_depth, args.any_nozzle, **layout_kwargs)
        print(f"{src.name}: {plan.name} on {plan.printer}")
        print(lay.summary())
        if not lay.fits:
            return 1
        if args.dry_run:
            return 0
        out = plan.write(lay, args.output or plan.default_output(args.count), force=args.force)
        print(f"wrote {out}")
        if args.open:
            pf.open_in_bambu(out)
    except (pf.FillError, OSError, KeyError, ValueError, zipfile.BadZipFile, RecursionError) as e:
        print(f"object-healer: error: {e}", file=sys.stderr)
        return 1
    return 0


def assemble_command(args):
    from . import assemble as asm
    from . import core_veneer as cv
    from . import plate_fill as pf
    try:
        printer = _resolve_target_printer(args)
    except ValueError as e:
        print(f"object-healer: error: {e}", file=sys.stderr)
        return 2
    src = Path(args.input).expanduser() if args.input else pf.recent_project()
    if src is None:
        print("object-healer: error: name a 3mf; Bambu Studio has no recent project",
              file=sys.stderr)
        return 2
    try:
        if src.suffix.lower() in (".stl", ".obj"):
            src = cv.wrap_mesh_as_3mf(src)
        settings = pf.read_settings(args.settings_from) if args.settings_from else None
        plan = asm.MultiPlan(src, settings)
        core_ext = args.core_extruder or ("black" if args.black_core else None)
        layout_kwargs = dict(h2c=(printer == "h2c" or bool(args.h2c)),
                             base_extruder=args.base_extruder, core_extruder=core_ext,
                             veneer_mm=args.veneer_mm)
        if printer is not None:
            layout_kwargs["printer"] = printer
        lay = plan.layout(args.mode, args.count, args.gap, args.rotate, args.edge, args.tower,
                          args.tower_depth, args.any_nozzle, **layout_kwargs)
        print(f"{src.name}: {plan.name} on {plan.printer}")
        print(lay.summary())
        if not lay.fits:
            return 1
        if args.dry_run:
            return 0
        out = plan.write(lay, args.output or plan.default_output(args.mode, args.count),
                         force=args.force)
        print(f"wrote {out}")
        if args.open:
            pf.open_in_bambu(out)
    except (pf.FillError, OSError, KeyError, ValueError, zipfile.BadZipFile, RecursionError) as e:
        print(f"object-healer: error: {e}", file=sys.stderr)
        return 1
    return 0

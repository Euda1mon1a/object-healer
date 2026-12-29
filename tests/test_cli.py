import pytest

from object_healer import __version__, cli, floaters
from object_healer.blender import BlenderNotFound, HealResult


@pytest.fixture
def fake_blender(monkeypatch):
    monkeypatch.setattr(cli, "find_blender", lambda env=None: "/bin/blender")


@pytest.mark.parametrize(("script", "name"), [
    ("/bin/fettle", "fettle"),
    ("/bin/object-healer", "object-healer"),
    ("__main__.py", "object-healer"),
])
def test_version(monkeypatch, capsys, script, name):
    monkeypatch.setattr("sys.argv", [script, "--version"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 0
    assert capsys.readouterr().out.strip() == f"{name} {__version__}"


@pytest.mark.parametrize("argv", [[], ["gui"]])
def test_no_command_opens_the_window(monkeypatch, argv):
    import object_healer.gui as gui
    monkeypatch.setattr(gui, "run_gui", lambda: 0)
    assert cli.main(argv) == 0


def test_output_needs_a_single_input(fake_blender, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["heal", "a.stl", "b.stl", "-o", "c.stl"])
    assert e.value.code == 2
    assert "single IN" in capsys.readouterr().err


def test_timeout_must_be_positive(fake_blender):
    with pytest.raises(SystemExit) as e:
        cli.main(["heal", "a.stl", "--timeout", "0"])
    assert e.value.code == 2


def test_strip_floaters_without_the_extra(monkeypatch, fake_blender, capsys):
    monkeypatch.setattr(floaters, "available", lambda: False)
    assert cli.main(["heal", "--strip-floaters", "a.ply"]) == 2
    assert "object-healer[scan]" in capsys.readouterr().err


def test_no_blender(monkeypatch, capsys):
    def missing(env=None):
        raise BlenderNotFound("Blender was not found.")
    monkeypatch.setattr(cli, "find_blender", missing)
    assert cli.main(["heal", "a.stl"]) == 2
    assert "Blender was not found" in capsys.readouterr().err


def test_blender_flag_is_checked(tmp_path, capsys):
    assert cli.main(["heal", "a.stl", "--blender", str(tmp_path / "nope")]) == 2
    assert "is not an executable file" in capsys.readouterr().err


def test_heal_reports_each_file_and_exit_status(monkeypatch, fake_blender, capsys):
    calls = []

    def fake_heal(src, dst, *, blender, strip_floaters, timeout):
        calls.append((src, dst, blender, strip_floaters, timeout))
        if src == "bad.stl":
            return HealResult(False, src, reason="no mesh in the file")
        return HealResult(True, src, "/out/" + src, 1234, 2000, floaters_removed=2)

    monkeypatch.setattr(cli, "heal_file", fake_heal)
    assert cli.main(["heal", "good.stl", "bad.stl", "--timeout", "9"]) == 1
    out, err = capsys.readouterr()
    assert "healed good.stl -> /out/good.stl (1,234 vertices, 2,000 faces; removed 2" in out
    assert "failed bad.stl: no mesh in the file" in err
    assert calls[0] == ("good.stl", None, "/bin/blender", False, 9.0)


def test_heal_all_good_is_zero(monkeypatch, fake_blender):
    monkeypatch.setattr(cli, "heal_file",
                        lambda src, dst, **kw: HealResult(True, src, "x_healed.stl", 8, 12))
    assert cli.main(["heal", "x.stl", "-o", "y.stl"]) == 0


def test_fill_and_assemble_printer_flags_and_conflicts(tmp_path, monkeypatch, capsys):
    import object_healer.assemble as asm
    import object_healer.plate_fill as pf

    fake_3mf = tmp_path / "part.3mf"
    fake_3mf.write_bytes(b"")
    fill_calls = []
    asm_calls = []

    class FakeLayout:
        fits = True

        def summary(self):
            return "1 placed"

    class FakePlan:
        name = "Part"
        printer = "Test"

        def __init__(self, src, settings=None):
            pass

        def layout(self, *args, **kwargs):
            fill_calls.append(kwargs)
            return FakeLayout()

        def default_output(self, count):
            return tmp_path / "out.3mf"

        def write(self, lay, out, force=False):
            return out

    class FakeMultiPlan:
        name = "Kit"
        printer = "Test"

        def __init__(self, src, settings=None):
            pass

        def layout(self, *args, **kwargs):
            asm_calls.append(kwargs)
            return FakeLayout()

        def default_output(self, mode, count):
            return tmp_path / "out_asm.3mf"

        def write(self, lay, out, force=False):
            return out

    monkeypatch.setattr(pf, "Plan", FakePlan)
    monkeypatch.setattr(asm, "MultiPlan", FakeMultiPlan)

    assert cli.main(["fill", str(fake_3mf), "-n", "1", "--a1", "--dry-run"]) == 0
    assert fill_calls[-1]["printer"] == "a1"
    assert cli.main(["fill", str(fake_3mf), "-n", "1", "--printer", "h2c", "--dry-run"]) == 0
    assert fill_calls[-1]["printer"] == "h2c"
    assert cli.main(["fill", str(fake_3mf), "-n", "1", "--h2c", "--a1", "--dry-run"]) == 2
    assert "Cannot combine" in capsys.readouterr().err

    assert cli.main(["assemble", str(fake_3mf), "--a1", "--dry-run"]) == 0
    assert asm_calls[-1]["printer"] == "a1"
    assert asm_calls[-1]["h2c"] is False
    assert cli.main(["assemble", str(fake_3mf), "--h2c", "--dry-run"]) == 0
    assert asm_calls[-1]["printer"] == "h2c"
    assert asm_calls[-1]["h2c"] is True
    assert cli.main(["assemble", str(fake_3mf), "--printer", "source", "--dry-run"]) == 0
    assert asm_calls[-1]["printer"] == "source"
    assert asm_calls[-1]["h2c"] is False
    assert cli.main(["assemble", str(fake_3mf), "--printer", "a1", "--h2c", "--dry-run"]) == 2
    assert "Cannot combine" in capsys.readouterr().err


def test_prepare_and_inspect_bambu_cli_a1_and_h2c(tmp_path, monkeypatch, capsys):
    import json
    import zipfile
    from object_healer import bambu_checks, bambu_prepare

    sys_dir = tmp_path / "BBL"
    (sys_dir / "machine").mkdir(parents=True)
    for nozzle, proc in (("0.4", "0.20mm Standard @BBL A1"), ("0.6", "0.30mm Strength @BBL A1 0.6 nozzle")):
        (sys_dir / "machine" / f"Bambu Lab A1 {nozzle} nozzle.json").write_text(json.dumps({
            "type": "machine",
            "name": f"Bambu Lab A1 {nozzle} nozzle",
            "instantiation": "true",
            "printer_model": "Bambu Lab A1",
            "printer_variant": nozzle,
            "physical_extruder_map": ["0"],
            "nozzle_diameter": [nozzle],
            "default_print_profile": proc,
        }))
    (sys_dir / "machine" / "Bambu Lab H2C 0.4 nozzle.json").write_text(json.dumps({
        "type": "machine",
        "name": "Bambu Lab H2C 0.4 nozzle",
        "instantiation": "true",
        "printer_model": "Bambu Lab H2C",
        "printer_variant": "0.4",
        "physical_extruder_map": ["1", "0"],
        "nozzle_diameter": ["0.4", "0.4"],
        "default_print_profile": "0.20mm Standard @BBL H2C",
    }))

    prep_calls = []
    inspect_calls = []

    def fake_prepare(src, out, **kw):
        prep_calls.append(kw)
        return {"output": str(out), "plate": kw["plate"]}

    def fake_inspect(path, system, plate, head, nozzle):
        inspect_calls.append((head, nozzle))
        return {"plate": plate, "used_nozzles": [{"head": head, "nozzle_mm": nozzle or 0.4}]}

    monkeypatch.setattr(bambu_prepare, "prepare_project", fake_prepare)
    monkeypatch.setattr(bambu_checks, "inspect_slice", fake_inspect)

    src = tmp_path / "in.3mf"
    out = tmp_path / "out.3mf"
    src.write_bytes(b"")

    # --a1 shortcut picks A1 0.4, default process, head=single, nozzle=0.4.
    assert cli.main(["prepare-bambu", str(src), "-o", str(out), "--a1", "--system-dir", str(sys_dir)]) == 0
    assert prep_calls[-1]["machine"] == "Bambu Lab A1 0.4 nozzle"
    assert prep_calls[-1]["process"] == "0.20mm Standard @BBL A1"
    assert (prep_calls[-1]["head"], prep_calls[-1]["nozzle"]) == ("single", 0.4)

    # --printer a1 --nozzle 0.6 picks A1 0.6 and its default process.
    assert cli.main(["prepare-bambu", str(src), "-o", str(out), "--printer", "a1", "--nozzle", "0.6",
                     "--system-dir", str(sys_dir)]) == 0
    assert prep_calls[-1]["machine"] == "Bambu Lab A1 0.6 nozzle"
    assert prep_calls[-1]["process"] == "0.30mm Strength @BBL A1 0.6 nozzle"
    assert (prep_calls[-1]["head"], prep_calls[-1]["nozzle"]) == ("single", 0.6)

    # Explicit A1 --machine + --process works with --head omitted.
    assert cli.main(["prepare-bambu", str(src), "-o", str(out), "--machine", "Bambu Lab A1 0.4 nozzle",
                     "--process", "0.20mm Standard @BBL A1", "--system-dir", str(sys_dir)]) == 0
    assert (prep_calls[-1]["head"], prep_calls[-1]["nozzle"]) == ("single", 0.4)

    # Dual-head H2C still requires --head and --nozzle (unless --head both).
    capsys.readouterr()
    assert cli.main(["prepare-bambu", str(src), "-o", str(out), "--h2c", "--system-dir", str(sys_dir)]) == 1
    assert "--head is required" in capsys.readouterr().err
    assert cli.main(["prepare-bambu", str(src), "-o", str(out), "--h2c", "--head", "right",
                     "--system-dir", str(sys_dir)]) == 1
    assert "--nozzle is required" in capsys.readouterr().err
    assert cli.main(["prepare-bambu", str(src), "-o", str(out), "--h2c", "--head", "both",
                     "--system-dir", str(sys_dir)]) == 0
    assert (prep_calls[-1]["head"], prep_calls[-1]["nozzle"]) == ("both", None)

    # inspect-bambu auto-infers single head for A1 slices and still requires --head for H2C slices.
    a1_slice = tmp_path / "a1.gcode.3mf"
    with zipfile.ZipFile(a1_slice, "w") as z:
        z.writestr("Metadata/project_settings.config", json.dumps({"physical_extruder_map": ["0"]}))
    assert cli.main(["inspect-bambu", str(a1_slice), "--system-dir", str(sys_dir)]) == 0
    assert inspect_calls[-1] == ("single", None)

    h2c_slice = tmp_path / "h2c.gcode.3mf"
    with zipfile.ZipFile(h2c_slice, "w") as z:
        z.writestr("Metadata/project_settings.config", json.dumps({"physical_extruder_map": ["1", "0"]}))
    capsys.readouterr()
    assert cli.main(["inspect-bambu", str(h2c_slice), "--system-dir", str(sys_dir)]) == 1
    assert "--head is required" in capsys.readouterr().err

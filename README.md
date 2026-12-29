<p align="center"><img src="https://raw.githubusercontent.com/Euda1mon1a/object-healer/v0.2.1/docs/icon/icon-256.png" width="112" alt="Fettle"></p>

# Fettle

Fettle repairs meshes for 3D printing. Drop an STL into **Heal mesh** to see the open
edges, write a repaired copy, and compare the two models. For a Bambu Studio project,
Fettle can also check the plate, inspect painted faces, and arrange copies.

## Install Fettle

The [PyPI package](https://pypi.org/project/object-healer/) is **`object-healer`**.
Version 0.2.0 adds the workbench. Both `fettle` and `object-healer` launch it.
The package named `fettle` on PyPI is a different project.

To try the command without replacing an existing launcher, use
[uv](https://docs.astral.sh/uv/guides/tools/) and name the package explicitly.

```sh
uvx --from object-healer fettle --version
uvx --from object-healer fettle tool inspect part.stl
```

For a persistent install, use `uv tool install object-healer`. If you installed
the earlier command with uv, run `uv tool upgrade object-healer`. For an
installation pinned to a specific release, use `uv tool install object-healer@latest`
to move to the current release. In a Python
virtual environment you can use `python -m pip install --upgrade object-healer`.
Check `fettle --version` and `object-healer --version` after updating. If they
differ, check `command -v fettle` for a separate app launcher.

For scan cleanup or the manifold repair fallback, install the extras with
`uv tool install 'object-healer[scan,manifold]'`. Blender and Bambu Studio
are separate applications.

On Apple silicon, the [Homebrew tap](https://github.com/Euda1mon1a/homebrew-tap)
packages both commands with the manifold tools. Use one installation method
so the shell can find the intended launcher.

```sh
brew install euda1mon1a/tap/object-healer
fettle --version
```

## Try one mesh

Use a copy of a small part with a known defect. Install Blender 4 or later for repair.
Fettle checks `BLENDER`, the standard macOS application locations and then your path.
Fettle needs Python 3.10 or later. Run `fettle` to open the window.

In **Heal mesh**, add the file and select **Heal & Fix**. Inspect the result before slicing.
Filling a hole can close an opening the part needs. A closed mesh can still be too thin,
the wrong size, or resting on the wrong face.

For a terminal session, substitute your own paths and use a fresh output name.

```sh
fettle tool inspect part.stl
fettle heal part.stl -o repaired.stl
fettle tool inspect repaired.stl
```

Check dimensions, triangle counts and open edges on both files. For a difficult
repair, keep the original so you can try another approach. `--blender PATH` selects a
Blender executable and `--timeout SECONDS` changes the 300-second per-file limit.
The heal command exits with 0 for success, 1 for a failed part and 2 for setup or usage errors.

## Working with a project

| Task | What to use | What to keep |
| --- | --- | --- |
| Repair a surface | **Heal mesh** or `fettle heal` | Original and repaired files. STL discards color. |
| Remove scan debris | `fettle heal --strip-floaters scan.ply` with the `scan` extra | The scan. Small disconnected pieces can be intentional. |
| Position copies | **Fill plate** or `fettle fill --help` | The saved 3MF and a separate output. Check the nozzle and exclusion areas. |
| Check printer settings | **Prepare for Bambu** or `fettle audit-bambu --help` | An editable copy. Reopen in Bambu Studio, reslice and review the toolpaths. |
| Inspect paint | `fettle paint-map Painted.3mf` | The original project with its assignments and filament slots. |
| Measure a placed part | `fettle maquette-mesh Part.maquette.zip` | The project with the placed mesh and manifest. Omit `-o` to measure only. |

Inspect the result of debris removal before accepting it.
The Bambu tools that run a slice need a compatible
local Bambu Studio installation. Printer profiles in this repository are starting
points for inspection.

### Reading Maquette files

An STL is enough for routine repair. A saved Maquette project with a binary placed STL
can also be opened for geometry without installing Maquette. Advanced workflows need
separate macOS applications. These tools are optional and are not bundled here.

- [Measure a model or freeze a frame](https://github.com/Euda1mon1a/object-healer/blob/v0.2.1/docs/maquette-models.md).
  GLB import uses a compatible Maquette installation. An animated model also needs
  Repoussé with the pose command and Blender. Pick a frame before repairing it.
  If those apps are unavailable, export a static STL from the original editor.
- [Check paint before slicing](https://github.com/Euda1mon1a/object-healer/blob/v0.2.1/docs/maquette-paint.md).
  A painted 3MF can be inspected directly. Reading paint from a reduced Maquette
  project and building its H2C plate require a compatible local Maquette installation.

### Local assistants

`fettle tool --help` lists the single-command tools. `fettle mcp --slice slm` starts
the compact stdio server. Use `--slice full` for the larger catalog. Some tools write
files or start a local process. Review those operations before enabling them in a client.

When asking for dimensions, request `fettle_inspect` with the exact file and verify
the returned path or digest. Check the actual tool result. A fluent answer alone
cannot establish that the assistant opened the model.

Workload coordination and local model metadata are optional. Fettle makes no bridge
requests on an unconfigured machine. Only set `FETTLE_STOMATA_URL` for a compatible,
trusted service at `http://127.0.0.1:<port>`. The model catalog checks the host
and schema against `FETTLE_BRIDGE_HOST` and `FETTLE_BRIDGE_SCHEMA`, which default to
`local` and `fettle.defaults.v1`. `FETTLE_STOMATA_DISABLE=1` disables automatic bridge access.
`fettle models --json` reports configuration and availability. It does not run inference.

## File handling

- Blender runs without your add-ons and with script auto-run disabled.
  Fettle refuses Blender project files. OBJ materials are omitted.
- A glTF or GLB can reference inline base64 data or ordinary files inside its folder.
  Absolute paths, URLs, paths that leave that folder and linked resources are refused.
  Blender receives a staged copy. The model and its external resources have separate
  1 GiB limits. The latter is a total across referenced files.
- Each glTF export uses a distinct sibling buffer name. Keep the `.gltf` file and
  its `.bin` together. For a single-file handoff, consider a GLB.
- A 3MF can contain multiple objects, settings and paint. Check the output in the
  target slicer. An old slice cannot establish that an edited project will print.

## Development

From a checkout, use Python 3.12 and uv. Add `--extra scan` to test scan cleanup.

```sh
uv sync --frozen --group dev --extra manifold
.venv/bin/fettle --version
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
```

Some tests use Blender, macOS build tools, the scan extra or specific local samples.
The optional regression samples in `tests/local_samples/` are excluded from Git and
the distribution. The regular test suite generates its own small meshes.

For a local macOS bundle, use a supported Apple Silicon Python and Xcode installation.
Run `bash scripts/build_app.sh --no-install`. The default build stays under
`output/portable` and uses ad hoc signing unless you set `FETTLE_SIGN_IDENTITY`.
To include scan cleanup, sync both extras before building. The build uses the
staged Qt libraries and leaves the Python environment intact. When building from
a downloaded archive, the receipt records source file hashes and leaves both Git
fields empty. Local test builds are not notarized releases. Installation requires
an explicit destination or an install flag.

## License

GPL-3.0-or-later. Copyright 2026 Aaron Montgomery. See [LICENSE](https://github.com/Euda1mon1a/object-healer/blob/v0.2.1/LICENSE).
ObjectHealer began as the repair step of [Splinter](https://github.com/Euda1mon1a/splinter).

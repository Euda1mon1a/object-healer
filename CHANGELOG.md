# Changelog

## v0.2.1

- Avoid spurious numerical warnings on macOS when transforming 3MF vertices
  for the preview. Check empty, single-vertex and batched inputs against
  the same rotation, scale and translation.

## v0.2.0

- Fettle adds a mesh and plate workbench. The existing `object-healer` command still works.
- Inspect defects, compare a repaired copy and check that Blender can reopen the result.
- Inspect, prepare and arrange Bambu 3MF projects. Compare filament assignments before and after a repair.
- [Measure a Maquette model](docs/maquette-models.md) or [inspect saved paint](docs/maquette-paint.md).
  Animated GLBs require an explicit frame and compatible companion software.
- Run individual local tools from the shell or expose a compact or full MCP catalog.
- Configure optional workload and model services explicitly. A normal standalone installation needs neither service.
- Keep the v0.1.1 glTF staging checks. Each exported glTF uses a distinct name for its sibling buffer.

## v0.1.1

The [published source](https://github.com/Euda1mon1a/object-healer/tree/v0.1.1)
checks the model and referenced files during staging and limits their size.

# Bring a Maquette model into Heal mesh

In **Heal mesh**, choose **Geometry…** under **Maquette**. You can also use
**File → Import Maquette Model…** or search for **Import Maquette Model** in the command palette.
Choose the file that represents the shape you want. Check the dimensions before saving.

## Compare a frozen frame before repair

For an animated GLB, use a zero-based frame at 30 fps. The installed Repoussé
evaluates the clip with Blender. If you already have its static `pose.glb`,
use standard glTF conventions and omit the frame. Never apply the Maquette
Finder scale to this file. Keep the original GLB and saved project.

```sh
repousse pose Take.glb --frame 30 -o Frozen
fettle maquette-mesh Frozen/pose.glb -o Restored.stl
fettle maquette-mesh Take.glb --frame 30 -o Direct.stl
```

Inspect the dimensions, orientation, part count and world position in each
copy. For the direct route compare the full STL against `Frozen/pose.stl`.
For a static GLB round trip the binary STL header can differ. Check the
face count and every triangle as well as the bounds. The geometry route
deliberately omits color. Use [paint review](maquette-paint.md) with the
reduced project and its editable plate to check the assignments.

Keep disconnected moving pieces separate. A pose can have closed individual
parts while one has no bed contact. Inspect the flat source in the slicer.
Do not join a designed gap simply because the viewer shows multiple solids.

## Choose the source units

| What you have | How to open it | What Fettle saves |
| --- | --- | --- |
| A project, before or after Reduce Colors | Choose the whole `.maquette.zip` | The exact placed STL stored inside the project |
| A GLB from a Maquette Splinter handoff or a standard glTF exporter | Choose **Standard glTF · metres · Y up** | A Z-up STL in millimetres with scene placement preserved |
| A static GLB from Maquette’s **Reveal in Finder** | Choose **Maquette Finder · mm · Z up** | A Z-up STL at the original scale |
| A rig or moving model | Pick a frame at 30 fps, then **Preview frame** | A single evaluated pose with all parts in their world positions |

Rotate the preview, or choose **Top**, **Front** or **Side**. **All faces** means the settled 3D view used every
triangle. The view simplifies while dragging and at the display budget limit. The dimensions come from all
saved triangles even on the simplified view. Fettle centers the view and keeps the model origin in the file.

Choose **Save STL and queue…** and give the copy a new name. It opens on **Heal mesh**.
Check the size and contact surfaces, especially on articulated assemblies. Start repair only if you
want it. Fettle keeps the original project, clip or model intact. The STL carries geometry only.
To keep paint, use [Maquette Paint Review](maquette-paint.md) with the original saved project.
Its print mesh may contain extra faces added by color reduction.

## Motion

Dropping a motion GLB on **Heal mesh** also opens the picker when its scene header is at most 4 MiB.
For larger scene descriptions use the File menu. The regular repair command refuses an unposed
rig or animation. Choose the frame on an embedded GLB first. Standard glTF uses metres and Y up.
Selecting a new frame disables Save until its preview is ready. Frame 0 is time zero, frame 30 is
one second. The last selectable frame is the last key rounded down, up to 599. A bare rig has frame 0.

Fettle uses the installed Maquette parts reader to check the scene and a signed Repoussé with
the `pose` command to evaluate the selected frame in Blender. Fettle verifies the source, frame,
pose record, frozen GLB digest, STL digest, triangle count, units and measured bounds. With an
older Repoussé, export a frozen STL from a compatible build first, then open it directly.
There is no silent conversion to the bind pose.

## Terminal

Omit the output to measure a static model or list a clip’s frame range without saving a copy.

```sh
fettle maquette-mesh Part.maquette.zip -o Placed.stl
fettle maquette-mesh Model.glb -o Model.stl
fettle maquette-mesh Finder.glb --maquette-mm -o Finder.stl
fettle maquette-mesh Glide.glb
fettle maquette-mesh Glide.glb --frame 30 -o Glide-30.stl
```

For a repeatable export add `--source-sha256` with the full `source_sha256` from the inspection.
Exit 0 reports a completed inspection or export. The command writes JSON to standard output.
A requested export fails if its destination exists, a required frame is missing, the source
changes or the checked output differs. A new file needs a folder on a volume that supports hard links.

## Scope

- Use Fettle.app with NumPy. A project needs a binary placed STL and its manifest. No Maquette
  installation or color assignments are required to open the project this way. The archive limit is 384 MiB.
- For GLBs, use an installed Maquette with the parts reader and its local runtime. Maquette verifies
  the embedding, hierarchy, primitive types and transforms. A static model can be up to 104 MiB,
  motion up to 96 MiB. The import limit is two million triangles. Use a working copy for large assets.
- Static imports include each node’s ancestor transforms. A reflected transform reverses the
  corresponding winding. Fettle checks the saved positions against the converted surface
  within 0.001 mm and refuses to collapse a triangle through rounding.
- A filename cannot identify an arbitrary GLB’s units. The model importer is explicit.
  Opening an ordinary static mesh directly keeps the existing numeric mesh workflow.
- No vertex welding, fit to bed, automatic repair, slicing or hardware check occurs during import.
  A pose can have open boundaries, intersecting parts or unsupported overhangs.

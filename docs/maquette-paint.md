# Inspect saved paint before slicing or repairing

In **Heal mesh**, choose **Paint…** under **Maquette**. You can also use
**File → Maquette Paint Review…** or find **Maquette Paint Review** in the command palette.
Start with the saved file that holds the colors. Saving an STL throws away the filament assignments.

## Compare a saved project without starting a slice

```sh
fettle paint-map Finish.maquette.zip --compare Painted.3mf
fettle paint-map Painted.3mf
```

Check both `same_painted_geometry` and `placement_check.matches`.
For a two-color test with 9,908 faces, the plate used 5,765 and 4,143
faces. The counts only prove coverage when the matching geometry, winding
and swatches refer to the same placed project. The geometry comparison
also checks 4,960 vertices in this example. A plate with a deliberate
rotation needs a separate inspection. Preserve it before making any edit.

## From a Maquette project

If you only need the original placed STL, choose **Geometry only…** to
[inspect and queue a separate copy](maquette-models.md). That copy omits paint.

1. In Maquette, finish the geometry, run **Reduce Colors**, then save a fresh project. Use a closed
   solid with two to sixteen distinct colors in use. Keep a copy of the source.
2. Drop one `.maquette.zip` on **Heal mesh** or the paint review, or use **Open paint…**.
   This opens the source in a separate review. It never queues the zip for mesh repair.
   Fettle asks the installed Maquette reader to restore the print mesh and verify its saved
   assignments. A saved STL can have a different triangle count after color reduction.
3. Choose **Top** and **Bottom** to check the two sides. Click a colored face or a numbered
   swatch to isolate a filament. Click it again for all colors. The area, number of connected
   patches and smallest patch come from **all** restored faces. Two faces must share an edge
   to join a patch. Surface area cannot predict filament consumption or visible print detail.
4. Choose **Check H2C plate…** if you already have an editable Maquette plate. Fettle verifies
   the plate with Maquette’s geometry checker and reads its colors independently. Switch between
   **Maquette** and **H2C plate** to inspect each at the same angle. A centered match requires
   a one-to-one vertex match within 0.0001 mm and identical triangle winding, filament
   assignments and swatches. It also checks the expected single printable part and H2C layout.
   An intentionally moved or rotated print can fail this check. Use Studio to inspect it.
5. To make a plate, choose **Build checked plate…** and name a **new** folder. To start with
   a build from an unopened project use **Build from Maquette…**.
   Fettle works on a private copy. The installed Maquette command uses Fettle’s installed preset
   tools and Bambu Studio to test-slice the part locally for H2C with both 0.4 mm nozzles, PLA
   Basic, Textured PEI and tree supports. The project is editable. No job goes to a printer.
6. Review any Studio warnings in `report.json`. The displayed time and mass belong to that local
   slice. Check actual nozzle sizes, loaded filaments, placement, supports and tower clearance in
   Studio. Slice the final project again before use.

The folder holds `Painted.3mf`, Maquette’s `report.json` and `Fettle.json` with the source and
output SHA-256 values, face counts, swatches and slice information. **Build checked plate…**
also saves the comparison with the reviewed project. Fettle withholds this folder if the project
changes or the saved plate fails that comparison. Renaming a plate or losing
its matching report disables the estimate. Edits to a file or report invalidate an open review.
Reports describe the saved file. They are local records, with no live hardware attestation.

## From a painted 3MF

Use **Open paint…** to inspect a project without running a slicer. Use **Open in Heal mesh**
to bring that copy into the usual repair flow. Save repairs separately. A gap surrounded by a
single color can inherit that color. A seam between different colors stops exact transfer.
**Place paint by position if needed** opts into an approximation. Check the result manually.

Return to the original and choose **Compare copy…**. Switch between **Original** and **Copy**
without losing the viewing angle. A color swap can leave all the totals unchanged. Fettle also
checks the slot attached to each oriented triangle, including repeated triangles, mesh IDs, units
and used swatches. Reordering triangles or cycling the starting corner leaves the result unchanged.
Reversing a triangle changes the result. A match at Blender’s single precision is reported
separately and still needs a fit check. A deliberate repair can change geometry and correctly
produce a difference.

The check covers explicit whole-face paint. Default extruders, transforms, assembly instances,
seams, supports, feed routing and physical fit are outside this comparison. Use Studio for
subdivided paint. A mesh without its own paint may still have an object or part extruder.

## Terminal

```sh
fettle paint-map Wheel.maquette.zip
fettle paint-map Wheel.maquette.zip --compare "Existing/Painted.3mf"
fettle maquette-plate Wheel.maquette.zip -o "Wheel H2C"
fettle paint-map "Wheel H2C/Painted.3mf"
fettle paint-map "Wheel H2C/Painted.3mf" --compare "Wheel repaired.3mf"
```

The map prints JSON. Exit 0 means all explicit paint resolved and at least one face had paint,
or an exact match in comparison mode. Exit 1 means unresolved paint, no paint or a difference.
Exit 2 means Fettle could not inspect the input. Check the separate `unpainted` count even when
all explicit paint resolves. Two 3MF files can be compared without Maquette or a slicer.

## What runs locally

- Paint review uses a simplified mesh while rotating. When you stop, **All faces** means
  the view checked depth from every input triangle at pixel centers. A tiny patch can fall
  between pixels. **Simplified view** can appear on very large views or meshes. Use the
  swatches and check the original, even if a patch is hard to see.
- Reading a Maquette project needs its signed installation and the same local Python
  environment as its terminal command. The worker calls Maquette’s painted H2C reader
  on a private copy. It checks saved assignments, mesh topology and part dimensions.
  It ignores source photos and the raw mesh. A single used color can be inspected.
  The plate builder needs at least two distinct colors.
- Small reads run under Maquette’s 512 MiB process monitor. Projects over 180,000 saved
  face labels, 16 MiB of mesh data or 24 MiB of expanded comparison plate data use the
  6 GiB workload path immediately. A read that hits the small limit retries once with
  that larger budget. An explicit resource refusal stops the operation. The terminal
  map records the reader peak and limit. The guarded build uses Bambu Studio separately.

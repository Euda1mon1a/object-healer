# A1 process presets

Import the JSON files with **File → Import → Import Configs** in Bambu Studio. Select the Bambu Lab A1 machine preset for the nozzle diameter in the filename, then choose the process. The presets inherit Studio’s installed Bambu Lab A1 parents (single-nozzle `Direct Drive Standard`, 256 × 256 × 256 mm bed — distinct from A1 mini).

| Choose this process | When to use it |
| --- | --- |
| Wall Display Fast PLA 0.42 · 0.6 mm | Large, single-color PLA display on an A1 0.6 mm nozzle. Two walls, one 0.36 mm bottom layer, and 10% Lightning infill with the prime tower disabled. Inspect the back on the intended face in Preview. |
| Wall Display Four Bottom Layers · 0.4 mm | PLA display with four bottom layers (0.8 mm) and 10% adaptive cubic infill. Check which face the orientation puts on the bed. |
| Functional PLA Five Walls · 0.4 mm | More material around bosses and fasteners (5 walls, 25% gyroid infill). Verify dimensions and strength on a printed sample before relying on them. |
| Lettering Arachne PLA · 0.4 mm | Test raised lettering with variable-width Arachne walls and outer-wall and top-surface speed capped at 80 mm/s. Examine small strokes in Preview. |

Use stock **0.20mm Standard @BBL A1** for everyday 0.4 mm PLA, **0.24mm Draft @BBL A1** for quick fit checks, **0.10mm Standard @BBL A1 0.2 nozzle** or **0.08mm High Quality @BBL A1 0.2 nozzle** with a 0.2 mm nozzle for fine lettering, or **0.40mm Standard @BBL A1 0.8 nozzle** with a 0.8 mm nozzle for fast thick-walled prints. Confirm the mounted nozzle, build plate (Textured PEI), and loaded AMS Lite spool before sending a job.

All four JSONs were loaded into Bambu Studio 2.9.2.62 CLI on matching A1 reference projects; export preserved the preset names and staged overrides, and slicing completed cleanly with zero warnings. Interactive GUI import and physical print acceptance remain open.

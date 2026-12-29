# H2C process presets

Import the JSON files with **File → Import → Import Configs** in Bambu Studio. Select the H2C machine preset for the nozzle diameter in the filename, then choose the process. The presets inherit Studio’s installed H2C parents.

| Choose this process | When to use it |
| --- | --- |
| Wall Display Fast PLA 0.42 · 0.6 mm | Large, single-color PLA display. Two walls, one 0.36 mm bottom layer and 10% Lightning infill. The prime tower is disabled. The compared project also used a 65 mm/s filament bridge speed with standard flow. Inspect the back on the intended face in Preview. |
| Wall Display Four Bottom Layers · 0.4 mm | PLA display with four bottom layers and 10% adaptive cubic infill. Check which face the orientation puts on the bed. |
| Functional PLA Five Walls · 0.4 mm | More material around bosses and fasteners. Verify dimensions and strength on a printed sample before relying on them. |
| Lettering Arachne PLA · 0.4 mm | Test raised lettering with variable-width walls and outer-wall and top-surface speed capped at 80 mm/s. Examine small strokes in Preview. |

Use stock **0.20mm Standard** for everyday 0.4 mm PLA, **0.24mm Standard** for quick fit checks, or **0.08mm High Quality** with a 0.2 mm nozzle for fine lettering. Orientation, support material and head assignments belong to the project. Check the physical hotend, plate and loaded filament before sending a job.

All four JSONs were loaded into Bambu Studio 2.9.1.70 with the CLI on matching reference projects. Re-export preserved the process names and every staged override. The corresponding editable projects passed Fettle’s settings audit. Interactive import and physical print acceptance remain open.

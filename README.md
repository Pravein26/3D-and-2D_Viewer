# STEP Measure Viewer (exact measurements)

Separate project from the GLB viewer. Nothing in the original folder is touched.

Flask + Three.js for display, **Open CASCADE** (the same kind of exact B-rep
geometry NX uses) for every measurement. The browser shows a tessellated copy;
each triangle knows which exact face it came from. A click sends face ids to the
server, which returns exact values. Tessellation quality and click accuracy no
longer affect the numbers.

## Run

    python -m venv .venv
    .venv\Scripts\activate          (Windows)   or   source .venv/bin/activate
    pip install -r requirements.txt
    python app.py

Open http://127.0.0.1:5001 (the old viewer can keep using port 5000).

## Get the file out of NX

File > Export > STEP (AP214 or AP242), solid bodies, units mm.
Export the actual part, not a faceted/visualization file.

## Tools

| Tool | You click | You get |
|---|---|---|
| Inspect face | any face | surface type, area, normal; holes show diameter and depth |
| Hole diameter and depth | wall of a hole | exact diameter, length, axis, center, through or blind |
| Surface to hole | flat face, then hole wall | distance to hole axis, to nearest/farthest wall; if the hole is drilled into the surface, distance to its near and far ends (depth) |
| Hole to hole | wall of hole A, wall of hole B | axis-to-axis distance (center to center), wall to wall |
| Face to face | two faces | exact minimum distance, parallel spacing or angle |
| Point to point | two points | distance and dX/dY/dZ, points snapped to vertices, edges or the exact surface |

Coordinates are the model's own (Z up, no axis swap), so values compare
directly with NX Measure Distance. Units are millimetres.

## Verify

    python tests/test_engine.py                 # engine vs dimensions known by construction
    python app.py                               # then, in another terminal:
    node tests/check_mesh_pipeline.mjs          # mesh decoding + picking -> face id

`samples/test_block.step` is a 100 x 60 x 30 block with a D10 through hole,
a D8 x 12 blind hole and a D6 cross hole. Re-create it with
`python samples/make_sample.py`.

## Notes and limits

- Parts are the solids in the STEP file, named "Part 1, 2, ...". NX assembly
  names are not read yet.
- Hole analysis covers cylindrical walls. Holes split into several cylinder
  faces are merged automatically. Cones (countersinks) are reported as faces.
- "Hole depth" is the cylindrical length. A closed end (floor or step) is
  reported in the Ends row.
- Picking uses plain raycasting. Very large assemblies may feel slower on hover.
  A BVH (three-mesh-bvh) is the next optimization if needed.
- three.js r180 is bundled in static/vendor, so the viewer works offline.

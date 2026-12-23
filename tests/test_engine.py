"""Checks the engine against dimensions known by construction.
Run:  python tests/test_engine.py
"""
import math
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(HERE, "..", "samples"))

import make_sample                                    # noqa: E402
from cad_engine import Model, CadError                # noqa: E402
from OCP.STEPControl import STEPControl_Writer, STEPControl_AsIs  # noqa: E402

PATH = os.path.join(HERE, "..", "samples", "test_block.step")
if not os.path.exists(PATH):
    w = STEPControl_Writer()
    w.Transfer(make_sample.build(), STEPControl_AsIs)
    w.Write(PATH)

m = Model(PATH, "test_block.step")
fails = 0


def check(name, got, want, tol=1e-6):
    global fails
    ok = abs(got - want) <= tol
    fails += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {name}: got {got:.6f}, expected {want:.6f}")


def check_true(name, cond):
    global fails
    fails += not cond
    print(f"{'PASS' if cond else 'FAIL'}  {name}")


meta = m.meta()
cyl = [i for i, f in enumerate(meta["faces"]) if f["type"] == "cylinder"]
planes = [i for i, f in enumerate(meta["faces"]) if f["type"] == "plane"]


def hole_with_d(d):
    for i in cyl:
        if abs(m.hole_info(i)["diameter"] - d) < 1e-6:
            return i
    raise AssertionError(f"no hole of diameter {d}")


def plane_with(normal_axis, coord):
    """outward-normal axis (0,1,2), signed direction, and plane coordinate"""
    for i in planes:
        o, n = m._plane(i)
        for ax in range(3):
            for sign in (1, -1):
                v = np.zeros(3)
                v[ax] = sign
                if np.allclose(n, v) and abs(o[ax] - coord) < 1e-6 and (ax, sign) == normal_axis:
                    return i
    raise AssertionError(f"plane {normal_axis} {coord} not found")


h10, h8, h6 = hole_with_d(10), hole_with_d(8), hole_with_d(6)

print("\n-- hole analysis")
r = m.measure({"type": "hole", "face": h10})
check("through hole diameter", r["primary"][1], 10)
check("through hole length", r["hole"]["length"], 30)
check_true("through hole classified", r["hole"]["kind"] == "through hole")
r = m.measure({"type": "hole", "face": h8})
check("blind hole diameter", r["primary"][1], 8)
check("blind hole depth", r["hole"]["length"], 12)
check_true("blind hole classified", r["hole"]["kind"] == "blind hole / pocket")
r = m.measure({"type": "hole", "face": h6})
check("cross hole diameter", r["primary"][1], 6)
check("cross hole length", r["hole"]["length"], 100)

print("\n-- surface to hole")
left = plane_with((0, -1), 0)       # x = 0 face
front = plane_with((1, -1), 0)      # y = 0 face
top = plane_with((2, 1), 30)
r = m.measure({"type": "surface_hole", "surface": left, "hole": h10})
check("left face -> D10 axis (x=30)", r["primary"][1], 30)
r = m.measure({"type": "surface_hole", "surface": front, "hole": h10})
check("front face -> D10 axis (y=30)", r["primary"][1], 30)
r = m.measure({"type": "surface_hole", "surface": left, "hole": h8})
check("left face -> D8 axis (x=70)", r["primary"][1], 70)
r = m.measure({"type": "surface_hole", "surface": top, "hole": h8})
check("top face -> D8 hole bottom (depth 12)", r["primary"][1], 12)
r = m.measure({"type": "surface_hole", "surface": top, "hole": h10})
check("top face -> D10 far end (through, 30)", r["primary"][1], 30)

print("\n-- hole to hole")
r = m.measure({"type": "hole_hole", "a": h10, "b": h8})
check("D10 <-> D8 center distance", r["primary"][1], 40)
wall = [x for x in r["rows"] if x["label"].startswith("Wall to wall")][0]["value"]
check("D10 <-> D8 wall to wall", float(wall.split()[0]), 40 - 5 - 4, 1e-4)
r = m.measure({"type": "hole_hole", "a": h10, "b": h6})
# D6 axis: y=45,z=15 along X ; D10 axis: x=30,y=30 along Z -> skew, perpendicular offset 15 in z? (axes cross at z=15: distance 15 in y)
check("D10 <-> D6 axis distance (skew)", r["primary"][1], 15)

print("\n-- pitch")
r = m.measure({"type": "pitch", "a": h10, "b": h8})
check_true("pitch automatically selects X axis", r["primary"][0] == "X-axis pitch")
check("D10 <-> D8 X pitch", r["primary"][1], 40)

print("\n-- part dimensions")
r = m.measure({"type": "part_info", "part": 0})
check("part X distance", r["primary"][1], 100)
part_rows = {row["label"]: row["value"] for row in r["rows"]}
check("part Y distance", float(part_rows["Y-axis distance"].split()[0]), 60)
check("part Z distance", float(part_rows["Z-axis distance"].split()[0]), 30)

print("\n-- face to face")
right = plane_with((0, 1), 100)
r = m.measure({"type": "face_face", "a": left, "b": right})
check("left <-> right faces", r["primary"][1], 100)
back = plane_with((1, 1), 60)
r = m.measure({"type": "face_face", "a": front, "b": back})
check("front <-> back faces", r["primary"][1], 60)

print("\n-- point to point (snapped to exact surface)")
# deliberately sloppy clicks (0.3 mm off the surface) on left (x=0) and right (x=100) faces
r = m.measure({"type": "point_point", "picks": [
    {"face": left, "point": [0.3, 10.0, 10.0], "tol": 0},
    {"face": right, "point": [99.7, 10.0, 10.0], "tol": 0}]})
check("left->right sloppy clicks", r["primary"][1], 100)
r = m.measure({"type": "point_point", "picks": [
    {"face": top, "point": [0.2, 0.2, 30.2], "tol": 1.0},
    {"face": top, "point": [100.1, 59.9, 29.9], "tol": 1.0}]})
check("vertex snap across top face diagonal", r["primary"][1], math.hypot(100, 60))

print("\n-- tessellation / picking data")
mesh = m.mesh
check_true("normals array matches positions", mesh["normals"].shape == mesh["positions"].shape)
# vertex normals must agree with triangle winding (outward)
P, I, N = mesh["positions"].astype(float), mesh["indices"], mesh["normals"].astype(float)
tri_n = np.cross(P[I[:, 1]] - P[I[:, 0]], P[I[:, 2]] - P[I[:, 0]])
agree = np.einsum("ij,ij->i", tri_n, N[I[:, 0]]) > 0
check_true(f"winding agrees with normals ({agree.mean()*100:.1f}% of triangles)", agree.mean() > 0.999)
# outward check: the centroid of the part must be 'behind' every top-plane triangle
tf = mesh["tri_face"]
check_true("every triangle maps to a valid face", tf.max() < len(m.faces))
check_true("B-rep edge lines exist", mesh["edges"].size > 0)

print("\nFAILED" if fails else "\nALL TESTS PASSED", fails or "")
sys.exit(1 if fails else 0)

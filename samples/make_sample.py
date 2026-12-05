"""Builds samples/test_block.step with holes whose true dimensions are known.

Block 100 x 60 x 30 mm, corner at the origin (Z up):
  - through hole  D10 along Z at (30, 30)
  - blind hole    D8, 12 deep from the top face, along Z at (70, 30)
  - cross hole    D6 along X through the block at y=45, z=15
"""
import os
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.gp import gp_Ax2, gp_Pnt, gp_Dir
from OCP.STEPControl import STEPControl_Writer, STEPControl_AsIs


def cyl(x, y, z, dx, dy, dz, r, h):
    return BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(x, y, z), gp_Dir(dx, dy, dz)), r, h).Shape()


def build():
    shape = BRepPrimAPI_MakeBox(100, 60, 30).Shape()
    for tool in (cyl(30, 30, -1, 0, 0, 1, 5, 32),
                 cyl(70, 30, 30 - 12, 0, 0, 1, 4, 13),
                 cyl(-1, 45, 15, 1, 0, 0, 3, 102)):
        shape = BRepAlgoAPI_Cut(shape, tool).Shape()
    return shape


if __name__ == "__main__":
    out = os.path.join(os.path.dirname(__file__), "test_block.step")
    w = STEPControl_Writer()
    w.Transfer(build(), STEPControl_AsIs)
    w.Write(out)
    print("wrote", out)

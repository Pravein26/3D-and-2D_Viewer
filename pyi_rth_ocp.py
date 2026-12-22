import os
import sys

if hasattr(sys, "_MEIPASS"):
    # cadquery-ocp's OCP/__init__.py calls os.add_dll_directory(os.path.join(..., "vtk.libs"))
    # unconditionally; ensure both _MEIPASS and _MEIPASS/vtk.libs exist on the DLL search path.
    os.add_dll_directory(sys._MEIPASS)
    vtk_libs = os.path.join(sys._MEIPASS, "vtk.libs")
    os.makedirs(vtk_libs, exist_ok=True)
    os.add_dll_directory(vtk_libs)
    ocp_libs = os.path.join(sys._MEIPASS, "cadquery_ocp.libs")
    if os.path.isdir(ocp_libs):
        os.add_dll_directory(ocp_libs)

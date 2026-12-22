# -*- mode: python ; coding: utf-8 -*-
import os
import site
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

sp_dirs = site.getsitepackages() + [site.getusersitepackages()]
dll_paths = []
for sp in sp_dirs:
    for sub in ("cadquery_ocp.libs", "vtk.libs"):
        p = os.path.join(sp, sub)
        if os.path.isdir(p):
            dll_paths.append(p)

ocp_submodules = collect_submodules("OCP")
ezdxf_datas = collect_data_files("ezdxf")

EXCLUDES = [
    "matplotlib",
    "scipy",
    "pandas",
    "tensorflow",
    "keras",
    "tf_keras",
    "vtk",
    "vtkmodules",
    "django",
    "streamlit",
    "pdfplumber",
    "pdfminer",
    "pypdfium2",
    "reportlab",
    "pyarrow",
    "scikit-learn",
    "sklearn",
    "seaborn",
    "altair",
    "pydeck",
    "openpyxl",
    "psycopg2",
    "git",
    "rich",
    "IPython",
    "pytest",
    "playwright",
    "tkinter",
    "_tkinter",
    "PyQt5",
    "PyQt6",
    "PySide2",
    "PySide6",
    "PIL.ImageQt",
    "PIL.ImageTk",
    "ezdxf.addons.drawing.matplotlib",
    "ezdxf.addons.drawing.pyqt",
    "ezdxf.addons.drawing.pymupdf",
]

a = Analysis(
    ["app.py"],
    pathex=["."] + dll_paths,
    binaries=[],
    datas=[
        ("templates", "templates"),
        ("static", "static"),
    ] + ezdxf_datas,
    hiddenimports=[
        "ezdxf.addons.drawing",
        "ezdxf.addons.drawing.svg",
        "ezdxf.addons.drawing.properties",
        "ezdxf.addons.drawing.layout",
        "ezdxf.addons.drawing.config",
    ] + ocp_submodules,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=["pyi_rth_ocp.py"],
    excludes=EXCLUDES,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="3D_STEP & 2D_Viewer",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon="static/images/app_icon.ico",
)

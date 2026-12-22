# 3D STEP & 2D Viewer

Windows desktop viewer for STEP models and 2D drawings. The distributable is a
single executable that starts a localhost-only server and opens the interface
in the default browser.

## Run from source

```powershell
py -3.13 -m pip install -r requirements.txt
py -3.13 app.py
```

Open `http://127.0.0.1:5001/` if the browser does not open automatically.

## Build the Windows executable

The PyInstaller configuration deliberately bundles the OpenCascade (`OCP`)
modules, native DLLs, templates, static assets, and the runtime DLL-path hook.
Do not remove `pyi_rth_ocp.py` or the `cadquery_ocp.libs` / `vtk.libs` handling
from `3D_STEP & 2D_Viewer.spec`; those are required for STEP loading in the
frozen executable.

```powershell
py -3.13 -m pip install --user pyinstaller
.\build_exe.ps1
```

The completed file is:

`dist\3D_STEP & 2D_Viewer.exe`

`build_exe.ps1` replaces the existing build in `dist` after a successful
package operation and removes the temporary `build` folder. Use
`-KeepBuildFiles` only while investigating PyInstaller output.

## Quick verification

1. Double-click `dist\3D_STEP & 2D_Viewer.exe`.
2. Wait for the browser to open. If port 5001 is occupied, the app chooses a free localhost port.
3. Open `samples\test_block.step`; the model should load and be viewable.
4. Keep the console window open while using the application. Closing it stops the local server.

The executable is not code-signed. Windows SmartScreen may therefore show a
warning when it is run on a different computer; code-signing is a separate
release/distribution step.

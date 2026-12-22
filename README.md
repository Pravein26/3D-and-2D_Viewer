# 3D STEP & 2D Viewer

Windows desktop viewer for STEP models and 2D drawings. The distributable is a
single executable that starts a localhost-only server and opens the interface
in the default browser.

## Run from source

```powershell
py -3.13 -m pip install -r requirements.txt
py -3.13 app.py
```

Open the Applicatin file [.exe] from dist folder, keep the terminal running behind your screens and within few seconds your application starts in the brower. Enjoy the application :)



## Quick verification

1. Double-click `dist\3D_STEP & 2D_Viewer.exe`.
2. Wait for the browser to open. If port 5001 is occupied, the app chooses a free localhost port.
3. Open `samples\test_block.step`; the model should load and be viewable.
4. Keep the console window open while using the application. Closing it stops the local server.

The executable is not code-signed. Windows SmartScreen may therefore show a
warning when it is run on a different computer; code-signing is a separate
release/distribution step. [ Just Click Allow for first time Instance ]

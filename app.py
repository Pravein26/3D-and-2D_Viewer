import io
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from collections import OrderedDict

from flask import (Flask, Response, jsonify, render_template, request,
                   send_file, send_from_directory)
from werkzeug.utils import secure_filename

from cad_engine import (CAD_LOCK, CadError, Model,
                        step_to_dxf, step_to_dxf_3d, step_to_iges)
from viewer2d_engine import ALLOWED_2D_EXTS, Viewer2DError, load_2d_file

FROZEN = getattr(sys, "frozen", False)
BASE = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
app = Flask(
    __name__,
    template_folder=os.path.join(BASE, "templates"),
    static_folder=os.path.join(BASE, "static"),
)
app.config["MAX_CONTENT_LENGTH"] = 300 * 1024 * 1024
ALLOWED = {"step", "stp"}
MAX_MODELS = 5
MODELS = OrderedDict()          # model id -> Model (most recent last)


def _get(model_id):
    m = MODELS.get(model_id)
    if m is None:
        raise CadError("This model is no longer loaded. Open the STEP file again.")
    MODELS.move_to_end(model_id)
    return m


@app.errorhandler(CadError)
def _cad_error(e):
    return jsonify({"error": str(e)}), 400


@app.errorhandler(413)
def _too_big(_):
    return jsonify({"error": "File is larger than 300 MB."}), 413


@app.route("/favicon.ico")
def favicon():
    return send_from_directory(
        os.path.join(app.static_folder, "images"),
        "app_icon.ico",
        mimetype="image/vnd.microsoft.icon",
    )


@app.route("/")
def intro():
    """Splash / intro page – shows for ~6 seconds then redirects to main app."""
    return render_template("intro.html")


@app.route("/app")
def main_app():
    return render_template("index.html")


@app.route("/converter")
def converter_page():
    return render_template("converter.html")


@app.route("/viewer2d")
def viewer2d_page():
    return render_template("viewer2d.html")


@app.route("/api/2d/upload", methods=["POST"])
def upload_2d():
    f = request.files.get("file")
    if f is None or f.filename == "":
        return jsonify(error="Choose a 2D file (.dxf, .svg, or image)."), 400
    ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
    if ext not in ALLOWED_2D_EXTS:
        return jsonify(error="Unsupported file type. Supported: .dxf, .svg, .png, .jpg, .webp."), 400

    tmp = tempfile.mkdtemp()
    safe = secure_filename(f.filename) or f"drawing.{ext}"
    path = os.path.join(tmp, safe)
    try:
        f.save(path)
        return jsonify(load_2d_file(path, f.filename))
    except Viewer2DError as exc:
        return jsonify(error=str(exc)), 400
    except Exception as exc:
        return jsonify(error=f"Could not render 2D file: {exc}"), 500
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _run_conversion(src_step, mode, base, out_dir, leaves=None):
    if mode == "iges":
        name = f"{base}.igs"
        out = os.path.join(out_dir, name)
        report = step_to_iges(src_step, out, profile="calypso", heal=True, dedupe=True,
                              leaves=leaves)
    elif mode == "dxf":
        name = f"{base}_views.dxf"
        out = os.path.join(out_dir, name)
        report = step_to_dxf(src_step, out, annotate=True)
    elif mode == "dxf3d":
        name = f"{base}_3d.dxf"
        out = os.path.join(out_dir, name)
        report = step_to_dxf_3d(src_step, out)
    else:
        raise CadError("Choose a valid conversion mode (iges, dxf, dxf3d).")
    with open(out, "rb") as fh:
        payload = fh.read()
    return payload, name, report


def _safe_report_header(report):
    raw = json.dumps(report, ensure_ascii=True)
    if len(raw) <= 3500:
        return raw
    slim = {k: v for k, v in report.items() if k not in ("duplicates_removed", "warnings")}
    if "duplicates_removed" in report:
        slim["duplicates_removed_count"] = len(report["duplicates_removed"])
    if "warnings" in report:
        slim["warnings"] = report["warnings"][:3]
    return json.dumps(slim, ensure_ascii=True)[:3500]


@app.route("/convert", methods=["POST"])
def convert():
    mode = request.form.get("mode")
    f = request.files.get("file")
    if mode not in ("iges", "dxf", "dxf3d") or f is None or f.filename == "":
        return jsonify(error="Choose a mode and a STEP file."), 400
    ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
    if ext not in ALLOWED:
        return jsonify(error="Please upload a .step or .stp file."), 400

    tmp = tempfile.mkdtemp()
    src = os.path.join(tmp, "in.step")
    base = os.path.splitext(secure_filename(f.filename) or "model")[0]
    try:
        f.save(src)
        payload, name, report = _run_conversion(src, mode, base, tmp)
    except CadError as exc:
        return jsonify(error=str(exc)), 400
    except Exception as exc:
        return jsonify(error=str(exc)), 500
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    resp = send_file(
        io.BytesIO(payload),
        as_attachment=True,
        download_name=name,
    )
    resp.headers["X-Convert-Report"] = _safe_report_header(report)
    return resp


@app.route("/api/model/<model_id>/export_part", methods=["POST"])
def export_part(model_id):
    req = request.get_json(silent=True) or {}
    picked = req.get("parts")
    mode = req.get("mode")
    if mode not in ("iges", "dxf", "dxf3d"):
        return jsonify(error="Choose a conversion format (IGES, DXF 2D, or DXF 3D)."), 400
    if not isinstance(picked, list) or not picked or any(type(i) is not int for i in picked):
        return jsonify(error="Select at least one part."), 400

    model = _get(model_id)
    picked = sorted(set(picked))
    if picked[0] < 0 or picked[-1] >= len(model.parts):
        return jsonify(error="That part does not exist in this model."), 400

    model_base = os.path.splitext(secure_filename(model.name) or "model")[0]
    label_slug = secure_filename(str(req.get("label") or ""))
    if label_slug:
        part_slug = label_slug
    elif len(picked) == 1:
        part_slug = secure_filename(model.parts[picked[0]]["name"]) or f"Part_{picked[0] + 1}"
    else:
        part_slug = f"{len(picked)}_parts"
    base = f"{model_base}_{part_slug}"

    tmp = tempfile.mkdtemp()
    src = os.path.join(tmp, f"{base}.step")
    try:
        if mode == "iges":        # written straight from memory: keeps names and colours
            leaves = model.leaves(picked)
            try:
                payload, name, _ = _run_conversion(src, mode, base, tmp, leaves)
            except Exception:
                # Fallback via clean STEP round-trip if in-memory XCAF export fails
                model.export_parts_step(picked, src)
                payload, name, _ = _run_conversion(src, mode, base, tmp, None)
        else:
            model.export_parts_step(picked, src)
            payload, name, _ = _run_conversion(src, mode, base, tmp, None)
    except CadError as exc:
        return jsonify(error=str(exc)), 400
    except Exception as exc:
        return jsonify(error=str(exc)), 500
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return send_file(
        io.BytesIO(payload),
        as_attachment=True,
        download_name=name,
    )


@app.route("/api/upload", methods=["POST"])
def upload():
    f = request.files.get("file")
    if f is None or f.filename == "":
        raise CadError("Choose a .step or .stp file.")
    ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
    if ext not in ALLOWED:
        raise CadError("Only .step / .stp files are supported. Export STEP (AP203/214/242) from NX.")
    safe = secure_filename(f.filename) or "model.step"
    model_id = uuid.uuid4().hex[:12]
    # The STEP file is only needed while the model loads, so it is always removed.
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, safe)
    t0 = time.time()
    try:
        f.save(path)
        model = Model(path, f.filename)
    except CadError:
        raise
    except Exception as exc:                                    # OCC failures
        raise CadError(f"Could not process this file: {exc}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    MODELS[model_id] = model
    while len(MODELS) > MAX_MODELS:
        MODELS.popitem(last=False)
    meta = model.meta()
    meta["id"] = model_id
    meta["loadSeconds"] = round(time.time() - t0, 2)
    return jsonify(meta)


@app.route("/api/model/<model_id>/mesh")
def mesh(model_id):
    with CAD_LOCK:
        blob, _ = _get(model_id).blob()
    return Response(blob, mimetype="application/octet-stream")


@app.route("/api/model/<model_id>/measure", methods=["POST"])
def measure(model_id):
    req = request.get_json(silent=True) or {}
    try:
        return jsonify(_get(model_id).measure(req))
    except CadError:
        raise
    except Exception as exc:
        raise CadError(f"Measurement failed: {exc}")


def _pick_port(preferred):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if s.connect_ex(("127.0.0.1", preferred)) != 0:
            return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _open_browser_when_ready(port):
    url = f"http://127.0.0.1:{port}/"
    for _ in range(40):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                webbrowser.open(url)
                return
        time.sleep(0.25)
    webbrowser.open(url)


if __name__ == "__main__":
    debug = False if FROZEN else (os.environ.get("VIEWER_DEBUG") == "1")
    preferred_port = int(os.environ.get("PORT", 5001))
    port = _pick_port(preferred_port) if FROZEN else preferred_port
    if FROZEN or os.environ.get("OPEN_BROWSER") == "1":
        print(f"Starting 3D_STEP & 2D_Viewer at http://127.0.0.1:{port}/")
        print("Close this window to stop the server.")
        threading.Thread(target=_open_browser_when_ready, args=(port,), daemon=True).start()
    app.run(host="127.0.0.1", port=port, debug=debug, threaded=True)
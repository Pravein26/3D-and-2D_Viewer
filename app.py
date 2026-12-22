import io
import json
import os
import shutil
import tempfile
import time
import uuid
from collections import OrderedDict

from flask import Flask, Response, jsonify, render_template, request, send_file
from werkzeug.utils import secure_filename

from cad_engine import (CAD_LOCK, CadError, Model,
                        step_to_dxf, step_to_dxf_3d, step_to_iges)

BASE = os.path.dirname(os.path.abspath(__file__))
UPLOADS = os.path.join(BASE, "uploads")
os.makedirs(UPLOADS, exist_ok=True)

app = Flask(__name__)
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


def _run_conversion(src_step, mode, base, out_dir):
    if mode == "iges":
        name = f"{base}.igs"
        out = os.path.join(out_dir, name)
        report = step_to_iges(src_step, out, profile="calypso", heal=True, dedupe=True)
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
    resp.headers["X-Convert-Report"] = json.dumps(report, ensure_ascii=True)
    return resp


@app.route("/api/model/<model_id>/export_part", methods=["POST"])
def export_part(model_id):
    req = request.get_json(silent=True) or {}
    part_idx = req.get("part")
    mode = req.get("mode")
    if mode not in ("iges", "dxf", "dxf3d"):
        return jsonify(error="Choose a conversion format (IGES, DXF 2D, or DXF 3D)."), 400
    if not isinstance(part_idx, int) or isinstance(part_idx, bool):
        return jsonify(error="Invalid part index."), 400

    model = _get(model_id)
    if part_idx < 0 or part_idx >= len(model.parts):
        return jsonify(error="That part does not exist in this model."), 400

    model_base = os.path.splitext(secure_filename(model.name) or "model")[0]
    part_slug = secure_filename(model.parts[part_idx]["name"]) or f"Part_{part_idx + 1}"
    base = f"{model_base}_{part_slug}"

    tmp = tempfile.mkdtemp()
    src = os.path.join(tmp, f"{base}.step")
    try:
        model.export_part_step(part_idx, src)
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
    resp.headers["X-Convert-Report"] = json.dumps(report, ensure_ascii=True)
    return resp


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
    path = os.path.join(UPLOADS, f"{model_id}_{safe}")
    f.save(path)
    t0 = time.time()
    try:
        model = Model(path, f.filename)
    except CadError:
        raise
    except Exception as exc:                                    # OCC failures
        raise CadError(f"Could not process this file: {exc}")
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


if __name__ == "__main__":
    debug = os.environ.get("VIEWER_DEBUG") == "1"
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 5001)),
            debug=debug, threaded=True)

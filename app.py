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

from cad_engine import (CAD_LOCK, IGES_PROFILES, CadError, Model,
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
    return render_template("converter.html", iges_profiles=list(IGES_PROFILES))


def _flag(val, default=False):
    if val is None:
        return default
    return str(val).strip().lower() in ("1", "true", "yes", "on")


@app.route("/convert", methods=["POST"])
def convert():
    mode = request.form.get("mode")
    f = request.files.get("file")
    if mode not in ("iges", "dxf", "dxf3d") or f is None or f.filename == "":
        return jsonify(error="Choose a mode and a STEP file."), 400
    ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
    if ext not in ALLOWED:
        return jsonify(error="Please upload a .step or .stp file."), 400

    profile = (request.form.get("profile") or "calypso").strip()
    if mode == "iges" and profile not in IGES_PROFILES:
        return jsonify(error=f"Unknown IGES profile: {profile}"), 400

    heal = _flag(request.form.get("heal"), False)
    dedupe = _flag(request.form.get("dedupe")) if "dedupe" in request.form else None
    annotate = _flag(request.form.get("annotate"), True)

    tmp = tempfile.mkdtemp()
    src = os.path.join(tmp, "in.step")
    base = os.path.splitext(secure_filename(f.filename) or "model")[0]
    try:
        f.save(src)
        if mode == "iges":
            name = f"{base}_{profile}.igs"
            out = os.path.join(tmp, name)
            report = step_to_iges(src, out, profile=profile, heal=heal, dedupe=dedupe)
        elif mode == "dxf":
            name = f"{base}_views.dxf"
            out = os.path.join(tmp, name)
            report = step_to_dxf(src, out, annotate=annotate)
        else:
            name = f"{base}_3d.dxf"
            out = os.path.join(tmp, name)
            report = step_to_dxf_3d(src, out)
        with open(out, "rb") as fh:
            payload = fh.read()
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

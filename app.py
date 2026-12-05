"""
Exact-measurement 3D viewer (STEP + Open CASCADE).

Run:   python app.py        ->  http://127.0.0.1:5001
Independent of the original GLB viewer (different folder, different port).
"""
import os
import time
import uuid
from collections import OrderedDict

from flask import Flask, Response, jsonify, render_template, request
from werkzeug.utils import secure_filename

from cad_engine import CAD_LOCK, CadError, Model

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
def index():
    return render_template("index.html")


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

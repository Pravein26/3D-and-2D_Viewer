import math, os, tempfile
from flask import Flask, request, send_file, jsonify

import ezdxf
from ezdxf import units

import OCC

from OCC.Core.STEPControl import STEPControl_Reader
from OCC.Core.STEPCAFControl import STEPCAFControl_Reader
from OCC.Core.IGESCAFControl import IGESCAFControl_Writer
from OCC.Core.IFSelect import IFSelect_RetDone
from OCC.Core.Interface import Interface_Static
from OCC.Core.TDocStd import TDocStd_Document
from OCC.Core.TCollection import TCollection_ExtendedString
from OCC.Core.HLRBRep import HLRBRep_Algo, HLRBRep_HLRToShape
from OCC.Core.HLRAlgo import HLRAlgo_Projector
from OCC.Core.gp import gp_Ax2, gp_Pnt, gp_Dir
from OCC.Core.TopExp import TopExp_Explorer
from OCC.Core.TopAbs import TopAbs_EDGE
from OCC.Core.TopoDS import topods
from OCC.Core.BRepAdaptor import BRepAdaptor_Curve
from OCC.Core.GCPnts import GCPnts_TangentialDeflection
from OCC.Core.GeomAbs import GeomAbs_Line

app = Flask(__name__, static_folder="static", static_url_path="")


# ---------- STEP -> IGES (keeps geometry, colours, names, layers) ----------
def step_to_iges(step_path, iges_path):
    doc = TDocStd_Document(TCollection_ExtendedString("doc"))
    rd = STEPCAFControl_Reader()
    rd.SetColorMode(True); rd.SetNameMode(True); rd.SetLayerMode(True)
    if rd.ReadFile(step_path) != IFSelect_RetDone:
        raise ValueError("Could not read the STEP file.")
    if not rd.Transfer(doc):
        raise ValueError("STEP transfer failed.")
    Interface_Static.SetCVal("write.iges.unit", "MM")
    wr = IGESCAFControl_Writer()
    wr.SetColorMode(True); wr.SetNameMode(True); wr.SetLayerMode(True)
    wr.Transfer(doc)
    if not wr.Write(iges_path):
        raise ValueError("IGES write failed.")


# ---------- STEP -> DXF (Top / Front / Right / ISO, 1:1 mm) ----------
def read_step_shape(path):
    rd = STEPControl_Reader()
    if rd.ReadFile(path) != IFSelect_RetDone:
        raise ValueError("Could not read the STEP file.")
    rd.TransferRoots()
    return rd.OneShape()


def edges_to_polylines(compound):
    """Return list of [(x, y), ...]. HLR output lies in the view's XY plane."""
    out = []
    if compound is None or compound.IsNull():
        return out
    exp = TopExp_Explorer(compound, TopAbs_EDGE)
    while exp.More():
        c = BRepAdaptor_Curve(topods.Edge(exp.Current()))
        f, l = c.FirstParameter(), c.LastParameter()
        if c.GetType() == GeomAbs_Line:
            a, b = c.Value(f), c.Value(l)
            out.append([(a.X(), a.Y()), (b.X(), b.Y())])
        else:
            d = GCPnts_TangentialDeflection(c, math.radians(2), 0.01)
            pts = [d.Value(i) for i in range(1, d.NbPoints() + 1)]
            out.append([(p.X(), p.Y()) for p in pts])
        exp.Next()
    return out


def project(shape, zdir, xdir):
    ax = gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(*zdir), gp_Dir(*xdir))
    algo = HLRBRep_Algo()
    algo.Add(shape)
    algo.Projector(HLRAlgo_Projector(ax))
    algo.Update()
    algo.Hide()
    h = HLRBRep_HLRToShape(algo)
    vis, hid = [], []
    for fn in ("VCompound", "Rg1LineVCompound", "OutLineVCompound"):
        vis += edges_to_polylines(getattr(h, fn)())
    for fn in ("HCompound", "Rg1LineHCompound", "OutLineHCompound"):
        hid += edges_to_polylines(getattr(h, fn)())
    return vis, hid


def bbox(polys):
    xs = [p[0] for pl in polys for p in pl]
    ys = [p[1] for pl in polys for p in pl]
    return min(xs), min(ys), max(xs), max(ys)


def step_to_dxf(step_path, dxf_path):
    shape = read_step_shape(step_path)
    views = {  # name: (view direction toward viewer, view X axis)
        "FRONT": ((0, -1, 0), (1, 0, 0)),
        "TOP":   ((0, 0, 1), (1, 0, 0)),
        "RIGHT": ((1, 0, 0), (0, 1, 0)),
        "ISO":   ((1, -1, 1), (1, 1, 0)),
    }
    data = {n: project(shape, z, x) for n, (z, x) in views.items()}
    box = {n: bbox(v + h) for n, (v, h) in data.items()}
    w = {n: b[2] - b[0] for n, b in box.items()}
    h_ = {n: b[3] - b[1] for n, b in box.items()}
    gap = 0.25 * max(list(w.values()) + list(h_.values()))

    # Third-angle layout: FRONT centre, TOP above, RIGHT to the right, ISO top-right
    pos = {"FRONT": (0, 0)}
    pos["TOP"] = (0, h_["FRONT"] + gap)
    pos["RIGHT"] = (w["FRONT"] + gap, 0)
    pos["ISO"] = (w["FRONT"] + gap, h_["FRONT"] + gap)

    doc = ezdxf.new("R2010", setup=True)
    doc.units = units.MM
    doc.layers.add("VISIBLE", color=7)
    doc.layers.add("HIDDEN", color=8, linetype="HIDDEN")
    doc.layers.add("LABELS", color=3)
    msp = doc.modelspace()
    for n, (vis, hid) in data.items():
        x0, y0, _, _ = box[n]
        dx, dy = pos[n][0] - x0, pos[n][1] - y0
        for polys, layer in ((vis, "VISIBLE"), (hid, "HIDDEN")):
            for pl in polys:
                pts = [(x + dx, y + dy) for x, y in pl]
                if len(pts) == 2:
                    msp.add_line(pts[0], pts[1], dxfattribs={"layer": layer})
                elif len(pts) > 2:
                    msp.add_lwpolyline(pts, dxfattribs={"layer": layer})
        msp.add_text(n + (" (isometric, foreshortened)" if n == "ISO" else ""),
                     height=max(2.0, 0.04 * max(w.values())),
                     dxfattribs={"layer": "LABELS"}).set_placement(
            (pos[n][0], pos[n][1] - 0.08 * max(h_.values()) - 2))
    doc.saveas(dxf_path)


# ---------- Web ----------
@app.route("/")
def index():
    return app.send_static_file("index.html")


@app.route("/convert", methods=["POST"])
def convert():
    mode = request.form.get("mode")
    f = request.files.get("file")
    if mode not in ("iges", "dxf") or not f:
        return jsonify(error="Choose a mode and a STEP file."), 400
    if not f.filename.lower().endswith((".step", ".stp")):
        return jsonify(error="Please upload a .step or .stp file."), 400
    tmp = tempfile.mkdtemp()
    src = os.path.join(tmp, "in.step")
    f.save(src)
    base = os.path.splitext(os.path.basename(f.filename))[0]
    try:
        if mode == "iges":
            out, name = os.path.join(tmp, "out.igs"), base + ".igs"
            step_to_iges(src, out)
        else:
            out, name = os.path.join(tmp, "out.dxf"), base + "_views.dxf"
            step_to_dxf(src, out)
    except Exception as e:
        return jsonify(error=str(e)), 500
    return send_file(out, as_attachment=True, download_name=name)


if __name__ == "__main__":
    app.run(debug=False, port=5000)

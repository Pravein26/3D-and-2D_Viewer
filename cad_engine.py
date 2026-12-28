import colorsys
import math
import os
import threading
import datetime

import ezdxf
from ezdxf import units, zoom
from ezdxf.enums import TextEntityAlignment
import numpy as np
from OCP.Bnd import Bnd_Box
from OCP.BRep import BRep_Builder, BRep_Tool
from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
from OCP.BRepBndLib import BRepBndLib
from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeVertex
from OCP.BRepExtrema import BRepExtrema_DistShapeShape
from OCP.BRepGProp import BRepGProp
from OCP.BRepLib import BRepLib_ToolTriangulatedShape
from OCP.BRepMesh import BRepMesh_IncrementalMesh
from OCP.BRepTools import BRepTools
from OCP.GCPnts import GCPnts_TangentialDeflection
from OCP.GeomAbs import (GeomAbs_Circle, GeomAbs_Cone, GeomAbs_Cylinder,
                         GeomAbs_Ellipse, GeomAbs_Line, GeomAbs_Plane,
                         GeomAbs_Sphere, GeomAbs_Torus)
from OCP.GProp import GProp_GProps
from OCP.HLRAlgo import HLRAlgo_Projector
from OCP.HLRBRep import HLRBRep_Algo, HLRBRep_HLRToShape
from OCP.IFSelect import IFSelect_RetDone
from OCP.IGESCAFControl import IGESCAFControl_Writer
from OCP.IGESControl import IGESControl_Controller
from OCP.Interface import Interface_Static
from OCP.STEPCAFControl import STEPCAFControl_Reader
from OCP.STEPControl import STEPControl_Reader
from OCP.TCollection import TCollection_ExtendedString
from OCP.TDocStd import TDocStd_Document
from OCP.TopAbs import (TopAbs_EDGE, TopAbs_FACE, TopAbs_REVERSED,
                        TopAbs_SOLID, TopAbs_VERTEX)
from OCP.TopExp import TopExp_Explorer
from OCP.TopLoc import TopLoc_Location
from OCP.TopoDS import TopoDS, TopoDS_Compound
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

# One global lock: OCC objects are not safe to share between threads.
CAD_LOCK = threading.RLock()

PARALLEL_TOL = 1e-6      # |cross| below this -> directions treated as parallel
COAXIAL_TOL = 1e-5       # mm, axis-to-axis offset for "same axis"
TYPE_NAMES = {
    GeomAbs_Plane: "plane",
    GeomAbs_Cylinder: "cylinder",
    GeomAbs_Cone: "cone",
    GeomAbs_Sphere: "sphere",
    GeomAbs_Torus: "torus",
}


def _cast(kind, shape):
    """TopoDS casts are TopoDS.Face_s in OCP 7.x and TopoDS.Face in newer builds."""
    fn = getattr(TopoDS, kind + "_s", None) or getattr(TopoDS, kind)
    return fn(shape)


class ShapeMap:
    """dict keyed by TopoDS shape identity (IsSame: ignores orientation).
    OCP's own == compares orientation too, so a plain dict would treat the
    same edge seen from two faces as two different edges."""

    def __init__(self):
        self._b = {}

    def _find(self, key):
        for k, v in self._b.get(hash(key), ()):
            if k.IsSame(key):
                return v
        return None

    def get(self, key, default=None):
        v = self._find(key)
        return default if v is None else v

    def __contains__(self, key):
        return self._find(key) is not None

    def setdefault(self, key, default):
        v = self._find(key)
        if v is None:
            self._b.setdefault(hash(key), []).append((key, default))
            return default
        return v

    def __setitem__(self, key, value):
        v = self._find(key)
        if v is None:
            self._b.setdefault(hash(key), []).append((key, value))
        else:
            bucket = self._b[hash(key)]
            for i, (k, _) in enumerate(bucket):
                if k.IsSame(key):
                    bucket[i] = (k, value)

    def values(self):
        for bucket in self._b.values():
            for _, v in bucket:
                yield v


class CadError(Exception):
    """Raised for problems the user should see (bad file, bad pick, ...)."""


# --------------------------------------------------------------------------
# small vector helpers (plain tuples / numpy)
# --------------------------------------------------------------------------
def _v(p):
    return np.array([p.X(), p.Y(), p.Z()], dtype=float)


def _dir(d):
    return np.array([d.X(), d.Y(), d.Z()], dtype=float)


def _unit(a):
    n = np.linalg.norm(a)
    return a / n if n > 0 else a


def _l(a):
    return [float(a[0]), float(a[1]), float(a[2])]


def _gp(a):
    return gp_Pnt(float(a[0]), float(a[1]), float(a[2]))


def _dist_shapes(s1, s2):
    """Exact minimum distance between two shapes -> (value, p1, p2)."""
    d = BRepExtrema_DistShapeShape(s1, s2)
    if not d.IsDone() or d.NbSolution() < 1:
        raise CadError("Distance computation failed for these shapes.")
    return float(d.Value()), _v(d.PointOnShape1(1)), _v(d.PointOnShape2(1))


# --------------------------------------------------------------------------
# Model
# --------------------------------------------------------------------------
class Model:
    def __init__(self, path, name):
        self.path = path
        self.name = name
        self.shape = None
        self.faces = []          # list[TopoDS_Face]
        self.face_part = []      # face index -> part index
        self.parts = []          # [{"name":..., "faces":[...]}]
        self.part_shapes = []    # part index -> TopoDS_Shape
        self.neighbors = {}      # face index -> set(face index)
        self._edge_faces = None
        self.mesh = None         # filled by tessellate()
        self.bbox = None
        self._hole_cache = {}
        self._source_parts = None  # XCAF part names / colours when STEP supplies them
        with CAD_LOCK:
            self._load(path)
            self._index()
            self.tessellate()

    # ---- loading ---------------------------------------------------------
    def _load(self, path):
        # STEPCAF retains assembly leaves, names and surface colours.  The plain
        # STEP reader below is kept as a compatibility fallback for older or
        # geometry-only STEP files.
        try:
            leaves = _leaf_components(path)
            if leaves:
                compound, builder = TopoDS_Compound(), BRep_Builder()
                builder.MakeCompound(compound)
                for leaf in leaves:
                    builder.Add(compound, leaf["shape"])
                self.shape = compound
                self._source_parts = leaves
                return
        except Exception:
            # Names/colours are optional metadata; never reject valid geometry
            # merely because an exporter has incomplete XCAF metadata.
            self._source_parts = None

        reader = STEPControl_Reader()
        status = reader.ReadFile(path)
        if status != IFSelect_RetDone:
            raise CadError("Could not read this STEP file.")
        if reader.TransferRoots() < 1:
            raise CadError("The STEP file contains no transferable geometry.")
        shape = reader.OneShape()
        if shape.IsNull():
            raise CadError("The STEP file produced an empty shape.")
        self.shape = shape

    def _index(self):
        solids = []
        exp = TopExp_Explorer(self.shape, TopAbs_SOLID)
        while exp.More():
            solids.append(exp.Current())
            exp.Next()

        if self._source_parts:
            groups = self._source_parts
        else:
            groups = [{"name": f"Part {i + 1}", "shape": shape}
                      for i, shape in enumerate(solids if solids else [self.shape])]
        self.part_shapes = [part["shape"] for part in groups]
        self._face_ids = ShapeMap()  # TopoDS_Face -> face index (IsSame identity)
        for gi, source_part in enumerate(groups):
            grp = source_part["shape"]
            ids = []
            fe = TopExp_Explorer(grp, TopAbs_FACE)
            while fe.More():
                f = _cast("Face", fe.Current())
                fe.Next()
                if f in self._face_ids:
                    continue
                self._face_ids[f] = len(self.faces)
                ids.append(len(self.faces))
                self.faces.append(f)
                self.face_part.append(gi)
            part = {"name": source_part.get("name") or f"Part {gi + 1}", "faces": ids,
                    "path": source_part.get("path", [])}
            color = _color_rgb(source_part.get("color"))
            if color is not None:
                part["color"] = color
            self.parts.append(part)
        if not self.faces:
            raise CadError("No faces found in this STEP file.")

        # adjacency: edge -> faces that use it
        self._edge_faces = ShapeMap()
        for fid, face in enumerate(self.faces):
            ex = TopExp_Explorer(face, TopAbs_EDGE)
            while ex.More():
                lst = self._edge_faces.setdefault(_cast("Edge", ex.Current()), [])
                if fid not in lst:
                    lst.append(fid)
                ex.Next()
        self.neighbors = {i: set() for i in range(len(self.faces))}
        for ids in self._edge_faces.values():
            for a in ids:
                for b in ids:
                    if a != b:
                        self.neighbors[a].add(b)

    # ---- tessellation (display only) ---------------------------------------
    def tessellate(self):
        box = Bnd_Box()
        BRepBndLib.Add_s(self.shape, box)
        lo, hi = box.CornerMin(), box.CornerMax()
        x0, y0, z0, x1, y1, z1 = lo.X(), lo.Y(), lo.Z(), hi.X(), hi.Y(), hi.Z()
        diag = math.sqrt((x1 - x0) ** 2 + (y1 - y0) ** 2 + (z1 - z0) ** 2) or 1.0
        self.bbox = {"min": [x0, y0, z0], "max": [x1, y1, z1], "diag": diag}

        BRepMesh_IncrementalMesh(self.shape, max(diag * 2e-4, 1e-4), False, 0.2, True)

        pos, nrm, idx, tri_face = [], [], [], []
        edge_lines = []     # flat [x,y,z, x,y,z, ...] segment pairs
        part_ranges = []
        vcount = 0
        tcount = 0

        for part in self.parts:
            v_start, t_start, e_start = vcount, tcount, len(edge_lines)
            for fid in part["faces"]:
                face = self.faces[fid]
                loc = TopLoc_Location()
                tri = BRep_Tool.Triangulation_s(face, loc)
                if tri is None:
                    continue
                trsf = loc.Transformation()
                n = tri.NbNodes()
                try:
                    BRepLib_ToolTriangulatedShape.ComputeNormals_s(face, tri)
                except Exception:
                    pass
                has_n = tri.HasNormals()
                reverse = face.Orientation() == TopAbs_REVERSED
                pts = np.empty((n, 3))
                nor = np.zeros((n, 3))
                for i in range(1, n + 1):
                    p = tri.Node(i).Transformed(trsf)
                    pts[i - 1] = (p.X(), p.Y(), p.Z())
                    if has_n:
                        d = tri.Normal(i).Transformed(trsf)
                        nor[i - 1] = (d.X(), d.Y(), d.Z())
                if reverse:                 # surface normal -> outward solid normal
                    nor = -nor
                nt = tri.NbTriangles()
                tris = np.empty((nt, 3), dtype=np.uint32)
                for i in range(1, nt + 1):
                    a, b, c = tri.Triangle(i).Get()
                    if reverse:
                        b, c = c, b
                    tris[i - 1] = (a - 1 + vcount, b - 1 + vcount, c - 1 + vcount)
                pos.append(pts)
                nrm.append(nor)
                idx.append(tris)
                tri_face.append(np.full(nt, fid, dtype=np.uint32))
                # B-rep edges (exact edge polylines from the same tessellation)
                self._collect_edges(face, tri, trsf, pts, edge_lines)
                vcount += n
                tcount += nt
            part_ranges.append({"vStart": v_start, "vEnd": vcount,
                                "tStart": t_start, "tEnd": tcount,
                                "eStart": e_start, "eEnd": len(edge_lines)})

        if tcount == 0:
            raise CadError("Tessellation produced no triangles.")
        self.mesh = {
            "positions": np.vstack(pos).astype("<f4"),
            "normals": np.vstack(nrm).astype("<f4"),
            "indices": np.vstack(idx).astype("<u4"),
            "tri_face": np.concatenate(tri_face).astype("<u4"),
            "edges": np.asarray(edge_lines, dtype="<f4").reshape(-1),
            "part_ranges": part_ranges,
        }

    def _collect_edges(self, face, tri, trsf, pts, out):
        ex = TopExp_Explorer(face, TopAbs_EDGE)
        while ex.More():
            edge = _cast("Edge", ex.Current())
            ex.Next()
            try:
                loc = TopLoc_Location()
                poly = BRep_Tool.PolygonOnTriangulation_s(edge, tri, loc)
                if poly is None:
                    continue
                nodes = [poly.Node(i) for i in range(1, poly.NbNodes() + 1)]
            except Exception:
                continue
            for a, b in zip(nodes[:-1], nodes[1:]):
                out.extend(pts[a - 1])
                out.extend(pts[b - 1])

    def blob(self):
        """Binary payload for the browser + the offsets that describe it."""
        m = self.mesh
        order = ["positions", "normals", "indices", "tri_face", "edges"]
        chunks, layout, offset = [], {}, 0
        for key in order:
            raw = m[key].tobytes()
            layout[key] = {"offset": offset, "length": len(raw),
                           "count": int(m[key].size)}
            chunks.append(raw)
            offset += len(raw)
        return b"".join(chunks), layout

    def meta(self):
        _, layout = self.blob()
        faces = []
        for i, f in enumerate(self.faces):
            s = BRepAdaptor_Surface(f)
            faces.append({"type": TYPE_NAMES.get(s.GetType(), "other"),
                          "part": self.face_part[i]})
        return {"name": self.name, "bbox": self.bbox, "parts": self.parts,
                "partRanges": self.mesh["part_ranges"], "faces": faces,
                "layout": layout}

    # ---- face helpers ----------------------------------------------------
    def face(self, fid):
        if not isinstance(fid, int) or fid < 0 or fid >= len(self.faces):
            raise CadError("That face does not exist in this model.")
        return self.faces[fid]

    def _mesh_points(self, face_ids):
        """Tessellation vertices of faces (they include the exact boundary)."""
        m = self.mesh
        tris = np.isin(m["tri_face"], list(face_ids))
        vi = np.unique(m["indices"][tris].reshape(-1))
        return m["positions"][vi].astype(float)

    def _plane(self, fid):
        face = self.face(fid)
        s = BRepAdaptor_Surface(face)
        if s.GetType() != GeomAbs_Plane:
            raise CadError("Select a flat (planar) face.")
        pl = s.Plane()
        n = _dir(pl.Axis().Direction())
        if face.Orientation() == TopAbs_REVERSED:
            n = -n                      # outward-pointing normal
        return _v(pl.Location()), n

    def face_area(self, face):
        props = GProp_GProps()
        BRepGProp.SurfaceProperties_s(face, props)
        return float(props.Mass())

    # ---- hole / cylinder analysis -----------------------------------------
    def _cyl(self, fid):
        face = self.face(fid)
        s = BRepAdaptor_Surface(face)
        if s.GetType() != GeomAbs_Cylinder:
            raise CadError("Select the wall of a hole (a cylindrical face).")
        c = s.Cylinder()
        ax = c.Axis()
        origin, d = _v(ax.Location()), _unit(_dir(ax.Direction()))
        return face, float(c.Radius()), origin, d

    def _is_concave(self, face, r, origin, d):
        """True when the material is OUTSIDE the cylinder (a hole)."""
        u0, u1, v0, v1 = BRepTools.UVBounds_s(face)
        s = BRepAdaptor_Surface(face)
        p = _v(s.Value((u0 + u1) / 2, (v0 + v1) / 2))
        radial = p - origin
        radial -= np.dot(radial, d) * d
        radial = _unit(radial)
        # outward normal of the SOLID at p
        from OCP.BRepGProp import BRepGProp_Face
        from OCP.gp import gp_Vec
        bf = BRepGProp_Face(face)
        pnt, vec = gp_Pnt(), gp_Vec()
        bf.Normal((u0 + u1) / 2, (v0 + v1) / 2, pnt, vec)
        n = _unit(np.array([vec.X(), vec.Y(), vec.Z()]))
        return float(np.dot(n, radial)) < 0

    def hole_group(self, fid):
        """All coaxial, same-radius cylindrical faces connected to fid
        (some CAD systems split one hole into two half cylinders)."""
        if fid in self._hole_cache:
            return self._hole_cache[fid]
        _, r, o, d = self._cyl(fid)
        group, todo = {fid}, [fid]
        while todo:
            cur = todo.pop()
            for nb in self.neighbors[cur]:
                if nb in group:
                    continue
                s = BRepAdaptor_Surface(self.faces[nb])
                if s.GetType() != GeomAbs_Cylinder:
                    continue
                c = s.Cylinder()
                if abs(c.Radius() - r) > 1e-6:
                    continue
                d2 = _unit(_dir(c.Axis().Direction()))
                o2 = _v(c.Axis().Location())
                if np.linalg.norm(np.cross(d, d2)) > PARALLEL_TOL:
                    continue
                off = o2 - o
                off -= np.dot(off, d) * d
                if np.linalg.norm(off) > COAXIAL_TOL:
                    continue
                group.add(nb)
                todo.append(nb)
        result = sorted(group)
        for g in result:
            self._hole_cache[g] = result
        return result

    def hole_info(self, fid):
        group = self.hole_group(fid)
        face, r, o, d = self._cyl(group[0])
        concave = self._is_concave(face, r, o, d)

        pts = self._mesh_points(group)
        t = (pts - o) @ d
        t0, t1 = float(t.min()), float(t.max())
        p_start, p_end = o + d * t0, o + d * t1
        center = (p_start + p_end) / 2
        length = t1 - t0

        ends = self._classify_ends(group, o, d, t0, t1)
        if concave:
            if all(e["status"] == "open" for e in ends) and len(ends) == 2:
                kind = "through hole"
            else:
                kind = "blind hole / pocket"
        else:
            kind = "boss / shaft"

        return {
            "faceIds": group, "radius": r, "diameter": 2 * r,
            "axisOrigin": _l(o), "axisDir": _l(d),
            "start": _l(p_start), "end": _l(p_end), "center": _l(center),
            "t0": t0, "t1": t1, "length": length,
            "concave": concave, "kind": kind, "ends": ends,
        }

    def _classify_ends(self, group, o, d, t0, t1):
        """Look at the circular edges closing the cylinder. An edge that is an
        INNER wire of the neighbouring face means the hole opens there; an
        OUTER wire means a floor / step closes it."""
        gset = set(group)
        out = []
        seen = ShapeMap()
        for fid in group:
            ex = TopExp_Explorer(self.faces[fid], TopAbs_EDGE)
            while ex.More():
                edge = _cast("Edge", ex.Current())
                ex.Next()
                if BRep_Tool.IsClosed_s(edge, self.faces[fid]):
                    continue                       # seam
                if edge in seen:
                    continue
                seen[edge] = True
                adj = self._edge_faces.get(edge, [])
                others = [a for a in adj if a not in gset]
                if len(adj) - len(others) >= 2:
                    continue                       # edge between two group faces
                curve = BRepAdaptor_Curve(edge)
                if curve.GetType() != GeomAbs_Circle:
                    continue
                pc = _v(curve.Circle().Location())
                tt = float(np.dot(pc - o, d))
                at_start = abs(tt - t0) <= abs(tt - t1)
                if not others:
                    status, adj_type = "open", "free edge"
                else:
                    af = self.faces[others[0]]
                    outer = BRepTools.OuterWire_s(af)
                    is_outer = False
                    we = TopExp_Explorer(outer, TopAbs_EDGE)
                    while we.More():
                        if we.Current().IsSame(edge):
                            is_outer = True
                            break
                        we.Next()
                    status = "closed" if is_outer else "open"
                    adj_type = TYPE_NAMES.get(BRepAdaptor_Surface(af).GetType(), "other")
                out.append({"t": tt, "side": "start" if at_start else "end",
                            "status": status, "adjacent": adj_type})
        # keep one entry per side (a split hole may report several arcs)
        merged = {}
        for e in out:
            cur = merged.get(e["side"])
            if cur is None or (cur["status"] == "open" and e["status"] == "closed"):
                merged[e["side"]] = e
        return [merged[k] for k in ("start", "end") if k in merged]

    def _compound(self, face_ids):
        comp = TopoDS_Compound()
        b = BRep_Builder()
        b.MakeCompound(comp)
        for f in face_ids:
            b.Add(comp, self.faces[f])
        return comp

    def export_parts_step(self, indices, step_path):
        """Write the selected parts, in their original positions, to one STEP file."""
        with CAD_LOCK:
            from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
            _set_static_str("write.step.unit", "MM")
            comp, builder = TopoDS_Compound(), BRep_Builder()
            builder.MakeCompound(comp)
            for i in indices:
                builder.Add(comp, self.part_shapes[i])
            wr = STEPControl_Writer()
            wr.Transfer(comp, STEPControl_AsIs)
            if wr.Write(step_path) != IFSelect_RetDone:
                raise CadError("Could not extract these parts to STEP.")

    def leaves(self, indices):
        """Selected parts, copied without mesh triangulation and coloured as the viewer shows them, ready for IGES."""
        with CAD_LOCK:
            from OCP.BRepBuilderAPI import BRepBuilderAPI_Copy
            out = []
            for i in indices:
                shp = self.part_shapes[i]
                try:
                    copied = BRepBuilderAPI_Copy(shp, True, False).Shape()
                    if not copied.IsNull():
                        shp = copied
                except Exception:
                    pass
                out.append({
                    "name": self.parts[i]["name"],
                    "shape": shp,
                    "color": _display_color(self.parts[i].get("color"), i),
                })
            return out

    # ---- public measurement API --------------------------------------------
    def measure(self, req):
        kind = req.get("type")
        with CAD_LOCK:
            fn = {
                "face_info": self._m_face_info,
                "hole": self._m_hole,
                "point_point": self._m_point_point,
                "face_face": self._m_face_face,
                "surface_hole": self._m_surface_hole,
                "hole_hole": self._m_hole_hole,
                "pitch": self._m_pitch,
                "part_info": self._m_part_info,
            }.get(kind)
            if fn is None:
                raise CadError(f"Unknown measurement type: {kind!r}")
            return fn(req)

    # -- face info
    def _m_face_info(self, req):
        fid = req.get("face")
        face = self.face(fid)
        s = BRepAdaptor_Surface(face)
        t = TYPE_NAMES.get(s.GetType(), "other")
        rows = [("Surface type", t), ("Area", f"{self.face_area(face):.4f} mm²")]
        draw = {"faces": [fid], "segments": [], "rings": [], "points": []}
        title = f"Face {fid} ({t})"
        primary = None
        if t == "cylinder":
            h = self.hole_info(fid)
            return self._hole_result(h, fid)
        if t == "plane":
            o, n = self._plane(fid)
            rows += [("Normal", _fmt3(n)), ("Point on plane", _fmt3(o))]
        elif t == "sphere":
            sp = s.Sphere()
            primary = ("Diameter", 2 * sp.Radius(), "mm")
            rows += [("Radius", f"{sp.Radius():.4f} mm"), ("Center", _fmt3(_v(sp.Location())))]
        elif t == "cone":
            c = s.Cone()
            rows += [("Half angle", f"{math.degrees(c.SemiAngle()):.4f}°"),
                     ("Axis", _fmt3(_unit(_dir(c.Axis().Direction()))))]
        elif t == "torus":
            tr = s.Torus()
            rows += [("Major radius", f"{tr.MajorRadius():.4f} mm"),
                     ("Minor radius", f"{tr.MinorRadius():.4f} mm")]
        return {"title": title, "primary": primary, "rows": _rows(rows), "draw": draw}

    # -- hole
    def _m_hole(self, req):
        fid = req.get("face")
        h = self.hole_info(fid)
        return self._hole_result(h, fid)

    def _hole_result(self, h, fid):
        ends = ", ".join(f"{e['side']}: {e['status']} ({e['adjacent']})" for e in h["ends"])
        rows = [
            ("Feature", h["kind"]),
            ("Radius", f"{h['radius']:.4f} mm"),
            ("Length along axis", f"{h['length']:.4f} mm"),
            ("Axis direction", _fmt3(h["axisDir"])),
            ("Center (mid-length)", _fmt3(h["center"])),
            ("Start point", _fmt3(h["start"])),
            ("End point", _fmt3(h["end"])),
        ]
        if ends:
            rows.append(("Ends", ends))
        if len(h["faceIds"]) > 1:
            rows.append(("Merged faces", str(len(h["faceIds"]))))
        return {
            "title": "Hole" if h["concave"] else "Cylinder",
            "primary": ("Diameter", h["diameter"], "mm"),
            "rows": _rows(rows),
            "draw": {
                "faces": h["faceIds"],
                "segments": [{"a": h["start"], "b": h["end"], "kind": "axis"}],
                "rings": [{"center": h["center"], "normal": h["axisDir"],
                           "radius": h["radius"]}],
                "points": [h["center"]],
            },
            "hole": {k: h[k] for k in ("diameter", "length", "kind")},
        }

    # -- point to point (snapped to the exact surface)
    def _snap(self, pick):
        face = self.face(pick.get("face"))
        raw = np.array(pick.get("point"), dtype=float)
        if raw.shape != (3,) or not np.all(np.isfinite(raw)):
            raise CadError("Invalid picked point.")
        tol = float(pick.get("tol", 0) or 0)

        # 1) vertices of the face
        best_v, best_vd = None, tol
        ve = TopExp_Explorer(face, TopAbs_VERTEX)
        while ve.More():
            p = _v(BRep_Tool.Pnt_s(_cast("Vertex", ve.Current())))
            dd = np.linalg.norm(p - raw)
            if dd <= best_vd:
                best_v, best_vd = p, dd
            ve.Next()
        if best_v is not None:
            return best_v, "vertex", float(np.linalg.norm(best_v - raw))

        vtx = BRepBuilderAPI_MakeVertex(_gp(raw)).Vertex()

        # 2) edges of the face
        best_e, best_ed = None, tol
        ee = TopExp_Explorer(face, TopAbs_EDGE)
        while ee.More():
            edge = ee.Current()
            ee.Next()
            try:
                dv, _, pe = _dist_shapes(vtx, edge)
            except CadError:
                continue
            if dv <= best_ed:
                best_e, best_ed = pe, dv
        if best_e is not None:
            return best_e, "edge", float(np.linalg.norm(best_e - raw))

        # 3) exact point on the surface
        _, _, ps = _dist_shapes(vtx, face)
        return ps, "surface", float(np.linalg.norm(ps - raw))

    def _m_point_point(self, req):
        picks = req.get("picks") or []
        if len(picks) != 2:
            raise CadError("Two points are needed.")
        (a, ka, ea), (b, kb, eb) = self._snap(picks[0]), self._snap(picks[1])
        delta = b - a
        dist = float(np.linalg.norm(delta))
        rows = [("Point A", f"{_fmt3(a)}  [{ka}]"), ("Point B", f"{_fmt3(b)}  [{kb}]"),
                ("ΔX", f"{delta[0]:.4f} mm"), ("ΔY", f"{delta[1]:.4f} mm"),
                ("ΔZ", f"{delta[2]:.4f} mm"),
                ("Click correction", f"{max(ea, eb):.4f} mm (removed by exact snapping)")]
        return {"title": "Point to point",
                "primary": ("Distance", dist, "mm"), "rows": _rows(rows),
                "draw": {"faces": [], "segments": [{"a": _l(a), "b": _l(b), "kind": "dim"}],
                         "rings": [], "points": [_l(a), _l(b)]}}

    # -- face to face
    def _m_face_face(self, req):
        fa, fb = req.get("a"), req.get("b")
        A, B = self.face(fa), self.face(fb)
        if fa == fb:
            raise CadError("Pick two different faces.")
        dist, pa, pb = _dist_shapes(A, B)
        rows = [("Minimum distance", f"{dist:.4f} mm"),
                ("Closest point on A", _fmt3(pa)), ("Closest point on B", _fmt3(pb))]
        sa, sb = BRepAdaptor_Surface(A), BRepAdaptor_Surface(B)
        if sa.GetType() == GeomAbs_Plane and sb.GetType() == GeomAbs_Plane:
            oa, na = self._plane(fa)
            ob, nb = self._plane(fb)
            cross = np.linalg.norm(np.cross(na, nb))
            ang = math.degrees(math.atan2(cross, abs(float(np.dot(na, nb)))))
            if cross < PARALLEL_TOL:
                rows.append(("Parallel plane spacing", f"{abs(float(np.dot(nb, ob - oa))):.4f} mm"))
            else:
                rows.append(("Angle between planes", f"{ang:.4f}°"))
        return {"title": "Face to face",
                "primary": ("Minimum distance", dist, "mm"), "rows": _rows(rows),
                "draw": {"faces": [fa, fb],
                         "segments": [{"a": _l(pa), "b": _l(pb), "kind": "dim"}],
                         "rings": [], "points": [_l(pa), _l(pb)]}}

    # -- surface to hole
    def _m_surface_hole(self, req):
        sid, hid = req.get("surface"), req.get("hole")
        po, n = self._plane(sid)
        h = self.hole_info(hid)
        o, d = np.array(h["axisOrigin"]), np.array(h["axisDir"])
        r = h["radius"]
        dot = float(np.dot(n, d))
        rows, segs = [], []
        faces = [sid] + h["faceIds"]

        center = np.array(h["center"])
        s_center = float(np.dot(n, center - po))
        foot = center - s_center * n

        comp_dist, pa, pb = _dist_shapes(self.faces[sid], self._compound(h["faceIds"]))

        if abs(abs(dot) - 1) < PARALLEL_TOL:
            # hole axis perpendicular to the surface: depth style measurement
            ps, pe = np.array(h["start"]), np.array(h["end"])
            ss = float(np.dot(n, ps - po))
            se = float(np.dot(n, pe - po))
            near, far = (("start", ps, ss), ("end", pe, se))
            if abs(se) < abs(ss):
                near, far = far, near
            primary = ("Surface to far end of hole", abs(far[2]), "mm")
            rows = [("Surface to near end of hole", f"{abs(near[2]):.4f} mm"),
                    ("Surface to far end of hole", f"{abs(far[2]):.4f} mm"),
                    ("Hole diameter", f"{h['diameter']:.4f} mm"),
                    ("Axis is", "perpendicular to the surface")]
            segs.append({"a": _l(far[1]), "b": _l(far[1] - far[2] * n), "kind": "dim"})
        elif abs(dot) < PARALLEL_TOL:
            axis_dist = abs(s_center)
            primary = ("Surface to hole center", axis_dist, "mm")
            rows = [("Surface to hole axis", f"{axis_dist:.4f} mm"),
                    ("Surface to nearest wall", f"{axis_dist - r:.4f} mm"),
                    ("Surface to farthest wall", f"{axis_dist + r:.4f} mm"),
                    ("Hole diameter", f"{h['diameter']:.4f} mm"),
                    ("Axis is", "parallel to the surface")]
            segs.append({"a": _l(center), "b": _l(foot), "kind": "dim"})
        else:
            ang = math.degrees(math.asin(min(1.0, abs(dot))))
            primary = ("Surface to hole center", abs(s_center), "mm")
            rows = [("Surface to hole center (perpendicular)", f"{abs(s_center):.4f} mm"),
                    ("Hole diameter", f"{h['diameter']:.4f} mm"),
                    ("Axis angle to surface normal", f"{math.degrees(math.acos(min(1.0, abs(dot)))):.4f}°"),
                    ("Axis angle to surface", f"{ang:.4f}°")]
            segs.append({"a": _l(center), "b": _l(foot), "kind": "dim"})
        rows.append(("Min distance, face to hole wall", f"{comp_dist:.4f} mm"))
        return {"title": "Surface to hole", "primary": primary, "rows": _rows(rows),
                "draw": {"faces": faces, "segments": segs,
                         "rings": [{"center": h["center"], "normal": h["axisDir"], "radius": r}],
                         "points": [h["center"]]}}

    # -- hole to hole
    def _m_hole_hole(self, req):
        ha, hb = self.hole_info(req.get("a")), self.hole_info(req.get("b"))
        if set(ha["faceIds"]) & set(hb["faceIds"]):
            raise CadError("Pick two different holes.")
        o1, d1 = np.array(ha["axisOrigin"]), np.array(ha["axisDir"])
        o2, d2 = np.array(hb["axisOrigin"]), np.array(hb["axisDir"])
        c1, c2 = np.array(ha["center"]), np.array(hb["center"])
        cross = np.cross(d1, d2)
        cn = float(np.linalg.norm(cross))
        w = o2 - o1
        rows = []
        if cn < PARALLEL_TOL:
            off = w - np.dot(w, d1) * d1
            axis_dist = float(np.linalg.norm(off))
            foot = c1 + (c2 - c1) - np.dot(c2 - c1, d1) * d1   # c2 projected on axis 1
            a_pt = c1 + np.dot(c2 - c1, d1) * d1
            seg = {"a": _l(a_pt), "b": _l(c2), "kind": "dim"}
            rows.append(("Axes", "parallel"))
        else:
            axis_dist = abs(float(np.dot(w, cross))) / cn
            # closest points between the two infinite axis lines
            A = np.array([[np.dot(d1, d1), -np.dot(d1, d2)],
                          [np.dot(d1, d2), -np.dot(d2, d2)]])
            bvec = np.array([np.dot(w, d1), np.dot(w, d2)])
            s, t = np.linalg.solve(A, bvec)
            seg = {"a": _l(o1 + s * d1), "b": _l(o2 + t * d2), "kind": "dim"}
            ang = math.degrees(math.asin(min(1.0, cn)))
            rows.append(("Angle between axes", f"{ang:.4f}°"))
        wall, pa, pb = _dist_shapes(self._compound(ha["faceIds"]), self._compound(hb["faceIds"]))
        rows = [("Hole A diameter", f"{ha['diameter']:.4f} mm"),
                ("Hole B diameter", f"{hb['diameter']:.4f} mm")] + rows
        rows += [("Distance between mid-length centers (3D)", f"{float(np.linalg.norm(c2 - c1)):.4f} mm"),
                 ("Wall to wall (minimum)", f"{wall:.4f} mm")]
        return {"title": "Hole to hole",
                "primary": ("Center to center (axis distance)", axis_dist, "mm"),
                "rows": _rows(rows),
                "draw": {"faces": ha["faceIds"] + hb["faceIds"], "segments": [seg],
                         "rings": [{"center": ha["center"], "normal": ha["axisDir"], "radius": ha["radius"]},
                                   {"center": hb["center"], "normal": hb["axisDir"], "radius": hb["radius"]}],
                         "points": [ha["center"], hb["center"]]}}

    # -- pitch (centre-to-centre along the automatically detected CAD axis)
    def _m_pitch(self, req):
        ha, hb = self.hole_info(req.get("a")), self.hole_info(req.get("b"))
        if set(ha["faceIds"]) & set(hb["faceIds"]):
            raise CadError("Pick two different holes.")
        a, b = np.array(ha["center"]), np.array(hb["center"])
        delta = b - a
        axis = int(np.argmax(np.abs(delta)))
        pitch = abs(float(delta[axis]))
        if pitch <= 1e-9:
            raise CadError("The two hole centres have no measurable X, Y, or Z pitch.")
        names = ("X", "Y", "Z")
        projected = a.copy()
        projected[axis] = b[axis]
        off_axis = float(np.linalg.norm(np.delete(delta, axis)))
        rows = [
            ("Detected pitch axis", names[axis]),
            ("Hole A centre", _fmt3(a)),
            ("Hole B centre", _fmt3(b)),
            ("ΔX", f"{delta[0]:.4f} mm"),
            ("ΔY", f"{delta[1]:.4f} mm"),
            ("ΔZ", f"{delta[2]:.4f} mm"),
            ("Off-axis deviation", f"{off_axis:.4f} mm"),
            ("Hole A diameter", f"{ha['diameter']:.4f} mm"),
            ("Hole B diameter", f"{hb['diameter']:.4f} mm"),
        ]
        return {"title": "Hole pitch",
                "primary": (f"{names[axis]}-axis pitch", pitch, "mm"), "rows": _rows(rows),
                "draw": {"faces": ha["faceIds"] + hb["faceIds"],
                         "segments": [{"a": _l(a), "b": _l(projected), "kind": "dim"}],
                         "rings": [{"center": ha["center"], "normal": ha["axisDir"], "radius": ha["radius"]},
                                   {"center": hb["center"], "normal": hb["axisDir"], "radius": hb["radius"]}],
                         "points": [ha["center"], hb["center"]]}}

    # -- whole-part dimensions, in the STEP model's global X/Y/Z coordinates
    def _m_part_info(self, req):
        idx = req.get("part")
        if not isinstance(idx, int) or isinstance(idx, bool) or not (0 <= idx < len(self.part_shapes)):
            raise CadError("That part does not exist in this model.")
        box = Bnd_Box()
        # Use analytic geometry without mesh or shape-tolerance inflation: this
        # is the manufacturing X/Y/Z size, not the display tessellation extent.
        BRepBndLib.AddOptimal_s(self.part_shapes[idx], box, False, False)
        if box.IsVoid():
            raise CadError("Could not calculate dimensions for this part.")
        lo, hi = box.CornerMin(), box.CornerMax()
        mn, mx = _v(lo), _v(hi)
        size = mx - mn
        rows = [
            ("X-axis distance", f"{size[0]:.4f} mm"),
            ("Y-axis distance", f"{size[1]:.4f} mm"),
            ("Z-axis distance", f"{size[2]:.4f} mm"),
            ("X range", f"{mn[0]:.4f} → {mx[0]:.4f} mm"),
            ("Y range", f"{mn[1]:.4f} → {mx[1]:.4f} mm"),
            ("Z range", f"{mn[2]:.4f} → {mx[2]:.4f} mm"),
        ]
        return {"title": f"Part dimensions — {self.parts[idx]['name']}",
                "primary": ("X-axis distance", float(size[0]), "mm"), "rows": _rows(rows),
                "draw": {"faces": self.parts[idx]["faces"], "segments": [], "rings": [], "points": []}}


def _fmt3(a):
    return f"({a[0]:.4f}, {a[1]:.4f}, {a[2]:.4f})"


def _rows(rows):
    return [{"label": k, "value": v} for k, v in rows]


def _color_rgb(color):
    """XCAF Quantity_Color -> browser RGB; None means the STEP had no colour."""
    if color is None:
        return None
    try:
        return [float(color.Red()), float(color.Green()), float(color.Blue())]
    except Exception:
        return None


# Keep in step with PART_COLORS and displayPartColor() in app.js.
PART_COLORS = (0xd0dce8, 0xe6c88f, 0x9edbb9, 0xd1b5ec, 0xeeaaaa, 0x9fd6eb)


def _display_color(rgb, index):
    """The colour the 3D viewer paints a part, as an OCC colour."""
    from OCP.Quantity import Quantity_Color, Quantity_TOC_RGB, Quantity_TOC_sRGB
    if rgb is None:
        c = PART_COLORS[index % len(PART_COLORS)]
        return Quantity_Color((c >> 16) / 255, (c >> 8 & 255) / 255, (c & 255) / 255,
                              Quantity_TOC_sRGB)
    h, l, s = colorsys.rgb_to_hls(*rgb)
    r, g, b = colorsys.hls_to_rgb(h, min(0.78, l + 0.10), min(1.0, s * 1.08))
    clamp = lambda x: min(1.0, max(0.0, float(x)))
    return Quantity_Color(clamp(r), clamp(g), clamp(b), Quantity_TOC_RGB)


# --------------------------------------------------------------------------
# STEP conversion (STEP -> IGES / STEP -> 2D DXF)
# --------------------------------------------------------------------------
def _set_static_str(key, val):
    fn = getattr(Interface_Static, "SetCVal_s", None) or getattr(Interface_Static, "SetCVal")
    fn(key, val)


def _set_static_int(key, val):
    fn = getattr(Interface_Static, "SetIVal_s", None) or getattr(Interface_Static, "SetIVal")
    fn(key, val)


# --------------------------------------------------------------------------
# IGES  (core behaviour unchanged: default profile "brep" == original output)
# --------------------------------------------------------------------------
# Different CMM / CAD importers understand different IGES entity families.
#   brep  : Manifold Solid B-Rep (186/514/510) + analytic surfaces (190/192)  <- original
#   faces : classic trimmed surfaces (144/142/143) + planes/revolutions
#   nurbs : trimmed surfaces with planes converted to NURBS (128) - the most
#           widely readable form when an importer ignores analytic surfaces
IGES_PROFILES = {
    "brep":  {"brep_mode": 1, "convert": "Off", "plane": "Plane"},
    "faces": {"brep_mode": 0, "convert": "Off", "plane": "Plane"},
    "nurbs": {"brep_mode": 0, "convert": "On",  "plane": "BSpline"},
    # calypso: modelled on a Siemens NX IGES that Zeiss Calypso reads perfectly -
    # every surface a NURBS (128) inside a trimmed surface (144), no 120/190/192/186,
    # closed (periodic) faces split in two like NX does, 1e-5 mm resolution.
    "calypso": {"brep_mode": 0, "convert": "On", "plane": "BSpline",
                "split_closed": True, "nurbs": True, "precision": 1e-5,
                "dedupe": True, "colors": True, "nx_flags": True},
    # experimental variants for faces that Calypso fails to draw (try them side by side)
    "calypso_tiled": {"brep_mode": 0, "convert": "On", "plane": "BSpline",
                      "split_closed": True, "nurbs": True, "precision": 1e-5,
                      "dedupe": True, "colors": True, "nx_flags": True, "tile_max_area": 2500.0},
    "calypso_tiled_fine": {"brep_mode": 0, "convert": "On", "plane": "BSpline",
                           "split_closed": True, "nurbs": True, "precision": 1e-5,
                           "dedupe": True, "colors": True, "nx_flags": True, "tile_max_area": 800.0},
}


def _count(shape, kind):
    n, ex = 0, TopExp_Explorer(shape, kind)
    while ex.More():
        n += 1
        ex.Next()
    return n


def _shape_stats(shape):
    """Volume / area / bbox / topology counts used to compare source vs output."""
    box = Bnd_Box()
    try:
        BRepBndLib.AddOptimal_s(shape, box, False, False)
    except Exception:
        BRepBndLib.Add_s(shape, box)
    lo, hi = box.CornerMin(), box.CornerMax()
    ap = GProp_GProps()
    BRepGProp.SurfaceProperties_s(shape, ap)
    nsol = _count(shape, TopAbs_SOLID)
    vol = None
    if nsol:
        vp = GProp_GProps()
        BRepGProp.VolumeProperties_s(shape, vp)
        vol = float(vp.Mass())
    return {"solids": nsol, "faces": _count(shape, TopAbs_FACE),
            "edges": _count(shape, TopAbs_EDGE), "area": float(ap.Mass()),
            "volume": vol,
            "bbox_min": [lo.X(), lo.Y(), lo.Z()], "bbox_max": [hi.X(), hi.Y(), hi.Z()]}


def _heal_shape(shape, tol=1e-5, merge_faces=False):
    """Optional shape healing before export (closes tiny gaps, fixes wires)."""
    from OCP.ShapeFix import ShapeFix_Shape
    fx = ShapeFix_Shape(shape)
    fx.SetPrecision(tol)
    fx.Perform()
    out = fx.Shape()
    if merge_faces:
        from OCP.ShapeUpgrade import ShapeUpgrade_UnifySameDomain
        u = ShapeUpgrade_UnifySameDomain(out, True, True, False)
        u.Build()
        out = u.Shape()
    return out


def _split_closed_faces(shape):
    """Split every closed (seam) face into two halves, as NX does for cylinders etc.
    Whole-NURBS periodic faces do not survive an IGES round trip; halves do."""
    from OCP.ShapeUpgrade import ShapeUpgrade_ShapeDivideClosed
    dv = ShapeUpgrade_ShapeDivideClosed(shape)
    dv.SetNbSplitPoints(1)
    dv.Perform()
    return dv.Result()


def _to_nurbs(shape):
    """Convert all surfaces (and curves) to NURBS geometry."""
    from OCP.BRepBuilderAPI import BRepBuilderAPI_NurbsConvert
    return BRepBuilderAPI_NurbsConvert(shape, True).Shape()


def _read_iges_shape(path):
    from OCP.IGESControl import IGESControl_Reader
    rd = IGESControl_Reader()
    if rd.ReadFile(path) != IFSelect_RetDone:
        raise CadError("Written IGES could not be read back.")
    rd.TransferRoots()
    shape = rd.OneShape()
    if shape.IsNull():
        raise CadError("Written IGES read back as an empty shape.")
    return shape


def verify_conversion(src_shape, out_shape, tol_rel=1e-3, tol_abs=1e-2):
    """Compare source and re-imported shapes -> {'ok', 'source', 'output', 'warnings'}."""
    a, b = _shape_stats(src_shape), _shape_stats(out_shape)
    warns = []
    if b["faces"] < a["faces"]:
        warns.append(f"Output has fewer faces ({b['faces']}) than source ({a['faces']}).")
    if a["area"] > 0 and abs(a["area"] - b["area"]) / a["area"] > tol_rel:
        warns.append(f"Surface area differs: {a['area']:.3f} -> {b['area']:.3f} mm2.")
    if a["volume"] and b["volume"] and abs(a["volume"] - b["volume"]) / a["volume"] > tol_rel:
        warns.append(f"Volume differs: {a['volume']:.3f} -> {b['volume']:.3f} mm3.")
    dbox = max(abs(x - y) for x, y in zip(a["bbox_min"] + a["bbox_max"], b["bbox_min"] + b["bbox_max"]))
    if dbox > tol_abs:
        warns.append(f"Bounding box shifted/scaled by up to {dbox:.4f} mm.")
    return {"ok": not warns, "source": a, "output": b, "warnings": warns}


def _solids_of(shape):
    out, ex = [], TopExp_Explorer(shape, TopAbs_SOLID)
    while ex.More():
        out.append(_cast("Solid", ex.Current()))
        ex.Next()
    return out


def _solid_key(solid):
    gp_ = GProp_GProps()
    BRepGProp.VolumeProperties_s(solid, gp_)
    com = gp_.CentreOfMass()
    return (round(gp_.Mass(), 3), round(com.X(), 3), round(com.Y(), 3), round(com.Z(), 3),
            _count(solid, TopAbs_FACE))


def _leaf_components(step_path):
    """Every leaf part of the STEP assembly as {name, color, shape (already placed)}."""
    from OCP.XCAFPrs import XCAFPrs_DocumentExplorer, XCAFPrs_DocumentExplorerFlags_None
    from OCP.XCAFDoc import XCAFDoc_ShapeTool
    from OCP.TDataStd import TDataStd_Name
    doc = TDocStd_Document(TCollection_ExtendedString("doc"))
    rd = STEPCAFControl_Reader()
    rd.SetColorMode(True)
    rd.SetNameMode(True)
    rd.SetLayerMode(True)
    if rd.ReadFile(step_path) != IFSelect_RetDone:
        raise CadError("Could not read the STEP file.")
    if not rd.Transfer(doc):
        raise CadError("STEP transfer failed.")
    leaves, ex = [], XCAFPrs_DocumentExplorer(doc, XCAFPrs_DocumentExplorerFlags_None)
    stack, n_asm = [], 0          # assemblies above the current node
    while ex.More():
        node = ex.Current()
        del stack[ex.CurrentDepth():]
        if node.IsAssembly:
            nm = TDataStd_Name()
            n_asm += 1
            label = (nm.Get().ToExtString() if node.RefLabel.FindAttribute(TDataStd_Name.GetID_s(), nm)
                     else f"Assembly {n_asm}")
            stack.append({"id": n_asm, "name": label})
        else:
            nm = TDataStd_Name()
            name = nm.Get().ToExtString() if node.RefLabel.FindAttribute(TDataStd_Name.GetID_s(), nm) else "part"
            st = node.Style
            color = st.GetColorSurf() if st.IsSetColorSurf() else None
            shape = XCAFDoc_ShapeTool.GetShape_s(node.RefLabel).Moved(node.Location)
            if name.strip().upper() in ("", "SOLID", "SHELL", "COMPOUND", "FACE", "PART"):
                name = f"{name.strip() or 'PART'}_{len(leaves) + 1}"      # unique, never anonymous
            leaves.append({"name": name, "color": color, "shape": shape, "path": list(stack)})
        ex.Next()
    if not leaves:
        raise CadError("STEP file contains no shapes.")
    return leaves


def _dedupe_leaves(leaves):
    """Drop solids that are exact copies (same volume, centre of mass, face count) of an
    earlier solid - bodies stacked on each other make the viewer flicker (z-fighting)."""
    seen, removed = {}, []
    builder = BRep_Builder()
    kept = []
    for lf in leaves:
        sols = _solids_of(lf["shape"])
        if not sols:
            kept.append(lf)
            continue
        keep = []
        for sol in sols:
            k = _solid_key(sol)
            if k in seen:
                removed.append({"part": lf["name"], "duplicate_of": seen[k], "volume": k[0],
                                "faces": k[4], "centre": [k[1], k[2], k[3]]})
            else:
                seen[k] = lf["name"]
                keep.append(sol)
        if len(keep) == len(sols):
            kept.append(lf)
        elif keep:
            comp = TopoDS_Compound()
            builder.MakeCompound(comp)
            for sol in keep:
                builder.Add(comp, sol)
            kept.append({**lf, "shape": comp})
    return kept, removed


def _tile_large_faces(shape, max_area):
    """Split faces bigger than max_area into smaller faces (big faces with many holes)."""
    from OCP.ShapeUpgrade import ShapeUpgrade_ShapeDivideArea
    dv = ShapeUpgrade_ShapeDivideArea(shape)
    dv.MaxArea = float(max_area)
    dv.Perform()
    return dv.Result()


def _write_iges_components(leaves, iges_path):
    """Write (name, colour, shape) parts through the XCAF writer -> IGES with colours/names."""
    from OCP.XCAFDoc import XCAFDoc_DocumentTool, XCAFDoc_ColorSurf
    from OCP.TDataStd import TDataStd_Name
    doc = TDocStd_Document(TCollection_ExtendedString("out"))
    st = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    ct = XCAFDoc_DocumentTool.ColorTool_s(doc.Main())
    added = 0
    for lf in leaves:
        shp = lf.get("shape")
        if shp is None or shp.IsNull():
            continue
        label = st.AddShape(shp, False)
        TDataStd_Name.Set_s(label, TCollection_ExtendedString(str(lf.get("name") or "part")))
        if lf.get("color") is not None:
            ct.SetColor(label, lf["color"], XCAFDoc_ColorSurf)
        added += 1
    if not added:
        raise CadError("No valid geometry to export to IGES.")
    wr = IGESCAFControl_Writer()
    wr.SetColorMode(True)
    wr.SetNameMode(True)
    wr.SetLayerMode(True)
    if not wr.Transfer(doc):
        raise CadError("IGES transfer failed.")
    if not wr.Write(iges_path):
        raise CadError("IGES write failed.")


def apply_iges_use_flags(iges_path):
    """Give every 2D trimming curve the IGES 'Entity Use Flag = 05 (parametric)'.

    IGES requires the curve in the parameter space of a surface (the B curve of a type 142
    Curve-on-Surface) to carry use flag 05 in its directory entry. OpenCASCADE sets it only
    on the 142 itself; Siemens NX (whose files Calypso reads) sets it on the curves too.
    Returns the number of directory entries changed."""
    with open(iges_path, "r", errors="replace", newline="") as fh:
        lines = fh.read().splitlines(keepends=True)
    d_idx = [i for i, l in enumerate(lines) if len(l) > 72 and l[72] == "D"]
    p_idx = [i for i, l in enumerate(lines) if len(l) > 72 and l[72] == "P"]
    de = {}
    for k in range(0, len(d_idx) - 1, 2):
        a, b = lines[d_idx[k]], lines[d_idx[k + 1]]
        try:
            de[int(a[73:80])] = {"type": int(a[0:8]), "pd": int(a[8:16]),
                                 "nl": int(b[24:32]), "line": d_idx[k]}
        except ValueError:
            continue

    def params(entry):
        return "".join(lines[p_idx[entry["pd"] - 1 + j]][:64] for j in range(entry["nl"])) \
            .replace(" ", "").rstrip(";").split(",")

    targets = set()
    for entry in de.values():
        if entry["type"] != 142:
            continue
        try:
            b = int(params(entry)[3])               # BPTR: curve in parameter space
        except (ValueError, IndexError):
            continue
        if b not in de:
            continue
        targets.add(b)
        if de[b]["type"] == 102:                    # composite -> its member curves too
            q = params(de[b])
            targets.update(int(x) for x in q[2:2 + int(q[1])] if int(x) in de)
    for seq in targets:
        i = de[seq]["line"]
        l = lines[i]
        lines[i] = l[:68] + "05" + l[70:]           # status = blank|subordinate|USE|hierarchy
    with open(iges_path, "w", newline="") as fh:
        fh.write("".join(lines))
    return len(targets)


def mesh_health(path_or_shape, deflection=0.1, weld=1e-3):
    """Offline mesh check similar to Meshy / slicer checks. Accepts an .igs/.stp path or a shape.
    non_manifold_edges > 0 usually means bodies stacked on each other (duplicates);
    open_edges is normally high for trimmed-surface IGES (faces are not welded) - not an error."""
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.TopLoc import TopLoc_Location
    shape = path_or_shape
    if isinstance(path_or_shape, str):
        shape = (_read_iges_shape(path_or_shape) if path_or_shape.lower().endswith((".igs", ".iges"))
                 else _read_step_shape(path_or_shape))
    BRepMesh_IncrementalMesh(shape, deflection, False, 0.5, True)
    verts, tris, ex = [], [], TopExp_Explorer(shape, TopAbs_FACE)
    while ex.More():
        f = _cast("Face", ex.Current())
        ex.Next()
        loc = TopLoc_Location()
        tri = BRep_Tool.Triangulation_s(f, loc)
        if tri is None:
            continue
        tr, base = loc.Transformation(), len(verts)
        for i in range(1, tri.NbNodes() + 1):
            q = tri.Node(i).Transformed(tr)
            verts.append((q.X(), q.Y(), q.Z()))
        for i in range(1, tri.NbTriangles() + 1):
            a, b, c3 = tri.Triangle(i).Get()
            tris.append((base + a - 1, base + b - 1, base + c3 - 1))
    if not tris:
        return {"triangles": 0, "non_manifold_edges": 0, "open_edges": 0, "shells": 0}
    V, T = np.array(verts), np.array(tris)
    _, inv = np.unique(np.round(V / weld).astype(np.int64), axis=0, return_inverse=True)
    T = inv.reshape(-1)[T.reshape(-1)].reshape(-1, 3)
    T = T[(T[:, 0] != T[:, 1]) & (T[:, 1] != T[:, 2]) & (T[:, 0] != T[:, 2])]
    E = np.sort(np.concatenate([T[:, [0, 1]], T[:, [1, 2]], T[:, [2, 0]]]), axis=1)
    _, cnt = np.unique(E, axis=0, return_counts=True)
    parent = list(range(int(inv.max()) + 1))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for a, b, c3 in T:
        for u, v in ((a, b), (b, c3)):
            ru, rv = find(int(u)), find(int(v))
            if ru != rv:
                parent[ru] = rv
    return {"triangles": int(len(T)), "non_manifold_edges": int((cnt > 2).sum()),
            "open_edges": int((cnt == 1).sum()),
            "shells": len({find(int(x)) for x in set(T.reshape(-1))})}


def stamp_iges_start(iges_path, text):
    """Write a visible note into the first line of the IGES Start section (free text), so you can
    see in any text editor which engine profile produced the file. Structure is unchanged."""
    with open(iges_path, "r", errors="replace", newline="") as fh:
        lines = fh.read().splitlines(keepends=True)
    for i, l in enumerate(lines):
        if len(l) > 72 and l[72] == "S":
            lines[i] = text[:72].ljust(72) + l[72:]
            with open(iges_path, "w", newline="") as fh:
                fh.write("".join(lines))
            return True
    return False


def step_to_iges(step_path, iges_path, profile="brep", precision=None,
                 heal=False, merge_faces=False, verify=True,
                 dedupe=None, tile_max_area=None, leaves=None):
    """Convert a STEP file to IGES (for Zeiss CMM / CAD).

    profile     'brep' (default, original behaviour) | 'faces' | 'nurbs' | 'calypso'
    precision   e.g. 1e-5 -> write tolerance in mm (OCC default is 1e-3)
    heal        run ShapeFix first (uses the plain writer: names/colours are not carried)
    merge_faces also merge split coplanar/co-cylindrical faces (only with heal=True)
    dedupe      remove bodies that are exact copies stacked on each other (default: on for
                the calypso profiles, off otherwise). Removed bodies are listed in the report.
    tile_max_area  split faces larger than this many mm2 (calypso_tiled uses 2500)
    verify      re-read the written IGES and compare area/volume/bbox/faces to the STEP
    Returns a report dict (earlier versions returned None).
    """
    if profile not in IGES_PROFILES:
        raise CadError(f"Unknown IGES profile {profile!r}; use one of {sorted(IGES_PROFILES)}")
    prof = IGES_PROFILES[profile]
    with CAD_LOCK:
        init_ctrl = getattr(IGESControl_Controller, "Init_s", None) or getattr(IGESControl_Controller, "Init")
        init_ctrl()
        _set_static_str("xstep.cascade.unit", "MM")
        _set_static_str("write.iges.unit", "MM")
        # 1 = Manifold Solid B-Rep (186/514/510) + analytic surfaces instead of loose trimmed faces (144)
        _set_static_int("write.iges.brep.mode", prof["brep_mode"])
        _set_static_str("write.convertsurface.mode", prof["convert"])
        _set_static_str("write.iges.plane.mode", prof["plane"])
        _set_static_str("write.iges.header.product", os.path.basename(iges_path))
        precision = precision or prof.get("precision")
        if precision:
            _set_static_int("write.precision.mode", 2)          # 2 = User value
            _set_static_str("write.precision.val", repr(float(precision)))
        else:
            _set_static_int("write.precision.mode", 0)          # OCC default (average)

        report = {"profile": profile, "heal": bool(heal), "precision": precision}
        if heal or prof.get("nurbs"):
            from OCP.IGESControl import IGESControl_Writer
            do_dedupe = prof.get("dedupe", False) if dedupe is None else dedupe
            tile = prof.get("tile_max_area") if tile_max_area is None else tile_max_area

            def _safe_step(shape, fn):
                try:
                    res = fn(shape)
                    return res if (res is not None and not res.IsNull()) else shape
                except Exception:
                    return shape

            def process(shape):
                if heal:
                    shape = _safe_step(shape, lambda s: _heal_shape(s, tol=float(precision or 1e-5), merge_faces=merge_faces))
                if prof.get("split_closed"):
                    shape = _safe_step(shape, _split_closed_faces)
                if tile:
                    shape = _safe_step(shape, lambda s: _tile_large_faces(s, tile))
                if prof.get("nurbs"):
                    shape = _safe_step(shape, _to_nurbs)
                return shape

            if prof.get("colors"):
                # part-by-part: keeps names + colours, can drop duplicate bodies
                if leaves is None:      # whole file: same colours as the viewer
                    leaves = _leaf_components(step_path)
                    for i, lf in enumerate(leaves):
                        lf["color"] = _display_color(_color_rgb(lf["color"]), i)
                removed = []
                if do_dedupe:
                    leaves, removed = _dedupe_leaves(leaves)
                src_comp, bld = TopoDS_Compound(), BRep_Builder()
                bld.MakeCompound(src_comp)
                for lf in leaves:
                    bld.Add(src_comp, lf["shape"])
                    lf["shape"] = process(lf["shape"])
                _write_iges_components(leaves, iges_path)
                report["components"] = len(leaves)
                report["duplicates_removed"] = removed
                verify_src = src_comp
            else:
                shape = process(_read_step_shape(step_path))
                wr = IGESControl_Writer("MM", prof["brep_mode"])
                wr.AddShape(shape)
                wr.ComputeModel()
                if not wr.Write(iges_path):
                    raise CadError("IGES write failed.")
                report["note"] = "Names/colours are not carried in this path (geometry only)."
                verify_src = None
        else:
            verify_src = None
            doc = TDocStd_Document(TCollection_ExtendedString("doc"))
            rd = STEPCAFControl_Reader()
            rd.SetColorMode(True)
            rd.SetNameMode(True)
            rd.SetLayerMode(True)
            if rd.ReadFile(step_path) != IFSelect_RetDone:
                raise CadError("Could not read the STEP file.")
            if not rd.Transfer(doc):
                raise CadError("STEP transfer failed.")

            wr = IGESCAFControl_Writer()
            wr.SetColorMode(True)
            wr.SetNameMode(True)
            wr.SetLayerMode(True)
            if not wr.Transfer(doc):
                raise CadError("IGES transfer failed.")
            if not wr.Write(iges_path):
                raise CadError("IGES write failed.")

        if prof.get("nx_flags"):
            report["use_flags_set"] = apply_iges_use_flags(iges_path)
        if profile != "brep":      # the default profile's file stays byte-identical to the original
            stamp_iges_start(iges_path, f"CAD_ENGINE PROFILE={profile} DEDUPE={bool(report.get('duplicates_removed') is not None)}")
        report["entities"] = iges_entity_summary(iges_path)
        if verify:
            try:
                rep = verify_conversion(verify_src if verify_src is not None else _read_step_shape(step_path),
                                        _read_iges_shape(iges_path))
                report.update({"ok": rep["ok"], "source": rep["source"],
                               "output": rep["output"], "warnings": rep["warnings"]})
            except Exception as exc:          # verification must never break the export
                report.update({"ok": None, "warnings": [f"Verification skipped: {exc}"]})
        return report


def iges_entity_summary(iges_path):
    """{'144': 9, '128': 7, ...} count of IGES entity types in the Directory section."""
    out = {}
    with open(iges_path, "r", errors="replace") as fh:
        for line in fh:
            if len(line) >= 80 and line[72] == "D" and line[73:80].strip().isdigit() \
                    and int(line[73:80]) % 2 == 1:
                k = line[:8].strip()
                out[k] = out.get(k, 0) + 1
    return out


def step_to_iges_variants(step_path, out_dir, base=None, **kw):
    """Write every IGES profile side by side so each can be tried in Calypso.
    Returns {profile: {'path':..., 'report':...} or {'error':...}}."""
    os.makedirs(out_dir, exist_ok=True)
    base = base or os.path.splitext(os.path.basename(step_path))[0]
    res = {}
    for prof in IGES_PROFILES:
        path = os.path.join(out_dir, f"{base}_{prof}.igs")
        try:
            res[prof] = {"path": path, "report": step_to_iges(step_path, path, profile=prof, **kw)}
        except CadError as exc:
            res[prof] = {"error": str(exc)}
    return res


def _read_step_shape(path):
    _set_static_str("xstep.cascade.unit", "MM")
    rd = STEPControl_Reader()
    if rd.ReadFile(path) != IFSelect_RetDone:
        raise CadError("Could not read the STEP file.")
    if rd.TransferRoots() < 1:
        raise CadError("The STEP file contains no transferable geometry.")
    shape = rd.OneShape()
    if shape.IsNull():
        raise CadError("The STEP file produced an empty shape.")
    return shape


def _ccw_arc_sweep(a0, a1, am, period):
    """Return (start, end) with end > start so a CCW sweep passes through am."""
    a0 %= period
    a1 %= period
    am %= period
    ccw_01 = (a1 - a0) % period
    ccw_0m = (am - a0) % period
    if 0 < ccw_0m < ccw_01:
        return a0, a0 + ccw_01
    return a1, a1 + ((a0 - a1) % period)


def _extract_hlr_entities(compound):
    """Convert an HLR compound (in the view's XY plane) into native 2D DXF primitives."""
    out = []
    if compound is None or compound.IsNull():
        return out
    exp = TopExp_Explorer(compound, TopAbs_EDGE)
    while exp.More():
        c = BRepAdaptor_Curve(_cast("Edge", exp.Current()))
        exp.Next()
        f, l = c.FirstParameter(), c.LastParameter()
        ctype = c.GetType()

        if ctype == GeomAbs_Line:
            a, b = c.Value(f), c.Value(l)
            ax, ay, bx, by = a.X(), a.Y(), b.X(), b.Y()
            if math.hypot(bx - ax, by - ay) < 1e-6:
                continue
            out.append({"kind": "line", "a": (ax, ay), "b": (bx, by)})

        elif ctype == GeomAbs_Circle:
            circ = c.Circle()
            cx, cy = circ.Location().X(), circ.Location().Y()
            r = float(circ.Radius())
            if r < 1e-6:
                continue
            if abs(abs(l - f) - 2 * math.pi) < 1e-4:
                out.append({"kind": "circle", "center": (cx, cy), "r": r})
            else:
                pa, pb, pm = c.Value(f), c.Value(l), c.Value(0.5 * (f + l))
                ang_a = math.degrees(math.atan2(pa.Y() - cy, pa.X() - cx))
                ang_b = math.degrees(math.atan2(pb.Y() - cy, pb.X() - cx))
                ang_m = math.degrees(math.atan2(pm.Y() - cy, pm.X() - cx))
                s_deg, e_deg = _ccw_arc_sweep(ang_a, ang_b, ang_m, 360.0)
                out.append({"kind": "arc", "center": (cx, cy), "r": r,
                            "a0": s_deg % 360.0, "a1": e_deg % 360.0})

        elif ctype == GeomAbs_Ellipse:
            el = c.Ellipse()
            cx, cy = el.Location().X(), el.Location().Y()
            maj_r, min_r = float(el.MajorRadius()), float(el.MinorRadius())
            if maj_r < 1e-6 or min_r < 1e-6:
                continue
            xd = el.XAxis().Direction()
            mx, my = xd.X() * maj_r, xd.Y() * maj_r
            ratio = min_r / maj_r

            def _el_t(pnt):
                dx, dy = pnt.X() - cx, pnt.Y() - cy
                u = (dx * mx + dy * my) / (maj_r * maj_r)
                v = (dx * (-my) + dy * mx) / (maj_r * min_r)
                return math.atan2(v, u)

            if abs(abs(l - f) - 2 * math.pi) < 1e-4:
                t0, t1 = 0.0, 2 * math.pi
            else:
                t0, t1 = _ccw_arc_sweep(
                    _el_t(c.Value(f)),
                    _el_t(c.Value(l)),
                    _el_t(c.Value(0.5 * (f + l))),
                    2 * math.pi,
                )
            out.append({"kind": "ellipse", "center": (cx, cy), "major": (mx, my),
                        "ratio": ratio, "t0": t0, "t1": t1})

        else:
            d = GCPnts_TangentialDeflection(c, math.radians(1.0), 0.005)
            pts = [(d.Value(i).X(), d.Value(i).Y()) for i in range(1, d.NbPoints() + 1)]
            if len(pts) < 2:
                pa, pb = c.Value(f), c.Value(l)
                pts = [(pa.X(), pa.Y()), (pb.X(), pb.Y())]
            if len(pts) >= 2:
                out.append({"kind": "poly", "pts": pts})
    return out


def _rp(p):
    return (round(p[0], 4), round(p[1], 4))


def _entity_key(e):
    k = e["kind"]
    if k == "line":
        a, b = _rp(e["a"]), _rp(e["b"])
        return ("line", min(a, b), max(a, b))
    if k == "circle":
        return ("circle", _rp(e["center"]), round(e["r"], 4))
    if k == "arc":
        return ("arc", _rp(e["center"]), round(e["r"], 4), round(e["a0"], 3), round(e["a1"], 3))
    if k == "ellipse":
        cx, cy = e["center"]
        mx, my = e["major"]
        rx, ry = -my * e["ratio"], mx * e["ratio"]
        pts = [(cx + mx * math.cos(t) + rx * math.sin(t),
                cy + my * math.cos(t) + ry * math.sin(t))
               for t in (e["t0"], 0.5 * (e["t0"] + e["t1"]), e["t1"])]
        p0, pm, p1 = _rp(pts[0]), _rp(pts[1]), _rp(pts[2])
        return ("ellipse", _rp(e["center"]), round(math.hypot(mx, my), 4),
                round(e["ratio"], 4), min(p0, p1), pm, max(p0, p1))
    pts = e["pts"]
    p0, pm, p1 = _rp(pts[0]), _rp(pts[len(pts) // 2]), _rp(pts[-1])
    return ("poly", len(pts), min(p0, p1), pm, max(p0, p1))


def _line_covered_by_visible(line, vis_lines):
    """True when a hidden line segment lies collinearly inside a visible line segment."""
    qx0, qy0 = line["a"]
    qx1, qy1 = line["b"]
    for vl in vis_lines:
        px0, py0 = vl["a"]
        px1, py1 = vl["b"]
        vx, vy = px1 - px0, py1 - py0
        length = math.hypot(vx, vy)
        if length < 1e-6:
            continue
        ux, uy = vx / length, vy / length
        d0 = abs((qx0 - px0) * uy - (qy0 - py0) * ux)
        d1 = abs((qx1 - px0) * uy - (qy1 - py0) * ux)
        if d0 > 1e-3 or d1 > 1e-3:
            continue
        t0 = (qx0 - px0) * ux + (qy0 - py0) * uy
        t1 = (qx1 - px0) * ux + (qy1 - py0) * uy
        if -1e-3 <= t0 <= length + 1e-3 and -1e-3 <= t1 <= length + 1e-3:
            return True
    return False


def _dedup_and_filter(vis, hid):
    vis_out, seen_vis = [], set()
    for e in vis:
        key = _entity_key(e)
        if key not in seen_vis:
            seen_vis.add(key)
            vis_out.append(e)

    vis_lines = [e for e in vis_out if e["kind"] == "line"]
    hid_out, seen_hid = [], set()
    for e in hid:
        key = _entity_key(e)
        if key in seen_vis or key in seen_hid:
            continue
        if e["kind"] == "line" and _line_covered_by_visible(e, vis_lines):
            continue
        seen_hid.add(key)
        hid_out.append(e)
    return vis_out, hid_out


def _project_hlr(shape, zdir, xdir):
    ax = gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(*zdir), gp_Dir(*xdir))
    algo = HLRBRep_Algo()
    algo.Add(shape)
    algo.Projector(HLRAlgo_Projector(ax))
    algo.Update()
    algo.Hide()
    h = HLRBRep_HLRToShape(algo)
    vis, hid = [], []
    for fn in ("VCompound", "Rg1LineVCompound", "OutLineVCompound"):
        vis += _extract_hlr_entities(getattr(h, fn)())
    for fn in ("HCompound", "Rg1LineHCompound", "OutLineHCompound"):
        hid += _extract_hlr_entities(getattr(h, fn)())
    return _dedup_and_filter(vis, hid)


def _entity_bbox(entities):
    xs, ys = [], []
    for e in entities:
        k = e["kind"]
        if k == "line":
            xs.extend((e["a"][0], e["b"][0]))
            ys.extend((e["a"][1], e["b"][1]))
        elif k == "circle":
            cx, cy = e["center"]
            r = e["r"]
            xs.extend((cx - r, cx + r))
            ys.extend((cy - r, cy + r))
        elif k == "arc":
            cx, cy = e["center"]
            r = e["r"]
            a0, a1 = e["a0"] % 360.0, e["a1"] % 360.0
            sweep = (a1 - a0) % 360.0
            angles = [a0, a1]
            for card in (0.0, 90.0, 180.0, 270.0):
                if (card - a0) % 360.0 <= sweep:
                    angles.append(card)
            for ang in angles:
                rad = math.radians(ang)
                xs.append(cx + r * math.cos(rad))
                ys.append(cy + r * math.sin(rad))
        elif k == "ellipse":
            cx, cy = e["center"]
            mx, my = e["major"]
            rx, ry = -my * e["ratio"], mx * e["ratio"]
            t0, t1 = e["t0"], e["t1"]
            for i in range(33):
                t = t0 + (t1 - t0) * (i / 32.0)
                xs.append(cx + mx * math.cos(t) + rx * math.sin(t))
                ys.append(cy + my * math.cos(t) + ry * math.sin(t))
        else:
            for px, py in e["pts"]:
                xs.append(px)
                ys.append(py)
    if not xs or not ys:
        return 0.0, 0.0, 0.0, 0.0
    return min(xs), min(ys), max(xs), max(ys)


def _emit_dxf_entities(msp, entities, layer, dx, dy):
    attr = {"layer": layer}
    for e in entities:
        k = e["kind"]
        if k == "line":
            msp.add_line((e["a"][0] + dx, e["a"][1] + dy),
                         (e["b"][0] + dx, e["b"][1] + dy), dxfattribs=attr)
        elif k == "circle":
            msp.add_circle((e["center"][0] + dx, e["center"][1] + dy),
                           e["r"], dxfattribs=attr)
        elif k == "arc":
            msp.add_arc((e["center"][0] + dx, e["center"][1] + dy),
                        e["r"], e["a0"], e["a1"], dxfattribs=attr)
        elif k == "ellipse":
            msp.add_ellipse((e["center"][0] + dx, e["center"][1] + dy),
                            e["major"], e["ratio"],
                            start_param=e["t0"], end_param=e["t1"],
                            dxfattribs=attr)
        else:
            pts = [(x + dx, y + dy) for x, y in e["pts"]]
            closed = math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1e-4
            if closed and len(pts) > 3:
                msp.add_lwpolyline(pts[:-1], close=True, dxfattribs=attr)
            else:
                msp.add_lwpolyline(pts, dxfattribs=attr)


# --------------------------------------------------------------------------
# DXF enrichment (additive layers only: VISIBLE / HIDDEN geometry is untouched)
# --------------------------------------------------------------------------
def _view_basis(zdir, xdir):
    """2D view axes exactly as gp_Ax2(origin, zdir, xdir) builds them."""
    z = _unit(np.array(zdir, dtype=float))
    x = np.array(xdir, dtype=float)
    x = _unit(x - np.dot(x, z) * z)
    return x, np.cross(z, x), z


def _step_features(step_path):
    """Holes / bosses found with the engine's own Model.hole_info(); fillets are skipped."""
    m = Model(step_path, os.path.basename(step_path))
    feats, seen, partial = [], set(), 0
    for fid, f in enumerate(m.faces):
        if fid in seen or BRepAdaptor_Surface(f).GetType() != GeomAbs_Cylinder:
            continue
        try:
            h = m.hole_info(fid)
        except Exception:
            continue
        seen.update(h["faceIds"])
        cover = 0.0
        for g in h["faceIds"]:
            u0, u1, _, _ = BRepTools.UVBounds_s(m.faces[g])
            cover += (u1 - u0)
        if cover < 1.5 * math.pi:          # < 270 deg of wall: a fillet / arc, not a hole
            partial += 1
            continue
        feats.append(h)
    feats.sort(key=lambda h: (not h["concave"], round(h["diameter"], 4),
                              tuple(round(c, 3) for c in h["center"])))
    nh = nb = 0
    for h in feats:
        if h["concave"]:
            nh += 1
            h["tag"] = f"H{nh}"
        else:
            nb += 1
            h["tag"] = f"B{nb}"
        h["short"] = ("THRU" if h["kind"] == "through hole" else
                      "BLIND" if h["concave"] else "BOSS")
    return feats, partial


def _axis_name(d):
    d = _unit(np.array(d, dtype=float))
    for i, n in enumerate("XYZ"):
        if abs(abs(d[i]) - 1.0) < 1e-6:
            return n
    return f"({d[0]:.3f},{d[1]:.3f},{d[2]:.3f})"


def _add_centermarks(msp, entities, dx, dy, ext=1.25):
    n = 0
    seen = set()
    for e in entities:
        if e["kind"] != "circle":
            continue
        cx, cy, r = e["center"][0] + dx, e["center"][1] + dy, e["r"]
        key = (round(cx, 3), round(cy, 3))
        if key in seen:
            continue
        seen.add(key)
        k = r * ext
        msp.add_line((cx - k, cy), (cx + k, cy), dxfattribs={"layer": "CENTER"})
        msp.add_line((cx, cy - k), (cx, cy + k), dxfattribs={"layer": "CENTER"})
        n += 1
    return n


def _ensure_cad_dimstyle(doc, text_h):
    """Create/configure an AutoCAD-native 1:1 mm dimstyle matching standard CAD styling:
    red dim/ext lines, standard closed arrows, green inline centered text, 2 decimals."""
    name = "CAD_MM"
    if name in doc.dimstyles:
        ds = doc.dimstyles.get(name)
    else:
        ds = doc.dimstyles.new(name)
    ds.dxf.dimscale = 1.0
    ds.dxf.dimlfac = 1.0
    ds.dxf.dimtxt = text_h * 0.85
    ds.dxf.dimasz = text_h * 0.75
    ds.dxf.dimexe = text_h * 0.45
    ds.dxf.dimexo = text_h * 0.25
    ds.dxf.dimgap = text_h * 0.30
    ds.dxf.dimdec = 2
    ds.dxf.dimdsep = ord(".")
    ds.dxf.dimzin = 0
    ds.dxf.dimtad = 0       # text centered inline inside the dimension line
    ds.dxf.dimtih = 0       # align text with horizontal dimension line
    ds.dxf.dimtoh = 0       # align text with vertical/angled dimension line
    ds.dxf.dimclrd = 1      # red dimension line & arrows
    ds.dxf.dimclre = 1      # red extension lines
    ds.dxf.dimclrt = 3      # green dimension text
    ds.dxf.dimblk = ""      # standard closed-filled AutoCAD arrow
    return name


def _detect_internal_features(vis_entities, outer_box, tol=0.05):
    """Find connected 2D visible sub-loops (pockets / cutouts / steps) strictly smaller
    than the outer view boundary, sorted largest-first by bounding area."""
    if not vis_entities:
        return []

    def endpoints(e):
        k = e["kind"]
        if k == "line":
            return [e["a"], e["b"]]
        if k == "circle":
            cx, cy = e["center"]
            return [(cx + e["r"], cy)]
        if k == "arc":
            cx, cy = e["center"]
            return [
                (cx + e["r"] * math.cos(math.radians(e["a0"])),
                 cy + e["r"] * math.sin(math.radians(e["a0"]))),
                (cx + e["r"] * math.cos(math.radians(e["a1"])),
                 cy + e["r"] * math.sin(math.radians(e["a1"]))),
            ]
        if k == "ellipse":
            cx, cy = e["center"]
            mx, my = e["major"]
            rx, ry = -my * e["ratio"], mx * e["ratio"]
            return [
                (cx + mx * math.cos(t) + rx * math.sin(t),
                 cy + my * math.cos(t) + ry * math.sin(t))
                for t in (e["t0"], e["t1"])
            ]
        pts = e["pts"]
        return [pts[0], pts[-1]]

    n = len(vis_entities)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    buckets = {}
    for i, e in enumerate(vis_entities):
        for px, py in endpoints(e):
            gx, gy = int(round(px / tol)), int(round(py / tol))
            hit = None
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    lst = buckets.get((gx + dx, gy + dy))
                    if lst:
                        for j, qx, qy in lst:
                            if math.hypot(px - qx, py - qy) <= tol:
                                hit = j
                                break
                    if hit is not None:
                        break
                if hit is not None:
                    break
            if hit is not None:
                union(i, hit)
            buckets.setdefault((gx, gy), []).append((i, px, py))

    groups = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(vis_entities[i])

    ox0, oy0, ox1, oy1 = outer_box
    ow, oh = max(ox1 - ox0, 1e-6), max(oy1 - oy0, 1e-6)
    feats = []
    for ents in groups.values():
        if len(ents) == 1 and ents[0]["kind"] == "circle":
            continue
        bx0, by0, bx1, by1 = _entity_bbox(ents)
        bw, bh = bx1 - bx0, by1 - by0
        if bw < 0.08 * ow and bh < 0.08 * oh:
            continue
        # Skip the outer perimeter loop itself (matches view bbox on both axes)
        if bw > ow - 0.5 and bh > oh - 0.5:
            continue
        # Must be smaller than outer span on at least one axis
        if bw >= ow - 0.5 and bh >= oh - 0.5:
            continue
        feats.append({"box": (bx0, by0, bx1, by1), "area": max(bw, 1e-3) * max(bh, 1e-3)})
    feats.sort(key=lambda f: f["area"], reverse=True)
    return feats


def _dim_h(msp, dimstyle, p1, p2, base_y):
    d = msp.add_linear_dim(
        base=(p1[0], base_y), p1=p1, p2=p2, angle=0,
        dimstyle=dimstyle, dxfattribs={"layer": "DIMENSIONS"},
    )
    d.render()


def _dim_v(msp, dimstyle, p1, p2, base_x):
    d = msp.add_linear_dim(
        base=(base_x, p1[1]), p1=p1, p2=p2, angle=90,
        dimstyle=dimstyle, dxfattribs={"layer": "DIMENSIONS"},
    )
    d.render()


def _add_view_dims(msp, name, box, vis_entities, dx, dy, span, text_h, dimstyle):
    """Add overall X/Y dimensions on non-colliding sides + primary internal feature dims.
    Returns (count, has_bottom_dim)."""
    x0, y0, x1, y1 = box[0] + dx, box[1] + dy, box[2] + dx, box[3] + dy
    off = 0.08 * span + 1.8 * text_h
    n = 0
    has_bottom = False

    # Place overall dims on outer sides so views never collide across internal gaps:
    # TOP: width ABOVE, height LEFT | FRONT: width BELOW, height LEFT | RIGHT: width BELOW, height RIGHT
    x_side = "top" if name == "TOP" else "bottom"
    y_side = "right" if name == "RIGHT" else "left"

    if x1 - x0 > 1e-6:
        if x_side == "top":
            _dim_h(msp, dimstyle, (x0, y1), (x1, y1), y1 + off)
        else:
            _dim_h(msp, dimstyle, (x0, y0), (x1, y0), y0 - off)
            has_bottom = True
        n += 1
    if y1 - y0 > 1e-6:
        if y_side == "left":
            _dim_v(msp, dimstyle, (x0, y0), (x0, y1), x0 - off)
        else:
            _dim_v(msp, dimstyle, (x1, y0), (x1, y1), x1 + off)
        n += 1

    # Internal pocket / cutout X & Y dimensions on the opposite sides (like AutoCAD reference)
    feats = _detect_internal_features(vis_entities, box)
    if feats:
        fx0, fy0, fx1, fy1 = feats[0]["box"]
        fx0, fy0, fx1, fy1 = fx0 + dx, fy0 + dy, fx1 + dx, fy1 + dy
        fw, fh = fx1 - fx0, fy1 - fy0
        vw, vh = x1 - x0, y1 - y0
        feat_off = 0.06 * span + 1.4 * text_h
        if 0.5 < fw < vw - 0.5:
            if x_side == "top":
                _dim_h(msp, dimstyle, (fx0, fy0), (fx1, fy0), y0 - feat_off)
                has_bottom = True
            else:
                _dim_h(msp, dimstyle, (fx0, fy1), (fx1, fy1), y1 + feat_off)
            n += 1
        if 0.5 < fh < vh - 0.5:
            if y_side == "left":
                _dim_v(msp, dimstyle, (fx1, fy0), (fx1, fy1), x1 + feat_off)
            else:
                _dim_v(msp, dimstyle, (fx0, fy0), (fx0, fy1), x0 - feat_off)
            n += 1
    return n, has_bottom


def _add_hole_tags(msp, feats, views, shifts, text_h, cap=24):
    """Print the hole ID next to every hole whose axis looks straight into a view."""
    if len(feats) > cap:
        return 0
    n = 0
    for name, (zdir, xdir) in views.items():
        if name == "ISO":
            continue
        X, Y, Z = _view_basis(zdir, xdir)
        dx, dy = shifts[name]
        for h in feats:
            if abs(abs(float(np.dot(_unit(np.array(h["axisDir"])), Z))) - 1.0) > 1e-6:
                continue
            p = np.array(h["center"])
            cx, cy, r = float(p @ X) + dx, float(p @ Y) + dy, h["radius"]
            msp.add_text(h["tag"], height=0.7 * text_h, dxfattribs={"layer": "HOLE_TAGS"}) \
                .set_placement((cx + 0.75 * r + 0.3 * text_h, cy + 0.75 * r + 0.3 * text_h),
                               align=TextEntityAlignment.BOTTOM_LEFT)
            n += 1
    return n


def _add_table(msp, x, y, header, rows, th, layer):
    """Simple ruled table of TEXT cells; (x, y) = top-left. Returns (width, height)."""
    cw = [max(len(str(r[i])) for r in [header] + rows) * th * 1.05 + 2.2 * th
          for i in range(len(header))]
    rh = 1.9 * th
    W, H = sum(cw), rh * (len(rows) + 1)
    for ri, row in enumerate([header] + rows):
        cx = x
        for ci, cell in enumerate(row):
            msp.add_text(str(cell), height=th, dxfattribs={"layer": layer}).set_placement(
                (cx + 0.8 * th, y - ri * rh - 0.95 * th), align=TextEntityAlignment.MIDDLE_LEFT)
            cx += cw[ci]
    for ri in range(len(rows) + 2):
        yy = y - ri * rh
        msp.add_line((x, yy), (x + W, yy), dxfattribs={"layer": layer})
    cx = x
    for c in cw + [0]:
        msp.add_line((cx, y), (cx, y - H), dxfattribs={"layer": layer})
        cx += c
    return W, H


def step_to_dxf(step_path, dxf_path, annotate=True, dimensions=True, centermarks=True,
                hole_table=True, title_block=True):
    """Project a STEP file to 2D AutoCAD DXF (Front, Top, Right, ISO views at 1:1 mm).

    annotate=False reproduces the geometry only (VISIBLE/HIDDEN/LABELS).
    With annotate=True AutoCAD-native dimensions (overall X/Y + internal pocket features),
    center marks, hole tags/table, and model data are added cleanly without overlaps.
    """
    warnings = []
    with CAD_LOCK:
        shape = _read_step_shape(step_path)
        views = {  # name: (view direction toward viewer, view X axis)
            "FRONT": ((0, -1, 0), (1, 0, 0)),
            "TOP":   ((0, 0, 1), (1, 0, 0)),
            "RIGHT": ((1, 0, 0), (0, 1, 0)),
            "ISO":   ((1, -1, 1), (1, 1, 0)),
        }
        data = {n: _project_hlr(shape, z, x) for n, (z, x) in views.items()}
        stats, feats, n_partial = None, [], 0
        if annotate:
            try:
                stats = _shape_stats(shape)
            except Exception as exc:
                warnings.append(f"Model statistics skipped: {exc}")
            if hole_table or title_block:
                try:
                    feats, n_partial = _step_features(step_path)
                except Exception as exc:
                    warnings.append(f"Feature extraction skipped: {exc}")

    box = {n: _entity_bbox(v + h) for n, (v, h) in data.items()}
    w = {n: b[2] - b[0] for n, b in box.items()}
    h_ = {n: b[3] - b[1] for n, b in box.items()}
    max_span = max(list(w.values()) + list(h_.values())) or 1.0
    text_h = max(2.5, 0.035 * max_span)
    dim_pad = (0.08 * max_span + 3.2 * text_h) if (annotate and dimensions) else 0.0
    gap = max(14.0, 0.25 * max_span) + dim_pad

    # True third-angle orthographic alignment: TOP aligns X with FRONT; RIGHT aligns Y with FRONT
    fx0, fy0, fx1, fy1 = box["FRONT"]
    tx0, ty0, tx1, _ = box["TOP"]
    rx0, ry0, _, _ = box["RIGHT"]
    ix0, iy0, _, _ = box["ISO"]

    dx_f, dy_f = -fx0, -fy0
    dx_t, dy_t = dx_f, (fy1 + dy_f) + gap - ty0
    right_col_x = max(fx1 + dx_f, tx1 + dx_t) + gap
    dx_r, dy_r = right_col_x - rx0, dy_f
    dx_i, dy_i = right_col_x - ix0, (fy1 + dy_f) + gap - iy0
    shifts = {"FRONT": (dx_f, dy_f), "TOP": (dx_t, dy_t),
              "RIGHT": (dx_r, dy_r), "ISO": (dx_i, dy_i)}

    doc = ezdxf.new("R2010", setup=True)
    doc.units = units.MM
    doc.header["$INSUNITS"] = 4
    doc.header["$MEASUREMENT"] = 1
    doc.header["$LTSCALE"] = max(0.5, round(max_span / 60.0, 2))
    # Layer colors matched to AutoCAD drafting conventions (outer yellow, hidden magenta, center red)
    doc.layers.add("VISIBLE", color=2, linetype="Continuous", lineweight=35)
    doc.layers.add("HIDDEN", color=6, linetype="DASHED", lineweight=18)
    doc.layers.add("LABELS", color=3, linetype="Continuous", lineweight=18)
    dimstyle_name = "Standard"
    if annotate:
        doc.layers.add("CENTER", color=1, linetype="CENTER", lineweight=13)
        doc.layers.add("DIMENSIONS", color=1, linetype="Continuous", lineweight=18)
        doc.layers.add("HOLE_TAGS", color=4, linetype="Continuous", lineweight=13)
        doc.layers.add("HOLE_TABLE", color=7, linetype="Continuous", lineweight=13)
        doc.layers.add("TITLE", color=7, linetype="Continuous", lineweight=18)
        dimstyle_name = _ensure_cad_dimstyle(doc, text_h)
    msp = doc.modelspace()

    all_x, all_y = [], []
    n_dims = n_cm = 0
    for n, (vis, hid) in data.items():
        dx, dy = shifts[n]
        _emit_dxf_entities(msp, vis, "VISIBLE", dx, dy)
        _emit_dxf_entities(msp, hid, "HIDDEN", dx, dy)

        has_bottom = False
        if annotate and n != "ISO":          # ISO is foreshortened: no dims / centre marks
            if centermarks:
                cm_ents = vis + [e for e in hid if e["kind"] == "circle"]
                n_cm += _add_centermarks(msp, cm_ents, dx, dy)
            if dimensions:
                try:
                    added, has_bottom = _add_view_dims(
                        msp, n, box[n], vis, dx, dy, max_span, text_h, dimstyle_name
                    )
                    n_dims += added
                    all_x.extend((box[n][0] + dx - dim_pad, box[n][2] + dx + dim_pad))
                    all_y.extend((box[n][1] + dy - dim_pad, box[n][3] + dy + dim_pad))
                except Exception as exc:
                    warnings.append(f"Dimension skipped on {n}: {exc}")

        x0, y0, x1, y1 = box[n]
        cx = 0.5 * (x0 + x1) + dx
        label_drop = (0.08 * max_span + 3.6 * text_h) if has_bottom else (1.2 * text_h)
        ly = y0 + dy - label_drop
        label = n + (" (ISOMETRIC)" if n == "ISO" else "")
        msp.add_text(label, height=text_h, dxfattribs={"layer": "LABELS"}).set_placement(
            (cx, ly), align=TextEntityAlignment.TOP_CENTER
        )
        all_x.extend((x0 + dx, x1 + dx))
        all_y.extend((ly - text_h, y1 + dy))

    summary = {"views": list(views), "centermarks": n_cm, "dimensions": n_dims,
               "holes": sum(1 for h in feats if h["concave"]),
               "bosses": sum(1 for h in feats if not h["concave"]),
               "fillet_like_cylinders_skipped": n_partial, "warnings": warnings}

    if annotate:
        if feats:
            summary["hole_tags"] = _add_hole_tags(msp, feats, views, shifts, text_h)
        # ---- data blocks below the drawing --------------------------------
        th = max(2.0, 0.025 * max_span)
        left = min(all_x) if all_x else 0.0
        cursor = (min(all_y) if all_y else 0.0) - max(12.0, 0.18 * max_span)
        if title_block:
            lines = ["MODEL DATA", f"SOURCE FILE : {os.path.basename(step_path)}",
                     "UNITS       : mm   (drawing scale 1:1, third-angle projection)",
                     f"GENERATED   : {datetime.date.today().isoformat()}"]
            if stats:
                size = [stats["bbox_max"][i] - stats["bbox_min"][i] for i in range(3)]
                lines += [f"BOUNDING BOX: {size[0]:.3f} x {size[1]:.3f} x {size[2]:.3f} mm (X x Y x Z)",
                          f"SURFACE AREA: {stats['area']:.3f} mm2",
                          f"SOLIDS/FACES: {stats['solids']} / {stats['faces']}"]
                if stats["volume"] is not None:
                    lines.insert(-1, f"VOLUME      : {stats['volume']:.3f} mm3")
                try:
                    doc.header.custom_vars.append("SOURCE_FILE", os.path.basename(step_path))
                    doc.header.custom_vars.append("BBOX_XYZ_MM", "{:.3f} x {:.3f} x {:.3f}".format(*size))
                    if stats["volume"] is not None:
                        doc.header.custom_vars.append("VOLUME_MM3", f"{stats['volume']:.3f}")
                except Exception:
                    pass
            if feats:
                lines.append(f"HOLES/BOSSES: {summary['holes']} / {summary['bosses']}")
            for i, ln in enumerate(lines):
                msp.add_text(ln, height=th * (1.2 if i == 0 else 1.0),
                             dxfattribs={"layer": "TITLE"}).set_placement(
                    (left, cursor - i * 1.8 * th), align=TextEntityAlignment.TOP_LEFT)
                all_y.append(cursor - (i + 1) * 1.8 * th)
            cursor -= (len(lines) + 1) * 1.8 * th
        if hole_table and feats:
            hdr = ("ID", "TYPE", "DIA mm", "DEPTH mm", "AXIS", "X", "Y", "Z")
            rows = [(h["tag"], h["short"], f"{h['diameter']:.3f}", f"{h['length']:.3f}",
                     _axis_name(h["axisDir"]), *(f"{c:.3f}" for c in h["center"])) for h in feats]
            msp.add_text("HOLE / BOSS TABLE  (centre XYZ in STEP model coordinates)",
                         height=th, dxfattribs={"layer": "HOLE_TABLE"}).set_placement(
                (left, cursor), align=TextEntityAlignment.TOP_LEFT)
            tw, th_tbl = _add_table(msp, left, cursor - 2.0 * th, hdr, rows, th, "HOLE_TABLE")
            all_x.append(left + tw)
            all_y.append(cursor - 2.0 * th - th_tbl)

    if all_x and all_y:
        ext_min = (min(all_x), min(all_y), 0.0)
        ext_max = (max(all_x), max(all_y), 0.0)
        doc.header["$EXTMIN"] = ext_min
        doc.header["$EXTMAX"] = ext_max
        doc.header["$LIMMIN"] = (ext_min[0], ext_min[1])
        doc.header["$LIMMAX"] = (ext_max[0], ext_max[1])
    zoom.extents(msp)
    doc.saveas(dxf_path)
    return summary


def step_to_dxf_3d(step_path, dxf_path, edges=True, axes=True):
    """True 3D DXF for AutoCAD: one MESH per surface type (layers FACES_<type>),
    the B-rep edges as 3D lines (EDGES_3D) and hole axes (AXES_3D). Units mm."""
    with CAD_LOCK:
        m = Model(step_path, os.path.basename(step_path))
        ftype = [TYPE_NAMES.get(BRepAdaptor_Surface(f).GetType(), "other") for f in m.faces]
        feats = []
        if axes:
            try:
                feats, _ = _step_features(step_path)
            except Exception:
                feats = []
    pos = m.mesh["positions"].astype(float)
    idx = m.mesh["indices"].astype(int)
    tri_face = m.mesh["tri_face"]

    doc = ezdxf.new("R2010", setup=True)
    doc.units = units.MM
    doc.header["$INSUNITS"] = 4
    colors = {"plane": 7, "cylinder": 4, "cone": 5, "sphere": 6, "torus": 3, "other": 8}
    for t, c in colors.items():
        doc.layers.add(f"FACES_{t.upper()}", color=c)
    doc.layers.add("EDGES_3D", color=7)
    doc.layers.add("AXES_3D", color=1, linetype="CENTER")
    msp = doc.modelspace()

    by_type = {}
    for ti in range(len(idx)):
        by_type.setdefault(ftype[int(tri_face[ti])], []).append(idx[ti])
    for t, tris in by_type.items():
        tris = np.array(tris)
        used = np.unique(tris.reshape(-1))
        remap = {int(o): i for i, o in enumerate(used)}
        mesh = msp.add_mesh(dxfattribs={"layer": f"FACES_{t.upper()}"})
        with mesh.edit_data() as md:
            md.vertices = [tuple(map(float, pos[o])) for o in used]
            md.faces = [tuple(remap[int(v)] for v in tri) for tri in tris]
    n_edges = 0
    if edges:   # exact B-rep edges, discretised here (independent of the viewer tessellation)
        with CAD_LOCK:
            seen = ShapeMap()
            ex = TopExp_Explorer(m.shape, TopAbs_EDGE)
            while ex.More():
                edge = _cast("Edge", ex.Current())
                ex.Next()
                if edge in seen or BRep_Tool.Degenerated_s(edge):
                    continue
                seen[edge] = True
                try:
                    g = GCPnts_TangentialDeflection(BRepAdaptor_Curve(edge), math.radians(2.0), 0.01)
                    pts = [(g.Value(i).X(), g.Value(i).Y(), g.Value(i).Z())
                           for i in range(1, g.NbPoints() + 1)]
                except Exception:
                    continue
                if len(pts) >= 2:
                    msp.add_polyline3d(pts, dxfattribs={"layer": "EDGES_3D"})
                    n_edges += 1
    for h in feats:
        d = _unit(np.array(h["axisDir"]))
        ext = 0.15 * max(h["length"], h["diameter"])
        msp.add_line(tuple(np.array(h["start"]) - d * ext), tuple(np.array(h["end"]) + d * ext),
                     dxfattribs={"layer": "AXES_3D"})
    zoom.extents(msp)
    doc.saveas(dxf_path)
    return {"faces": len(m.faces), "triangles": int(len(idx)), "edge_polylines": n_edges,
            "axes": len(feats)}
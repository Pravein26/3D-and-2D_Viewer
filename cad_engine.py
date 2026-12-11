import math
import threading

import ezdxf
from ezdxf import units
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
                         GeomAbs_Line, GeomAbs_Plane, GeomAbs_Sphere,
                         GeomAbs_Torus)
from OCP.GProp import GProp_GProps
from OCP.HLRAlgo import HLRAlgo_Projector
from OCP.HLRBRep import HLRBRep_Algo, HLRBRep_HLRToShape
from OCP.IFSelect import IFSelect_RetDone
from OCP.IGESCAFControl import IGESCAFControl_Writer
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
        self.name = name
        self.shape = None
        self.faces = []          # list[TopoDS_Face]
        self.face_part = []      # face index -> part index
        self.parts = []          # [{"name":..., "faces":[...]}]
        self.neighbors = {}      # face index -> set(face index)
        self._edge_faces = None
        self.mesh = None         # filled by tessellate()
        self.bbox = None
        self._hole_cache = {}
        with CAD_LOCK:
            self._load(path)
            self._index()
            self.tessellate()

    # ---- loading ---------------------------------------------------------
    def _load(self, path):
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

        groups = solids if solids else [self.shape]   # sheet bodies: one part
        self._face_ids = ShapeMap()  # TopoDS_Face -> face index (IsSame identity)
        for gi, grp in enumerate(groups):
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
            self.parts.append({"name": f"Part {gi + 1}", "faces": ids})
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


def _fmt3(a):
    return f"({a[0]:.4f}, {a[1]:.4f}, {a[2]:.4f})"


def _rows(rows):
    return [{"label": k, "value": v} for k, v in rows]


# --------------------------------------------------------------------------
# STEP conversion (STEP -> IGES / STEP -> 2D DXF)
# --------------------------------------------------------------------------
def step_to_iges(step_path, iges_path):
    """Convert a STEP file to IGES, preserving geometry, colours, names and layers."""
    with CAD_LOCK:
        doc = TDocStd_Document(TCollection_ExtendedString("doc"))
        rd = STEPCAFControl_Reader()
        rd.SetColorMode(True)
        rd.SetNameMode(True)
        rd.SetLayerMode(True)
        if rd.ReadFile(step_path) != IFSelect_RetDone:
            raise CadError("Could not read the STEP file.")
        if not rd.Transfer(doc):
            raise CadError("STEP transfer failed.")
        set_cval = getattr(Interface_Static, "SetCVal_s", None) or getattr(Interface_Static, "SetCVal")
        set_cval("write.iges.unit", "MM")
        wr = IGESCAFControl_Writer()
        wr.SetColorMode(True)
        wr.SetNameMode(True)
        wr.SetLayerMode(True)
        wr.Transfer(doc)
        if not wr.Write(iges_path):
            raise CadError("IGES write failed.")


def _read_step_shape(path):
    rd = STEPControl_Reader()
    if rd.ReadFile(path) != IFSelect_RetDone:
        raise CadError("Could not read the STEP file.")
    if rd.TransferRoots() < 1:
        raise CadError("The STEP file contains no transferable geometry.")
    shape = rd.OneShape()
    if shape.IsNull():
        raise CadError("The STEP file produced an empty shape.")
    return shape


def _edges_to_polylines(compound):
    """Return list of [(x, y), ...] from an HLR compound lying in the view XY plane."""
    out = []
    if compound is None or compound.IsNull():
        return out
    exp = TopExp_Explorer(compound, TopAbs_EDGE)
    while exp.More():
        c = BRepAdaptor_Curve(_cast("Edge", exp.Current()))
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
        vis += _edges_to_polylines(getattr(h, fn)())
    for fn in ("HCompound", "Rg1LineHCompound", "OutLineHCompound"):
        hid += _edges_to_polylines(getattr(h, fn)())
    return vis, hid


def _poly_bbox(polys):
    xs = [p[0] for pl in polys for p in pl]
    ys = [p[1] for pl in polys for p in pl]
    if not xs or not ys:
        return 0.0, 0.0, 0.0, 0.0
    return min(xs), min(ys), max(xs), max(ys)


def step_to_dxf(step_path, dxf_path):
    """Project a STEP file to 2D DXF (Front, Top, Right, ISO views at 1:1 mm)."""
    with CAD_LOCK:
        shape = _read_step_shape(step_path)
        views = {  # name: (view direction toward viewer, view X axis)
            "FRONT": ((0, -1, 0), (1, 0, 0)),
            "TOP":   ((0, 0, 1), (1, 0, 0)),
            "RIGHT": ((1, 0, 0), (0, 1, 0)),
            "ISO":   ((1, -1, 1), (1, 1, 0)),
        }
        data = {n: _project_hlr(shape, z, x) for n, (z, x) in views.items()}

    box = {n: _poly_bbox(v + h) for n, (v, h) in data.items()}
    w = {n: b[2] - b[0] for n, b in box.items()}
    h_ = {n: b[3] - b[1] for n, b in box.items()}
    max_dim = max(list(w.values()) + list(h_.values())) or 1.0
    gap = 0.25 * max_dim

    # Third-angle layout: FRONT centre, TOP above, RIGHT to the right, ISO top-right
    pos = {
        "FRONT": (0, 0),
        "TOP": (0, h_["FRONT"] + gap),
        "RIGHT": (w["FRONT"] + gap, 0),
        "ISO": (w["FRONT"] + gap, h_["FRONT"] + gap),
    }

    doc = ezdxf.new("R2010", setup=True)
    doc.units = units.MM
    doc.layers.add("VISIBLE", color=7)
    doc.layers.add("HIDDEN", color=8, linetype="HIDDEN")
    doc.layers.add("LABELS", color=3)
    msp = doc.modelspace()
    max_w = max(w.values()) or 1.0
    max_h = max(h_.values()) or 1.0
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
        msp.add_text(
            n + (" (isometric, foreshortened)" if n == "ISO" else ""),
            height=max(2.0, 0.04 * max_w),
            dxfattribs={"layer": "LABELS"},
        ).set_placement((pos[n][0], pos[n][1] - 0.08 * max_h - 2))
    doc.saveas(dxf_path)

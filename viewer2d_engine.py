import base64
import math
import os
import re
import xml.etree.ElementTree as ET

import ezdxf
from ezdxf import units as dxf_units
from ezdxf.addons.drawing import Frontend, RenderContext, layout
from ezdxf.addons.drawing.svg import SVGBackend
from ezdxf.colors import aci2rgb
from PIL import Image

ALLOWED_2D_EXTS = {"dxf", "svg", "png", "jpg", "jpeg", "webp", "bmp", "gif"}

DXF_VERSION_NAMES = {
    "AC1009": "R12 (AC1009)",
    "AC1012": "R13 (AC1012)",
    "AC1014": "R14 (AC1014)",
    "AC1015": "AutoCAD 2000 (AC1015)",
    "AC1018": "AutoCAD 2004 (AC1018)",
    "AC1021": "AutoCAD 2007 (AC1021)",
    "AC1024": "AutoCAD 2010 (AC1024)",
    "AC1027": "AutoCAD 2013 (AC1027)",
    "AC1032": "AutoCAD 2018 (AC1032)",
}

INSUNITS_NAMES = {
    0: "Unitless",
    1: "Inches",
    2: "Feet",
    3: "Miles",
    4: "Millimetres (mm)",
    5: "Centimetres (cm)",
    6: "Metres (m)",
    7: "Kilometres (km)",
    8: "Microinches",
    9: "Mils",
    10: "Yards",
    14: "Decimetres",
}

SVG_NS = "http://www.w3.org/2000/svg"
ET.register_namespace("", SVG_NS)


class Viewer2DError(Exception):
    """User-facing 2D file loading/rendering error."""


def _fmt_size(nbytes):
    if nbytes < 1024:
        return f"{nbytes} B"
    if nbytes < 1024 * 1024:
        return f"{nbytes / 1024:.1f} KB"
    return f"{nbytes / (1024 * 1024):.2f} MB"


def _layer_hex(layer):
    try:
        rgb = layer.rgb
        if rgb is not None:
            return f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"
    except Exception:
        pass
    aci = abs(int(getattr(layer, "color", 7) or 7))
    r, g, b = aci2rgb(aci if 1 <= aci <= 255 else 7)
    return f"#{r:02x}{g:02x}{b:02x}"


def _local_tag(tag):
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _prefix_svg_classes(node, prefix):
    """Namespace CSS class names in <style> and class attributes so merged layers never collide."""
    for el in node.iter():
        tag = _local_tag(el.tag)
        if tag == "style" and el.text:
            el.text = re.sub(r"\.(C\d+)\b", rf".{prefix}\1", el.text)
        cls = el.attrib.get("class")
        if cls:
            el.attrib["class"] = " ".join(
                f"{prefix}{tok}" if re.fullmatch(r"C\d+", tok) else tok
                for tok in cls.split()
            )


def _render_dxf(path, filename, file_size):
    try:
        doc = ezdxf.readfile(path)
    except Exception as exc:
        raise Viewer2DError(f"Could not read DXF file: {exc}")

    msp = doc.modelspace()
    if len(msp) == 0:
        raise Viewer2DError("This DXF file has no entities in modelspace.")

    # Compute overall bounding box + transformation matrix once
    full_backend = SVGBackend()
    Frontend(RenderContext(doc), full_backend).draw_layout(msp, finalize=True)
    rb = full_backend.player().bbox()
    if not rb.has_data:
        raise Viewer2DError("This DXF file contains no drawable 2D geometry.")

    page = layout.Page(0, 0, layout.Units.mm, margins=layout.Margins.all(4))
    settings = layout.Settings(output_layers=False, fit_page=False)
    root_full = full_backend.get_xml_root_element(page, settings=settings, render_box=rb)

    vb_str = root_full.attrib.get("viewBox", "0 0 1000 1000")
    vb = [float(x) for x in vb_str.split()]
    mat = full_backend.transformation_matrix
    sx = float(mat[0, 0])
    sy = float(mat[1, 1])
    tx = float(mat[3, 0])
    ty = float(mat[3, 1])

    # Count entities by type and by layer
    type_counts = {}
    layer_counts = {}
    for ent in msp:
        t = ent.dxftype()
        type_counts[t] = type_counts.get(t, 0) + 1
        ln = ent.dxf.layer
        layer_counts[ln] = layer_counts.get(ln, 0) + 1

    # Order layers by DXF layer table, followed by any undeclared layers found on entities
    ordered_layers = []
    seen_layers = set()
    for lyr in doc.layers:
        ln = lyr.dxf.name
        if ln in layer_counts and ln not in seen_layers:
            ordered_layers.append((ln, _layer_hex(lyr), lyr.is_on() and not lyr.is_frozen()))
            seen_layers.add(ln)
    for ln in sorted(layer_counts):
        if ln not in seen_layers:
            ordered_layers.append((ln, "#ffffff", True))
            seen_layers.add(ln)

    # Build a single merged SVG with one <g data-layer="..."> per layer
    merged_svg = ET.Element(
        f"{{{SVG_NS}}}svg",
        {
            "id": "dxfSvg",
            "viewBox": vb_str,
            "preserveAspectRatio": "xMidYMid meet",
        },
    )
    merged_defs = ET.SubElement(merged_svg, f"{{{SVG_NS}}}defs")

    layers_meta = []
    for idx, (lname, color_hex, is_vis) in enumerate(ordered_layers):
        b_layer = SVGBackend()
        Frontend(RenderContext(doc), b_layer).draw_layout(
            msp,
            finalize=True,
            filter_func=lambda e, target=lname: e.dxf.layer == target,
        )
        root_l = b_layer.get_xml_root_element(page, settings=settings, render_box=rb)
        prefix = f"L{idx}_"
        _prefix_svg_classes(root_l, prefix)

        for child in root_l:
            tag = _local_tag(child.tag)
            if tag == "defs":
                for st_el in child:
                    merged_defs.append(st_el)
            elif tag == "g":
                child.attrib["data-layer"] = lname
                if not is_vis:
                    child.attrib["style"] = "display:none"
                merged_svg.append(child)

        layers_meta.append({
            "name": lname,
            "color": color_hex,
            "count": layer_counts[lname],
            "visible": bool(is_vis),
        })

    svg_text = ET.tostring(merged_svg, encoding="unicode", xml_declaration=False)

    insunits = int(doc.header.get("$INSUNITS", 0) or 0)
    if insunits == 0 and getattr(doc, "units", 0):
        insunits = int(doc.units)
    unit_label = INSUNITS_NAMES.get(insunits, f"Code {insunits}")
    short_unit = {4: "mm", 5: "cm", 6: "m", 1: "in", 2: "ft"}.get(insunits, "")
    u_sfx = f" {short_unit}" if short_unit else ""

    extmin = (float(rb.extmin.x), float(rb.extmin.y))
    extmax = (float(rb.extmax.x), float(rb.extmax.y))
    width = extmax[0] - extmin[0]
    height = extmax[1] - extmin[1]

    blocks = [b.name for b in doc.blocks if not b.name.startswith("*")]
    ver = doc.dxfversion
    ver_label = DXF_VERSION_NAMES.get(ver, ver)

    rows = [
        {"label": "File", "value": filename},
        {"label": "File size", "value": _fmt_size(file_size)},
        {"label": "DXF version", "value": ver_label},
        {"label": "Units", "value": unit_label},
        {"label": "Drawing size (W × H)", "value": f"{width:.3f} × {height:.3f}{u_sfx}"},
        {"label": "Extents min (X, Y)", "value": f"({extmin[0]:.3f}, {extmin[1]:.3f}){u_sfx}"},
        {"label": "Extents max (X, Y)", "value": f"({extmax[0]:.3f}, {extmax[1]:.3f}){u_sfx}"},
        {"label": "Total entities", "value": str(len(msp))},
        {"label": "Layers", "value": str(len(layers_meta))},
        {"label": "Blocks", "value": str(len(blocks))},
    ]

    try:
        for k, v in doc.header.custom_vars:
            rows.append({"label": str(k), "value": str(v)})
    except Exception:
        pass

    entity_breakdown = [
        {"type": k, "count": v}
        for k, v in sorted(type_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    return {
        "kind": "dxf",
        "name": filename,
        "svg": svg_text,
        "viewBox": vb,
        "transform": {"sx": sx, "sy": sy, "tx": tx, "ty": ty, "unit": short_unit},
        "layers": layers_meta,
        "info": rows,
        "entities": entity_breakdown,
    }


def _strip_svg_scripts(root):
    for parent in list(root.iter()):
        for child in list(parent):
            if _local_tag(child.tag).lower() == "script":
                parent.remove(child)
        for attr in list(parent.attrib):
            if attr.lower().startswith("on"):
                del parent.attrib[attr]


def _render_svg(path, filename, file_size):
    try:
        tree = ET.parse(path)
        root = tree.getroot()
    except Exception as exc:
        raise Viewer2DError(f"Could not read SVG file: {exc}")

    _strip_svg_scripts(root)
    vb_raw = root.attrib.get("viewBox")
    if vb_raw:
        vb = [float(x) for x in re.split(r"[\s,]+", vb_raw.strip()) if x]
    else:
        w = float(re.sub(r"[^0-9.\-]", "", root.attrib.get("width", "1000")) or 1000)
        h = float(re.sub(r"[^0-9.\-]", "", root.attrib.get("height", "1000")) or 1000)
        vb = [0.0, 0.0, w, h]
        root.attrib["viewBox"] = f"0 0 {w} {h}"

    root.attrib["id"] = "dxfSvg"
    root.attrib["preserveAspectRatio"] = "xMidYMid meet"
    root.attrib.pop("width", None)
    root.attrib.pop("height", None)

    counts = {}
    for el in root.iter():
        t = _local_tag(el.tag)
        if t in ("path", "line", "circle", "ellipse", "rect", "polygon", "polyline", "text"):
            counts[t.upper()] = counts.get(t.upper(), 0) + 1

    svg_text = ET.tostring(root, encoding="unicode", xml_declaration=False)
    rows = [
        {"label": "File", "value": filename},
        {"label": "File size", "value": _fmt_size(file_size)},
        {"label": "Format", "value": "SVG Vector"},
        {"label": "ViewBox", "value": f"{vb[2]:.2f} × {vb[3]:.2f}"},
        {"label": "Elements", "value": str(sum(counts.values()))},
    ]
    return {
        "kind": "svg",
        "name": filename,
        "svg": svg_text,
        "viewBox": vb,
        "transform": None,
        "layers": [],
        "info": rows,
        "entities": [{"type": k, "count": v} for k, v in sorted(counts.items())],
    }


def _render_image(path, filename, file_size, ext):
    try:
        with Image.open(path) as im:
            w, h = im.size
            fmt = im.format or ext.upper()
            mode = im.mode
    except Exception as exc:
        raise Viewer2DError(f"Could not open image file: {exc}")

    mime = {
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "webp": "image/webp",
        "bmp": "image/bmp",
        "gif": "image/gif",
    }.get(ext, "image/png")

    with open(path, "rb") as fh:
        b64 = base64.b64encode(fh.read()).decode("ascii")

    rows = [
        {"label": "File", "value": filename},
        {"label": "File size", "value": _fmt_size(file_size)},
        {"label": "Format", "value": f"{fmt} Image"},
        {"label": "Dimensions", "value": f"{w} × {h} px"},
        {"label": "Color mode", "value": mode},
    ]
    return {
        "kind": "image",
        "name": filename,
        "dataUrl": f"data:{mime};base64,{b64}",
        "width": w,
        "height": h,
        "layers": [],
        "info": rows,
        "entities": [],
    }


def load_2d_file(path, filename):
    """Parse and prepare a .dxf, .svg, or raster 2D file for the 2D viewer."""
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in ALLOWED_2D_EXTS:
        raise Viewer2DError("Unsupported file type. Open a .dxf, .svg, or image (.png/.jpg/.webp) file.")
    file_size = os.path.getsize(path)
    if ext == "dxf":
        return _render_dxf(path, filename, file_size)
    if ext == "svg":
        return _render_svg(path, filename, file_size)
    return _render_image(path, filename, file_size, ext)

"""Deterministic, offline preview bundle for the example KML.

    python3 -m erpmap.preview [--out DIR] [--kml PATH]

Renders ``examples/directional-gantry.kml`` into a static SVG, copies the
icon contact sheet, validates the KML structure, and writes a SHA-256
bundle manifest. Everything is generated with the standard library only:
no network, no map tiles, no external services, and no timestamps or run
identifiers anywhere in the generated content. The same commit therefore
always produces a byte-identical bundle, which CI uploads as the
per-PR preview artifact (see .github/workflows/ci.yml).

The projection is schematic: longitude and latitude are each scaled
independently to the canvas minus padding, with north up. The SVG shows
feature layout, geometry and styling at a glance; it is a readable
diagram, not a geographically proportioned map.

Bundle contents (fixed names):

- ``directional-gantry.svg`` - static rendering of every KML feature
- ``kml-validation-report.json`` - feature/geometry inventory, polygon
  ring closure and styleUrl resolution checks
- ``contact-sheet.png`` - byte copy of the committed icon contact sheet
- ``manifest.json`` - fixed file order with the SHA-256 and size of each
  file (written last; it never hashes itself)
"""

import argparse
import hashlib
import json
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import escape

from erpmap import __version__
from erpmap.paths import REPO_ROOT

DEFAULT_OUT = REPO_ROOT / "cache" / "preview"
DEFAULT_KML = REPO_ROOT / "examples" / "directional-gantry.kml"

CANVAS_WIDTH = 800
CANVAS_HEIGHT = 1100
PADDING = 70

# KML aabbggrr colors are converted to CSS colors; unstyled geometry gets
# these deterministic defaults.
DEFAULT_STROKE = "#5f6368"
DEFAULT_STROKE_WIDTH = 2.0
DEFAULT_POINT_FILL = "#1967d2"
LABEL_FILL = "#202124"
LABEL_HALO = "#ffffff"

SVG_NAME = "directional-gantry.svg"
REPORT_NAME = "kml-validation-report.json"
CONTACT_SHEET_NAME = "contact-sheet.png"
MANIFEST_NAME = "manifest.json"


# --------------------------------------------------------------------------
# KML parsing (namespace-agnostic, matching how the tests read the file)
# --------------------------------------------------------------------------

def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _child(node, name):
    for candidate in node:
        if _local(candidate.tag) == name:
            return candidate
    return None


def _child_text(node, name):
    child = _child(node, name)
    if child is None or child.text is None:
        return ""
    return child.text.strip()


def parse_coordinates(text):
    """Parse KML ``lon,lat[,alt]`` whitespace-separated tuples."""
    points = []
    for token in (text or "").split():
        parts = token.split(",")
        if len(parts) < 2:
            continue
        try:
            points.append((float(parts[0]), float(parts[1])))
        except ValueError:
            continue
    return points


def parse_styles(root):
    """Map ``Style[@id]`` to its line/poly style entries."""
    styles = {}
    for node in root.iter():
        if _local(node.tag) != "Style":
            continue
        style_id = node.get("id")
        if style_id is None:
            continue
        entry = {}
        line = _child(node, "LineStyle")
        if line is not None:
            color = _child(line, "color")
            width = _child(line, "width")
            if color is not None and color.text:
                entry["stroke"] = color.text.strip()
            if width is not None and width.text:
                try:
                    entry["width"] = float(width.text.strip())
                except ValueError:
                    pass
        poly = _child(node, "PolyStyle")
        if poly is not None:
            color = _child(poly, "color")
            if color is not None and color.text:
                entry["fill"] = color.text.strip()
        styles[style_id] = entry
    return styles


def parse_placemarks(root):
    """Collect placemarks in document order with geometry and style refs."""
    placemarks = []
    for node in root.iter():
        if _local(node.tag) != "Placemark":
            continue
        entry = {
            "id": node.get("id"),
            "name": _child_text(node, "name"),
            "style_url": _child_text(node, "styleUrl"),
            "geometry": "none",
            "coordinates": [],
            "rings": [],
        }
        line = _child(node, "LineString")
        if line is not None:
            entry["geometry"] = "LineString"
            entry["coordinates"] = parse_coordinates(_child_text(line, "coordinates"))
        else:
            point = _child(node, "Point")
            if point is not None:
                entry["geometry"] = "Point"
                entry["coordinates"] = parse_coordinates(_child_text(point, "coordinates"))
            else:
                polygon = _child(node, "Polygon")
                if polygon is not None:
                    entry["geometry"] = "Polygon"
                    for boundary in ("outerBoundaryIs", "innerBoundaryIs"):
                        holder = _child(polygon, boundary)
                        if holder is None:
                            continue
                        ring = _child(holder, "LinearRing")
                        if ring is None:
                            continue
                        entry["rings"].append({
                            "boundary": boundary,
                            "points": parse_coordinates(_child_text(ring, "coordinates")),
                        })
        placemarks.append(entry)
    return placemarks


def kml_color(value):
    """Convert a KML ``aabbggrr`` color to ``(css_color, opacity)``.

    Six-digit ``rrggbb`` values are tolerated (opaque). Malformed input
    yields ``(None, None)`` so callers can fall back to defaults.
    """
    digits = (value or "").strip().lstrip("#")
    try:
        if len(digits) == 6:
            return "#" + digits.lower(), 1.0
        if len(digits) == 8:
            opacity = round(int(digits[0:2], 16) / 255.0, 2)
            return "#" + digits[2:8].lower(), opacity
    except ValueError:
        pass
    return None, None


# --------------------------------------------------------------------------
# Validation report
# --------------------------------------------------------------------------

def _repo_relative(path):
    try:
        return path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return path.name


def build_report(kml_rel, styles, placemarks):
    geometry_counts = {}
    features = []
    ring_checks = []
    referenced = set()

    for index, placemark in enumerate(placemarks):
        geometry = placemark["geometry"]
        geometry_counts[geometry] = geometry_counts.get(geometry, 0) + 1

        style_url = placemark["style_url"]
        resolved = None
        if style_url:
            referenced.add(style_url)
            resolved = (
                style_url.startswith("#")
                and style_url[1:] in styles
            )

        features.append({
            "index": index,
            "id": placemark["id"],
            "name": placemark["name"],
            "geometry": geometry,
            "coordinate_count": len(placemark["coordinates"])
            + sum(len(ring["points"]) for ring in placemark["rings"]),
            "style_url": style_url or None,
            "style_resolved": resolved,
        })

        for ring in placemark["rings"]:
            points = ring["points"]
            ring_checks.append({
                "placemark": placemark["id"],
                "boundary": ring["boundary"],
                "vertex_count": len(points),
                "closed": len(points) >= 4 and points[0] == points[-1],
            })

    defined = sorted(styles)
    unresolved = sorted(
        ref[1:] for ref in referenced
        if not (ref.startswith("#") and ref[1:] in styles)
    )
    ok = bool(placemarks) and all(
        feature["style_resolved"] for feature in features if feature["style_url"]
    ) and all(check["closed"] for check in ring_checks)

    flat = [
        point
        for placemark in placemarks
        for point in placemark["coordinates"]
    ] + [
        point
        for placemark in placemarks
        for ring in placemark["rings"]
        for point in ring["points"]
    ]
    if flat:
        bounds = {
            "min_lon": min(lon for lon, _ in flat),
            "min_lat": min(lat for _, lat in flat),
            "max_lon": max(lon for lon, _ in flat),
            "max_lat": max(lat for _, lat in flat),
        }
    else:
        bounds = None

    return {
        "source": kml_rel,
        "ok": ok,
        "feature_count": len(placemarks),
        "geometry_type_counts": {
            geometry: geometry_counts[geometry] for geometry in sorted(geometry_counts)
        },
        "features": features,
        "polygon_ring_closure": ring_checks,
        "style_urls": {
            "defined": defined,
            "referenced": sorted(referenced),
            "unresolved": unresolved,
        },
        "bounds": bounds,
    }


# --------------------------------------------------------------------------
# SVG rendering
# --------------------------------------------------------------------------

def _projection(bounds):
    """Return a lon/lat -> SVG coordinate mapper (north up, schematic)."""
    if bounds is None:
        bounds = {"min_lon": 0.0, "min_lat": 0.0, "max_lon": 0.0, "max_lat": 0.0}
    min_lon = bounds["min_lon"]
    min_lat = bounds["min_lat"]
    max_lon = bounds["max_lon"]
    max_lat = bounds["max_lat"]
    usable_w = CANVAS_WIDTH - 2 * PADDING
    usable_h = CANVAS_HEIGHT - 2 * PADDING
    lon_span = max_lon - min_lon
    lat_span = max_lat - min_lat

    def project(lon, lat):
        if lon_span > 0:
            x = PADDING + (lon - min_lon) / lon_span * usable_w
        else:
            x = CANVAS_WIDTH / 2
        if lat_span > 0:
            y = PADDING + (max_lat - lat) / lat_span * usable_h
        else:
            y = CANVAS_HEIGHT / 2
        return x, y

    return project


def _centroid(points):
    return (
        sum(lon for lon, _ in points) / len(points),
        sum(lat for _, lat in points) / len(points),
    )


def _anchor_for(x, y):
    """Label placement: right half of the canvas gets end-anchored text."""
    if x > CANVAS_WIDTH / 2:
        return x - 10, y - 8, "end"
    return x + 10, y - 8, "start"


def render_svg(document_name, document_description, styles, placemarks, bounds, source_rel):
    project = _projection(bounds)
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" '
            f'width="{CANVAS_WIDTH}" height="{CANVAS_HEIGHT}" '
            f'viewBox="0 0 {CANVAS_WIDTH} {CANVAS_HEIGHT}" '
            f'font-family="Helvetica, Arial, sans-serif">'
        ),
        f"  <title>{escape(document_name)}</title>",
        f"  <desc>{escape(document_description)}</desc>",
        f'  <rect width="{CANVAS_WIDTH}" height="{CANVAS_HEIGHT}" fill="#ffffff"/>',
        (
            f'  <text x="{PADDING}" y="44" font-size="20" font-weight="600" '
            f'fill="{LABEL_FILL}">{escape(document_name)}</text>'
        ),
    ]

    for placemark in placemarks:
        geometry = placemark["geometry"]
        style = {}
        if placemark["style_url"].startswith("#"):
            style = styles.get(placemark["style_url"][1:], {})
        stroke, stroke_opacity = kml_color(style.get("stroke"))
        if stroke_opacity is None:
            stroke, stroke_opacity = DEFAULT_STROKE, 1.0
        stroke_width = style.get("width", DEFAULT_STROKE_WIDTH)
        fill, fill_opacity = kml_color(style.get("fill"))

        if geometry == "LineString":
            points = [project(lon, lat) for lon, lat in placemark["coordinates"]]
            if points:
                parts.append(
                    '    <polyline fill="none"'
                    f' stroke="{stroke}"'
                    f' stroke-width="{stroke_width:g}"'
                    + (f' stroke-opacity="{stroke_opacity:g}"' if stroke_opacity < 1.0 else "")
                    + ' stroke-linecap="round" stroke-linejoin="round"'
                    + f' points="{" ".join(f"{x:.2f},{y:.2f}" for x, y in points)}"/>'
                )
        elif geometry == "Point" and placemark["coordinates"]:
            point = project(*placemark["coordinates"][0])
            point_fill = stroke if stroke != DEFAULT_STROKE else DEFAULT_POINT_FILL
            parts.append(
                f'    <circle cx="{point[0]:.2f}" cy="{point[1]:.2f}" r="7" '
                f'fill="{point_fill}" stroke="{LABEL_HALO}" stroke-width="2"/>'
            )
        elif geometry == "Polygon":
            rings = [project(lon, lat) for ring in placemark["rings"] for lon, lat in ring["points"]]
            if rings:
                attrs = (
                    '    <polygon'
                    f' fill="{fill or "none"}"'
                    + (f' fill-opacity="{fill_opacity:g}"' if fill and fill_opacity < 1.0 else "")
                    + f' stroke="{stroke}"'
                    f' stroke-width="{stroke_width:g}"'
                    + ' stroke-linejoin="round"'
                    + f' points="{" ".join(f"{x:.2f},{y:.2f}" for x, y in rings)}"/>'
                )
                parts.append(attrs)
        anchor_points = placemark["coordinates"] or (
            placemark["rings"][0]["points"] if placemark["rings"] else []
        )
        if placemark["name"] and anchor_points:
            anchor_lon, anchor_lat = _centroid(anchor_points)
            x, y, anchor = _anchor_for(*project(anchor_lon, anchor_lat))
            parts.append(
                f'    <text x="{x:.2f}" y="{y:.2f}" font-size="13" '
                f'text-anchor="{anchor}" fill="{LABEL_FILL}" '
                f'stroke="{LABEL_HALO}" stroke-width="3" paint-order="stroke" '
                f'stroke-linejoin="round">{escape(placemark["name"])}</text>'
            )

    parts.append(
        f'  <text x="{PADDING}" y="{CANVAS_HEIGHT - 28}" font-size="12" fill="{DEFAULT_STROKE}">'
        f"Rendered offline by erpmap.preview from {escape(source_rel)} - schematic"
        " lat/lon scaling, north up, no map data.</text>"
    )
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


# --------------------------------------------------------------------------
# Bundle assembly
# --------------------------------------------------------------------------

def build_bundle(out_dir, kml_path):
    out_dir.mkdir(parents=True, exist_ok=True)

    tree = ET.parse(kml_path)
    root = tree.getroot()
    styles = parse_styles(root)
    placemarks = parse_placemarks(root)

    document_name = ""
    document_description = ""
    for node in root.iter():
        if _local(node.tag) == "Document":
            document_name = _child_text(node, "name")
            document_description = _child_text(node, "description")
            break

    kml_rel = _repo_relative(kml_path)

    contact_sheet = REPO_ROOT / "assets" / "erp-icons" / CONTACT_SHEET_NAME
    if not contact_sheet.is_file():
        raise FileNotFoundError(
            f"icon contact sheet not found: {contact_sheet} - run generate-erp-icons first"
        )

    report = build_report(kml_rel, styles, placemarks)
    svg = render_svg(
        document_name, document_description, styles, placemarks, report["bounds"], source_rel=kml_rel
    )
    (out_dir / SVG_NAME).write_text(svg, encoding="utf-8")
    (out_dir / REPORT_NAME).write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    shutil.copyfile(contact_sheet, out_dir / CONTACT_SHEET_NAME)

    files = []
    for name in sorted([SVG_NAME, REPORT_NAME, CONTACT_SHEET_NAME]):
        data = (out_dir / name).read_bytes()
        files.append({
            "path": name,
            "sha256": hashlib.sha256(data).hexdigest(),
            "bytes": len(data),
        })
    manifest = {
        "generator": "erpmap.preview",
        "generator_version": __version__,
        "source_kml": kml_rel,
        "files": files,
    }
    (out_dir / MANIFEST_NAME).write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def main(argv=None):
    cli = argparse.ArgumentParser(
        prog="python3 -m erpmap.preview",
        description=(
            "Generate the deterministic offline preview bundle "
            "(SVG render, KML validation report, icon contact sheet, manifest)."
        ),
    )
    cli.add_argument(
        "--out", default=None,
        help=f"output directory (default: {DEFAULT_OUT}, gitignored)",
    )
    cli.add_argument(
        "--kml", default=None,
        help=f"KML to render (default: {DEFAULT_KML})",
    )
    args = cli.parse_args(argv)

    out_dir = Path(args.out) if args.out else DEFAULT_OUT
    kml_path = Path(args.kml) if args.kml else DEFAULT_KML

    manifest = build_bundle(out_dir, kml_path)
    print(
        f"Wrote preview bundle ({len(manifest['files'])} files + {MANIFEST_NAME}) to {out_dir}"
    )


if __name__ == "__main__":
    main()
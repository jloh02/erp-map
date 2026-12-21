import argparse
import contextlib
import hashlib
import json
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import escape

from erpmap import __version__
from erpmap.paths import REPO_ROOT
from erpmap.pipeline import preview_map

DEFAULT_OUT = REPO_ROOT / "cache" / "preview"
DEFAULT_KML = REPO_ROOT / "examples" / "directional-gantry.kml"
DEFAULT_ERP_KML = REPO_ROOT / "examples" / "all-erp-preview.kml"

CANVAS_WIDTH = 800
CANVAS_HEIGHT = 1100
PADDING = 70

DEFAULT_STROKE = "#5f6368"
DEFAULT_STROKE_WIDTH = 2.0
DEFAULT_POINT_FILL = "#1967d2"
LABEL_FILL = "#202124"
LABEL_HALO = "#ffffff"

BASEMAP_PATH = REPO_ROOT / "assets" / "preview" / "sg-basemap.geojson"
WATER_FILL = "#aad3df"
LAND_FILL = "#f2efe9"
LAND_STROKE = "#9f9b8e"

SVG_NAME = "directional-gantry.svg"
REPORT_NAME = "kml-validation-report.json"
CONTACT_SHEET_NAME = "contact-sheet.png"
MANIFEST_NAME = "manifest.json"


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
                with contextlib.suppress(ValueError):
                    entry["width"] = float(width.text.strip())
        poly = _child(node, "PolyStyle")
        if poly is not None:
            color = _child(poly, "color")
            if color is not None and color.text:
                entry["fill"] = color.text.strip()
        styles[style_id] = entry
    return styles


def parse_placemarks(root):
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
                        entry["rings"].append(
                            {
                                "boundary": boundary,
                                "points": parse_coordinates(_child_text(ring, "coordinates")),
                            }
                        )
        placemarks.append(entry)
    return placemarks


def kml_color(value):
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
            resolved = style_url.startswith("#") and style_url[1:] in styles

        features.append(
            {
                "index": index,
                "id": placemark["id"],
                "name": placemark["name"],
                "geometry": geometry,
                "coordinate_count": len(placemark["coordinates"])
                + sum(len(ring["points"]) for ring in placemark["rings"]),
                "style_url": style_url or None,
                "style_resolved": resolved,
            }
        )

        for ring in placemark["rings"]:
            points = ring["points"]
            ring_checks.append(
                {
                    "placemark": placemark["id"],
                    "boundary": ring["boundary"],
                    "vertex_count": len(points),
                    "closed": len(points) >= 4 and points[0] == points[-1],
                }
            )

    defined = sorted(styles)
    unresolved = sorted(ref[1:] for ref in referenced if not (ref.startswith("#") and ref[1:] in styles))
    ok = (
        bool(placemarks)
        and all(feature["style_resolved"] for feature in features if feature["style_url"])
        and all(check["closed"] for check in ring_checks)
    )

    flat = [point for placemark in placemarks for point in placemark["coordinates"]] + [
        point for placemark in placemarks for ring in placemark["rings"] for point in ring["points"]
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
        "geometry_type_counts": {geometry: geometry_counts[geometry] for geometry in sorted(geometry_counts)},
        "features": features,
        "polygon_ring_closure": ring_checks,
        "style_urls": {
            "defined": defined,
            "referenced": sorted(referenced),
            "unresolved": unresolved,
        },
        "bounds": bounds,
    }


def _projection(bounds):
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
        x = PADDING + (lon - min_lon) / lon_span * usable_w if lon_span > 0 else CANVAS_WIDTH / 2
        y = PADDING + (max_lat - lat) / lat_span * usable_h if lat_span > 0 else CANVAS_HEIGHT / 2
        return x, y

    return project


def _centroid(points):
    return (
        sum(lon for lon, _ in points) / len(points),
        sum(lat for _, lat in points) / len(points),
    )


def _anchor_for(x, y):
    if x > CANVAS_WIDTH / 2:
        return x - 10, y - 8, "end"
    return x + 10, y - 8, "start"


def _load_basemap():
    if not BASEMAP_PATH.is_file():
        raise FileNotFoundError(f"basemap asset not found: {BASEMAP_PATH} - run scripts/clip_basemap.py")
    asset = json.loads(BASEMAP_PATH.read_text(encoding="utf-8"))
    clip_bbox = [float(value) for value in asset["properties"]["clip_bbox"]]
    rings = []
    for feature in asset.get("features", []):
        geometry = feature.get("geometry") or {}
        if geometry.get("type") != "MultiPolygon":
            continue
        for polygon in geometry.get("coordinates") or []:
            for ring in polygon:
                if len(ring) >= 4:
                    rings.append([(float(point[0]), float(point[1])) for point in ring])
    return clip_bbox, rings


def _basemap_intersects(bounds, clip_bbox):
    if bounds is None:
        return False
    min_lon, min_lat, max_lon, max_lat = clip_bbox
    return not (
        bounds["max_lon"] < min_lon
        or bounds["min_lon"] > max_lon
        or bounds["max_lat"] < min_lat
        or bounds["min_lat"] > max_lat
    )


def _basemap_layer(rings, project):
    subpaths = []
    for ring in rings:
        commands = "L".join(f"{x:.2f},{y:.2f}" for x, y in (project(lon, lat) for lon, lat in ring))
        subpaths.append("M" + commands + "Z")
    return (
        f'  <path d="{" ".join(subpaths)}" fill="{LAND_FILL}" stroke="{LAND_STROKE}" '
        f'stroke-width="1" fill-rule="evenodd"/>'
    )


def render_svg(
    document_name,
    document_description,
    styles,
    placemarks,
    bounds,
    source_rel,
    labels=True,
    point_radius=7.0,
    basemap=None,
):
    project = _projection(bounds)
    background = WATER_FILL if basemap else "#ffffff"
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
        f'  <rect width="{CANVAS_WIDTH}" height="{CANVAS_HEIGHT}" fill="{background}"/>',
    ]
    if basemap:
        parts.append(_basemap_layer(basemap, project))
    parts.append(
        f'  <text x="{PADDING}" y="44" font-size="20" font-weight="600" '
        f'fill="{LABEL_FILL}">{escape(document_name)}</text>'
    )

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
                f'    <circle cx="{point[0]:.2f}" cy="{point[1]:.2f}" r="{point_radius:g}" '
                f'fill="{point_fill}" stroke="{LABEL_HALO}" stroke-width="2"/>'
            )
        elif geometry == "Polygon":
            rings = [project(lon, lat) for ring in placemark["rings"] for lon, lat in ring["points"]]
            if rings:
                attrs = (
                    "    <polygon"
                    f' fill="{fill or "none"}"'
                    + (f' fill-opacity="{fill_opacity:g}"' if fill and fill_opacity < 1.0 else "")
                    + f' stroke="{stroke}"'
                    f' stroke-width="{stroke_width:g}"'
                    + ' stroke-linejoin="round"'
                    + f' points="{" ".join(f"{x:.2f},{y:.2f}" for x, y in rings)}"/>'
                )
                parts.append(attrs)
        anchor_points = placemark["coordinates"] or (placemark["rings"][0]["points"] if placemark["rings"] else [])
        if labels and placemark["name"] and anchor_points:
            anchor_lon, anchor_lat = _centroid(anchor_points)
            x, y, anchor = _anchor_for(*project(anchor_lon, anchor_lat))
            parts.append(
                f'    <text x="{x:.2f}" y="{y:.2f}" font-size="13" '
                f'text-anchor="{anchor}" fill="{LABEL_FILL}" '
                f'stroke="{LABEL_HALO}" stroke-width="3" paint-order="stroke" '
                f'stroke-linejoin="round">{escape(placemark["name"])}</text>'
            )

    credit = "Natural Earth basemap (public domain), " if basemap else ""
    parts.append(
        f'  <text x="{PADDING}" y="{CANVAS_HEIGHT - 28}" font-size="12" fill="{DEFAULT_STROKE}">'
        f"Rendered offline by erpmap.preview from {escape(source_rel)} - {credit}"
        "schematic lat/lon scaling, north up.</text>"
    )
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def build_bundle(
    out_dir,
    kml_path,
    labels=True,
    point_radius=7.0,
    svg_name=SVG_NAME,
    report_name=REPORT_NAME,
    manifest_name=MANIFEST_NAME,
    with_contact_sheet=True,
):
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

    if with_contact_sheet:
        contact_sheet = REPO_ROOT / "assets" / "erp-icons" / CONTACT_SHEET_NAME
        if not contact_sheet.is_file():
            raise FileNotFoundError(f"icon contact sheet not found: {contact_sheet} - run generate-erp-icons first")

    report = build_report(kml_rel, styles, placemarks)
    clip_bbox, basemap_rings = _load_basemap()
    basemap = basemap_rings if _basemap_intersects(report["bounds"], clip_bbox) else None
    svg = render_svg(
        document_name,
        document_description,
        styles,
        placemarks,
        report["bounds"],
        source_rel=kml_rel,
        labels=labels,
        point_radius=point_radius,
        basemap=basemap,
    )
    (out_dir / svg_name).write_text(svg, encoding="utf-8")
    (out_dir / report_name).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    written = [svg_name, report_name]
    if with_contact_sheet:
        shutil.copyfile(contact_sheet, out_dir / CONTACT_SHEET_NAME)
        written.append(CONTACT_SHEET_NAME)

    files = []
    for name in sorted(written):
        data = (out_dir / name).read_bytes()
        files.append(
            {
                "path": name,
                "sha256": hashlib.sha256(data).hexdigest(),
                "bytes": len(data),
            }
        )
    manifest = {
        "generator": "erpmap.preview",
        "generator_version": __version__,
        "source_kml": kml_rel,
        "render_options": {"labels": labels, "point_radius": point_radius},
        "files": files,
    }
    (out_dir / manifest_name).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def build_all_erp_bundle(out_dir, source_kml=DEFAULT_ERP_KML):
    regenerated = out_dir / "all-erp-preview.kml"
    preview_map.main(["--out", str(regenerated), "--gaps-out", str(out_dir / "all-erp-gaps.md")])
    committed_sha = hashlib.sha256(source_kml.read_bytes()).hexdigest()
    regenerated_sha = hashlib.sha256(regenerated.read_bytes()).hexdigest()
    manifest = build_bundle(
        out_dir,
        regenerated,
        labels=False,
        point_radius=4.0,
        svg_name="erp-full-map.svg",
        report_name="erp-full-map-report.json",
        manifest_name="manifest-full.json",
        with_contact_sheet=False,
    )
    status = {
        "up_to_date": committed_sha == regenerated_sha,
        "committed_sha256": committed_sha,
        "regenerated_sha256": regenerated_sha,
    }
    (out_dir / "full-map-status.json").write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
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
        "--out",
        default=None,
        help=f"output directory (default: {DEFAULT_OUT}, gitignored)",
    )
    cli.add_argument(
        "--kml",
        default=None,
        help=f"KML to render (default: {DEFAULT_KML})",
    )
    cli.add_argument(
        "--no-labels",
        action="store_true",
        help="render markers without feature labels (city-scale maps)",
    )
    cli.add_argument(
        "--point-radius",
        type=float,
        default=7.0,
        help="marker radius in SVG units (default: 7.0)",
    )
    cli.add_argument(
        "--svg-name",
        default=SVG_NAME,
        help=f"SVG file name inside the bundle (default: {SVG_NAME})",
    )
    args = cli.parse_args(argv)

    out_dir = Path(args.out) if args.out else DEFAULT_OUT
    kml_path = Path(args.kml) if args.kml else DEFAULT_KML

    manifest = build_bundle(
        out_dir,
        kml_path,
        labels=not args.no_labels,
        point_radius=args.point_radius,
        svg_name=args.svg_name,
    )
    print(f"Wrote preview bundle ({len(manifest['files'])} files + {MANIFEST_NAME}) to {out_dir}")
    full_manifest = build_all_erp_bundle(out_dir)
    print(f"Wrote full-ERP map bundle ({len(full_manifest['files'])} files) to {out_dir}")


if __name__ == "__main__":
    main()

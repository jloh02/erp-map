import json
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import escape

from erpmap import paths, preview

BUNDLE_FILES = {
    "all-erp-gaps.md",
    "all-erp-preview.kml",
    "contact-sheet.png",
    "directional-gantry.svg",
    "erp-full-map-report.json",
    "erp-full-map.svg",
    "full-map-status.json",
    "kml-validation-report.json",
    "manifest-full.json",
    "manifest.json",
}

TIMESTAMP_KEY = re.compile(
    r"time|date|stamp|created|updated|modified|generated|run|revision|commit|epoch|build",
    re.IGNORECASE,
)
TIMESTAMP_VALUE = re.compile(r"\d{4}-\d{2}-\d{2}|\d{2}:\d{2}:\d{2}|\d{4}T\d{2}")


def local_name(tag):
    return tag.rsplit("}", 1)[-1]


class PreviewBundleTests(unittest.TestCase):
    def generate(self, out_dir):
        preview.main(["--out", str(out_dir)])
        return sorted(entry.name for entry in out_dir.iterdir())

    def test_two_runs_are_byte_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "first"
            second = Path(tmp) / "second"
            names_first = self.generate(first)
            names_second = self.generate(second)
            self.assertEqual(names_first, names_second)
            self.assertEqual(set(names_first), BUNDLE_FILES)
            for name in names_first:
                with self.subTest(file=name):
                    self.assertEqual(
                        (first / name).read_bytes(),
                        (second / name).read_bytes(),
                        f"{name} differs between two generation runs",
                    )

    def test_manifest_contains_no_timestamp_like_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "bundle"
            self.generate(out)
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))

            def scan(node, trail):
                if isinstance(node, dict):
                    for key, value in node.items():
                        self.assertIsNone(
                            TIMESTAMP_KEY.search(str(key)),
                            f"manifest key {key!r} at {trail} looks timestamp-like",
                        )
                        scan(value, f"{trail}/{key}")
                elif isinstance(node, list):
                    for index, value in enumerate(node):
                        scan(value, f"{trail}[{index}]")
                elif isinstance(node, str):
                    self.assertIsNone(
                        TIMESTAMP_VALUE.search(node),
                        f"manifest string {node!r} at {trail} looks like a timestamp",
                    )
                elif isinstance(node, (int, float)) and not isinstance(node, bool):
                    self.assertLess(node, 10**9, f"manifest number at {trail} looks like an epoch")

            scan(manifest, "manifest")
            self.assertEqual(
                [entry["path"] for entry in manifest["files"]],
                sorted(entry["path"] for entry in manifest["files"]),
                "manifest file order is not fixed/sorted",
            )

    def test_contact_sheet_is_the_committed_asset(self):
        committed = paths.REPO_ROOT / "assets" / "erp-icons" / "contact-sheet.png"
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "bundle"
            self.generate(out)
            self.assertEqual((out / "contact-sheet.png").read_bytes(), committed.read_bytes())


class PreviewReportTests(unittest.TestCase):
    def generate_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "bundle"
            preview.main(["--out", str(out)])
            report = json.loads((out / "kml-validation-report.json").read_text(encoding="utf-8"))
            svg = (out / "directional-gantry.svg").read_text(encoding="utf-8")
        return report, svg

    def test_report_matches_committed_example(self):
        report, _ = self.generate_report()

        root = ET.parse(paths.REPO_ROOT / "examples" / "directional-gantry.kml").getroot()
        placemarks = [node for node in root.iter() if local_name(node.tag) == "Placemark"]
        self.assertGreater(len(placemarks), 0, "committed example has no placemarks")
        self.assertEqual(report["feature_count"], len(placemarks))

        geometry_counts = {}
        for placemark in placemarks:
            geometry = next(
                (
                    local_name(child.tag)
                    for child in placemark
                    if local_name(child.tag) in ("LineString", "Point", "Polygon")
                ),
                "none",
            )
            geometry_counts[geometry] = geometry_counts.get(geometry, 0) + 1
        self.assertEqual(report["geometry_type_counts"], geometry_counts)

        defined = {
            node.get("id") for node in root.iter() if local_name(node.tag) == "Style" and node.get("id") is not None
        }
        referenced = {
            child.text.strip()
            for placemark in placemarks
            for child in placemark
            if local_name(child.tag) == "styleUrl" and child.text
        }
        for reference in referenced:
            self.assertTrue(reference.startswith("#"), reference)
            self.assertIn(reference[1:], defined, f"{reference} does not resolve")
        self.assertEqual(report["style_urls"]["unresolved"], [])
        self.assertEqual(sorted(referenced), report["style_urls"]["referenced"])

        self.assertTrue(report["ok"])
        self.assertTrue(report["polygon_ring_closure"])
        for check in report["polygon_ring_closure"]:
            self.assertTrue(check["closed"], check)

    def test_svg_labels_every_feature(self):
        report, svg = self.generate_report()
        root = ET.parse(paths.REPO_ROOT / "examples" / "directional-gantry.kml").getroot()
        for placemark in root.iter():
            if local_name(placemark.tag) != "Placemark":
                continue
            name = next(
                (child.text.strip() for child in placemark if local_name(child.tag) == "name" and child.text),
                None,
            )
            if name:
                with self.subTest(feature=name):
                    self.assertIn(escape(name), svg)
        self.assertEqual(report["feature_count"], len(report["features"]))


class RenderOptionTests(unittest.TestCase):
    def test_no_labels_keeps_only_header_and_footer_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            preview.main(["--out", str(root / "labeled")])
            preview.main(["--out", str(root / "plain"), "--no-labels"])
            labeled = (root / "labeled" / preview.SVG_NAME).read_text(encoding="utf-8")
            plain = (root / "plain" / preview.SVG_NAME).read_text(encoding="utf-8")
            self.assertGreater(labeled.count("<text"), plain.count("<text"))
            self.assertEqual(plain.count("<text"), 2)

    def test_point_radius_and_svg_name_flow_into_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kml = paths.REPO_ROOT / "examples" / "directional-gantry.kml"
            manifest = preview.build_bundle(root, kml, point_radius=4.0, svg_name="erp-full-map.svg")
            svg = (root / "erp-full-map.svg").read_text(encoding="utf-8")
            self.assertIn('r="4"', svg)
            self.assertEqual(manifest["render_options"], {"labels": True, "point_radius": 4.0})
            self.assertIn("erp-full-map.svg", [entry["path"] for entry in manifest["files"]])


class BasemapAssetTests(unittest.TestCase):
    def test_committed_basemap_is_well_formed(self):
        asset_path = paths.REPO_ROOT / "assets" / "preview" / "sg-basemap.geojson"
        asset = json.loads(asset_path.read_text(encoding="utf-8"))
        self.assertEqual(asset["type"], "FeatureCollection")
        self.assertEqual(asset["properties"]["license"], "Natural Earth, public domain")
        min_lon, min_lat, max_lon, max_lat = asset["properties"]["clip_bbox"]
        self.assertEqual(len(asset["features"]), 1)
        for feature in asset["features"]:
            self.assertEqual(feature["geometry"]["type"], "MultiPolygon")
            for polygon in feature["geometry"]["coordinates"]:
                for ring in polygon:
                    self.assertGreaterEqual(len(ring), 4)
                    self.assertEqual(ring[0], ring[-1])
                    for lon, lat in ring:
                        self.assertGreaterEqual(lon, min_lon)
                        self.assertLessEqual(lon, max_lon)
                        self.assertGreaterEqual(lat, min_lat)
                        self.assertLessEqual(lat, max_lat)

    def test_committed_examples_render_with_basemap(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "bundle"
            preview.main(["--out", str(out)])
            for name in (preview.SVG_NAME, "erp-full-map.svg"):
                svg = (out / name).read_text(encoding="utf-8")
                with self.subTest(svg=name):
                    self.assertIn(preview.WATER_FILL, svg)
                    self.assertIn("<path", svg)
                    self.assertIn("Natural Earth basemap", svg)

    def test_bounds_outside_clip_render_without_basemap(self):
        kml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
            "<Placemark><name>offmap</name><Point><coordinates>0,0,0</coordinates></Point></Placemark>"
            "</Document></kml>"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kml_path = root / "offmap.kml"
            kml_path.write_text(kml, encoding="utf-8")
            preview.build_bundle(root, kml_path)
            svg = (root / preview.SVG_NAME).read_text(encoding="utf-8")
            self.assertNotIn(preview.WATER_FILL, svg)
            self.assertNotIn("Natural Earth", svg)
            expected = f'<rect width="{preview.CANVAS_WIDTH}" height="{preview.CANVAS_HEIGHT}" fill="#ffffff"/>'
            self.assertIn(expected, svg)


class AllErpBundleTests(unittest.TestCase):
    def test_full_map_renders_without_labels_and_reports_stale_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "bundle"
            preview.main(["--out", str(out)])
            manifest = json.loads((out / "manifest-full.json").read_text(encoding="utf-8"))
            svg = (out / "erp-full-map.svg").read_text(encoding="utf-8")
            status = json.loads((out / "full-map-status.json").read_text(encoding="utf-8"))
            self.assertEqual(svg.count("<text"), 2)
            self.assertTrue(status["up_to_date"])
            self.assertEqual(manifest["render_options"], {"labels": False, "point_radius": 4.0})
            self.assertEqual(
                [entry["path"] for entry in manifest["files"]],
                sorted(entry["path"] for entry in manifest["files"]),
            )


if __name__ == "__main__":
    unittest.main()

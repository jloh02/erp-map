"""The preview bundle is deterministic and reports the example KML faithfully."""

import json
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import escape

from erpmap import paths, preview

BUNDLE_FILES = {
    "contact-sheet.png",
    "directional-gantry.svg",
    "kml-validation-report.json",
    "manifest.json",
}

# Keys whose presence would make the bundle non-deterministic across runs.
TIMESTAMP_KEY = re.compile(
    r"time|date|stamp|created|updated|modified|generated|run|revision|commit|epoch|build",
    re.IGNORECASE,
)
# Values that look like timestamps rather than content.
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
                    # Plausible byte sizes only; epoch-like values are seconds
                    # since 1970 and far larger than any file here.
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

        # Count placemarks and geometry independently of the generator.
        root = ET.parse(paths.REPO_ROOT / "examples" / "directional-gantry.kml").getroot()
        placemarks = [
            node for node in root.iter() if local_name(node.tag) == "Placemark"
        ]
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

        # Every styleUrl reference in the committed KML must resolve.
        defined = {
            node.get("id")
            for node in root.iter()
            if local_name(node.tag) == "Style" and node.get("id") is not None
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

        # All polygon rings in the committed KML are closed, and the report
        # says so.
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
                (
                    child.text.strip()
                    for child in placemark
                    if local_name(child.tag) == "name" and child.text
                ),
                None,
            )
            if name:
                with self.subTest(feature=name):
                    self.assertIn(escape(name), svg)
        self.assertEqual(report["feature_count"], len(report["features"]))


if __name__ == "__main__":
    unittest.main()
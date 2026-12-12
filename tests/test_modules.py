"""Smoke tests: every module imports and compiles, data files parse, paths resolve."""

import importlib
import unittest
import xml.etree.ElementTree as ET

from erpmap import paths

MODULES = [
    "erpmap",
    "erpmap.cli",
    "erpmap.client",
    "erpmap.browser",
    "erpmap.icons",
    "erpmap.paths",
    "erpmap.pipeline",
    "erpmap.pipeline.fetch",
    "erpmap.pipeline.pdf_rates",
    "erpmap.pipeline.join",
    "erpmap.pipeline.curate",
    "erpmap.pipeline.curation_candidates",
    "erpmap.pipeline.validate",
]


class ModuleImportTests(unittest.TestCase):
    def test_all_modules_import(self):
        for name in MODULES:
            with self.subTest(module=name):
                importlib.import_module(name)

    def test_all_package_sources_compile(self):
        import compileall

        ok = compileall.compile_dir(
            str(paths.REPO_ROOT / "src" / "erpmap"), quiet=2, force=True
        )
        self.assertTrue(ok, "compileall reported failures under src/erpmap")


class PathConstantTests(unittest.TestCase):
    def test_repo_root_resolves(self):
        self.assertTrue((paths.REPO_ROOT / "pyproject.toml").is_file())
        self.assertTrue((paths.REPO_ROOT / "README.md").is_file())

    def test_pipeline_path_constants(self):
        import os

        from erpmap.pipeline import fetch, validate

        self.assertTrue(os.path.isfile(fetch.PINS_PATH), fetch.PINS_PATH)
        self.assertTrue(os.path.isfile(fetch.LEDGER_PATH), fetch.LEDGER_PATH)
        self.assertIn("data/erp", fetch.PINS_PATH)
        self.assertEqual(validate.REPO, str(paths.REPO_ROOT))

    def test_browser_snippet_path(self):
        from erpmap import browser

        self.assertTrue(browser.SNIPPET_PATH.is_file(), browser.SNIPPET_PATH)
        snippet = browser.SNIPPET_PATH.read_text(encoding="utf-8")
        self.assertIn("erpMyMaps", snippet)

    def test_committed_data_and_docs_exist(self):
        for rel in (
            "data/erp/source-pins.json",
            "data/erp/fetch-ledger.jsonl",
            "data/erp/crosswalk.csv",
            "docs/directional-gantries.md",
            "docs/erp-join-rules.md",
            "examples/directional-gantry.kml",
            "assets/erp-icons/manifest.json",
        ):
            with self.subTest(path=rel):
                self.assertTrue((paths.REPO_ROOT / rel).is_file(), rel)


class KmlTests(unittest.TestCase):
    def test_example_kml_parses(self):
        tree = ET.parse(paths.REPO_ROOT / "examples" / "directional-gantry.kml")
        root = tree.getroot()
        self.assertTrue(root.tag.lower().endswith("}kml"), root.tag)
        placemarks = [
            node for node in root.iter()
            if node.tag.lower().endswith("placemark")
        ]
        self.assertGreater(len(placemarks), 0, "no Placemark elements found")


if __name__ == "__main__":
    unittest.main()
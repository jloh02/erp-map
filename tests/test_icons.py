"""Icon generation is deterministic and reproduces the committed assets."""

import tempfile
import unittest
from pathlib import Path

from erpmap import icons, paths

ASSET_NAMES = sorted(
    entry.name
    for entry in (paths.REPO_ROOT / "assets" / "erp-icons").iterdir()
    if entry.is_file()
)


class IconDeterminismTests(unittest.TestCase):
    def test_two_runs_are_byte_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            first, second = Path(tmp) / "first", Path(tmp) / "second"
            icons.main(["--out", str(first)])
            icons.main(["--out", str(second)])
            self.assertEqual(sorted(p.name for p in first.iterdir()), ASSET_NAMES)
            for name in ASSET_NAMES:
                with self.subTest(asset=name):
                    self.assertEqual(
                        (first / name).read_bytes(),
                        (second / name).read_bytes(),
                        f"{name} differs between two generation runs",
                    )

    def test_generation_matches_committed_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "regenerated"
            icons.main(["--out", str(out)])
            committed = paths.REPO_ROOT / "assets" / "erp-icons"
            for name in ASSET_NAMES:
                with self.subTest(asset=name):
                    self.assertEqual(
                        (out / name).read_bytes(),
                        (committed / name).read_bytes(),
                        f"{name} does not match the committed asset; "
                        "a Pillow upgrade may change encoding - regenerate assets/erp-icons",
                    )


if __name__ == "__main__":
    unittest.main()
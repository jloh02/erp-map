"""Icon generation is deterministic and visually reproduces the committed assets."""

import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageChops, ImageStat

from erpmap import icons, paths

ASSET_NAMES = sorted(
    entry.name
    for entry in (paths.REPO_ROOT / "assets" / "erp-icons").iterdir()
    if entry.is_file()
)

# The committed PNGs are generated on the maintainer's macOS font stack. Other
# machines (e.g. GitHub's macOS runners) render the same system font with
# slightly different OS builds, so cross-machine reproduction is checked as
# pixel similarity rather than byte identity. Same-machine generation stays
# byte-identical (see test_two_runs_are_byte_identical) and manifest.json is
# pure data, so byte identity applies there. Structural regressions (missing
# glyphs, wrong shapes or colors, blank output) produce differences far above
# the threshold; font hinting and antialiasing drift produce small ones.
MAX_MEAN_PIXEL_DIFF = 8.0  # mean absolute per-channel pixel difference, 0-255


def mean_pixel_diff(path_a, path_b):
    """Mean absolute pixel difference (0-255) between two images' RGBA channels."""
    with Image.open(path_a) as first, Image.open(path_b) as second:
        diff = ImageChops.difference(first.convert("RGBA"), second.convert("RGBA"))
        return sum(ImageStat.Stat(diff).mean) / 4.0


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
                    if name.endswith(".json"):
                        self.assertEqual(
                            (out / name).read_bytes(),
                            (committed / name).read_bytes(),
                            f"{name} does not match the committed manifest",
                        )
                        continue
                    difference = mean_pixel_diff(out / name, committed / name)
                    self.assertLessEqual(
                        difference,
                        MAX_MEAN_PIXEL_DIFF,
                        f"{name} differs from the committed asset by mean "
                        f"{difference:.2f}/255 (threshold {MAX_MEAN_PIXEL_DIFF}); "
                        "font-stack drift should stay small - a structural change "
                        "means assets/erp-icons must be deliberately regenerated",
                    )


if __name__ == "__main__":
    unittest.main()
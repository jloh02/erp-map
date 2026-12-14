"""Icon generation is deterministic and visually reproduces the committed assets."""

import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageChops, ImageStat

from erpmap import icons, paths

ASSET_NAMES = sorted(entry.name for entry in (paths.REPO_ROOT / "assets" / "erp-icons").iterdir() if entry.is_file())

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


class SignPlateVariantTests(unittest.TestCase):
    """The sign-plate variants keep their design sizes and regenerate identically.

    The directionless plates (96x36, 64x24) sit alongside the wide 384x100
    reference plate; both the committed sizes and the two-run byte identity
    are checked here so a font or Pillow drift cannot slip in unnoticed.
    """

    PLATE_SIZES = {
        "erp-sign-plate.png": (384, 100),
        "erp-plate-96x36.png": (96, 36),
        "erp-plate-64x24.png": (64, 24),
    }

    def test_committed_plate_variants_have_expected_dimensions(self):
        for name, size in self.PLATE_SIZES.items():
            with self.subTest(asset=name), Image.open(paths.REPO_ROOT / "assets" / "erp-icons" / name) as img:
                self.assertEqual(img.size, size)

    def test_committed_plate_variants_carry_blue_plate_and_white_ink(self):
        # Structural floor against blank or glyph-less output: the plate blue
        # and the white wordmark/bars must both be present.
        for name in self.PLATE_SIZES:
            with self.subTest(asset=name):
                with Image.open(paths.REPO_ROOT / "assets" / "erp-icons" / name) as img:
                    inks = {px[:3] for px in img.convert("RGBA").getdata() if px[3] == 255}
                self.assertIn(icons.PLATE_BLUE[:3], inks, f"{name}: plate blue missing")
                self.assertTrue(any(sum(ink) > 720 for ink in inks), f"{name}: no white ink found")

    def test_plate_regeneration_is_byte_identical(self):
        # Same-machine determinism, per the comment above: two fresh
        # generations must agree byte-for-byte, the new variants included.
        with tempfile.TemporaryDirectory() as tmp:
            first, second = Path(tmp) / "first", Path(tmp) / "second"
            icons.main(["--out", str(first)])
            icons.main(["--out", str(second)])
            for name in self.PLATE_SIZES:
                with self.subTest(asset=name):
                    self.assertEqual(
                        (first / name).read_bytes(),
                        (second / name).read_bytes(),
                        f"{name} differs between two generation runs",
                    )


if __name__ == "__main__":
    unittest.main()

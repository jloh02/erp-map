import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from erpmap import paths

CHECKER = paths.REPO_ROOT / "scripts" / "check_no_comments.py"


class NoCommentsTests(unittest.TestCase):
    def test_repository_passes_comment_ban(self):
        result = subprocess.run(
            [sys.executable, str(CHECKER), str(paths.REPO_ROOT)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    def _check_source(self, source):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.py"
            path.write_text(source, encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(CHECKER), str(path)],
                capture_output=True,
                text=True,
                check=False,
            )

    def test_js_line_comment_inside_string_is_flagged(self):
        result = self._check_source('JS = r"""\n// stubs fetch\nconst x = 1;\n"""\n')
        self.assertEqual(result.returncode, 1)
        self.assertIn("string-comment", result.stderr)

    def test_js_block_comment_inside_string_is_flagged(self):
        block_open = "/" + "*"
        block_close = "*" + "/"
        result = self._check_source(f'JS = "catch (e) {{ {block_open} nope {block_close} }}"\n')
        self.assertEqual(result.returncode, 1)
        self.assertIn("string-comment", result.stderr)

    def test_urls_inside_strings_are_not_flagged(self):
        result = self._check_source(
            'U = "https://www.google.com/maps/d/u/0/edit"\nK = "http://www.opengis.net/kml/2.2"\n'
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)


if __name__ == "__main__":
    unittest.main()

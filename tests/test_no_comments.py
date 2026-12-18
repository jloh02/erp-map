import subprocess
import sys
import unittest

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


if __name__ == "__main__":
    unittest.main()

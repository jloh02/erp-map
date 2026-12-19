import tempfile
import unittest
from pathlib import Path
from unittest import mock

from erpmap import watch


class PlanActionTests(unittest.TestCase):
    def test_creates_syncs_and_trashes_are_disjoint(self):
        state = {"2": "mid2", "3": "mid3"}
        states = {1: "OPEN", 3: "MERGED"}
        to_create, to_sync, to_trash = watch.plan_actions({1, 2}, state, lambda n: states[n])
        self.assertEqual(to_create, [1])
        self.assertEqual(to_sync, [2])
        self.assertEqual(to_trash, [3])

    def test_unknown_open_pr_is_created_not_trashed(self):
        to_create, to_sync, to_trash = watch.plan_actions({4}, {}, lambda n: "OPEN")
        self.assertEqual((to_create, to_sync, to_trash), ([4], [], []))

    def test_trash_only_when_pr_actually_closed(self):
        states = {5: "CLOSED", 6: "OPEN"}
        _, _, to_trash = watch.plan_actions(set(), {"5": "a", "6": "b"}, lambda n: states[n])
        self.assertEqual(to_trash, [5])


class CommentBodyTests(unittest.TestCase):
    def test_body_carries_marker_and_link(self):
        body = watch.comment_body("1AbCdEf")
        self.assertIn(watch.MARKER, body)
        self.assertIn("https://www.google.com/maps/d/u/0/edit?mid=1AbCdEf", body)


class StateTests(unittest.TestCase):
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "state.json"
            watch.save_state(path, {"7": "mid"})
            self.assertEqual(watch.load_state(path), {"7": "mid"})

    def test_missing_state_is_empty(self):
        self.assertEqual(watch.load_state(Path("/nonexistent/state.json")), {})


class PostCommentTests(unittest.TestCase):
    def test_posts_via_gh_with_temp_body(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[0] == "gh":
                body = Path(cmd[-1]).read_text(encoding="utf-8")
                self.assertIn(watch.MARKER, body)
            return mock.Mock(stdout="")

        with mock.patch.object(watch, "run", side_effect=fake_run):
            watch.post_comment(9, "mid9")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:3], ["gh", "pr", "comment"])


if __name__ == "__main__":
    unittest.main()

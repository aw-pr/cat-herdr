import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.cat_herdr import list_view


class ListViewTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state")}))
        self.path = self.home / "state" / "cat-herdr" / "list-view.json"
        self.flat = {"agents": "flat", "runs": "flat"}

    def test_missing_file_is_flat_and_read_does_not_create_state(self):
        self.assertEqual(list_view.list_view_path(), self.path)
        self.assertEqual(list_view.load_list_views(), self.flat)
        self.assertFalse(self.path.parent.exists())
        os.environ.pop("XDG_STATE_HOME")
        self.assertEqual(list_view.list_view_path(), self.home / ".local/state/cat-herdr/list-view.json")

    def test_reads_each_view_independently(self):
        self.path.parent.mkdir(parents=True)
        for data, expected in (
            ({"agents": "tree"}, {"agents": "tree", "runs": "flat"}),
            ({"agents": ["tree"], "runs": "tree"}, {"agents": "flat", "runs": "tree"}),
            ({"agents": "tree", "runs": "sideways"}, {"agents": "tree", "runs": "flat"}),
            (["tree", "flat"], self.flat),
        ):
            with self.subTest(data=data):
                self.path.write_text(json.dumps(data), encoding="utf-8")
                self.assertEqual(list_view.load_list_views(), expected)

    def test_bad_or_unreadable_file_is_flat(self):
        self.path.parent.mkdir(parents=True)
        for contents in (b"not json", b"\xff"):
            with self.subTest(contents=contents):
                self.path.write_bytes(contents)
                self.assertEqual(list_view.load_list_views(), self.flat)
        with patch.object(Path, "read_text", side_effect=PermissionError):
            self.assertEqual(list_view.load_list_views(), self.flat)

    def test_toggle_preserves_other_views_saved_by_another_dashboard(self):
        first = list_view.load_list_views()
        second = list_view.load_list_views()
        list_view.toggle_list_view(first, "runs")
        self.assertEqual(first, {"agents": "flat", "runs": "tree"})
        self.assertEqual(json.loads(self.path.read_text()), first)
        list_view.toggle_list_view(second, "agents")
        self.assertEqual(second, {"agents": "tree", "runs": "flat"})
        self.assertEqual(list_view.load_list_views(), {"agents": "tree", "runs": "tree"})
        list_view.toggle_list_view(first, "runs")
        self.assertEqual(list_view.load_list_views(), {"agents": "tree", "runs": "flat"})

    def test_failed_replace_keeps_disk_state_and_session_view(self):
        views = list_view.load_list_views()
        list_view.toggle_list_view(views, "agents")
        before = self.path.read_bytes()
        with patch.object(Path, "replace", side_effect=PermissionError) as replace:
            list_view.toggle_list_view(views, "agents")
        replace.assert_called_once_with(self.path)
        self.assertEqual(views, self.flat)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

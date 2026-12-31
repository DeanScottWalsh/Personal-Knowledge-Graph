import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import gui  # noqa: E402
import takeout_import  # noqa: E402


class Phase2ImportTests(unittest.TestCase):
    def test_bookmark_folder_cleaning(self):
        self.assertEqual(takeout_import.clean_bookmark_folder("Bookmarks Toolbar/Sailing/Basics"), "Sailing/Basics")
        self.assertEqual(takeout_import.clean_bookmark_folder("Bookmarks Menu/Recipes"), "Recipes")
        self.assertEqual(takeout_import.clean_bookmark_folder("Bookmarks Toolbar"), "")
        self.assertEqual(takeout_import.clean_bookmark_folder("Other Bookmarks/Unsorted"), "")

    def test_chrome_bookmark_export_keeps_nested_folder_path(self):
        html = """<DL><p>
        <DT><H3>Bookmarks bar</H3>
        <DL><p>
          <DT><A HREF="https://example.com/a" ADD_DATE="1700000000000000">A</A>
          <DT><H3>Recipes</H3>
          <DL><p>
            <DT><A HREF="https://example.com/b" ADD_DATE="1700000000000001">B</A>
          </DL><p>
        </DL><p>
        </DL><p>"""
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / "takeout.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("Takeout/Chrome/Bookmarks.html", html)
            with zipfile.ZipFile(archive) as zf:
                raw_bookmarks, _raw_history = takeout_import._parse_chrome(zf)
        records = takeout_import._chrome_bookmark_records(raw_bookmarks)
        folders = {record["url"]: record.get("folder") for record in records}
        self.assertEqual(folders["https://example.com/a"], "")
        self.assertEqual(folders["https://example.com/b"], "Recipes")

    def test_search_query_annotates_visits_within_the_time_window(self):
        searches = [{
            "query": "sailing knots",
            "event_times": ["2026-11-15T10:00:00Z"],
        }]
        history = [
            {"url": "https://example.com/within", "occurrences": [{"dateTime": "2026-11-15T10:05:00Z"}]},
            {"url": "https://example.com/later", "occurrences": [{"dateTime": "2026-11-15T10:20:00Z"}]},
        ]
        count = takeout_import._annotate_search_context(searches, history)
        self.assertEqual(count, 1)
        self.assertEqual(history[0]["search_context"], "sailing knots")
        self.assertNotIn("search_context", history[1])

    def test_chrome_history_records_keep_search_context_from_phase3_payload(self):
        searches = [{
            "query": "sailing knots",
            "event_times": ["2026-11-15T10:00:00Z"],
        }]
        history = [{
            "url": "https://example.com/within",
            "occurrences": [{"dateTime": "2026-11-15T10:05:00Z"}],
        }]
        count = takeout_import._annotate_search_context(searches, history)
        self.assertEqual(count, 1)
        # The GUI import copies this field to the Resource's searchContext property.
        self.assertEqual(history[0]["search_context"], "sailing knots")

    def test_firefox_bookmarks_keep_folder_path_and_merge_sets_property(self):
        data = {
            "type": "text/x-moz-place-container",
            "title": "",
            "children": [{
                "type": "text/x-moz-place-container",
                "title": "Bookmarks Toolbar",
                "children": [{
                    "type": "text/x-moz-place-container",
                    "title": "Sailing",
                    "children": [
                        {"type": "text/x-moz-place-container", "title": "Basics", "children": [
                            {"type": "text/x-moz-place", "title": "Knots",
                             "uri": "https://example.com/knots", "dateAdded": 1700000000000000},
                        ]},
                        {"type": "text/x-moz-place-container", "title": "Cooking", "children": [
                            {"type": "text/x-moz-place", "title": "Bread",
                             "uri": "https://example.com/bread", "dateAdded": 1700000000000001},
                        ]},
                    ],
                }],
            }],
        }
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bookmarks.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            bookmarks_by_url, occurrences = gui.parse_firefox_bookmarks(path)
        self.assertEqual(bookmarks_by_url["https://example.com/knots"][3], "Sailing/Basics")
        self.assertEqual(bookmarks_by_url["https://example.com/bread"][3], "Sailing/Cooking")
        nodes = []
        relationships = []
        new, _updated, _unchanged, _added, next_id = gui.merge_firefox_bookmarks(
            nodes, relationships, bookmarks_by_url, occurrences, 1, person_id=None
        )
        self.assertEqual(new, 2)
        self.assertEqual(next_id, 3)
        folders = {node["props"]["url"]: node["props"].get("folder") for node in nodes}
        self.assertEqual(folders["https://example.com/knots"], "Sailing/Basics")
        self.assertEqual(folders["https://example.com/bread"], "Sailing/Cooking")


if __name__ == "__main__":
    unittest.main()

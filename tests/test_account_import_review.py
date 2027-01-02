import copy
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import account_import as ai  # noqa: E402
import gui  # noqa: E402
import storage  # noqa: E402


def netflix_batch():
    return {
        "schemaVersion": 1,
        "batchId": "review-netflix-0001",
        "source": "netflix",
        "collectedAt": "2027-01-01T18:00:00Z",
        "context": {"profile": "Synthetic Profile"},
        "flows": [{
            "flow": "netflix.viewing_history",
            "status": "complete",
            "dateRange": {"first": "2026-12-20", "last": "2026-12-31"},
            "resources": [
                {"key": "title:81000001", "type": "video", "name": "Synthetic Film One",
                 "url": "https://www.netflix.com/title/81000001"},
                {"key": "title:81000002", "type": "video", "name": "Synthetic Film Two",
                 "url": "https://www.netflix.com/title/81000002"},
            ],
            "interactions": [
                {"resource": "title:81000001", "kind": "watched", "count": 2,
                 "first": "2026-12-20", "last": "2026-12-31"},
                {"resource": "title:81000002", "kind": "watched", "count": 1,
                 "first": "2026-12-30", "last": "2026-12-30"},
            ],
        }],
    }


class AccountImportPreviewTests(unittest.TestCase):
    def setUp(self):
        self.nodes = [{"id": "n1", "labels": ("Person",), "props": {"name": "Synthetic Person"}}]
        self.relationships = []

    def test_batch_label_and_coverage_text_describe_flow_and_profile(self):
        batch = ai.validate_batch(netflix_batch())
        label = gui.account_batch_label(batch)
        self.assertIn("Netflix viewing history (complete)", label)
        self.assertIn('profile "Synthetic Profile"', label)
        self.assertIn("2027-01-01 18:00", label)

        coverage = gui.account_coverage_text(batch)
        self.assertIn('profile "Synthetic Profile"', coverage)
        self.assertIn("Netflix viewing history: complete", coverage)
        self.assertIn("2026-12-20 to 2026-12-31", coverage)
        self.assertIn("2 resources, 2 interactions, 0 list memberships", coverage)

    def test_coverage_text_shows_stop_reason_and_warnings(self):
        batch = ai.validate_batch(netflix_batch())
        batch["flows"][0]["status"] = "partial"
        batch["flows"][0]["stopReason"] = "Stopped at the page limit."
        batch["flows"][0]["warnings"] = ["Older entries were not read."]
        coverage = gui.account_coverage_text(batch)
        self.assertIn("Stopped: Stopped at the page limit.", coverage)
        self.assertIn("Warning: Older entries were not read.", coverage)

    def test_preview_rows_show_new_titles_and_aggregated_interactions(self):
        plan = ai.plan_import(self.nodes, self.relationships, netflix_batch(), person_id="n1")
        rows, total = gui.account_plan_preview(plan, self.nodes, limit=200)
        self.assertEqual(total, 4)
        self.assertEqual(len(rows), 4)
        self.assertIn(
            ("New", "Video", "Synthetic Film One",
             "title:81000001 · https://www.netflix.com/title/81000001"),
            rows,
        )
        watched = next(row for row in rows if row[1] == "Watched" and row[2] == "Synthetic Film One")
        self.assertEqual(watched[0], "New")
        self.assertEqual(watched[3], "count=2, first=2026-12-20, last=2026-12-31")

    def test_preview_rows_show_updates_and_limit_samples(self):
        batch = netflix_batch()
        ai.apply_plan(
            self.nodes, self.relationships, 2,
            ai.plan_import(self.nodes, self.relationships, batch, person_id="n1"),
        )
        changed = netflix_batch()
        changed["batchId"] = "review-netflix-0002"
        for resource in changed["flows"][0]["resources"]:
            if resource["key"] == "title:81000001":
                resource["name"] = "Synthetic Film One Renamed"
        changed["flows"][0]["interactions"][0]["count"] = 5
        plan = ai.plan_import(self.nodes, self.relationships, changed, person_id="n1")
        self.assertEqual(plan["summary"]["nodesUpdated"], 1)
        self.assertEqual(plan["summary"]["relationshipsUpdated"], 1)

        rows, total = gui.account_plan_preview(plan, self.nodes, limit=1)
        self.assertEqual(total, 2)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "Update")
        self.assertEqual(rows[0][1], "Video")
        self.assertEqual(rows[0][2], "Synthetic Film One Renamed")
        self.assertIn("name: Synthetic Film One → Synthetic Film One Renamed", rows[0][3])

        rows, total = gui.account_plan_preview(plan, self.nodes, limit=200)
        self.assertEqual(total, 2)
        watched = next(row for row in rows if row[1] == "Watched")
        self.assertEqual(watched[0], "Update")
        self.assertIn("count: 2 → 5", watched[3])

    def test_ratings_flow_coverage_and_preview_show_rated_rows(self):
        batch = {
            "schemaVersion": 1,
            "batchId": "review-netflix-ratings-0001",
            "source": "netflix",
            "collectedAt": "2027-01-02T09:00:00Z",
            "context": {"profile": "Synthetic Profile"},
            "flows": [{
                "flow": "netflix.ratings",
                "status": "complete",
                "dateRange": {"first": "2026-12-01", "last": "2026-12-01"},
                "resources": [{
                    "key": "title:81000007", "type": "video", "name": "Synthetic Rated Film",
                    "url": "https://www.netflix.com/title/81000007",
                }],
                "interactions": [{
                    "resource": "title:81000007", "kind": "rated",
                    "rating": "twoThumbsUp", "date": "2026-12-01",
                }],
            }],
        }
        validated = ai.validate_batch(batch)
        label = gui.account_batch_label(validated)
        self.assertIn("Netflix ratings (complete)", label)
        coverage = gui.account_coverage_text(validated)
        self.assertIn("Netflix ratings: complete", coverage)

        plan = ai.plan_import(self.nodes, self.relationships, validated, person_id="n1")
        rows, total = gui.account_plan_preview(plan, self.nodes, limit=200)
        self.assertEqual(total, 2)
        self.assertIn(("New", "Video", "Synthetic Rated Film",
                       "title:81000007 · https://www.netflix.com/title/81000007"), rows)
        rated = next(row for row in rows if row[1] == "Rated")
        self.assertEqual(rated[0], "New")
        self.assertEqual(rated[2], "Synthetic Rated Film")
        self.assertEqual(rated[3], "date=2026-12-01, rating=twoThumbsUp")

    def test_amazon_orders_coverage_and_preview_show_products_and_purchases(self):
        batch = {
            "schemaVersion": 1,
            "batchId": "review-amazon-orders-0001",
            "source": "amazon.co.uk",
            "collectedAt": "2027-01-02T10:00:00Z",
            "flows": [{
                "flow": "amazon.orders",
                "status": "complete",
                "dateRange": {"first": "2026-01-01", "last": "2026-03-01"},
                "resources": [{
                    "key": "product:B000000001", "type": "device",
                    "name": "Synthetic Product One",
                    "url": "https://www.amazon.co.uk/dp/B000000001",
                    "categories": ["Electronics & Photo", "Headphones"],
                }],
                "interactions": [{
                    "resource": "product:B000000001", "kind": "purchased",
                    "count": 2, "first": "2026-01-01", "last": "2026-03-01",
                }],
            }],
        }
        validated = ai.validate_batch(batch)
        label = gui.account_batch_label(validated)
        self.assertIn("Amazon orders (complete)", label)
        coverage = gui.account_coverage_text(validated)
        self.assertIn("Amazon orders: complete", coverage)
        self.assertIn("2026-01-01 to 2026-03-01", coverage)

        plan = ai.plan_import(self.nodes, self.relationships, validated, person_id="n1")
        rows, total = gui.account_plan_preview(plan, self.nodes, limit=200)
        self.assertEqual(total, 2)
        self.assertIn((
            "New", "Item", "Synthetic Product One",
            "product:B000000001 · Type: device · Categories: Electronics & Photo, Headphones"
            " · https://www.amazon.co.uk/dp/B000000001",
        ), rows)
        purchased = next(row for row in rows if row[1] == "Purchased")
        self.assertEqual(purchased[0], "New")
        self.assertEqual(purchased[2], "Synthetic Product One")
        self.assertEqual(purchased[3], "count=2, first=2026-01-01, last=2026-03-01")

    def test_no_changes_produces_no_preview_rows(self):
        batch = netflix_batch()
        ai.apply_plan(
            self.nodes, self.relationships, 2,
            ai.plan_import(self.nodes, self.relationships, batch, person_id="n1"),
        )
        plan = ai.plan_import(self.nodes, self.relationships, batch, person_id="n1")
        rows, total = gui.account_plan_preview(plan, self.nodes, limit=200)
        self.assertEqual(rows, [])
        self.assertEqual(total, 0)

    def test_prime_history_coverage_preview_and_apply(self):
        batch = {
            "schemaVersion": 1,
            "batchId": "review-prime-history-0001",
            "source": "amazon.co.uk",
            "collectedAt": "2027-01-02T12:00:00Z",
            "context": {"profile": "Synthetic Profile"},
            "flows": [{
                "flow": "amazon.prime_video.watch_history",
                "status": "complete",
                "dateRange": {"first": "2026-08-01", "last": "2026-12-31"},
                "resources": [
                    {
                        "key": "video:10000000000000000000000001", "type": "movie",
                        "name": "Synthetic Prime Film",
                        "url": "https://www.amazon.co.uk/gp/video/detail/10000000000000000000000001",
                    },
                    {
                        "key": "video:10000000000000000000000002", "type": "series",
                        "name": "Synthetic Prime Series - Season 1",
                        "url": "https://www.amazon.co.uk/gp/video/detail/10000000000000000000000002",
                    },
                ],
                "interactions": [
                    {"resource": "video:10000000000000000000000001", "kind": "watched",
                     "count": 2, "first": "2026-08-05", "last": "2026-12-31"},
                    {"resource": "video:10000000000000000000000002", "kind": "watched",
                     "count": 5, "first": "2026-08-01", "last": "2026-12-31"},
                ],
            }],
        }
        validated = ai.validate_batch(batch)
        label = gui.account_batch_label(validated)
        self.assertIn("Prime Video watch history (complete)", label)
        self.assertIn('profile "Synthetic Profile"', label)
        coverage = gui.account_coverage_text(validated)
        self.assertIn("Prime Video watch history: complete", coverage)
        self.assertIn("2026-08-01 to 2026-12-31", coverage)
        self.assertIn("2 resources, 2 interactions, 0 list memberships", coverage)

        plan = ai.plan_import(self.nodes, self.relationships, validated, person_id="n1")
        rows, total = gui.account_plan_preview(plan, self.nodes, limit=200)
        self.assertEqual(total, 4)
        self.assertIn(("New", "Film", "Synthetic Prime Film", rows[0][3]), rows)
        self.assertIn(("New", "Series", "Synthetic Prime Series - Season 1", rows[1][3]), rows)
        film_watched = next(row for row in rows if row[1] == "Watched" and row[2] == "Synthetic Prime Film")
        series_watched = next(row for row in rows if row[1] == "Watched" and row[2] == "Synthetic Prime Series - Season 1")
        self.assertEqual(film_watched[3], "count=2, first=2026-08-05, last=2026-12-31")
        self.assertEqual(series_watched[3], "count=5, first=2026-08-01, last=2026-12-31")

        result = ai.apply_plan(self.nodes, self.relationships, 2, plan)
        self.assertEqual(result["nodesAdded"], 2)
        self.assertEqual(result["relationshipsAdded"], 2)
        series = next(node for node in self.nodes
                      if node["props"].get("sourceId") == "video:10000000000000000000000002")
        self.assertEqual(series["labels"], ("Resource",))
        self.assertEqual(series["props"]["type"], "series")
        series_interaction = next(
            rel for rel in self.relationships
            if rel["target"] == series["id"] and rel["type"] == "INTERACTION"
        )
        self.assertEqual(series_interaction["props"], {
            "kind": "watched", "count": 5,
            "first": "2026-08-01", "last": "2026-12-31",
        })
        self.assertFalse(any(
            "episode" in str(node["props"]).lower()
            or node["props"].get("type") == "episode" for node in self.nodes
        ))

    def test_amazon_lists_coverage_preview_apply_and_absent_membership_opt_in(self):
        batch = {
            "schemaVersion": 1,
            "batchId": "review-amazon-lists-0001",
            "source": "amazon.co.uk",
            "collectedAt": "2027-01-02T13:00:00Z",
            "flows": [{
                "flow": "amazon.lists",
                "status": "complete",
                "dateRange": {"first": "2026-05-01", "last": "2026-05-02"},
                "resources": [
                    {
                        "key": "list:EXAMPLELIST1", "type": "productList",
                        "name": "Synthetic Wish List",
                        "url": "https://www.amazon.co.uk/hz/wishlist/ls/EXAMPLELIST1",
                    },
                    {
                        "key": "product:B000000001", "type": "device",
                        "name": "Synthetic Product One",
                        "url": "https://www.amazon.co.uk/dp/B000000001",
                        "categories": ["Electronics & Photo", "Headphones"],
                    },
                    {
                        "key": "product:B000000003", "type": "grocery",
                        "name": "Synthetic Product Three",
                        "url": "https://www.amazon.co.uk/dp/B000000003",
                        "categories": ["Grocery", "Drinks"],
                    },
                ],
                "interactions": [],
                "memberships": [
                    {"list": "list:EXAMPLELIST1", "item": "product:B000000001",
                     "dateAdded": "2026-05-01", "quantity": 1},
                    {"list": "list:EXAMPLELIST1", "item": "product:B000000003",
                     "quantity": 2},
                ],
            }],
        }
        validated = ai.validate_batch(batch)
        label = gui.account_batch_label(validated)
        self.assertIn("Amazon product lists (complete)", label)
        coverage = gui.account_coverage_text(validated)
        self.assertIn("Amazon product lists: complete", coverage)
        self.assertIn("3 resources, 0 interactions, 2 list memberships", coverage)

        plan = ai.plan_import(self.nodes, self.relationships, validated, person_id=None)
        rows, total = gui.account_plan_preview(plan, self.nodes, limit=200)
        self.assertEqual(total, 5)
        self.assertIn(("New", "Product list", "Synthetic Wish List",
                       "list:EXAMPLELIST1 · https://www.amazon.co.uk/hz/wishlist/ls/EXAMPLELIST1"), rows)
        self.assertIn((
            "New", "Item", "Synthetic Product One",
            "product:B000000001 · Type: device · Categories: Electronics & Photo, Headphones"
            " · https://www.amazon.co.uk/dp/B000000001",
        ), rows)
        membership_one = next(row for row in rows
                              if row[1] == "List membership" and row[2] == "Synthetic Product One")
        self.assertEqual(
            membership_one[3],
            "List: Synthetic Wish List · dateAdded=2026-05-01, quantity=1",
        )
        membership_three = next(row for row in rows
                                if row[1] == "List membership" and row[2] == "Synthetic Product Three")
        self.assertEqual(membership_three[3], "List: Synthetic Wish List · quantity=2")

        result = ai.apply_plan(self.nodes, self.relationships, 2, plan)
        self.assertEqual(result["nodesAdded"], 3)
        self.assertEqual(result["relationshipsAdded"], 2)
        list_node = next(node for node in self.nodes
                         if node["props"].get("sourceId") == "list:EXAMPLELIST1")
        product_three = next(node for node in self.nodes
                             if node["props"].get("sourceId") == "product:B000000003")
        self.assertEqual(list_node["labels"], ("Resource",))
        self.assertEqual(list_node["props"]["type"], "productList")
        self.assertEqual(product_three["labels"], ("Item",))
        links = [rel for rel in self.relationships if rel["type"] == "CONTAINS"]
        self.assertEqual(len(links), 2)
        self.assertTrue(any(
            rel["source"] == list_node["id"] and rel["target"] == product_three["id"]
            and rel["props"] == {"quantity": 2} for rel in links
        ))

        # A complete later snapshot without product 3 reports it as an absent membership,
        # and removal remains an explicit opt-in action.
        changed = copy.deepcopy(batch)
        changed["batchId"] = "review-amazon-lists-0002"
        changed["flows"][0]["resources"] = [
            resource for resource in changed["flows"][0]["resources"]
            if resource["key"] != "product:B000000003"
        ]
        changed["flows"][0]["memberships"] = [changed["flows"][0]["memberships"][0]]
        changed_plan = ai.plan_import(
            self.nodes, self.relationships, ai.validate_batch(changed), person_id=None,
        )
        self.assertEqual(changed_plan["summary"]["absentMemberships"], 1)
        self.assertEqual(
            [(item["list_key"], item["item_key"]) for item in changed_plan["absentMemberships"]],
            [("list:EXAMPLELIST1", "product:B000000003")],
        )
        before_count = len(self.relationships)
        ai.apply_plan(self.nodes, self.relationships, 20, changed_plan)
        self.assertEqual(len(self.relationships), before_count)
        removed = ai.apply_plan(
            self.nodes, self.relationships, 20, changed_plan, remove_absent_memberships=True,
        )
        self.assertEqual(removed["membershipsRemoved"], 1)
        self.assertFalse(any(
            rel["type"] == "CONTAINS" and rel["target"] == product_three["id"]
            for rel in self.relationships
        ))

        # Alexa-skipped runs stay partial, so complete-list absent-membership cleanup is
        # conservatively skipped even though the standard list itself was read.
        partial = copy.deepcopy(batch)
        partial["batchId"] = "review-amazon-lists-0003"
        partial["flows"][0]["status"] = "partial"
        partial["flows"][0]["stopReason"] = (
            "1 Alexa Shopping List link was skipped because Alexa lists are not supported."
        )
        partial["flows"][0]["warnings"] = [partial["flows"][0]["stopReason"]]
        partial["flows"][0]["memberships"] = [partial["flows"][0]["memberships"][0]]
        partial_validated = ai.validate_batch(partial)
        partial_coverage = gui.account_coverage_text(partial_validated)
        self.assertIn("Amazon product lists: partial", partial_coverage)
        self.assertIn("Alexa Shopping List", partial_coverage)
        partial_plan = ai.plan_import(
            self.nodes, self.relationships, partial_validated, person_id=None,
        )
        self.assertEqual(partial_plan["summary"]["absentMemberships"], 0)
        self.assertEqual(partial_plan["absentMemberships"], [])


class LegacyMigrationLoadPathTests(unittest.TestCase):
    class FakeStatus:
        def __init__(self):
            self.messages = []
            self.value = ""

        def set(self, value):
            self.value = value
            self.messages.append(value)

    class FakeFilterVar:
        def __init__(self):
            self.value = ""

        def set(self, value):
            self.value = value

    class LoadedDataTab(gui.DataTab):
        def __init__(self, app):
            self.app = app
            self.nodes = []
            self.relationships = []
            self.next_id = 1
            self.saved_data = ([], [])
            self._load_migration_note = ""
            self.expanded_node_ids = set()
            self.shown_node_ids = set()
            self.extra_shown_relationships = []
            self._extra_shown_rel_ids = set()
            self.status = LegacyMigrationLoadPathTests.FakeStatus()
            self.filter_label = None
            self.filter_var = LegacyMigrationLoadPathTests.FakeFilterVar()
            self.selected_labels = []
            self.entries = {}
            self.editing = None
            self.quick_active = None
            self.refreshed = 0

        def database_file(self):
            return Path(getattr(self.app, "database_path", "graph.db"))

        def ontology(self):
            return self.app.ontology

        def ensure_account_import_ontology_file(self):
            return False

        def refresh_tree(self):
            self.refreshed += 1

        def set_lazy_view(self, value):
            self.lazy_view = value

        def cancel_editing(self):
            pass

    class FakeApp:
        def __init__(self, ontology):
            self.ontology = ontology
            self.database_path = Path("graph.db")
            self.data_tab = LegacyMigrationLoadPathTests.LoadedDataTab(self)
            self.settings_tab = None
            self.active = None

        def set_active_database(self, path, persist=True):
            self.active = Path(path)
            self.database_path = Path(path)

    def _legacy_database(self, folder):
        ontology = ai.ensure_account_import_ontology(gui.Ontology())[0]
        nodes = [
            {"id": "n1", "labels": ("Person",), "props": {"name": "Synthetic Person"}},
            {"id": "n2", "labels": ("Resource",), "props": {
                "name": "Synthetic Product One", "type": "product",
                "source": "amazon.co.uk", "sourceId": "product:B000000001",
                "url": "https://www.amazon.co.uk/dp/B000000001",
            }},
        ]
        relationships = [{
            "source": "n1", "type": "INTERACTION", "target": "n2",
            "props": {"kind": "purchased", "count": 2, "first": "2026-01-01", "last": "2026-02-01"},
        }]
        path = Path(folder) / "legacy.db"
        storage.save_graph(path, nodes, relationships, ontology)
        return path, ontology

    def test_switch_database_migrates_legacy_products_even_without_a_batch(self):
        with tempfile.TemporaryDirectory() as folder:
            path, ontology = self._legacy_database(folder)
            app = self.FakeApp(ontology)
            ok = gui.App.switch_database(app, path, confirm=False, allow_create=False)
            self.assertTrue(ok)
            dt = app.data_tab
            item = next(node for node in dt.nodes
                        if node["props"].get("sourceId") == "product:B000000001")
            self.assertEqual(item["labels"], ("Item",))
            self.assertEqual(item["props"]["type"], "other")
            rel = dt.relationships[0]
            self.assertEqual(rel["type"], "PURCHASED")
            self.assertNotIn("kind", rel["props"])
            self.assertIn("Migrated 1 imported product node(s) to Item", dt.status.value)
            self.assertIn("Use Save changes to database", dt.status.value)
            # saved_data remains the pre-migration database content, so Save is needed.
            self.assertTrue(gui.DataTab.has_unsaved_changes(dt))

    def test_read_database_migrates_legacy_products_and_records_note(self):
        with tempfile.TemporaryDirectory() as folder:
            path, ontology = self._legacy_database(folder)
            app = self.FakeApp(ontology)
            app.data_tab.read_database(path)
            dt = app.data_tab
            item = next(node for node in dt.nodes
                        if node["props"].get("sourceId") == "product:B000000001")
            self.assertEqual(item["labels"], ("Item",))
            self.assertIn("Migrated 1 imported product node(s)", dt._load_migration_note)
            self.assertIn("Migrated 1", dt.loaded_database_prefix(path, True))
            self.assertEqual(dt.loaded_database_prefix(path, False), "")


if __name__ == "__main__":
    unittest.main()

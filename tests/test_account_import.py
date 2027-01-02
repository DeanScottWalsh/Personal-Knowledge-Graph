import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import account_import as ai  # noqa: E402
from ontology import (  # noqa: E402
    NodeType,
    Ontology,
    PropertyDef,
    RelationshipType,
    load_ontology,
    node_identity,
    save_ontology,
)
import storage  # noqa: E402


def make_resource(key, resource_type, name=None, **extra):
    prefix, ident = key.split(":", 1)
    default_names = {
        "product": "Synthetic Product",
        "list": "Synthetic List",
        "video": "Synthetic Video",
        "title": "Synthetic Title",
    }
    record = {"key": key, "type": resource_type, "name": name or default_names[prefix]}
    if prefix in ("product", "list", "video"):
        record["url"] = f"https://www.amazon.co.uk/fixture/{ident}"
    else:
        record["url"] = f"https://www.netflix.com/title/{ident}"
    record.update(extra)
    return record


def make_flow(name, status="complete", resources=None, interactions=None, memberships=None, **extra):
    record = {"flow": name, "status": status}
    if resources is not None:
        record["resources"] = copy.deepcopy(resources)
    if interactions is not None:
        record["interactions"] = copy.deepcopy(interactions)
    if memberships is not None:
        record["memberships"] = copy.deepcopy(memberships)
    record.update(extra)
    return record


def make_batch(source, flows, batch_id="test-batch-0001", profile=None):
    batch = {
        "schemaVersion": 1,
        "batchId": batch_id,
        "source": source,
        "collectedAt": "2027-01-01T10:00:00Z",
        "flows": flows,
    }
    if profile is not None:
        batch["context"] = {"profile": profile}
    return batch


def netflix_batch():
    movie = make_resource("title:80000001", "movie", "Synthetic Movie")
    series = make_resource("title:80000002", "series", "Synthetic Series")
    episode = make_resource(
        "title:80000003", "episode", "Synthetic Episode", partOf="title:80000002",
    )
    return make_batch(
        "netflix",
        [
            make_flow(
                "netflix.viewing_history",
                resources=[movie, series, episode],
                interactions=[
                    {"resource": "title:80000001", "kind": "watched", "count": 2,
                     "first": "2026-01-01", "last": "2026-01-02"},
                    {"resource": "title:80000003", "kind": "watched", "count": 1,
                     "first": "2026-01-03", "last": "2026-01-03"},
                ],
            ),
            make_flow(
                "netflix.ratings",
                resources=[movie, series],
                interactions=[
                    {"resource": "title:80000001", "kind": "rated", "rating": "thumbsUp",
                     "date": "2026-01-04"},
                ],
            ),
        ],
        profile="Synthetic Profile",
    )


def amazon_batch():
    product_one = make_resource(
        "product:B000000001", "device", "Synthetic Product One",
        categories=["Electronics & Photo", "Headphones"],
    )
    product_two = make_resource(
        "product:B000000002", "household", "Synthetic Product Two",
        categories=["Home & Kitchen", "Bedding"],
    )
    product_three = make_resource(
        "product:B000000003", "grocery", "Synthetic Product Three",
        categories=["Grocery", "Drinks"],
    )
    product_list = make_resource("list:EXAMPLELIST1", "productList", "Synthetic Wish List")
    prime_movie = make_resource("video:00000000000000000000000001", "movie", "Synthetic Prime Film")
    prime_series = make_resource("video:00000000000000000000000002", "series", "Synthetic Prime Series")
    prime_episode = make_resource(
        "video:00000000000000000000000003", "episode", "Synthetic Prime Episode",
        partOf="video:00000000000000000000000002",
    )
    return make_batch(
        "amazon.co.uk",
        [
            make_flow(
                "amazon.orders",
                resources=[product_one, product_two],
                interactions=[
                    {"resource": "product:B000000001", "kind": "purchased", "count": 2,
                     "first": "2026-02-01", "last": "2026-03-01"},
                ],
            ),
            make_flow(
                "amazon.prime_video.watch_history",
                resources=[prime_movie, prime_series, prime_episode],
                interactions=[
                    {"resource": "video:00000000000000000000000001", "kind": "watched",
                     "count": 1, "first": "2026-04-01", "last": "2026-04-01"},
                    {"resource": "video:00000000000000000000000003", "kind": "watched",
                     "count": 2, "first": "2026-04-02", "last": "2026-04-03"},
                ],
            ),
            make_flow(
                "amazon.lists",
                resources=[product_list, product_one, product_three],
                memberships=[
                    {"list": "list:EXAMPLELIST1", "item": "product:B000000001",
                     "dateAdded": "2026-05-01", "quantity": 1},
                    {"list": "list:EXAMPLELIST1", "item": "product:B000000003",
                     "dateAdded": "2026-05-02"},
                ],
            ),
        ],
    )


def existing_graph():
    return [
        {"id": "n1", "labels": ("Person",), "props": {"name": "Synthetic Person"}},
    ], []


class BatchContractTests(unittest.TestCase):
    def assertInvalid(self, batch, pattern):
        with self.assertRaisesRegex(ai.BatchValidationError, pattern):
            ai.validate_batch(batch)

    def test_representative_netflix_and_amazon_batches_validate(self):
        netflix = ai.validate_batch(netflix_batch())
        self.assertEqual(netflix["source"], "netflix")
        self.assertEqual(netflix["context"], {"profile": "Synthetic Profile"})
        self.assertEqual([flow["flow"] for flow in netflix["flows"]], [
            "netflix.viewing_history", "netflix.ratings",
        ])
        self.assertEqual(netflix["flows"][0]["memberships"], [])
        self.assertEqual(netflix["flows"][1]["interactions"][0]["rating"], "thumbsUp")

        amazon = ai.validate_batch(amazon_batch())
        self.assertEqual(amazon["source"], "amazon.co.uk")
        self.assertEqual(amazon["context"], {})
        self.assertEqual(amazon["flows"][2]["memberships"][0]["list"], "list:EXAMPLELIST1")
        # Validation does not change the caller's object.
        original = amazon_batch()
        self.assertNotIn("context", original)

    def test_json_examples_are_valid_batches(self):
        folder = ROOT / "tests" / "fixtures" / "account_import" / "batches"
        for name, expected_source, expected_flows in (
            ("netflix-example.json", "netflix", ["netflix.viewing_history", "netflix.ratings"]),
            ("amazon-example.json", "amazon.co.uk", [
                "amazon.orders", "amazon.prime_video.watch_history", "amazon.lists",
            ]),
        ):
            with self.subTest(name=name):
                batch = json.loads((folder / name).read_text(encoding="utf-8"))
                validated = ai.validate_batch(batch)
                self.assertEqual(validated["source"], expected_source)
                self.assertEqual([flow["flow"] for flow in validated["flows"]], expected_flows)

    def test_netflix_viewing_history_accepts_generic_video_resources(self):
        batch = make_batch("netflix", [
            make_flow(
                "netflix.viewing_history",
                resources=[make_resource("title:81000001", "video", "Synthetic Video")],
                interactions=[{
                    "resource": "title:81000001", "kind": "watched",
                    "count": 2, "first": "2026-01-01", "last": "2026-02-01",
                }],
            ),
        ])
        validated = ai.validate_batch(batch)
        self.assertEqual(validated["flows"][0]["resources"][0]["type"], "video")

    def test_resource_genres_are_validated_and_planned(self):
        batch = make_batch("netflix", [
            make_flow(
                "netflix.viewing_history",
                resources=[make_resource(
                    "title:81000001", "video", "Synthetic Film",
                    genres=["Comedies", "Action & Adventure Movies"],
                )],
            ),
        ])
        validated = ai.validate_batch(batch)
        self.assertEqual(validated["flows"][0]["resources"][0]["genres"],
                         ["Comedies", "Action & Adventure Movies"])
        nodes = [{"id": "n1", "labels": ("Person",), "props": {"name": "Synthetic Person"}}]
        plan = ai.plan_import(nodes, [], batch, person_id="n1")
        self.assertEqual(plan["nodes"]["add"][0]["props"]["genres"],
                         ["Comedies", "Action & Adventure Movies"])

        invalid = make_batch("netflix", [
            make_flow("netflix.viewing_history", resources=[make_resource(
                "title:81000001", "video", "Synthetic Film", genres=["Comedies", "Comedies"],
            )]),
        ])
        self.assertInvalid(invalid, "duplicate labels")

        too_many = make_batch("netflix", [
            make_flow("netflix.viewing_history", resources=[make_resource(
                "title:81000001", "video", "Synthetic Film",
                genres=[f"Genre {index}" for index in range(13)],
            )]),
        ])
        self.assertInvalid(too_many, "at most 12")

        conflicting = make_batch("netflix", [
            make_flow("netflix.viewing_history", resources=[
                make_resource(
                    "title:81000001", "video", "Synthetic Film", genres=["Comedies"],
                ),
                make_resource(
                    "title:81000001", "video", "Synthetic Film", genres=["Horror"],
                ),
            ]),
        ])
        self.assertInvalid(conflicting, "genres.*conflicts")

    def test_item_categories_and_purchased_relationships_are_validated_and_planned(self):
        batch = make_batch("amazon.co.uk", [
            make_flow(
                "amazon.orders",
                resources=[make_resource(
                    "product:B000000001", "device", "Synthetic Device",
                    categories=["Electronics & Photo", "Headphones"],
                )],
                interactions=[{
                    "resource": "product:B000000001", "kind": "purchased",
                    "count": 2, "first": "2026-01-01", "last": "2026-02-01",
                }],
            ),
        ])
        validated = ai.validate_batch(batch)
        self.assertEqual(
            validated["flows"][0]["resources"][0]["categories"],
            ["Electronics & Photo", "Headphones"],
        )
        nodes, relationships = existing_graph()
        plan = ai.plan_import(nodes, relationships, batch, person_id="n1")
        item = plan["nodes"]["add"][0]
        self.assertEqual(item["labels"], ["Item"])
        self.assertEqual(item["props"]["type"], "device")
        self.assertEqual(item["props"]["categories"], ["Electronics & Photo", "Headphones"])
        purchase = plan["relationships"]["add"][0]
        self.assertEqual(purchase["type"], "PURCHASED")
        self.assertEqual(purchase["props"], {
            "count": 2, "first": "2026-01-01", "last": "2026-02-01",
        })
        self.assertNotIn("kind", purchase["props"])

        ai.apply_plan(nodes, relationships, 2, plan)
        node = next(node for node in nodes if node["props"].get("sourceId") == "product:B000000001")
        node["props"]["categories"].append("Wireless")
        plan_again = ai.plan_import(nodes, relationships, batch, person_id="n1")
        self.assertEqual(plan_again["summary"]["nodesUpdated"], 0)
        self.assertEqual(plan_again["summary"]["nodesUnchanged"], 1)
        self.assertEqual(plan_again["summary"]["relationshipsUnchanged"], 1)

        invalid_cases = []
        duplicate = make_batch("amazon.co.uk", [make_flow(
            "amazon.orders",
            resources=[make_resource(
                "product:B000000001", "device", "Synthetic Device",
                categories=["Grocery", "Grocery"],
            )],
        )])
        invalid_cases.append((duplicate, "duplicate labels"))
        too_many = make_batch("amazon.co.uk", [make_flow(
            "amazon.orders",
            resources=[make_resource(
                "product:B000000001", "device", "Synthetic Device",
                categories=["A", "B", "C", "D", "E", "F", "G", "H", "I"],
            )],
        )])
        invalid_cases.append((too_many, "at most 8"))
        on_resource = make_batch("netflix", [make_flow(
            "netflix.viewing_history",
            resources=[make_resource(
                "title:80000001", "movie", "Synthetic Film", categories=["Drama"],
            )],
        )])
        invalid_cases.append((on_resource, "only allowed on Item nodes"))
        genres_on_item = make_batch("amazon.co.uk", [make_flow(
            "amazon.orders",
            resources=[make_resource(
                "product:B000000001", "device", "Synthetic Device", genres=["Drama"],
            )],
        )])
        invalid_cases.append((genres_on_item, "only allowed on Resource nodes"))
        for invalid, pattern in invalid_cases:
            with self.subTest(pattern=pattern):
                self.assertInvalid(invalid, pattern)
        bad_target = make_batch("amazon.co.uk", [make_flow(
            "amazon.prime_video.watch_history",
            resources=[make_resource("video:00000000000000000000000001", "movie")],
        ), make_flow(
            "amazon.orders",
            resources=[make_resource("product:B000000001", "device", "Synthetic Device")],
            interactions=[{
                "resource": "product:B000000001", "kind": "watched", "count": 1,
            }],
        )])
        self.assertInvalid(bad_target, "not allowed in this flow")

    def test_legacy_product_nodes_migrate_to_items_and_purchased_links(self):
        nodes = [
            {"id": "n1", "labels": ("Person",), "props": {"name": "Synthetic Person"}},
            {"id": "n2", "labels": ("Resource",), "props": {
                "name": "Synthetic Product One", "type": "product",
                "source": "amazon.co.uk", "sourceId": "product:B000000001",
                "url": "https://www.amazon.co.uk/dp/B000000001",
            }},
            {"id": "n3", "labels": ("Resource",), "props": {
                "name": "Synthetic Movie", "type": "movie",
                "source": "netflix", "sourceId": "title:80000001",
            }},
        ]
        relationships = [
            {"source": "n1", "type": "INTERACTION", "target": "n2", "props": {
                "kind": "purchased", "count": 2,
                "first": "2026-01-01", "last": "2026-02-01",
            }},
            {"source": "n1", "type": "INTERACTION", "target": "n3", "props": {
                "kind": "watched", "count": 1, "first": "2026-01-01", "last": "2026-01-01",
            }},
        ]
        result = ai.migrate_legacy_product_nodes(nodes, relationships)
        self.assertEqual(result, {"nodesMigrated": 1, "relationshipsMigrated": 1})
        self.assertIn("Item", nodes[1]["labels"])
        self.assertNotIn("Resource", nodes[1]["labels"])
        self.assertEqual(nodes[1]["props"]["type"], "other")
        self.assertEqual(relationships[0]["type"], "PURCHASED")
        self.assertEqual(relationships[0]["props"], {
            "count": 2, "first": "2026-01-01", "last": "2026-02-01",
        })
        self.assertEqual(relationships[1]["type"], "INTERACTION")
        self.assertEqual(nodes[2]["labels"], ("Resource",))
        again = ai.migrate_legacy_product_nodes(nodes, relationships)
        self.assertEqual(again, {"nodesMigrated": 0, "relationshipsMigrated": 0})
        # Old Item nodes using the former "food" type are renamed to grocery.
        food_item = {"id": "n4", "labels": ("Item",), "props": {"name": "Synthetic Food", "type": "food"}}
        nodes.append(food_item)
        self.assertEqual(
            ai.migrate_legacy_product_nodes(nodes, relationships),
            {"nodesMigrated": 1, "relationshipsMigrated": 0},
        )
        self.assertEqual(food_item["props"]["type"], "grocery")

    def test_top_level_fields_are_strict(self):
        base = netflix_batch()
        cases = []
        batch = copy.deepcopy(base)
        batch["extra"] = "not allowed"
        cases.append((batch, "unsupported field"))
        batch = copy.deepcopy(base)
        batch["schemaVersion"] = 2
        cases.append((batch, "schemaVersion"))
        batch = copy.deepcopy(base)
        batch["schemaVersion"] = True
        cases.append((batch, "schemaVersion"))
        batch = copy.deepcopy(base)
        batch["batchId"] = "short"
        cases.append((batch, "batchId"))
        batch = copy.deepcopy(base)
        batch["source"] = "amazon.com"
        cases.append((batch, "source"))
        batch = copy.deepcopy(base)
        batch["collectedAt"] = "2027-01-01T10:00:00"
        cases.append((batch, "time zone"))
        batch = copy.deepcopy(base)
        batch["collectedAt"] = "yesterday"
        cases.append((batch, "timestamp"))
        batch = copy.deepcopy(base)
        batch["context"]["account"] = "Synthetic Account"
        cases.append((batch, "context.*unsupported"))
        batch = copy.deepcopy(base)
        batch["context"]["profile"] = "x" * 201
        cases.append((batch, "longer than 200"))
        batch = copy.deepcopy(base)
        batch["flows"] = []
        cases.append((batch, "non-empty"))
        batch = copy.deepcopy(base)
        batch["flows"][0]["price"] = "£9.99"
        cases.append((batch, "unsupported field.*price"))
        for batch, pattern in cases:
            with self.subTest(pattern=pattern):
                self.assertInvalid(batch, pattern)

    def test_context_can_be_missing_or_null_but_not_another_type(self):
        batch = netflix_batch()
        del batch["context"]
        self.assertEqual(ai.validate_batch(batch)["context"], {})
        batch["context"] = None
        self.assertEqual(ai.validate_batch(batch)["context"], {})
        batch["context"] = []
        self.assertInvalid(batch, "context.*object")

    def test_flow_coverage_status_rules(self):
        batch = netflix_batch()
        batch["flows"] = [{"flow": "netflix.viewing_history", "status": "partial"}]
        self.assertInvalid(batch, "stopReason.*required")

        batch = netflix_batch()
        batch["flows"] = [{
            "flow": "netflix.viewing_history", "status": "failed",
            "stopReason": "Sign-in required", "resources": [make_resource("title:80000001", "movie")],
        }]
        self.assertInvalid(batch, "failed flow must not contain records")

        batch = netflix_batch()
        batch["flows"] = [{
            "flow": "netflix.viewing_history", "status": "skipped",
            "resources": [make_resource("title:80000001", "movie")],
        }]
        self.assertInvalid(batch, "skipped flow must not contain records")

        batch = netflix_batch()
        batch["flows"] = [{
            "flow": "netflix.viewing_history", "status": "partial",
            "stopReason": "Stopped at the page cap",
            "dateRange": {"first": "2026-01-01", "last": "2026-01-03"},
            "warnings": [" Coverage may be incomplete. "],
            "resources": [make_resource("title:80000001", "movie")],
        }]
        validated = ai.validate_batch(batch)
        normalized = validated["flows"][0]
        self.assertEqual(normalized["stopReason"], "Stopped at the page cap")
        self.assertEqual(normalized["warnings"], ["Coverage may be incomplete."])
        self.assertEqual(normalized["dateRange"], {"first": "2026-01-01", "last": "2026-01-03"})

        batch = netflix_batch()
        batch["flows"][0]["dateRange"] = {"first": "2026-01-03", "last": "2026-01-01"}
        self.assertInvalid(batch, "first date is after last date")

        batch = netflix_batch()
        batch["flows"].append(copy.deepcopy(batch["flows"][0]))
        self.assertInvalid(batch, "more than once")

        batch = netflix_batch()
        batch["flows"][0]["flow"] = "amazon.orders"
        self.assertInvalid(batch, "supported for netflix")

    def test_status_failed_and_skipped_can_be_empty_and_date_range_is_optional(self):
        batch = netflix_batch()
        batch["flows"] = [
            {"flow": "netflix.viewing_history", "status": "skipped"},
            {"flow": "netflix.ratings", "status": "failed", "stopReason": "Page changed"},
        ]
        validated = ai.validate_batch(batch)
        self.assertEqual(validated["flows"][0]["resources"], [])
        self.assertEqual(validated["flows"][1]["stopReason"], "Page changed")

    def test_resource_fields_keys_and_urls(self):
        cases = []
        batch = netflix_batch()
        batch["flows"][0]["resources"][0]["price"] = "£9.99"
        cases.append((batch, "unsupported field.*price"))

        batch = netflix_batch()
        batch["flows"][0]["resources"][0]["key"] = "product:B000000001"
        cases.append((batch, "key prefixes allowed for netflix"))

        batch = netflix_batch()
        batch["flows"][0]["resources"][0]["key"] = "title:not a key"
        cases.append((batch, "not a valid title key"))

        batch = amazon_batch()
        batch["flows"][0]["resources"][0]["key"] = "product:B0001"
        cases.append((batch, "not a valid product key"))

        batch = netflix_batch()
        batch["flows"][0]["resources"][0]["type"] = "device"
        cases.append((batch, "not allowed in this flow"))

        batch = netflix_batch()
        batch["flows"][0]["resources"][0]["name"] = "   "
        cases.append((batch, "name.*must not be empty"))

        batch = netflix_batch()
        batch["flows"][0]["resources"][0]["name"] = "x" * 501
        cases.append((batch, "longer than 500"))

        batch = netflix_batch()
        batch["flows"][0]["resources"][0]["url"] = "javascript:alert(1)"
        cases.append((batch, "http or https"))

        batch = netflix_batch()
        batch["flows"][0]["resources"][0]["url"] = "https://user:password@example.com/x"
        cases.append((batch, "credentials"))

        batch = netflix_batch()
        batch["flows"][0]["resources"][0]["url"] = "https://example.com/a b"
        cases.append((batch, "whitespace"))

        for batch, pattern in cases:
            with self.subTest(pattern=pattern):
                self.assertInvalid(batch, pattern)

    def test_duplicate_resource_definitions_must_agree_and_can_fill_missing_optional_fields(self):
        batch = netflix_batch()
        ratings_movie = batch["flows"][1]["resources"][0]
        ratings_movie["name"] = "A different title"
        self.assertInvalid(batch, "conflicts with the earlier definition")

        batch = netflix_batch()
        del batch["flows"][1]["resources"][0]["url"]
        validated = ai.validate_batch(batch)
        self.assertEqual(validated["flows"][1]["resources"][0]["key"], "title:80000001")

    def test_episode_series_part_of_rules(self):
        batch = netflix_batch()
        batch["flows"][0]["resources"][0]["partOf"] = "title:80000002"
        self.assertInvalid(batch, "only allowed on an episode")

        batch = netflix_batch()
        batch["flows"][0]["resources"][2]["partOf"] = "title:80009999"
        self.assertInvalid(batch, "declared in this batch")

        batch = netflix_batch()
        batch["flows"][0]["resources"][2]["partOf"] = "title:80000001"
        self.assertInvalid(batch, "must refer to a series")

        batch = netflix_batch()
        batch["flows"][0]["resources"][2]["partOf"] = "title:80000003"
        self.assertInvalid(batch, "cannot be part of itself")

    def test_valid_episode_can_point_to_a_series_declared_in_a_later_flow(self):
        series = make_resource("title:80000002", "series", "Synthetic Series")
        episode = make_resource(
            "title:80000003", "episode", "Synthetic Episode", partOf="title:80000002",
        )
        batch = make_batch("netflix", [
            make_flow("netflix.viewing_history", resources=[episode, series]),
        ])
        self.assertEqual(ai.validate_batch(batch)["flows"][0]["resources"][0]["partOf"], "title:80000002")

    def test_interaction_rules(self):
        cases = []

        batch = netflix_batch()
        batch["flows"][0]["interactions"][0]["resource"] = "title:89999999"
        cases.append((batch, "must refer to a resource"))

        batch = netflix_batch()
        batch["flows"][0]["interactions"][0]["kind"] = "purchased"
        cases.append((batch, "not allowed in this flow"))

        batch = netflix_batch()
        del batch["flows"][0]["interactions"][0]["count"]
        cases.append((batch, "count.*whole number"))

        batch = netflix_batch()
        batch["flows"][0]["interactions"][0]["count"] = 0
        cases.append((batch, "between 1 and"))

        batch = netflix_batch()
        batch["flows"][0]["interactions"][0]["count"] = True
        cases.append((batch, "count.*whole number"))

        batch = netflix_batch()
        batch["flows"][0]["interactions"][0]["first"] = "2026-13-01"
        cases.append((batch, "real calendar date"))

        batch = netflix_batch()
        batch["flows"][0]["interactions"][0]["first"] = "2026-02-01"
        batch["flows"][0]["interactions"][0]["last"] = "2026-01-01"
        cases.append((batch, "first date is after last date"))

        batch = netflix_batch()
        batch["flows"][0]["interactions"][0]["rating"] = "thumbsUp"
        cases.append((batch, "may only carry count, first and last"))

        batch = netflix_batch()
        del batch["flows"][1]["interactions"][0]["rating"]
        cases.append((batch, "rating.*must be one of"))

        batch = netflix_batch()
        batch["flows"][1]["interactions"][0]["rating"] = "fiveStars"
        cases.append((batch, "rating.*must be one of"))

        batch = netflix_batch()
        batch["flows"][1]["interactions"][0]["count"] = 1
        cases.append((batch, "may only carry rating and optional date"))

        batch = netflix_batch()
        batch["flows"][0]["interactions"].append(copy.deepcopy(batch["flows"][0]["interactions"][0]))
        cases.append((batch, "duplicates the watched interaction"))

        batch = netflix_batch()
        # An episode may be watched, but a rating can only target a film or series.
        batch["flows"][1]["interactions"].append(
            {"resource": "title:80000003", "kind": "rated", "rating": "thumbsUp"}
        )
        cases.append((batch, "rated interaction cannot target 'episode'"))

        for batch, pattern in cases:
            with self.subTest(pattern=pattern):
                self.assertInvalid(batch, pattern)

    def test_valid_cross_flow_references_are_order_independent(self):
        movie = make_resource("title:80000001", "movie", "Synthetic Movie")
        batch = make_batch("netflix", [
            make_flow("netflix.ratings", interactions=[
                {"resource": "title:80000001", "kind": "rated", "rating": "twoThumbsUp"},
            ]),
            make_flow("netflix.viewing_history", resources=[movie], interactions=[
                {"resource": "title:80000001", "kind": "watched", "count": 1},
            ]),
        ])
        validated = ai.validate_batch(batch)
        self.assertEqual(validated["flows"][0]["interactions"][0]["resource"], "title:80000001")
        self.assertEqual(validated["flows"][1]["resources"][0]["key"], "title:80000001")

    def test_netflix_ratings_accept_generic_video_resources_and_targets(self):
        rated_video = make_resource("title:80000009", "video", "Synthetic Rated Video")
        batch = make_batch("netflix", [
            make_flow(
                "netflix.ratings",
                resources=[rated_video],
                interactions=[{
                    "resource": "title:80000009", "kind": "rated",
                    "rating": "twoThumbsUp", "date": "2026-02-02",
                }],
            ),
        ])
        validated = ai.validate_batch(batch)
        self.assertEqual(validated["flows"][0]["resources"][0]["type"], "video")
        self.assertEqual(
            validated["flows"][0]["interactions"][0],
            {"resource": "title:80000009", "kind": "rated",
             "rating": "twoThumbsUp", "date": "2026-02-02"},
        )

        nodes, relationships = existing_graph()
        plan = ai.plan_import(nodes, relationships, batch, person_id="n1")
        self.assertEqual({item["key"]: item["props"] for item in plan["nodes"]["add"]}[
            "title:80000009"
        ]["type"], "video")
        rated = [rel for rel in plan["relationships"]["add"] if rel["props"]["kind"] == "rated"]
        self.assertEqual(len(rated), 1)
        self.assertEqual(rated[0]["target_key"], "title:80000009")

    def test_rating_changes_update_the_existing_interaction_in_place(self):
        rated_video = make_resource("title:80000009", "video", "Synthetic Rated Video")

        def rating_batch(rating, day):
            return make_batch("netflix", [
                make_flow(
                    "netflix.ratings",
                    resources=[rated_video],
                    interactions=[{
                        "resource": "title:80000009", "kind": "rated",
                        "rating": rating, "date": day,
                    }],
                ),
            ])

        nodes, relationships = existing_graph()
        ai.apply_plan(
            nodes, relationships, 2,
            ai.plan_import(nodes, relationships, rating_batch("thumbsUp", "2026-02-02"), person_id="n1"),
        )
        changed = rating_batch("thumbsDown", "2026-02-03")
        plan = ai.plan_import(nodes, relationships, changed, person_id="n1")
        self.assertEqual(plan["summary"]["nodesAdded"], 0)
        self.assertEqual(plan["summary"]["relationshipsAdded"], 0)
        self.assertEqual(plan["summary"]["relationshipsUpdated"], 1)
        update = plan["relationships"]["update"][0]
        self.assertEqual(update["before"], {"kind": "rated", "rating": "thumbsUp", "date": "2026-02-02"})
        self.assertEqual(update["after"], {"kind": "rated", "rating": "thumbsDown", "date": "2026-02-03"})

    def test_membership_rules(self):
        cases = []

        batch = amazon_batch()
        batch["flows"][0]["memberships"] = [
            {"list": "list:EXAMPLELIST1", "item": "product:B000000001"},
        ]
        cases.append((batch, "membership records are not allowed"))

        batch = amazon_batch()
        batch["flows"][2]["memberships"][0]["list"] = "product:B000000001"
        cases.append((batch, "must refer to a productList"))

        batch = amazon_batch()
        batch["flows"][2]["memberships"][0]["item"] = "list:EXAMPLELIST1"
        cases.append((batch, "must refer to an Item node"))

        batch = amazon_batch()
        batch["flows"][2]["memberships"][0]["list"] = "list:NOEXIST"
        cases.append((batch, "declared in this batch"))

        batch = amazon_batch()
        batch["flows"][2]["memberships"][0]["quantity"] = 0
        cases.append((batch, "between 1 and"))

        batch = amazon_batch()
        batch["flows"][2]["memberships"][0]["quantity"] = False
        cases.append((batch, "quantity.*whole number"))

        batch = amazon_batch()
        batch["flows"][2]["memberships"][0]["dateAdded"] = "2026-02-30"
        cases.append((batch, "real calendar date"))

        batch = amazon_batch()
        batch["flows"][2]["memberships"].append(copy.deepcopy(batch["flows"][2]["memberships"][0]))
        cases.append((batch, "duplicates the membership"))

        for batch, pattern in cases:
            with self.subTest(pattern=pattern):
                self.assertInvalid(batch, pattern)

    def test_a_complete_list_flow_may_have_no_memberships(self):
        batch = make_batch("amazon.co.uk", [
            make_flow(
                "amazon.lists",
                resources=[make_resource("list:EMPTYLIST1", "productList", "Empty List")],
            ),
        ])
        validated = ai.validate_batch(batch)
        self.assertEqual(validated["flows"][0]["memberships"], [])


class OntologyAndIdentityTests(unittest.TestCase):
    def test_migration_adds_only_missing_model_parts_and_is_idempotent(self):
        custom = Ontology(
            (
                NodeType("Resource", (
                    PropertyDef("name", required=True),
                    PropertyDef("type", choices=("movie", "customType")),
                )),
                NodeType("Person", (PropertyDef("name", required=True),)),
                NodeType("Custom", (PropertyDef("name", required=True),)),
            ),
            (
                RelationshipType("INTERACTION", "Person", "Resource", (
                    PropertyDef("kind", choices=("visit", "watched")),
                    PropertyDef("date", "date"),
                )),
                RelationshipType("CONTAINS", "Resource", "Resource"),
                RelationshipType("CUSTOM", "Custom", "Resource"),
            ),
        )
        upgraded, changed = ai.ensure_account_import_ontology(custom)
        self.assertTrue(changed)
        upgraded.validate()

        resource = next(node for node in upgraded.node_types if node.name == "Resource")
        props = {prop.name: prop for prop in resource.properties}
        self.assertIn("source", props)
        self.assertIn("sourceId", props)
        self.assertEqual(
            props["type"].choices,
            ("movie", "customType", "series", "episode", "video", "productList"),
        )
        self.assertIn("Item", {node.name for node in upgraded.node_types})
        self.assertTrue(any(node.name == "Custom" for node in upgraded.node_types))
        self.assertTrue(any(rel.name == "CUSTOM" and rel.source == "Custom" for rel in upgraded.relationship_types))

        defs = {}
        for rel in upgraded.relationship_types:
            defs.setdefault((rel.source, rel.name, rel.target), []).append(rel)
        interaction = defs[("Person", "INTERACTION", "Resource")][0]
        interaction_props = {prop.name: prop for prop in interaction.properties}
        self.assertEqual(interaction_props["kind"].choices, ("visit", "watched", "purchased", "rated"))
        self.assertEqual(interaction_props["count"].type, "int")
        self.assertEqual(interaction_props["first"].type, "date")
        self.assertEqual(interaction_props["last"].type, "date")
        self.assertEqual(interaction_props["rating"].choices, ai.RATING_VALUES)
        membership = defs[("Resource", "CONTAINS", "Resource")][0]
        membership_props = {prop.name: prop for prop in membership.properties}
        self.assertEqual(membership_props["dateAdded"].type, "date")
        self.assertEqual(membership_props["quantity"].type, "int")
        self.assertIn(("Resource", "PART_OF", "Resource"), defs)
        self.assertIn(("Resource", "CONTAINS", "Item"), defs)
        self.assertIn(("Person", "PURCHASED", "Item"), defs)
        item = next(node for node in upgraded.node_types if node.name == "Item")
        item_props = {prop.name: prop for prop in item.properties}
        self.assertEqual(item_props["type"].choices, ai.ITEM_TYPES)

        again, changed_again = ai.ensure_account_import_ontology(upgraded)
        self.assertFalse(changed_again)
        self.assertIs(again, upgraded)

    def test_migration_adds_interaction_relation_when_missing_from_a_default_ontology(self):
        upgraded, changed = ai.ensure_account_import_ontology(Ontology())
        self.assertTrue(changed)
        upgraded.validate()
        resource = next(node for node in upgraded.node_types if node.name == "Resource")
        self.assertIn("source", {prop.name for prop in resource.properties})
        self.assertIn("sourceId", {prop.name for prop in resource.properties})
        self.assertTrue(any(
            rel.name == "INTERACTION" and rel.source == "Person" and rel.target == "Resource"
            for rel in upgraded.relationship_types
        ))
        self.assertTrue(any(
            rel.name == "ABOUT" and rel.source == "Item" and rel.target == "Topic"
            for rel in upgraded.relationship_types
        ))
        self.assertTrue(any(
            rel.name == "BELONGS_TO" and rel.source == "Item" and rel.target == "Genre"
            for rel in upgraded.relationship_types
        ))
        item = next(node for node in upgraded.node_types if node.name == "Item")
        item_type = next(prop for prop in item.properties if prop.name == "type")
        self.assertEqual(item_type.choices, ai.ITEM_TYPES)

    def test_upgrade_ontology_file_roundtrips(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ontology.json"
            save_ontology(Ontology(), path)
            self.assertTrue(ai.upgrade_ontology_file(path))
            self.assertFalse(ai.upgrade_ontology_file(path))
            reloaded = load_ontology(path)
            reloaded.validate()
            self.assertTrue(any(
                rel.name == "CONTAINS" and rel.source == "Resource" and rel.target == "Resource"
                for rel in reloaded.relationship_types
            ))

    def test_provenance_is_the_identity_of_an_imported_resource(self):
        ontology = Ontology(
            (
                NodeType("Resource", (
                    PropertyDef("name", required=True),
                    PropertyDef("type", required=True),
                    PropertyDef("source"),
                    PropertyDef("sourceId"),
                )),
            ),
            (),
        )
        movie_a = {"id": "n1", "labels": ("Resource",), "props": {
            "name": "Same Title", "type": "movie", "source": "netflix", "sourceId": "title:1",
        }}
        movie_b = {"id": "n2", "labels": ("Resource",), "props": {
            "name": "Same Title", "type": "movie", "source": "amazon.co.uk", "sourceId": "video:2",
        }}
        movie_a_again = {"id": "n3", "labels": ("Resource",), "props": dict(movie_a["props"])}
        manual = {"id": "n4", "labels": ("Resource",), "props": {"name": "Same Title", "type": "movie"}}
        self.assertNotEqual(node_identity(movie_a, ontology), node_identity(movie_b, ontology))
        self.assertEqual(node_identity(movie_a, ontology), node_identity(movie_a_again, ontology))
        self.assertNotEqual(node_identity(movie_a, ontology), node_identity(manual, ontology))
        self.assertEqual(node_identity(movie_a, ontology), (
            "Resource", ("source", "sourceId"), ("netflix", "title:1"),
        ))


class PlannerTests(unittest.TestCase):
    def test_plan_adds_resources_interactions_and_episode_series_links(self):
        nodes, relationships = existing_graph()
        before_nodes = copy.deepcopy(nodes)
        batch = netflix_batch()
        plan = ai.plan_import(nodes, relationships, batch, person_id="n1")

        self.assertEqual(nodes, before_nodes)
        self.assertEqual(plan["summary"], {
            "nodesAdded": 3, "nodesUpdated": 0, "nodesUnchanged": 0,
            "relationshipsAdded": 4, "relationshipsUpdated": 0, "relationshipsUnchanged": 0,
            "absentMemberships": 0,
        })
        self.assertEqual([flow["flow"] for flow in plan["flows"]], [
            "netflix.viewing_history", "netflix.ratings",
        ])
        added = {item["key"]: item["props"] for item in plan["nodes"]["add"]}
        self.assertEqual(added["title:80000001"]["source"], "netflix")
        self.assertEqual(added["title:80000001"]["sourceId"], "title:80000001")
        self.assertEqual(added["title:80000001"]["type"], "movie")
        self.assertEqual(added["title:80000003"]["type"], "episode")
        self.assertEqual(len(added), 3)

        relations = plan["relationships"]["add"]
        self.assertEqual(len(relations), 4)
        part_of = [rel for rel in relations if rel["kind"] == "partOf"]
        self.assertEqual(len(part_of), 1)
        self.assertEqual(part_of[0]["source_key"], "title:80000003")
        self.assertEqual(part_of[0]["target_key"], "title:80000002")
        interactions = [rel for rel in relations if rel["kind"] == "interaction"]
        self.assertEqual(len(interactions), 3)
        self.assertTrue(all(rel["person"] == "n1" for rel in interactions))
        ratings = [rel for rel in interactions if rel["props"]["kind"] == "rated"]
        self.assertEqual(ratings[0]["props"], {"kind": "rated", "rating": "thumbsUp", "date": "2026-01-04"})

        result = ai.apply_plan(nodes, relationships, 2, plan)
        self.assertEqual(result, {
            "nodesAdded": 3, "nodesUpdated": 0, "relationshipsAdded": 4,
            "relationshipsUpdated": 0, "membershipsRemoved": 0, "nextId": 5,
        })
        self.assertEqual(len(nodes), 4)
        self.assertEqual(len(relationships), 4)
        self.assertNotIn("source", nodes[0]["props"])

        plan_again = ai.plan_import(nodes, relationships, batch, person_id="n1")
        self.assertEqual(plan_again["summary"], {
            "nodesAdded": 0, "nodesUpdated": 0, "nodesUnchanged": 3,
            "relationshipsAdded": 0, "relationshipsUpdated": 0, "relationshipsUnchanged": 4,
            "absentMemberships": 0,
        })

    def test_plan_updates_in_place_and_preserves_unrelated_properties(self):
        nodes, relationships = existing_graph()
        batch = netflix_batch()
        ai.apply_plan(nodes, relationships, 2, ai.plan_import(nodes, relationships, batch, person_id="n1"))

        movie = next(node for node in nodes if node["props"].get("sourceId") == "title:80000001")
        movie["props"]["keywords"] = ["user keyword"]
        movie["props"]["savedDate"] = "2025-12-01"
        watched = next(
            rel for rel in relationships
            if rel["type"] == "INTERACTION" and rel["target"] == movie["id"]
            and rel["props"].get("kind") == "watched"
        )
        watched["props"]["dateTime"] = "user note"
        person = nodes[0]

        changed = netflix_batch()
        changed["batchId"] = "test-batch-0002"
        for flow in changed["flows"]:
            for resource in flow["resources"]:
                if resource["key"] == "title:80000001":
                    resource["name"] = "Synthetic Movie Renamed"
                    resource["description"] = "Synthetic description"
        changed["flows"][0]["interactions"][0] = {
            "resource": "title:80000001", "kind": "watched",
            "count": 5, "first": "2026-01-01", "last": "2026-06-01",
        }
        plan = ai.plan_import(nodes, relationships, changed, person_id=person["id"])
        self.assertEqual(plan["summary"]["nodesUpdated"], 1)  # only the movie changes
        self.assertEqual(plan["summary"]["relationshipsUpdated"], 1)
        self.assertEqual(plan["summary"]["relationshipsAdded"], 0)

        movie_update = next(c for c in plan["nodes"]["update"] if c["key"] == "title:80000001")
        self.assertEqual(movie_update["id"], movie["id"])
        self.assertEqual(movie_update["after"]["name"], "Synthetic Movie Renamed")
        self.assertEqual(movie_update["after"]["description"], "Synthetic description")
        self.assertEqual(movie_update["after"]["keywords"], ["user keyword"])
        self.assertEqual(movie_update["after"]["savedDate"], "2025-12-01")
        self.assertEqual(plan["nodes"]["unchanged"][0]["key"], "title:80000002")

        applied = ai.apply_plan(nodes, relationships, 2, plan)
        self.assertEqual(applied["nodesUpdated"], 1)
        refreshed = next(node for node in nodes if node["id"] == movie["id"])
        self.assertEqual(refreshed["props"]["name"], "Synthetic Movie Renamed")
        self.assertEqual(refreshed["props"]["keywords"], ["user keyword"])
        self.assertEqual(refreshed["props"]["savedDate"], "2025-12-01")
        watched = next(rel for rel in relationships if rel["target"] == movie["id"]
                       and rel["type"] == "INTERACTION" and rel["props"].get("kind") == "watched")
        self.assertEqual(watched["props"]["count"], 5)
        self.assertEqual(watched["props"]["first"], "2026-01-01")
        self.assertEqual(watched["props"]["last"], "2026-06-01")
        self.assertEqual(watched["props"]["dateTime"], "user note")
        self.assertEqual(len([rel for rel in relationships if rel["target"] == movie["id"]
                              and rel["props"].get("kind") == "watched"]), 1)

    def test_product_is_shared_by_orders_and_lists_and_membership_updates_in_place(self):
        nodes, relationships = existing_graph()
        batch = amazon_batch()
        plan = ai.plan_import(nodes, relationships, batch, person_id="n1")
        self.assertEqual(plan["summary"]["nodesAdded"], 7)
        self.assertEqual(plan["summary"]["relationshipsAdded"], 6)
        product_keys = [item["key"] for item in plan["nodes"]["add"] if item["key"].startswith("product:")]
        self.assertEqual(sorted(product_keys), [
            "product:B000000001", "product:B000000002", "product:B000000003",
        ])
        ai.apply_plan(nodes, relationships, 2, plan)
        self.assertEqual(
            len([node for node in nodes if node["props"].get("sourceId") == "product:B000000001"]), 1,
        )
        memberships = [rel for rel in relationships if rel["type"] == "CONTAINS"]
        self.assertEqual(len(memberships), 2)
        first_membership = next(
            rel for rel in memberships
            if rel["source"] == next(n["id"] for n in nodes if n["props"].get("sourceId") == "list:EXAMPLELIST1")
            and rel["target"] == next(n["id"] for n in nodes if n["props"].get("sourceId") == "product:B000000001")
        )
        self.assertEqual(first_membership["props"], {"dateAdded": "2026-05-01", "quantity": 1})

        changed = amazon_batch()
        changed["batchId"] = "test-batch-0002"
        changed["flows"][2]["memberships"][0] = {
            "list": "list:EXAMPLELIST1", "item": "product:B000000001",
            "dateAdded": "2026-05-01", "quantity": 4,
        }
        plan = ai.plan_import(nodes, relationships, changed, person_id="n1")
        self.assertEqual(plan["summary"]["nodesAdded"], 0)
        self.assertEqual(plan["summary"]["relationshipsAdded"], 0)
        self.assertEqual(plan["summary"]["relationshipsUpdated"], 1)
        self.assertEqual(plan["summary"]["relationshipsUnchanged"], 5)
        ai.apply_plan(nodes, relationships, 20, plan)
        first_membership = next(
            rel for rel in relationships if rel["type"] == "CONTAINS"
            and rel["target"] == next(n["id"] for n in nodes if n["props"].get("sourceId") == "product:B000000001")
        )
        self.assertEqual(first_membership["props"]["quantity"], 4)
        self.assertEqual(len([rel for rel in relationships if rel["type"] == "CONTAINS"]), 2)

    def test_complete_list_reports_absent_memberships_and_removal_is_opt_in(self):
        nodes, relationships = existing_graph()
        batch = amazon_batch()
        ai.apply_plan(nodes, relationships, 2, ai.plan_import(nodes, relationships, batch, person_id="n1"))
        list_id = next(node["id"] for node in nodes if node["props"].get("sourceId") == "list:EXAMPLELIST1")

        # A manual link to a non-product Resource must never be treated as an absent product.
        manual = {"id": "n20", "labels": ("Resource",), "props": {"name": "Manual Link", "type": "website"}}
        nodes.append(manual)
        relationships.append({"source": list_id, "type": "CONTAINS", "target": "n20", "props": {}})

        product_one = make_resource("product:B000000001", "device", "Synthetic Product One")
        product_list = make_resource("list:EXAMPLELIST1", "productList", "Synthetic Wish List")
        complete = make_batch("amazon.co.uk", [
            make_flow(
                "amazon.lists",
                resources=[product_list, product_one],
                memberships=[{
                    "list": "list:EXAMPLELIST1", "item": "product:B000000001",
                    "dateAdded": "2026-05-01", "quantity": 1,
                }],
            ),
        ], batch_id="test-batch-0003")
        plan = ai.plan_import(nodes, relationships, complete, person_id="n1")
        self.assertEqual(plan["summary"]["absentMemberships"], 1)
        self.assertEqual(
            [(item["list_key"], item["item_key"]) for item in plan["absentMemberships"]],
            [("list:EXAMPLELIST1", "product:B000000003")],
        )
        # Default apply does not remove anything.
        count_before = len(relationships)
        ai.apply_plan(nodes, relationships, 21, plan)
        self.assertEqual(len(relationships), count_before)
        self.assertEqual(plan["summary"]["absentMemberships"], 1)

        # The user can choose to remove just the imported membership that disappeared.
        result = ai.apply_plan(nodes, relationships, 21, plan, remove_absent_memberships=True)
        self.assertEqual(result["membershipsRemoved"], 1)
        remaining = [rel for rel in relationships if rel["type"] == "CONTAINS"]
        self.assertEqual(len(remaining), 2)  # product B1 and the manual non-product link
        self.assertTrue(any(rel["target"] == "n20" for rel in remaining))
        product_three = next(n for n in nodes if n["props"].get("sourceId") == "product:B000000003")
        self.assertFalse(any(rel["target"] == product_three["id"] for rel in remaining))
        self.assertTrue(any(node["id"] == product_three["id"] for node in nodes))

    def test_partial_list_does_not_report_absent_memberships(self):
        nodes, relationships = existing_graph()
        ai.apply_plan(
            nodes, relationships, 2,
            ai.plan_import(nodes, relationships, amazon_batch(), person_id="n1"),
        )
        partial = make_batch("amazon.co.uk", [
            make_flow(
                "amazon.lists", status="partial", stopReason="Stopped after first page",
                resources=[
                    make_resource("list:EXAMPLELIST1", "productList", "Synthetic Wish List"),
                    make_resource("product:B000000001", "device", "Synthetic Product One"),
                ],
                memberships=[{
                    "list": "list:EXAMPLELIST1", "item": "product:B000000001",
                    "dateAdded": "2026-05-01", "quantity": 1,
                }],
            ),
        ], batch_id="test-batch-0004")
        plan = ai.plan_import(nodes, relationships, partial, person_id=None)
        self.assertEqual(plan["summary"]["absentMemberships"], 0)
        self.assertEqual(plan["absentMemberships"], [])
        self.assertEqual(plan["flows"][0]["status"], "partial")
        self.assertEqual(plan["flows"][0]["stopReason"], "Stopped after first page")

    def test_complete_empty_list_reports_all_imported_memberships_as_absent(self):
        nodes, relationships = existing_graph()
        ai.apply_plan(
            nodes, relationships, 2,
            ai.plan_import(nodes, relationships, amazon_batch(), person_id="n1"),
        )
        batch = make_batch("amazon.co.uk", [
            make_flow(
                "amazon.lists",
                resources=[make_resource("list:EXAMPLELIST1", "productList", "Synthetic Wish List")],
            ),
        ], batch_id="test-batch-0005")
        plan = ai.plan_import(nodes, relationships, batch, person_id=None)
        self.assertEqual(
            sorted(item["item_key"] for item in plan["absentMemberships"]),
            ["product:B000000001", "product:B000000003"],
        )

    def test_plan_requires_a_valid_person_when_there_are_interactions(self):
        nodes, relationships = existing_graph()
        with self.assertRaisesRegex(ValueError, "Choose a Person"):
            ai.plan_import(nodes, relationships, netflix_batch())
        with self.assertRaisesRegex(ValueError, "not in the graph"):
            ai.plan_import(nodes, relationships, netflix_batch(), person_id="n999")
        nodes.append({"id": "n2", "labels": ("Resource",), "props": {"name": "Not a person", "type": "website"}})
        with self.assertRaisesRegex(ValueError, "not a Person"):
            ai.plan_import(nodes, relationships, netflix_batch(), person_id="n2")

    def test_lists_only_batch_does_not_need_a_person(self):
        nodes, relationships = existing_graph()
        batch = make_batch("amazon.co.uk", [
            make_flow("amazon.lists", resources=[
                make_resource("list:EXAMPLELIST1", "productList", "Synthetic Wish List"),
            ]),
        ])
        plan = ai.plan_import(nodes, relationships, batch)
        self.assertEqual(plan["summary"]["nodesAdded"], 1)
        self.assertEqual(plan["summary"]["relationshipsAdded"], 0)

    def test_existing_duplicate_source_ids_are_rejected(self):
        nodes, relationships = existing_graph()
        duplicate_props = {
            "name": "Synthetic Movie", "type": "movie",
            "source": "netflix", "sourceId": "title:80000001",
        }
        nodes.append({"id": "n2", "labels": ("Resource",), "props": dict(duplicate_props)})
        nodes.append({"id": "n3", "labels": ("Resource",), "props": dict(duplicate_props)})
        with self.assertRaisesRegex(ValueError, "Two imported nodes already use"):
            ai.plan_import(nodes, relationships, netflix_batch(), person_id="n1")

    def test_duplicate_existing_interactions_update_the_first_and_warn(self):
        nodes, relationships = existing_graph()
        ai.apply_plan(
            nodes, relationships, 2,
            ai.plan_import(nodes, relationships, netflix_batch(), person_id="n1"),
        )
        movie = next(node for node in nodes if node["props"].get("sourceId") == "title:80000001")
        existing = next(rel for rel in relationships if rel["target"] == movie["id"]
                        and rel["type"] == "INTERACTION" and rel["props"].get("kind") == "watched")
        duplicate = copy.deepcopy(existing)
        relationships.append(duplicate)
        changed = netflix_batch()
        changed["flows"][0]["interactions"][0]["count"] = 9
        plan = ai.plan_import(nodes, relationships, changed, person_id="n1")
        self.assertEqual(plan["summary"]["relationshipsAdded"], 0)
        self.assertEqual(plan["summary"]["relationshipsUpdated"], 1)
        self.assertTrue(any("Multiple watched interactions" in warning for warning in plan["warnings"]))
        ai.apply_plan(nodes, relationships, 20, plan)
        self.assertEqual(existing["props"]["count"], 9)
        self.assertEqual(duplicate["props"]["count"], 2)
        self.assertEqual(len([rel for rel in relationships if rel["target"] == movie["id"]
                              and rel["props"].get("kind") == "watched"]), 2)

    def test_plans_keep_same_named_titles_from_different_sources_separate(self):
        nodes, relationships = existing_graph()
        netflix_plan = ai.plan_import(nodes, relationships, netflix_batch(), person_id="n1")
        ai.apply_plan(nodes, relationships, 2, netflix_plan)
        # A Prime Video title with the same display name gets its own key and node.
        amazon = make_batch("amazon.co.uk", [
            make_flow("amazon.prime_video.watch_history", resources=[
                make_resource("video:00000000000000000000000001", "movie", "Synthetic Movie"),
            ], interactions=[{
                "resource": "video:00000000000000000000000001", "kind": "watched", "count": 1,
            }]),
        ])
        plan = ai.plan_import(nodes, relationships, amazon, person_id="n1")
        self.assertEqual(plan["summary"]["nodesAdded"], 1)
        movies = [node for node in nodes if node["props"].get("name") == "Synthetic Movie"]
        self.assertEqual(len(movies), 1)  # only the Netflix one exists before apply
        ai.apply_plan(nodes, relationships, 10, plan)
        movies = [node for node in nodes if node["props"].get("name") == "Synthetic Movie"]
        self.assertEqual(len(movies), 2)
        self.assertEqual({node["props"]["source"] for node in movies}, {"netflix", "amazon.co.uk"})
        ontology = ai.ensure_account_import_ontology(Ontology())[0]
        self.assertNotEqual(node_identity(movies[0], ontology), node_identity(movies[1], ontology))


class ApplyAndStorageTests(unittest.TestCase):
    def test_apply_is_deterministic_and_round_trips_through_sqlite(self):
        ontology, changed = ai.ensure_account_import_ontology(Ontology())
        self.assertTrue(changed)
        nodes, relationships = existing_graph()
        result = ai.apply_plan(
            nodes, relationships, 2,
            ai.plan_import(nodes, relationships, amazon_batch(), person_id="n1"),
        )
        self.assertEqual(result["nextId"], 9)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "graph.db"
            storage.save_graph(path, nodes, relationships, ontology)
            loaded_nodes, loaded_relationships = storage.load_graph(path, ontology)
        self.assertEqual(len(loaded_nodes), len(nodes))
        self.assertEqual(len(loaded_relationships), len(relationships))
        purchase = next(
            rel for rel in loaded_relationships if rel["type"] == "PURCHASED"
        )
        self.assertEqual(purchase["props"], {
            "count": 2, "first": "2026-02-01", "last": "2026-03-01",
        })
        item = next(
            node for node in loaded_nodes
            if node["props"].get("sourceId") == "product:B000000001"
        )
        self.assertIn("Item", item["labels"])
        self.assertEqual(item["props"]["type"], "device")
        self.assertEqual(
            item["props"]["categories"], ["Electronics & Photo", "Headphones"],
        )
        membership = next(rel for rel in loaded_relationships if rel["type"] == "CONTAINS")
        self.assertEqual(membership["props"]["quantity"], 1)
        self.assertEqual(membership["props"]["dateAdded"], "2026-05-01")

        plan_again = ai.plan_import(loaded_nodes, loaded_relationships, amazon_batch(), person_id="n1")
        self.assertEqual(plan_again["summary"], {
            "nodesAdded": 0, "nodesUpdated": 0, "nodesUnchanged": 7,
            "relationshipsAdded": 0, "relationshipsUpdated": 0, "relationshipsUnchanged": 6,
            "absentMemberships": 0,
        })

    def test_removing_absent_memberships_leaves_other_relationship_types_alone(self):
        nodes, relationships = existing_graph()
        ai.apply_plan(
            nodes, relationships, 2,
            ai.plan_import(nodes, relationships, amazon_batch(), person_id="n1"),
        )
        unrelated = {"source": "n1", "type": "FOLLOWS", "target": "n2", "props": {}}
        relationships.append(unrelated)
        product_one = make_resource("product:B000000001", "device", "Synthetic Product One")
        list_resource = make_resource("list:EXAMPLELIST1", "productList", "Synthetic Wish List")
        complete = make_batch("amazon.co.uk", [
            make_flow("amazon.lists", resources=[list_resource, product_one], memberships=[{
                "list": "list:EXAMPLELIST1", "item": "product:B000000001",
            }]),
        ], batch_id="test-batch-0006")
        apply_result = ai.apply_plan(
            nodes, relationships, 20, ai.plan_import(nodes, relationships, complete, person_id=None),
            remove_absent_memberships=True,
        )
        self.assertEqual(apply_result["membershipsRemoved"], 1)
        self.assertIn(unrelated, relationships)


if __name__ == "__main__":
    unittest.main()

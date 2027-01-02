import hashlib
import json
import math
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import generate_topics  # noqa: E402
import gui  # noqa: E402
import storage  # noqa: E402
from ontology import NodeType, Ontology, PropertyDef, RelationshipType  # noqa: E402

STRENGTH = PropertyDef("strength", "float", required=True, low=0.0, high=100.0)
ORIGIN = PropertyDef("origin")

ONTOLOGY = Ontology(
    node_types=(
        NodeType("Person", (PropertyDef("name", required=True),)),
        NodeType("Resource", (
            PropertyDef("name", required=True),
            PropertyDef("type", required=True),
            PropertyDef("description"),
            PropertyDef("keywords", "list"),
        )),
        NodeType("Item", (
            PropertyDef("name", required=True),
            PropertyDef("type", required=True),
            PropertyDef("description"),
            PropertyDef("categories", "list"),
            PropertyDef("url"),
        )),
        NodeType("Topic", (
            PropertyDef("name", required=True),
            PropertyDef("description"),
            PropertyDef("keywords", "list"),
            ORIGIN,
        )),
        NodeType("Genre", (PropertyDef("name", required=True), ORIGIN)),
    ),
    relationship_types=(
        RelationshipType("ABOUT", "Resource", "Topic", (STRENGTH, ORIGIN)),
        RelationshipType("BELONGS_TO", "Resource", "Genre", (STRENGTH, ORIGIN)),
        RelationshipType("ABOUT", "Item", "Topic", (STRENGTH, ORIGIN)),
        RelationshipType("BELONGS_TO", "Item", "Genre", (STRENGTH, ORIGIN)),
        RelationshipType("INTERESTED_IN", "Person", "Topic", (STRENGTH, ORIGIN)),
        RelationshipType("INTERESTED_IN", "Person", "Genre", (STRENGTH, ORIGIN)),
        RelationshipType("RELATED_TO", "Topic", "Topic", (STRENGTH, ORIGIN)),
        RelationshipType("INTERACTION", "Person", "Resource"),
        RelationshipType(
            "FOLLOWS", "Person", "Resource",
            (PropertyDef("watchCount", "int"), PropertyDef("likedCount", "int")),
        ),
    ),
)

AXES = {"sailing": 0, "boat": 0, "cooking": 1, "recipe": 1, "comedy": 2, "graph": 3, "knowledge": 3, "fashion": 4}
DIM = 16


def _fallback_vector(text):
    digest = hashlib.sha1(text.encode("utf-8")).digest()
    values = [digest[index] / 255.0 - 0.5 for index in range(DIM)]
    norm = math.sqrt(sum(value * value for value in values)) or 1.0
    return [value / norm for value in values]


class FakeEmbedder:
    name = "fake-test-model"

    def __init__(self, mapping=None):
        self.seen = []
        self.calls = 0
        self.mapping = dict(AXES)
        if mapping:
            self.mapping.update(mapping)

    def embed(self, texts):
        self.calls += 1
        result = []
        for text in texts:
            self.seen.append(text)
            low = text.lower()
            vector = [0.0] * DIM
            matched = False
            for word, axis in self.mapping.items():
                if word in low:
                    vector[axis] = 1.0
                    matched = True
            if not matched:
                vector = _fallback_vector(text)
            # an axis vector is already unit length; mixed matches are normalised too
            norm = math.sqrt(sum(value * value for value in vector)) or 1.0
            result.append([value / norm for value in vector])
        return result


def node(ident, labels, **props):
    return {"id": f"n{ident}", "labels": tuple(labels), "props": props}


def base_graph():
    return [node(1, ["Person"], name="Dean")], []


SETTINGS = {"owner": {"type": "person", "name": "Dean"}}


def edges(proposal, rel_type=None, status=None):
    return [
        rel for rel in proposal.relationships
        if (rel_type is None or rel["type"] == rel_type)
        and (status is None or rel.get("status") == status)
    ]


class GenerateTopicsTests(unittest.TestCase):
    def propose(self, nodes, relationships, settings=None, embedder=None, cache=None, today=None):
        embedder = embedder or FakeEmbedder()
        proposal = generate_topics.propose(
            nodes, relationships, ONTOLOGY, settings if settings is not None else SETTINGS,
            embedder, cache, today=today,
        )
        return proposal, embedder

    def test_single_visit_history_needs_a_domain_group_and_a_lone_headline_creates_nothing(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Resource"], name="Sailing page", type="browserHistory",
                 url="https://small.example/sailing"),
            node(3, ["Resource"], name="Sailing race results", type="article"),
        ]
        proposal, embedder = self.propose(nodes, rels)
        self.assertTrue(proposal.is_empty())
        self.assertEqual(proposal.stats["excluded_history_single_ungrouped"], 1)
        self.assertNotIn("Sailing page", embedder.seen)
        self.assertEqual(proposal.new_nodes, [])

    def test_single_view_history_pages_grouped_by_domain_create_a_topic(self):
        nodes, rels = base_graph()
        titles = ["Sailing Basics", "Sailing Knots", "Sailing Weather", "Sailing Guide"]
        for index, title in enumerate(titles):
            nodes.append(node(10 + index, ["Resource"], name=title, type="browserHistory",
                              url=f"https://www.news.example/sailing-{index}", lastVisited="2026-12-01"))
        # utility pages never count, even when they share a domain
        nodes.append(node(99, ["Resource"], name="sailing - Google Search", type="browserHistory",
                          url="https://www.google.com/search?q=sailing", lastVisited="2026-12-01"))
        proposal, embedder = self.propose(nodes, rels)
        topics = [spec for spec in proposal.new_nodes if "Topic" in spec["labels"]]
        self.assertEqual(len(topics), 1)
        self.assertEqual(topics[0]["props"]["name"], "Sailing")
        self.assertIn("4 visited pages", topics[0]["props"]["description"])
        about = edges(proposal, "ABOUT", "new")
        self.assertEqual({rel["source"] for rel in about}, {"n10", "n11", "n12", "n13"})
        self.assertTrue(all(rel["props"]["strength"] >= 70 for rel in about))
        self.assertIn("Sailing Basics", embedder.seen)
        self.assertNotIn("sailing - Google Search", embedder.seen)
        self.assertEqual(proposal.stats["excluded_history_utility"], 1)
        self.assertEqual(proposal.stats["history_single_view"], 4)
        self.assertEqual(proposal.stats["history_domain_groups"], 1)
        self.assertEqual(len(edges(proposal, "INTERESTED_IN", "new")), 1)

    def test_revisited_history_can_attach_to_an_existing_topic(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Topic"], name="Sailing"),
            node(3, ["Resource"], name="Sailing Knots", type="browserHistory",
                 url="https://small.example/knots", lastVisited="2026-12-02"),
        ]
        for day in ("2026-12-01", "2026-12-02", "2026-12-03"):
            rels.append({"source": "n1", "type": "INTERACTION", "target": "n3",
                         "props": {"kind": "visit", "date": day}})
        proposal, _ = self.propose(nodes, rels)
        self.assertEqual(proposal.new_nodes, [])
        about = edges(proposal, "ABOUT", "new")
        self.assertEqual([(rel["source"], rel["target"]) for rel in about], [("n3", "n2")])
        self.assertGreaterEqual(about[0]["props"]["strength"], 70)
        self.assertEqual(proposal.stats["history_repeated"], 1)

    def test_history_visits_fold_into_a_matching_bookmark(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Topic"], name="Sailing"),
            node(3, ["Resource"], name="Sailing Guide", type="bookmark",
                 url="https://www.example.com/sailing-guide?utm_source=newsletter"),
            node(4, ["Resource"], name="Example Sailing Guide", type="browserHistory",
                 url="https://example.com/sailing-guide/", lastVisited="2026-12-03"),
        ]
        for day in ("2026-12-01", "2026-12-03", "2026-12-03"):
            rels.append({"source": "n1", "type": "INTERACTION", "target": "n4",
                         "props": {"kind": "visit", "date": day}})
        proposal, embedder = self.propose(nodes, rels)
        about = edges(proposal, "ABOUT", "new")
        self.assertEqual([(rel["source"], rel["target"]) for rel in about], [("n3", "n2")])
        # 3 visits over 2 days lift the bookmark above the plain bookmark strength of 85
        self.assertGreaterEqual(about[0]["props"]["strength"], 90)
        self.assertNotIn("Example Sailing Guide", embedder.seen)
        self.assertEqual(proposal.stats["history_folded_into_bookmarks"], 1)
        self.assertEqual(proposal.stats["bookmarks_with_history"], 1)

    def test_single_watch_videos_can_form_a_video_only_topic(self):
        nodes, rels = base_graph()
        titles = ["Sailing Basics", "Sailing Knots", "Sailing Weather"]
        for index, title in enumerate(titles):
            ident = 10 + index
            nodes.append(node(ident, ["Resource"], name=title, type="youTubeVideo"))
            rels.append({"source": "n1", "type": "INTERACTION", "target": f"n{ident}",
                         "props": {"kind": "watched", "date": "2026-12-01"}})
        proposal, _ = self.propose(nodes, rels)
        topics = [spec for spec in proposal.new_nodes if "Topic" in spec["labels"]]
        self.assertEqual(len(topics), 1)
        self.assertEqual(topics[0]["props"]["name"], "Sailing")
        about = edges(proposal, "ABOUT", "new")
        self.assertEqual({rel["source"] for rel in about}, {"n10", "n11", "n12"})
        self.assertEqual(proposal.stats["kind_video"], 3)

    def test_single_watch_videos_grouped_by_channel_qualify_together(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Resource"], name="Acme Media", type="channel"),
            node(3, ["Resource"], name="Sailing Basics", type="youTubeVideo"),
            node(4, ["Resource"], name="Sailing Knots", type="youTubeVideo"),
        ]
        rels.append({"source": "n1", "type": "FOLLOWS", "target": "n2",
                     "props": {"watchCount": 200, "likedCount": 0}})
        # channel -> video association (any resource relationship works)
        rels.append({"source": "n2", "type": "HAS", "target": "n3", "props": {}})
        rels.append({"source": "n2", "type": "HAS", "target": "n4", "props": {}})
        for target in ("n3", "n4"):
            rels.append({"source": "n1", "type": "INTERACTION", "target": target,
                         "props": {"kind": "watched", "date": "2026-12-01"}})
        proposal, _ = self.propose(nodes, rels)
        topics = [spec for spec in proposal.new_nodes if "Topic" in spec["labels"]]
        self.assertEqual(len(topics), 1)
        about = edges(proposal, "ABOUT", "new")
        self.assertEqual({rel["source"] for rel in about}, {"n3", "n4"})
        self.assertEqual(proposal.stats["channel_groups"], 1)
        self.assertEqual(proposal.stats["videos_in_channel_groups"], 2)
        self.assertEqual(proposal.stats["seed_supported_clusters"], 1)
        self.assertIn("behaviour seed: channel", proposal.evidence[topics[0]["ref"]])
        self.assertEqual(proposal.feedback_profiles[topics[0]["ref"]], "video_channel")

    def test_notes_heavy_clusters_are_capped_to_reserve_slots_for_other_evidence(self):
        words = ["amber", "brisk", "coral", "dusk", "ember", "flint", "grove"]
        extra = ["haven", "ivory", "joker", "knoll"]
        mapping = {word: 5 + index for index, word in enumerate(words)}
        mapping.update({word: 12 + index for index, word in enumerate(extra)})
        nodes, rels = base_graph()
        ident = 10
        for word in words:
            for _ in range(2):
                nodes.append(node(ident, ["Resource"], name=f"{word.title()} Bulletin", type="notes",
                                  description=(word + " ") * 300))
                ident += 1
            nodes.append(node(ident, ["Resource"], name=f"{word.title()} Reference", type="bookmark",
                              url="https://example.com/ref"))
            ident += 1
        for word in extra:
            for index in range(3):
                nodes.append(node(ident, ["Resource"], name=f"{word.title()} Handbook {index + 1}",
                                  type="bookmark", url=f"https://example.com/{word}-{index}"))
                ident += 1
        embedder = FakeEmbedder(mapping)
        proposal, _ = self.propose(nodes, rels, embedder=embedder)
        names = [spec["props"]["name"] for spec in proposal.new_nodes if "Topic" in spec["labels"]]
        note_names = [name for name in names if any(word.title() in name for word in words)]
        other_names = [name for name in names if any(word.title() in name for word in extra)]
        self.assertEqual(len(names), 10)
        self.assertEqual(len(note_names), 6)
        self.assertEqual(len(other_names), 4)
        self.assertGreaterEqual(proposal.stats["skipped_note_quota"], 1)

    def test_mixed_sources_create_a_topic_with_edges_and_owner_interest(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Resource"], name="Sailing Basics.md", type="notes", description="Learn sailing basics and knots."),
            node(3, ["Resource"], name="Sailing Knots.md", type="notes", description="A note about sailing knots."),
            node(4, ["Resource"], name="Sailing Guide", type="bookmark"),
        ]
        proposal, _ = self.propose(nodes, rels)
        topics = [spec for spec in proposal.new_nodes if "Topic" in spec["labels"]]
        self.assertEqual(len(topics), 1)
        topic = topics[0]
        self.assertEqual(topic["props"]["name"], "Sailing")
        self.assertEqual(topic["props"]["origin"], "generated")
        self.assertIn("2 notes", topic["props"]["description"])
        self.assertIn("1 bookmark", topic["props"]["description"])
        about = edges(proposal, "ABOUT", "new")
        self.assertEqual({rel["source"] for rel in about}, {"n2", "n3", "n4"})
        self.assertTrue(all(rel["target"] == topic["ref"] for rel in about))
        self.assertTrue(all(rel["props"]["strength"] >= 70 for rel in about))
        self.assertTrue(all(rel["props"]["origin"] == "generated" for rel in about))
        interest = edges(proposal, "INTERESTED_IN", "new")
        self.assertEqual(len(interest), 1)
        self.assertEqual(interest[0]["source"], "n1")
        self.assertEqual(interest[0]["target"], topic["ref"])
        self.assertGreaterEqual(interest[0]["props"]["strength"], 70)
        self.assertIn("New topics (1)", proposal.report)
        self.assertIn("+ Topic 'Sailing'", proposal.report)
        # applying assigns real ids and a rerun changes nothing
        next_id = generate_topics.apply_proposal(nodes, rels, 5, proposal)
        self.assertEqual(next_id, 6)
        new_topic = next(node for node in nodes if node["id"] == "n5")
        self.assertIn("Topic", new_topic["labels"])
        self.assertEqual(new_topic["props"]["name"], "Sailing")
        self.assertEqual(sum(1 for rel in rels if rel["type"] == "ABOUT"), 3)
        second, _ = self.propose(nodes, rels)
        self.assertTrue(second.is_empty(), second.report)

    def test_a_single_long_note_with_a_specific_title_can_create_a_topic(self):
        nodes, rels = base_graph()
        nodes.append(node(2, ["Resource"], name="Sailing Basics.md", type="notes", description="sailing " * 300))
        proposal, _ = self.propose(nodes, rels)
        topics = [spec for spec in proposal.new_nodes if "Topic" in spec["labels"]]
        self.assertEqual(len(topics), 1)
        self.assertEqual(topics[0]["props"]["name"], "Sailing Basics")
        about = edges(proposal, "ABOUT", "new")
        self.assertEqual([(rel["source"], rel["target"]) for rel in about], [("n2", topics[0]["ref"])])

    def test_headlines_alone_never_create_a_topic_even_in_a_pile(self):
        nodes, rels = base_graph()
        for index in range(5):
            nodes.append(node(10 + index, ["Resource"], name=f"Sailing story {index}", type="article"))
        proposal, _ = self.propose(nodes, rels)
        self.assertEqual(proposal.new_nodes, [])
        self.assertEqual(proposal.relationships, [])

    def test_search_queries_vote_but_are_not_resources_with_topic_edges(self):
        nodes, rels = base_graph()
        nodes.append(node(2, ["Resource"], name="Sailing Guide", type="bookmark"))
        nodes.append(node(3, ["Resource"], name="Sailing Knots.md", type="notes", description="Sailing knots."))
        for index in range(3):
            nodes.append(node(10 + index, ["Resource"], name="sailing knots", type="searchQuery",
                              description="Google Search query (searched 3 time(s); first 2026-11-15T10:52:44Z; last 2026-11-15T10:52:44Z)"))
        proposal, _ = self.propose(nodes, rels)
        topics = [spec for spec in proposal.new_nodes if "Topic" in spec["labels"]]
        self.assertEqual(len(topics), 1)
        self.assertEqual(topics[0]["props"]["name"], "Sailing Knots")
        self.assertIn("3 searches", topics[0]["props"]["description"])
        self.assertIn("1 bookmark", topics[0]["props"]["description"])
        self.assertIn("1 note", topics[0]["props"]["description"])
        about = edges(proposal, "ABOUT", "new")
        self.assertEqual({rel["source"] for rel in about}, {"n2", "n3"})

    def test_a_single_bookmark_surrounded_by_searches_does_not_become_a_topic(self):
        nodes, rels = base_graph()
        nodes.append(node(2, ["Resource"], name="Sailing Guide", type="bookmark"))
        for index in range(5):
            nodes.append(node(10 + index, ["Resource"], name="sailing knots", type="searchQuery",
                              description="Google Search query (searched 4 time(s); first 2026-11-15T10:52:44Z; last 2026-11-15T10:52:44Z)"))
        proposal, _ = self.propose(nodes, rels)
        self.assertEqual(proposal.new_nodes, [])

    def test_existing_topic_is_reused_user_links_kept_and_keywords_added_only(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Topic"], name="Graph Knowledgebases", keywords=["AI"]),
            node(3, ["Resource"], name="Graph Knowledgebases personal", type="bookmark"),
            node(4, ["Resource"], name="Graph Knowledgebases personal notes", type="notes",
                 description="Notes about graph knowledgebases."),
        ]
        rels.append({"source": "n3", "type": "ABOUT", "target": "n2", "props": {"strength": 100}})
        proposal, _ = self.propose(nodes, rels)
        self.assertEqual(proposal.new_nodes, [])
        about = edges(proposal, "ABOUT")
        self.assertEqual([(rel["source"], rel["target"], rel["status"]) for rel in about], [("n4", "n2", "new")])
        self.assertNotIn("n3", [rel["source"] for rel in proposal.relationships])
        updates = {update["node_id"]: update["props"] for update in proposal.updates}
        self.assertEqual(updates["n2"]["keywords"], ["AI", "personal"])
        # the user's existing edge is untouched
        user_edge = next(rel for rel in rels if rel["source"] == "n3")
        self.assertEqual(user_edge["props"], {"strength": 100})
        # applying and rerunning is idempotent
        next_id = generate_topics.apply_proposal(nodes, rels, 5, proposal)
        self.assertEqual(next_id, 5)
        second, _ = self.propose(nodes, rels)
        self.assertTrue(second.is_empty(), second.report)
        self.assertEqual(updates["n2"]["keywords"], ["AI", "personal"])
        # the generated edge was written and the note kept its link
        generated = [rel for rel in rels if rel["type"] == "ABOUT" and rel["props"].get("origin") == "generated"]
        self.assertEqual([(rel["source"], rel["target"]) for rel in generated], [("n4", "n2")])

    def test_genres_need_two_entertainment_resources_and_stay_on_the_controlled_list(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Resource"], name="Stand-Up Comedy Special", type="youTubeVideo"),
            node(3, ["Resource"], name="Comedy Sketch Show", type="youTubeVideo"),
            node(4, ["Resource"], name="Comedy Writing Notes.md", type="notes", description="Notes on writing jokes."),
            node(5, ["Resource"], name="Horror Movie Night", type="youTubeVideo"),
            node(6, ["Resource"], name="News Headlines Today", type="youTubeVideo"),
            node(7, ["Resource"], name="Comedy article", type="article"),
        ]
        proposal, _ = self.propose(nodes, rels)
        genres = [spec for spec in proposal.new_nodes if "Genre" in spec["labels"]]
        self.assertEqual([spec["props"]["name"] for spec in genres], ["Comedy"])
        belongs = edges(proposal, "BELONGS_TO", "new")
        self.assertEqual({rel["source"] for rel in belongs}, {"n2", "n3"})
        self.assertTrue(all(rel["target"] == genres[0]["ref"] for rel in belongs))
        self.assertTrue(all(rel["props"]["strength"] >= 70 and rel["props"]["origin"] == "generated" for rel in belongs))
        self.assertNotIn("Horror", [spec["props"].get("name") for spec in proposal.new_nodes])
        self.assertNotIn("News", [spec["props"].get("name") for spec in proposal.new_nodes])

    def test_book_item_category_label_creates_new_topic_and_about_link(self):
        nodes, rels = base_graph()
        nodes.append(node(
            2, ["Item"],
            name="The Awakened Brain: The Psychology of Spirituality and Our Search for Meaning",
            type="book",
            categories=[
                "Books", "University Textbooks", "Medicine & Health Sciences",
                "Medicine", "Basic Sciences", "Neuroscience",
            ],
            url="https://www.amazon.co.uk/dp/B08WHDBKTK",
        ))
        proposal, embedder = self.propose(nodes, rels)
        topics = [spec for spec in proposal.new_nodes if "Topic" in spec["labels"]]
        self.assertEqual([spec["props"]["name"] for spec in topics], ["Neuroscience"])
        about = edges(proposal, "ABOUT", "new")
        self.assertEqual(len(about), 1)
        self.assertEqual(about[0]["source"], "n2")
        self.assertEqual(about[0]["target"], topics[0]["ref"])
        self.assertGreaterEqual(about[0]["props"]["strength"], 70)
        self.assertEqual(about[0]["props"]["origin"], "generated")
        self.assertTrue(any("Neuroscience" in text for text in embedder.seen))
        self.assertTrue(any(
            suggestion["kind"] == "Topic" and suggestion["name"] == "Neuroscience"
            and suggestion["new"] for suggestion in proposal.suggestions
        ))
        next_id = generate_topics.apply_proposal(nodes, rels, 3, proposal)
        self.assertEqual(next_id, 4)
        self.assertTrue(any(rel["type"] == "ABOUT" and rel["source"] == "n2" for rel in rels))
        second, _ = self.propose(nodes, rels)
        self.assertTrue(second.is_empty(), second.report)

    def test_book_item_category_label_links_existing_topic(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Topic"], name="Neuroscience"),
            node(3, ["Item"], name="Synthetic Neuroscience Book", type="book",
                 categories=["Books", "University Textbooks", "Neuroscience"]),
        ]
        proposal, _ = self.propose(nodes, rels)
        self.assertEqual([spec for spec in proposal.new_nodes if "Topic" in spec["labels"]], [])
        about = edges(proposal, "ABOUT", "new")
        self.assertEqual([(rel["source"], rel["target"]) for rel in about], [("n3", "n2")])
        self.assertEqual(about[0]["props"]["origin"], "generated")

    def test_book_item_categories_can_feed_controlled_genres(self):
        nodes, rels = base_graph()
        nodes += [
            node(3, ["Item"], name="Synthetic Sci-Fi Book One", type="book",
                 categories=["Books", "Science Fiction & Fantasy", "Science Fiction"]),
            node(4, ["Item"], name="Synthetic Sci-Fi Book Two", type="book",
                 categories=["Books", "Science Fiction"]),
        ]
        proposal, _ = self.propose(nodes, rels)
        genres = [spec for spec in proposal.new_nodes if "Genre" in spec["labels"]]
        self.assertEqual([spec["props"]["name"] for spec in genres], ["Science Fiction"])
        belongs = edges(proposal, "BELONGS_TO", "new")
        self.assertEqual({rel["source"] for rel in belongs}, {"n3", "n4"})
        self.assertTrue(all(
            rel["props"]["origin"] == "generated" and rel["props"]["strength"] >= 70
            for rel in belongs
        ))
        self.assertEqual([spec for spec in proposal.new_nodes if "Topic" in spec["labels"]], [])

    def test_generic_video_resources_use_explicit_source_genres(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Resource"], name="Synthetic Film One", type="video",
                 genres=["Comedies", "Action & Adventure Movies", "Surreal"]),
            node(3, ["Resource"], name='Synthetic Series: Season 1: "Episode A"', type="video",
                 genres=["Sitcoms", "Sci-Fi Series", "Comedy Series"]),
            node(4, ["Resource"], name="Synthetic Film Two", type="video",
                 genres=["Documentaries"]),
            node(5, ["Resource"], name="Synthetic Film Three", type="video",
                 genres=["Documentaries", "Action & Adventure Movies"]),
            node(6, ["Resource"], name="Synthetic Film Four", type="video",
                 genres=["Sci-Fi Series"]),
        ]
        proposal, embedder = self.propose(nodes, rels)
        genres = [spec for spec in proposal.new_nodes if "Genre" in spec["labels"]]
        self.assertEqual(
            sorted(spec["props"]["name"] for spec in genres),
            ["Action", "Adventure", "Comedy", "Documentary", "Science Fiction"],
        )
        self.assertNotIn("Surreal", [spec["props"]["name"] for spec in genres])
        # The generic Netflix Resource.type ('video') is no longer excluded from
        # topic/genre generation, and its explicit genres enter the embedding text.
        self.assertEqual(proposal.stats.get("excluded_other_type", 0), 0)
        self.assertEqual(proposal.stats.get("direct_items", 0), 5)
        self.assertTrue(any(
            "Genres: Comedies, Action & Adventure Movies, Surreal" in text
            for text in embedder.seen
        ))
        by_name = {spec["props"]["name"]: spec["ref"] for spec in genres}
        action_sources = {
            rel["source"] for rel in edges(proposal, "BELONGS_TO", "new")
            if rel["target"] == by_name["Action"]
        }
        self.assertEqual(action_sources, {"n2", "n5"})
        comedy_sources = {
            rel["source"] for rel in edges(proposal, "BELONGS_TO", "new")
            if rel["target"] == by_name["Comedy"]
        }
        self.assertEqual(comedy_sources, {"n2", "n3"})

    def test_removing_a_new_topic_keeps_other_suggestions(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Resource"], name="Sailing Basics.md", type="notes", description="Learn sailing basics."),
            node(3, ["Resource"], name="Sailing Knots.md", type="notes", description="A note about sailing knots."),
            node(4, ["Resource"], name="Sailing Guide", type="bookmark"),
            node(5, ["Resource"], name="Stand-Up Comedy Special", type="youTubeVideo"),
            node(6, ["Resource"], name="Comedy Sketch Show", type="youTubeVideo"),
        ]
        proposal, _ = self.propose(nodes, rels)
        labels = {(entry["kind"], entry["name"]): entry for entry in proposal.suggestions}
        self.assertIn(("Topic", "Sailing"), labels)
        self.assertIn(("Genre", "Comedy"), labels)
        self.assertEqual(len(proposal.suggestions), 2)
        self.assertTrue(proposal.suggestions[0]["new"])
        sailing_key = labels[("Topic", "Sailing")]["key"]
        comedy_key = labels[("Genre", "Comedy")]["key"]

        self.assertTrue(generate_topics.remove_suggestion(proposal, sailing_key))
        self.assertFalse(generate_topics.remove_suggestion(proposal, sailing_key))
        self.assertEqual([spec["ref"] for spec in proposal.new_nodes], [comedy_key])
        self.assertTrue(proposal.relationships)
        self.assertTrue(all(rel["target"] == comedy_key for rel in proposal.relationships))
        self.assertTrue(all(rel["type"] == "BELONGS_TO" or rel["source"] == "n1" for rel in proposal.relationships))
        self.assertEqual([entry["key"] for entry in proposal.suggestions], [comedy_key])
        self.assertNotIn("Sailing", [spec["props"].get("name") for spec in proposal.new_nodes])
        self.assertIn("New topics: none", proposal.report)
        self.assertIn("+ Genre 'Comedy'", proposal.report)

        self.assertTrue(generate_topics.remove_suggestion(proposal, comedy_key))
        self.assertTrue(proposal.is_empty())
        self.assertEqual(proposal.suggestions, [])
        self.assertIn("Nothing met the evidence and confidence floors", proposal.report)

    def test_removing_an_existing_topic_drops_its_links_and_keyword_updates(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Topic"], name="Graph Knowledgebases", keywords=["AI"]),
            node(3, ["Resource"], name="Graph Knowledgebases personal finance", type="bookmark"),
            node(4, ["Resource"], name="Graph Knowledgebases personal finance notes", type="notes",
                 description="Notes about graph knowledgebases personal finance."),
        ]
        rels.append({"source": "n3", "type": "ABOUT", "target": "n2", "props": {"strength": 100}})
        proposal, _ = self.propose(nodes, rels)
        kinds = {(entry["kind"], entry["name"], entry["new"]) for entry in proposal.suggestions}
        self.assertEqual(kinds, {("Topic", "Graph Knowledgebases", False)})
        self.assertTrue(any(update["node_id"] == "n4" and update.get("target") == "n2" for update in proposal.updates))
        self.assertTrue(generate_topics.remove_suggestion(proposal, "n2"))
        self.assertTrue(proposal.is_empty(), proposal.report)
        self.assertEqual(proposal.relationships, [])
        self.assertEqual(proposal.updates, [])
        self.assertEqual(proposal.suggestions, [])

    def test_history_cleanup_deletes_filtered_and_stale_single_view_pages(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Resource"], name="Sailing search", type="browserHistory",
                 url="https://www.google.com/search?q=sailing", lastVisited="2026-12-20"),
            node(3, ["Resource"], name="Sailing home", type="browserHistory",
                 url="https://example.org/", lastVisited="2026-12-20"),
            node(4, ["Resource"], name="Home", type="browserHistory",
                 url="https://example.org/home", lastVisited="2026-12-20"),
            node(5, ["Resource"], name="Sailing Notes (2)", type="browserHistory",
                 url="https://example.org/article", lastVisited="2026-12-20"),
            node(6, ["Resource"], name="Sailing Guide", type="browserHistory",
                 url="https://old.example/sailing-guide", lastVisited="2026-06-01"),
            node(7, ["Resource"], name="Sailing News", type="browserHistory",
                 url="https://recent.example/news", lastVisited="2026-12-20"),
            node(14, ["Topic"], name="Sailing"),
            node(13, ["Resource"], name="Sailing search protected", type="browserHistory",
                 url="https://www.google.com/search?q=sailing+guide", lastVisited="2026-12-20"),
            node(16, ["Resource"], name="Bookmarked history page", type="bookmark",
                 url="https://example.com/bookmarked"),
            # An old homepage with no active domain group is stale and proposed for deletion.
            node(17, ["Resource"], name="Sailing Home", type="browserHistory",
                 url="https://oldhome.example/", lastVisited="2026-05-01"),
            # Homepages never become evidence, but this one belongs to the active news.example group.
            node(18, ["Resource"], name="News Home", type="browserHistory",
                 url="https://news.example/", lastVisited="2026-05-01"),
        ]
        rels.append({"source": "n13", "type": "ABOUT", "target": "n14", "props": {"strength": 50}})
        rels.append({"source": "n1", "type": "INTERACTION", "target": "n6",
                     "props": {"kind": "visit", "date": "2026-06-01"}})
        # Four old single-view pages on one domain are associated with that domain and stay.
        for index, title in enumerate(("Sailing Basics", "Sailing Knots", "Sailing Weather", "Sailing Guide")):
            nodes.append(node(20 + index, ["Resource"], name=title, type="browserHistory",
                              url=f"https://news.example/story-{index}", lastVisited="2026-06-01"))
        nodes.append(node(15, ["Resource"], name="Example bookmarked page", type="browserHistory",
                          url="https://example.com/bookmarked", lastVisited="2026-06-01"))
        proposal, _ = self.propose(nodes, rels, today=date(2026, 12, 31))
        # n3 (recent homepage) and n18 (homepage of the active news.example domain group) stay.
        self.assertEqual(set(proposal.deletions), {"n2", "n4", "n5", "n6", "n17"})
        self.assertEqual(proposal.deletion_stats["filtered"], 3)
        self.assertEqual(proposal.deletion_stats["stale_single"], 1)
        self.assertEqual(proposal.deletion_stats["stale_homepage"], 1)
        cleanup = [entry for entry in proposal.suggestions if entry["kind"] == "Cleanup"]
        self.assertEqual(len(cleanup), 1)
        self.assertIn("5", cleanup[0]["label"])
        self.assertIn("History cleanup: 5", proposal.report)
        self.assertIn("2026-09-30", proposal.report)
        self.assertIn("homepage(s) last viewed", proposal.report)

        next_id = generate_topics.apply_proposal(nodes, rels, 50, proposal)
        remaining_ids = {item["id"] for item in nodes}
        self.assertTrue({"n2", "n4", "n5", "n6", "n17"}.isdisjoint(remaining_ids))
        self.assertTrue({"n3", "n7", "n13", "n15", "n16", "n18", "n20", "n21", "n22", "n23"} <= remaining_ids)
        self.assertFalse(any(rel["target"] == "n6" for rel in rels))
        self.assertTrue(any(rel["target"] == "n14" for rel in rels))
        self.assertEqual(next_id, 50)

        # Removing the cleanup suggestion leaves every page in place.
        nodes2, rels2 = base_graph()
        nodes2 += [
            node(2, ["Resource"], name="Sailing search", type="browserHistory",
                 url="https://www.google.com/search?q=sailing", lastVisited="2026-12-20"),
            node(6, ["Resource"], name="Sailing Guide", type="browserHistory",
                 url="https://old.example/sailing-guide", lastVisited="2026-06-01"),
        ]
        proposal3, _ = self.propose(nodes2, rels2, today=date(2026, 12, 31))
        self.assertEqual(set(proposal3.deletions), {"n2", "n6"})
        self.assertTrue(generate_topics.remove_suggestion(proposal3, generate_topics.CLEANUP_KEY))
        self.assertEqual(proposal3.deletions, [])
        self.assertFalse(any(entry["kind"] == "Cleanup" for entry in proposal3.suggestions))
        self.assertNotIn("History cleanup", proposal3.report)
        generate_topics.apply_proposal(nodes2, rels2, 50, proposal3)
        self.assertEqual({item["id"] for item in nodes2}, {"n1", "n2", "n6"})

    def test_bookmark_folder_groups_two_bookmarks_and_names_the_topic(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Resource"], name="Tides Guide", type="bookmark",
                 url="https://example.com/tides", folder="Bookmarks Toolbar/Sailing Basics"),
            node(3, ["Resource"], name="Weather Patterns", type="bookmark",
                 url="https://example.com/weather", folder="Bookmarks Toolbar/Sailing Basics"),
        ]
        proposal, _ = self.propose(nodes, rels)
        topics = [spec for spec in proposal.new_nodes if "Topic" in spec["labels"]]
        self.assertEqual(len(topics), 1)
        self.assertEqual(topics[0]["props"]["name"], "Sailing Basics")
        self.assertIn("2 bookmarks", topics[0]["props"]["description"])
        about = edges(proposal, "ABOUT", "new")
        self.assertEqual({rel["source"] for rel in about}, {"n2", "n3"})
        self.assertEqual(proposal.stats["folder_groups"], 1)
        self.assertIn("behaviour seed: folder", proposal.evidence[topics[0]["ref"]])
        self.assertEqual(proposal.feedback_profiles[topics[0]["ref"]], "bookmark")

    def test_search_context_is_used_when_embedding_history_pages(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Topic"], name="Sailing"),
            node(3, ["Resource"], name="Buying Guide", type="browserHistory",
                 url="https://shop.example/guide", lastVisited="2026-12-20",
                 searchContext="sailing knots"),
        ]
        for day in ("2026-12-18", "2026-12-20"):
            rels.append({"source": "n1", "type": "INTERACTION", "target": "n3",
                         "props": {"kind": "visit", "date": day}})
        proposal, _ = self.propose(nodes, rels, today=date(2026, 12, 31))
        about = edges(proposal, "ABOUT", "new")
        self.assertEqual([(rel["source"], rel["target"]) for rel in about], [("n3", "n2")])

    def test_video_watch_count_increases_link_strength(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Topic"], name="Sailing"),
            node(3, ["Resource"], name="Sailing Basics", type="youTubeVideo",
                 url="https://www.youtube.com/watch?v=x", watchCount=100, watchDays=8),
        ]
        rels.append({"source": "n1", "type": "INTERACTION", "target": "n3",
                     "props": {"kind": "watched", "date": "2026-12-01"}})
        proposal, _ = self.propose(nodes, rels)
        about = edges(proposal, "ABOUT", "new")
        self.assertEqual([(rel["source"], rel["target"]) for rel in about], [("n3", "n2")])
        self.assertGreaterEqual(about[0]["props"]["strength"], 99)

    def test_evidence_breakdown_shows_likes_watches_and_feedback_profile(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Topic"], name="Sailing"),
            node(3, ["Resource"], name="Sailing Basics", type="youTubeVideo",
                 url="https://www.youtube.com/watch?v=x", watchCount=5, watchDays=3),
        ]
        rels.append({"source": "n1", "type": "INTERACTION", "target": "n3",
                     "props": {"kind": "watched", "date": "2026-12-01"}})
        rels.append({"source": "n1", "type": "INTERACTION", "target": "n3",
                     "props": {"kind": "liked", "date": "2026-12-01"}})
        proposal, _ = self.propose(nodes, rels)
        evidence = proposal.evidence["n2"]
        self.assertIn("1 YouTube video (1 liked, 5 watches)", evidence)
        self.assertEqual(proposal.feedback_profiles["n2"], "video_channel")

    def test_auto_apply_requires_high_confidence_and_acceptance_history(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Resource"], name="Sailing Basics.md", type="notes",
                 description="Learn sailing basics and knots. " * 20),
            node(3, ["Resource"], name="Sailing Knots.md", type="notes",
                 description="A note about sailing knots and weather. " * 20),
            node(4, ["Resource"], name="Sailing Guide", type="bookmark"),
        ]
        proposal, _ = self.propose(nodes, rels)
        topics = [spec for spec in proposal.new_nodes if "Topic" in spec["labels"]]
        self.assertEqual(len(topics), 1)
        key = topics[0]["ref"]
        profile = proposal.feedback_profiles[key]
        accepted = {profile: {"shown": 9, "applied": 8, "removed": 1}}
        self.assertEqual(generate_topics.auto_apply_keys(proposal, accepted), {key})
        too_new = {profile: {"shown": 2, "applied": 2, "removed": 0}}
        self.assertEqual(generate_topics.auto_apply_keys(proposal, too_new), set())
        rejected = {profile: {"shown": 9, "applied": 4, "removed": 5}}
        self.assertEqual(generate_topics.auto_apply_keys(proposal, rejected), set())
        self.assertEqual(generate_topics.auto_apply_keys(proposal, {}), set())

    def test_related_topics_from_resource_cooccurrence_and_removal(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Topic"], name="Sailing Basics"),
            node(3, ["Topic"], name="Sailing Knots"),
            node(4, ["Resource"], name="Sailing Guide", type="bookmark", url="https://example.com/a"),
            node(5, ["Resource"], name="Sailing Notes", type="bookmark", url="https://example.com/b"),
        ]
        for topic_id in ("n2", "n3"):
            for resource_id in ("n4", "n5"):
                rels.append({"source": resource_id, "type": "ABOUT", "target": topic_id,
                             "props": {"strength": 90}})
        proposal, _ = self.propose(nodes, rels, today=date(2026, 12, 31))
        related = [rel for rel in proposal.relationships if rel["type"] == "RELATED_TO"]
        self.assertEqual(len(related), 1)
        relation = related[0]
        self.assertEqual((relation["source"], relation["target"]), ("n2", "n3"))
        self.assertEqual(relation["props"], {"strength": 100, "origin": "generated"})
        self.assertTrue(relation["suggestion_key"].startswith(generate_topics.RELATION_SUGGESTION_PREFIX))
        entries = [entry for entry in proposal.suggestions if entry["kind"] == "Related Topic"]
        self.assertEqual(len(entries), 1)
        self.assertIn("Sailing Basics <-> Sailing Knots", entries[0]["label"])
        self.assertIn("2 shared resource(s)", proposal.evidence[relation["suggestion_key"]])
        self.assertIn("Related topics (1)", proposal.report)

        # Removing the related-topic suggestion removes only that relationship.
        self.assertTrue(generate_topics.remove_suggestion(proposal, relation["suggestion_key"]))
        self.assertFalse(any(rel["type"] == "RELATED_TO" for rel in proposal.relationships))
        self.assertFalse(any(entry["kind"] == "Related Topic" for entry in proposal.suggestions))
        self.assertNotIn("Related topics (", proposal.report)

        # Applying works and a rerun does not duplicate the generated link.
        proposal2, _ = self.propose(nodes, rels, today=date(2026, 12, 31))
        self.assertTrue(any(rel["type"] == "RELATED_TO" for rel in proposal2.relationships))
        generate_topics.apply_proposal(nodes, rels, 50, proposal2)
        self.assertTrue(any(rel["type"] == "RELATED_TO" for rel in rels))
        rerun, _ = self.propose(nodes, rels, today=date(2026, 12, 31))
        self.assertFalse(any(rel["type"] == "RELATED_TO" for rel in rerun.relationships))

    def test_user_related_topic_link_is_kept(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Topic"], name="Sailing Basics"),
            node(3, ["Topic"], name="Sailing Knots"),
            node(4, ["Resource"], name="Sailing Guide", type="bookmark", url="https://example.com/a"),
            node(5, ["Resource"], name="Sailing Notes", type="bookmark", url="https://example.com/b"),
        ]
        for topic_id in ("n2", "n3"):
            for resource_id in ("n4", "n5"):
                rels.append({"source": resource_id, "type": "ABOUT", "target": topic_id,
                             "props": {"strength": 90}})
        rels.append({"source": "n2", "type": "RELATED_TO", "target": "n3", "props": {"strength": 77}})
        proposal, _ = self.propose(nodes, rels, today=date(2026, 12, 31))
        self.assertFalse(any(rel["type"] == "RELATED_TO" for rel in proposal.relationships))
        user_edge = next(rel for rel in rels if rel["type"] == "RELATED_TO")
        self.assertEqual(user_edge["props"], {"strength": 77})

    def test_feedback_multiplier_and_recency_floor(self):
        from datetime import date

        feedback = {
            "notes": {"shown": 10, "removed": 8, "applied": 2},
            "bookmark": {"shown": 4, "removed": 4, "applied": 0},
            "history": {"shown": 10, "removed": 0, "applied": 10},
        }
        self.assertLess(generate_topics.feedback_multiplier("notes", feedback), 1.0)
        self.assertEqual(generate_topics.feedback_multiplier("bookmark", feedback), 1.0)
        self.assertEqual(generate_topics.feedback_multiplier("history", feedback), 1.0)
        self.assertEqual(generate_topics.feedback_multiplier("mixed", feedback), 1.0)
        today = date(2026, 12, 31)
        recent = generate_topics._recency_factor("2026-12-01", today)
        old = generate_topics._recency_factor("2022-01-01", today)
        self.assertGreater(recent, 0.95)
        self.assertGreater(old, generate_topics.RECENCY_FLOOR)
        self.assertLess(old, recent)

    def test_rejected_topic_suggestion_is_filtered_from_new_suggestions(self):
        nodes, rels = base_graph()
        nodes.append(node(
            2, ["Item"], name="Synthetic Neuroscience Book", type="book",
            categories=["Books", "University Textbooks", "Neuroscience"],
        ))
        first, _ = self.propose(nodes, rels)
        entries = [entry for entry in first.suggestions if entry["kind"] == "Topic"]
        self.assertEqual(len(entries), 1)
        identity = entries[0]["identity"]
        self.assertEqual(identity, generate_topics.suggestion_identity("Topic", "Neuroscience"))

        settings = {**SETTINGS, "rejected_suggestions": [{
            "key": identity, "kind": "Topic", "name": "Neuroscience",
        }]}
        second, _ = self.propose(nodes, rels, settings)
        self.assertEqual(second.new_nodes, [])
        self.assertEqual(second.suggestions, [])
        self.assertFalse(any(rel["type"] == "ABOUT" for rel in second.relationships))
        self.assertEqual(second.stats["skipped_rejected_suggestion"], 1)
        self.assertIn("suggestion was previously rejected", second.report)

        # Matching ignores case/punctuation differences in the stored identity.
        settings_alt = {**SETTINGS, "rejected_suggestions": [
            {"kind": "Topic", "name": "neuroscience"},
        ]}
        third, _ = self.propose(nodes, rels, settings_alt)
        self.assertEqual(third.new_nodes, [])
        self.assertEqual(third.suggestions, [])

    def test_rejected_related_topic_suggestion_is_filtered_regardless_of_order(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Topic"], name="Sailing Basics"),
            node(3, ["Topic"], name="Sailing Knots"),
            node(4, ["Resource"], name="Sailing Guide", type="bookmark", url="https://example.com/a"),
            node(5, ["Resource"], name="Sailing Notes", type="bookmark", url="https://example.com/b"),
        ]
        for topic_id in ("n2", "n3"):
            for resource_id in ("n4", "n5"):
                rels.append({"source": resource_id, "type": "ABOUT", "target": topic_id,
                             "props": {"strength": 90}})
        first, _ = self.propose(nodes, rels, today=date(2026, 12, 31))
        related = [entry for entry in first.suggestions if entry["kind"] == "Related Topic"]
        self.assertEqual(len(related), 1)
        reverse_identity = generate_topics.suggestion_identity(
            "Related Topic", "Sailing Knots <-> Sailing Basics",
        )
        self.assertEqual(related[0]["identity"], reverse_identity)
        settings = {**SETTINGS, "rejected_suggestions": [
            {"key": reverse_identity, "kind": "Related Topic",
             "name": "Sailing Knots <-> Sailing Basics"},
        ]}
        second, _ = self.propose(nodes, rels, settings, today=date(2026, 12, 31))
        self.assertFalse(any(rel["type"] == "RELATED_TO" for rel in second.relationships))
        self.assertFalse(any(entry["kind"] == "Related Topic" for entry in second.suggestions))
        self.assertIn("suggestion was previously rejected", second.report)

    def test_removed_suggestions_are_persisted_in_settings(self):
        with tempfile.TemporaryDirectory() as folder:
            old_settings_file = gui.SETTINGS_FILE
            gui.SETTINGS_FILE = Path(folder) / "settings.json"
            try:
                entry = {
                    "key": "g1", "kind": "Topic", "name": "Neuroscience",
                    "identity": "topic:neuroscience",
                }
                gui.record_rejected_suggestion(entry)
                gui.record_rejected_suggestion(entry)
                stored = json.loads(gui.SETTINGS_FILE.read_text(encoding="utf-8"))
                self.assertEqual(stored["rejected_suggestions"], [{
                    "key": "topic:neuroscience", "kind": "Topic", "name": "Neuroscience",
                }])
                # Cleanup and unknown suggestion entries are not stored as rejections.
                gui.record_rejected_suggestion({"key": generate_topics.CLEANUP_KEY, "kind": "Cleanup", "name": "Cleanup"})
                stored = json.loads(gui.SETTINGS_FILE.read_text(encoding="utf-8"))
                self.assertEqual(len(stored["rejected_suggestions"]), 1)
            finally:
                gui.SETTINGS_FILE = old_settings_file

    def test_rejected_suggestions_can_be_viewed_removed_and_cleared(self):
        with tempfile.TemporaryDirectory() as folder:
            settings_path = Path(folder) / "settings.json"
            settings_path.write_text(json.dumps({
                "owner": {"type": "app"},
                "negative_preferences": [{"entity": "fashion", "setting": "NOT_INTERESTED"}],
                "rejected_suggestions": [
                    {"key": "topic:neuroscience", "kind": "Topic", "name": "Neuroscience"},
                    {"key": "related:astronomy|sailing", "kind": "Related Topic",
                     "name": "Astronomy <-> Sailing"},
                    {"kind": "Genre", "name": "Documentary"},
                    "g1",
                ],
            }), encoding="utf-8")

            entries = gui.load_rejected_suggestions(settings_path)
            self.assertEqual([entry["key"] for entry in entries], [
                "g1", "genre:documentary", "related:astronomy|sailing", "topic:neuroscience",
            ])
            self.assertEqual(
                next(entry for entry in entries if entry["key"] == "genre:documentary")["kind"],
                "Genre",
            )

            removed = gui.remove_rejected_suggestions(
                ["topic:neuroscience", "genre:documentary", "missing"], settings_path,
            )
            self.assertEqual(removed, 2)
            stored = json.loads(settings_path.read_text(encoding="utf-8"))
            self.assertEqual([entry["key"] for entry in stored["rejected_suggestions"]], [
                "g1", "related:astronomy|sailing",
            ])
            self.assertEqual(stored["owner"], {"type": "app"})
            self.assertEqual(stored["negative_preferences"], [
                {"entity": "fashion", "setting": "NOT_INTERESTED"},
            ])

            remaining = gui.clear_rejected_suggestions(settings_path)
            self.assertEqual(remaining, 2)
            stored = json.loads(settings_path.read_text(encoding="utf-8"))
            self.assertEqual(stored["rejected_suggestions"], [])
            self.assertEqual(stored["owner"], {"type": "app"})
            self.assertEqual(gui.clear_rejected_suggestions(settings_path), 0)
            self.assertEqual(gui.remove_rejected_suggestions([], settings_path), 0)

    def test_negative_preferences_stop_a_generated_topic(self):
        nodes, rels = base_graph()
        nodes.append(node(2, ["Resource"], name="Fashion Trends.md", type="notes", description="fashion " * 300))
        settings = {**SETTINGS, "negative_preferences": [{"entity": "fashion", "setting": "NOT_INTERESTED"}]}
        proposal, _ = self.propose(nodes, rels, settings)
        self.assertEqual(proposal.new_nodes, [])
        self.assertIn("name matches a negative preference", proposal.report)

    def test_embeddings_are_cached_in_the_sidecar_table_and_survive_graph_saves(self):
        nodes, rels = base_graph()
        nodes += [
            node(2, ["Resource"], name="Sailing Basics.md", type="notes", description="Learn sailing basics."),
            node(3, ["Resource"], name="Sailing Knots.md", type="notes", description="A note about sailing knots."),
            node(4, ["Resource"], name="Sailing Guide", type="bookmark"),
        ]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "graph.db"
            storage.connect(path).close()
            first_embedder = FakeEmbedder()
            generate_topics.propose(
                nodes, rels, ONTOLOGY, SETTINGS, first_embedder,
                generate_topics.EmbeddingCache(path, first_embedder.name),
            )
            self.assertGreater(first_embedder.calls, 0)
            saved = storage.load_embedding_cache(path, first_embedder.name)
            self.assertTrue(saved)
            # saving graph data must not clear the cache
            storage.save_graph(path, [], [], ONTOLOGY)
            self.assertEqual(storage.load_embedding_cache(path, first_embedder.name), saved)
            # a second run with a fresh cache object and embedder uses only cached vectors
            second_embedder = FakeEmbedder()
            generate_topics.propose(
                nodes, rels, ONTOLOGY, SETTINGS, second_embedder,
                generate_topics.EmbeddingCache(path, second_embedder.name),
            )
            self.assertEqual(second_embedder.calls, 0)


if __name__ == "__main__":
    unittest.main()

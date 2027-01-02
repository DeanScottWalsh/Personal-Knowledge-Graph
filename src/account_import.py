"""Account-import batch contract and graph planning.

This module is the browser-independent half of the account importer. It defines
the versioned batch format that an extension or import file produces, validates
it, extends the ontology with the small number of properties and relationships
the importer needs, and plans how a batch changes the graph.

Planning never mutates the graph. ``apply_plan`` applies an already-reviewed plan
to the in-memory node and relationship lists used by the Data tab. Saving those
lists to SQLite remains the existing explicit database-save step. Nothing here
opens browser data, contacts a network service, or reads account pages.
"""

from __future__ import annotations

import copy
import re
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit

from ontology import (
    ITEM_TYPES,
    NodeType,
    Ontology,
    PropertyDef,
    RelationshipType,
    load_ontology,
    save_ontology,
)


SCHEMA_VERSION = 1
NETFLIX = "netflix"
AMAZON_UK = "amazon.co.uk"

RESOURCE_TYPES = ("movie", "series", "episode", "video", "productList")
RATING_VALUES = ("thumbsDown", "thumbsUp", "twoThumbsUp")
RATING_LABELS = {
    "thumbsDown": "Thumbs down",
    "thumbsUp": "Thumbs up",
    "twoThumbsUp": "Two thumbs up",
}
INTERACTION_KINDS = ("watched", "rated", "purchased")

IMPORTED_NODE_LABELS = ("Resource", "Item")
INTERACTION_TYPE = "INTERACTION"
PURCHASED_TYPE = "PURCHASED"
MEMBERSHIP_TYPE = "CONTAINS"
PART_OF_TYPE = "PART_OF"

ITEM_RESOURCE_TYPES = {item_type: "Item" for item_type in ITEM_TYPES}
RESOURCE_TYPE_MAP = {resource_type: "Resource" for resource_type in RESOURCE_TYPES}

# Each source has its own key prefixes and its own set of supported flows. A flow
# declares which resource types (and resulting node labels), interaction kinds and
# membership records it may carry. This is deliberately explicit: a malformed or
# unexpected flow fails before it can produce graph changes.
SOURCE_SPECS = {
    NETFLIX: {
        "prefixes": ("title",),
        "flows": {
            "netflix.viewing_history": {
                "resources": {
                    **{name: "Resource" for name in ("movie", "series", "episode", "video")},
                },
                "interactions": ("watched",),
                "memberships": False,
            },
            "netflix.ratings": {
                "resources": {
                    **{name: "Resource" for name in ("movie", "series", "video")},
                },
                "interactions": ("rated",),
                "memberships": False,
            },
        },
    },
    AMAZON_UK: {
        "prefixes": ("product", "list", "video"),
        "flows": {
            "amazon.orders": {
                "resources": dict(ITEM_RESOURCE_TYPES),
                "interactions": ("purchased",),
                "memberships": False,
            },
            "amazon.prime_video.watch_history": {
                "resources": {
                    **{name: "Resource" for name in ("movie", "series", "episode")},
                },
                "interactions": ("watched",),
                "memberships": False,
            },
            "amazon.lists": {
                "resources": {"productList": "Resource", **ITEM_RESOURCE_TYPES},
                "interactions": (),
                "memberships": True,
            },
        },
    },
}

FLOW_LABELS = {
    "netflix.viewing_history": "Netflix viewing history",
    "netflix.ratings": "Netflix ratings",
    "amazon.orders": "Amazon orders",
    "amazon.prime_video.watch_history": "Prime Video watch history",
    "amazon.lists": "Amazon product lists",
}

KEY_PATTERNS = {
    "product": re.compile(r"^product:[A-Z0-9]{10}$"),
    "list": re.compile(r"^list:[A-Za-z0-9_-]{1,80}$"),
    "video": re.compile(r"^video:[A-Za-z0-9_-]{1,100}$"),
    "title": re.compile(r"^title:[A-Za-z0-9_-]{1,60}$"),
}
FLOW_STATUSES = ("complete", "partial", "skipped", "failed")
BATCH_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,99}$")
DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")

MAX_FLOWS = 20
MAX_RECORDS_PER_FLOW = 50000
MAX_WARNINGS = 20
MAX_NAME = 500
MAX_URL = 2048
MAX_DESCRIPTION = 8000
MAX_PROFILE = 200
MAX_REASON = 500
MAX_WARNING = 500
MAX_COUNT = 1000000
MAX_GENRES = 12
MAX_GENRE_LENGTH = 80
MAX_CATEGORIES = 8
MAX_CATEGORY_LENGTH = 80

TOP_LEVEL_KEYS = ("schemaVersion", "batchId", "source", "collectedAt", "flows")
TOP_LEVEL_OPTIONAL_KEYS = ("context",)


class BatchValidationError(ValueError):
    """A batch does not conform to the versioned account-import contract."""


# ---------------------------------------------------------------------------
# Ontology additions


ACCOUNT_RESOURCE_PROPERTIES = (
    PropertyDef("source"),
    PropertyDef("sourceId"),
    PropertyDef("genres", "list"),
)
ACCOUNT_RESOURCE_TYPES = RESOURCE_TYPES  # movie, series, episode, video, productList
ACCOUNT_ITEM_PROPERTIES = (
    PropertyDef("source"),
    PropertyDef("sourceId"),
    PropertyDef("categories", "list"),
)
ACCOUNT_ITEM_PROPERTY_DEFS = (
    PropertyDef("name", required=True),
    PropertyDef("type", required=True, choices=ITEM_TYPES),
    PropertyDef("url"),
    PropertyDef("description"),
    PropertyDef("categories", "list"),
    PropertyDef("source"),
    PropertyDef("sourceId"),
)
ACCOUNT_PURCHASED_PROPERTIES = (
    PropertyDef("count", "int"),
    PropertyDef("first", "date"),
    PropertyDef("last", "date"),
)
ACCOUNT_TOPIC_LINK_PROPERTIES = (
    PropertyDef("strength", "float", required=True, low=0.0, high=100.0),
    PropertyDef("origin"),
)
DEFAULT_INTERACTION_KINDS = (
    "visit", "modified", "bookmarked", "watched", "liked", "purchased", "rated",
)
ACCOUNT_INTERACTION_PROPERTIES = (
    PropertyDef("count", "int"),
    PropertyDef("first", "date"),
    PropertyDef("last", "date"),
    PropertyDef("rating", choices=RATING_VALUES),
)
ACCOUNT_MEMBERSHIP_PROPERTIES = (
    PropertyDef("dateAdded", "date"),
    PropertyDef("quantity", "int"),
)


def _add_missing_properties(properties, extras):
    """Append property definitions whose names are not already present."""
    existing = {prop.name for prop in properties}
    additions = tuple(prop for prop in extras if prop.name not in existing)
    return tuple(properties) + additions


def _extend_choices(properties, property_name, choices):
    """Return properties with the named text property's choices extended."""
    updated = []
    for prop in properties:
        if prop.name == property_name and prop.choices:
            extras = tuple(choice for choice in choices if choice not in prop.choices)
            if extras:
                prop = PropertyDef(
                    prop.name, prop.type, prop.required, prop.low, prop.high,
                    prop.unit, tuple(prop.choices) + extras,
                )
        updated.append(prop)
    return tuple(updated)


def _adjust_choices(properties, property_name, added=(), removed=()):
    """Extend and/or remove choices on a named text property."""
    updated = []
    for prop in properties:
        if prop.name == property_name and prop.choices:
            choices = tuple(choice for choice in prop.choices if choice not in removed)
            for choice in added:
                if choice not in choices:
                    choices += (choice,)
            if choices != prop.choices:
                prop = PropertyDef(
                    prop.name, prop.type, prop.required, prop.low, prop.high,
                    prop.unit, choices,
                )
        updated.append(prop)
    return tuple(updated)


def ensure_account_import_ontology(ontology: Ontology) -> tuple[Ontology, bool]:
    """Return an ontology with the account-import model and whether it changed.

    Existing node types, relationship definitions, custom choices and property
    order are preserved. Missing additions are appended. Running the function a
    second time returns the same ontology and ``False``.
    """
    changed = False
    node_types = []

    for node_type in ontology.node_types:
        if node_type.name == "Resource":
            properties = node_type.properties
            type_prop = next((prop for prop in properties if prop.name == "type"), None)
            if type_prop is None:
                raise ValueError("The Resource node type has no 'type' property")
            if type_prop.choices:
                properties = _adjust_choices(
                    properties, "type", added=ACCOUNT_RESOURCE_TYPES, removed=("product",),
                )
            properties = _add_missing_properties(properties, ACCOUNT_RESOURCE_PROPERTIES)
            if properties != node_type.properties:
                changed = True
            node_types.append(NodeType(node_type.name, properties))
            continue
        if node_type.name == "Item":
            properties = node_type.properties
            type_prop = next((prop for prop in properties if prop.name == "type"), None)
            if type_prop is not None and type_prop.choices:
                properties = _adjust_choices(
                    properties, "type", added=ITEM_TYPES, removed=("food",),
                )
            properties = _add_missing_properties(properties, ACCOUNT_ITEM_PROPERTY_DEFS)
            if properties != node_type.properties:
                changed = True
            node_types.append(NodeType(node_type.name, properties))
            continue
        node_types.append(node_type)

    if not any(node_type.name == "Resource" for node_type in node_types):
        raise ValueError("The ontology has no Resource node type")
    if not any(node_type.name == "Item" for node_type in node_types):
        node_types.append(NodeType("Item", ACCOUNT_ITEM_PROPERTY_DEFS))
        changed = True

    relationships = []
    interaction_found = False
    membership_found = False
    item_membership_found = False
    part_of_found = False
    purchased_found = False
    item_topic_found = False
    item_genre_found = False

    for rel_type in ontology.relationship_types:
        name = rel_type.name
        if name == INTERACTION_TYPE and rel_type.source == "Person" and rel_type.target == "Resource":
            interaction_found = True
            properties = rel_type.properties
            kind_prop = next((prop for prop in properties if prop.name == "kind"), None)
            if kind_prop is None:
                properties = _add_missing_properties(
                    properties,
                    (PropertyDef("kind", choices=DEFAULT_INTERACTION_KINDS),),
                )
            else:
                properties = _extend_choices(
                    properties, "kind", ("watched", "purchased", "rated"),
                )
            properties = _add_missing_properties(properties, ACCOUNT_INTERACTION_PROPERTIES)
            if properties != rel_type.properties:
                changed = True
            relationships.append(
                RelationshipType(rel_type.name, rel_type.source, rel_type.target, properties)
            )
            continue

        if name == MEMBERSHIP_TYPE and rel_type.source == "Resource" and rel_type.target == "Resource":
            membership_found = True
            properties = _add_missing_properties(rel_type.properties, ACCOUNT_MEMBERSHIP_PROPERTIES)
            if properties != rel_type.properties:
                changed = True
            relationships.append(
                RelationshipType(rel_type.name, rel_type.source, rel_type.target, properties)
            )
            continue

        if name == MEMBERSHIP_TYPE and rel_type.source == "Resource" and rel_type.target == "Item":
            item_membership_found = True
            properties = _add_missing_properties(rel_type.properties, ACCOUNT_MEMBERSHIP_PROPERTIES)
            if properties != rel_type.properties:
                changed = True
            relationships.append(
                RelationshipType(rel_type.name, rel_type.source, rel_type.target, properties)
            )
            continue

        if name == PURCHASED_TYPE and rel_type.source == "Person" and rel_type.target == "Item":
            purchased_found = True
            properties = _add_missing_properties(rel_type.properties, ACCOUNT_PURCHASED_PROPERTIES)
            if properties != rel_type.properties:
                changed = True
            relationships.append(
                RelationshipType(rel_type.name, rel_type.source, rel_type.target, properties)
            )
            continue

        if name == "ABOUT" and rel_type.source == "Item" and rel_type.target == "Topic":
            item_topic_found = True
            properties = _add_missing_properties(rel_type.properties, ACCOUNT_TOPIC_LINK_PROPERTIES)
            if properties != rel_type.properties:
                changed = True
            relationships.append(
                RelationshipType(rel_type.name, rel_type.source, rel_type.target, properties)
            )
            continue

        if name == "BELONGS_TO" and rel_type.source == "Item" and rel_type.target == "Genre":
            item_genre_found = True
            properties = _add_missing_properties(rel_type.properties, ACCOUNT_TOPIC_LINK_PROPERTIES)
            if properties != rel_type.properties:
                changed = True
            relationships.append(
                RelationshipType(rel_type.name, rel_type.source, rel_type.target, properties)
            )
            continue

        if name == PART_OF_TYPE and rel_type.source == "Resource" and rel_type.target == "Resource":
            part_of_found = True
            relationships.append(rel_type)
            continue

        relationships.append(rel_type)

    if not interaction_found:
        relationships.append(RelationshipType(
            INTERACTION_TYPE, "Person", "Resource",
            (
                PropertyDef("date", "date"),
                PropertyDef("dateTime"),
                PropertyDef("kind", choices=DEFAULT_INTERACTION_KINDS),
            ) + ACCOUNT_INTERACTION_PROPERTIES,
        ))
        changed = True

    if not membership_found:
        relationships.append(RelationshipType(
            MEMBERSHIP_TYPE, "Resource", "Resource", ACCOUNT_MEMBERSHIP_PROPERTIES,
        ))
        changed = True

    if not item_membership_found:
        relationships.append(RelationshipType(
            MEMBERSHIP_TYPE, "Resource", "Item", ACCOUNT_MEMBERSHIP_PROPERTIES,
        ))
        changed = True

    if not purchased_found:
        relationships.append(RelationshipType(
            PURCHASED_TYPE, "Person", "Item", ACCOUNT_PURCHASED_PROPERTIES,
        ))
        changed = True

    if not part_of_found:
        relationships.append(RelationshipType(PART_OF_TYPE, "Resource", "Resource"))
        changed = True

    node_type_names = {node_type.name for node_type in node_types}
    if not item_topic_found and "Topic" in node_type_names:
        relationships.append(RelationshipType(
            "ABOUT", "Item", "Topic", ACCOUNT_TOPIC_LINK_PROPERTIES,
        ))
        changed = True

    if not item_genre_found and "Genre" in node_type_names:
        relationships.append(RelationshipType(
            "BELONGS_TO", "Item", "Genre", ACCOUNT_TOPIC_LINK_PROPERTIES,
        ))
        changed = True

    if not changed:
        return ontology, False
    upgraded = Ontology(tuple(node_types), tuple(relationships))
    upgraded.validate()
    return upgraded, True

def upgrade_ontology_file(path) -> bool:
    """Upgrade an ontology JSON file in place when needed."""
    ontology = load_ontology(path)
    upgraded, changed = ensure_account_import_ontology(ontology)
    if changed:
        upgraded.validate()
        save_ontology(upgraded, path)
    return changed


def migrate_legacy_product_nodes(nodes, relationships) -> dict:
    """Convert historical Resource(type='product') nodes to Item + PURCHASED.

    Earlier Phase 7 builds stored Amazon purchases as Resource nodes with
    INTERACTION kind='purchased'. This migration updates them in place while
    keeping names, provenance, URLs and dates. Unrelated nodes and relationships
    are untouched. Returns counts of migrated nodes and relationships.
    """
    migrated_ids = set()
    nodes_migrated = 0
    for node in nodes:
        labels = tuple(node.get("labels") or ())
        props = node.get("props") or {}
        if (
            "Resource" in labels
            and props.get("source") == AMAZON_UK
            and props.get("type") == "product"
        ):
            new_labels = tuple("Item" if label == "Resource" else label for label in labels)
            if "Item" not in new_labels:
                new_labels += ("Item",)
            node["labels"] = new_labels
            props["type"] = "other"
            node["props"] = props
            migrated_ids.add(node.get("id"))
            nodes_migrated += 1
        elif "Item" in labels and props.get("type") == "food":
            props["type"] = "grocery"
            node["props"] = props
            nodes_migrated += 1

    relationships_migrated = 0
    for rel in relationships:
        if (
            rel.get("type") == INTERACTION_TYPE
            and rel.get("target") in migrated_ids
            and (rel.get("props") or {}).get("kind") == "purchased"
        ):
            rel["type"] = PURCHASED_TYPE
            rel_props = dict(rel.get("props") or {})
            rel_props.pop("kind", None)
            rel["props"] = rel_props
            relationships_migrated += 1
    return {
        "nodesMigrated": nodes_migrated,
        "relationshipsMigrated": relationships_migrated,
    }


# ---------------------------------------------------------------------------
# Batch validation


def _fail(path, message):
    raise BatchValidationError(f"{path}: {message}")


def _require_object(value, path):
    if not isinstance(value, dict):
        _fail(path, "must be an object")


def _check_keys(value, path, required, optional=()):
    _require_object(value, path)
    required = set(required)
    allowed = required | set(optional)
    missing = sorted(required - set(value))
    if missing:
        _fail(path, f"missing required field(s): {', '.join(missing)}")
    extra = sorted(set(value) - allowed)
    if extra:
        _fail(path, f"unsupported field(s): {', '.join(extra)}")


def _optional_string(value, path, max_length, multiline=False):
    if value is None:
        return None
    if not isinstance(value, str):
        _fail(path, "must be text")
    value = value.strip()
    if not value:
        return None
    if "\x00" in value or (not multiline and any(ord(ch) < 32 for ch in value)):
        _fail(path, "contains a control character")
    if len(value) > max_length:
        _fail(path, f"is longer than {max_length} characters")
    return value


def _required_string(value, path, max_length, multiline=False):
    text = _optional_string(value, path, max_length, multiline=multiline)
    if text is None:
        _fail(path, "must not be empty")
    return text


def _date(value, path):
    if not isinstance(value, str) or not DATE_PATTERN.match(value):
        _fail(path, "must be a date in YYYY-MM-DD form")
    try:
        date.fromisoformat(value)
    except ValueError:
        _fail(path, "is not a real calendar date")
    return value


def _timestamp(value, path):
    if not isinstance(value, str) or not value.strip():
        _fail(path, "must be an ISO 8601 timestamp with a time zone")
    text = value.strip()
    candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        _fail(path, "must be an ISO 8601 timestamp with a time zone")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        _fail(path, "must include a time zone")
    return text


def _bounded_int(value, path, low=1, high=MAX_COUNT):
    if not isinstance(value, int) or isinstance(value, bool):
        _fail(path, "must be a whole number")
    if value < low or value > high:
        _fail(path, f"must be between {low} and {high}")
    return value


def _url(value, path):
    if value is None:
        return None
    if not isinstance(value, str):
        _fail(path, "must be text")
    text = value.strip()
    if not text:
        return None
    if len(text) > MAX_URL:
        _fail(path, f"is longer than {MAX_URL} characters")
    if any(ord(ch) < 33 for ch in text):
        _fail(path, "contains whitespace or a control character")
    parsed = urlsplit(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        _fail(path, "must be an http or https URL with a host")
    if parsed.username is not None or parsed.password is not None:
        _fail(path, "must not contain credentials")
    return text


def resource_key_prefix(key):
    """Return the namespace before ``:`` for a resource key."""
    return key.partition(":")[0] if isinstance(key, str) and ":" in key else ""


def _resource_key(value, source, path):
    if not isinstance(value, str) or not value.strip():
        _fail(path, "must be a non-empty resource key")
    key = value.strip()
    prefix = resource_key_prefix(key)
    if prefix not in SOURCE_SPECS[source]["prefixes"]:
        allowed = ", ".join(SOURCE_SPECS[source]["prefixes"])
        _fail(path, f"must use one of the key prefixes allowed for {source}: {allowed}")
    if not KEY_PATTERNS[prefix].match(key):
        _fail(path, f"is not a valid {prefix} key")
    return key


def _string_list(value, path, max_items, max_length):
    if value is None:
        return []
    if not isinstance(value, list):
        _fail(path, "must be a list")
    if len(value) > max_items:
        _fail(path, f"may contain at most {max_items} items")
    result = []
    for index, item in enumerate(value):
        item_path = f"{path}[{index}]"
        if not isinstance(item, str):
            _fail(item_path, "must be text")
        text = item.strip()
        if len(text) > max_length:
            _fail(item_path, f"is longer than {max_length} characters")
        if text:
            result.append(text)
    return result


def _record_list(flow, key, path):
    value = flow.get(key, [])
    if value is None:
        value = []
    if not isinstance(value, list):
        _fail(f"{path}.{key}", "must be a list")
    if len(value) > MAX_RECORDS_PER_FLOW:
        _fail(f"{path}.{key}", f"may contain at most {MAX_RECORDS_PER_FLOW} records")
    return value


def _validate_calendar_range(first, last, path):
    if first is not None and last is not None and first > last:
        _fail(path, "first date is after last date")


def _validate_flow_resource(raw, path, source, flow_spec, canonical):
    _check_keys(
        raw, path, ("key", "type", "name"),
        ("url", "description", "partOf", "genres", "categories"),
    )
    key = _resource_key(raw["key"], source, f"{path}.key")
    resource_type = raw.get("type")
    allowed_resources = flow_spec["resources"]
    all_types = RESOURCE_TYPES + ITEM_TYPES
    if resource_type not in all_types:
        _fail(f"{path}.type", f"must be one of: {', '.join(all_types)}")
    if resource_type not in allowed_resources:
        _fail(
            f"{path}.type",
            f"{resource_type!r} is not allowed in this flow "
            f"(allowed: {', '.join(allowed_resources)})",
        )
    node_label = allowed_resources[resource_type]
    name = _required_string(raw.get("name"), f"{path}.name", MAX_NAME)
    url = _url(raw.get("url"), f"{path}.url")
    description = _optional_string(
        raw.get("description"), f"{path}.description", MAX_DESCRIPTION, multiline=True,
    )
    part_of = raw.get("partOf")
    if part_of is not None:
        if node_label != "Resource":
            _fail(f"{path}.partOf", "is only allowed on Resource nodes")
        part_of = _resource_key(part_of, source, f"{path}.partOf")
        if resource_type != "episode":
            _fail(f"{path}.partOf", "is only allowed on an episode resource")
        if part_of == key:
            _fail(f"{path}.partOf", "an episode cannot be part of itself")

    raw_genres = raw.get("genres")
    if raw_genres is not None and node_label != "Resource" and raw_genres != []:
        _fail(f"{path}.genres", "is only allowed on Resource nodes")
    genres = (
        _string_list(raw_genres, f"{path}.genres", MAX_GENRES, MAX_GENRE_LENGTH)
        if node_label == "Resource" else []
    )
    if len(genres) != len(dict.fromkeys(genres)):
        _fail(f"{path}.genres", "must not contain duplicate labels")

    raw_categories = raw.get("categories")
    if raw_categories is not None and node_label != "Item" and raw_categories != []:
        _fail(f"{path}.categories", "is only allowed on Item nodes")
    categories = (
        _string_list(raw_categories, f"{path}.categories", MAX_CATEGORIES, MAX_CATEGORY_LENGTH)
        if node_label == "Item" else []
    )
    if len(categories) != len(dict.fromkeys(categories)):
        _fail(f"{path}.categories", "must not contain duplicate labels")

    record = {
        "key": key, "type": resource_type, "name": name,
        "url": url, "description": description, "partOf": part_of,
        "genres": genres, "categories": categories,
    }

    existing = canonical.get(key)
    if existing is None:
        canonical[key] = {"record": copy.deepcopy(record), "node": node_label, "path": path}
    else:
        if existing["node"] != node_label:
            _fail(f"{path}.type", f"conflicts with the earlier definition at {existing['path']}")
        for field in ("type", "name"):
            if existing["record"][field] != record[field]:
                _fail(f"{path}.{field}", f"conflicts with the earlier definition at {existing['path']}")
        for field in ("url", "description", "partOf"):
            old_value = existing["record"][field]
            new_value = record[field]
            if old_value is not None and new_value is not None and old_value != new_value:
                _fail(f"{path}.{field}", f"conflicts with the earlier definition at {existing['path']}")
            if old_value is None and new_value is not None:
                existing["record"][field] = new_value
        for field in ("genres", "categories"):
            old_values = existing["record"][field]
            new_values = record[field]
            if old_values and new_values and old_values != new_values:
                _fail(f"{path}.{field}", f"conflicts with the earlier definition at {existing['path']}")
            if not old_values and new_values:
                existing["record"][field] = list(new_values)
    return record

def _validate_interaction(raw, path, source, flow_spec, seen):
    _check_keys(raw, path, ("resource", "kind"), ("count", "first", "last", "date", "rating"))
    resource = _resource_key(raw["resource"], source, f"{path}.resource")
    kind = raw.get("kind")
    if kind not in INTERACTION_KINDS:
        _fail(f"{path}.kind", f"must be one of: {', '.join(INTERACTION_KINDS)}")
    if kind not in flow_spec["interactions"]:
        allowed = ", ".join(flow_spec["interactions"]) or "none"
        _fail(f"{path}.kind", f"{kind!r} is not allowed in this flow (allowed: {allowed})")

    pair = (resource, kind)
    if pair in seen:
        _fail(path, f"duplicates the {kind} interaction for {resource} at {seen[pair]}")
    seen[pair] = path

    if kind == "rated":
        if any(raw.get(field) is not None for field in ("count", "first", "last")):
            _fail(path, "a rated interaction may only carry rating and optional date")
        rating = raw.get("rating")
        if rating not in RATING_VALUES:
            _fail(f"{path}.rating", f"must be one of: {', '.join(RATING_VALUES)}")
        record = {"resource": resource, "kind": kind, "rating": rating}
        if raw.get("date") is not None:
            record["date"] = _date(raw["date"], f"{path}.date")
        return record

    if raw.get("date") is not None or raw.get("rating") is not None:
        _fail(path, f"a {kind} interaction may only carry count, first and last")
    count = _bounded_int(raw.get("count"), f"{path}.count")
    record = {"resource": resource, "kind": kind, "count": count}
    if raw.get("first") is not None:
        record["first"] = _date(raw["first"], f"{path}.first")
    if raw.get("last") is not None:
        record["last"] = _date(raw["last"], f"{path}.last")
    _validate_calendar_range(record.get("first"), record.get("last"), path)
    return record


def _validate_membership(raw, path, source, seen):
    _check_keys(raw, path, ("list", "item"), ("dateAdded", "quantity"))
    list_key = _resource_key(raw["list"], source, f"{path}.list")
    item_key = _resource_key(raw["item"], source, f"{path}.item")
    pair = (list_key, item_key)
    if pair in seen:
        _fail(path, f"duplicates the membership for {list_key} and {item_key} at {seen[pair]}")
    seen[pair] = path
    record = {"list": list_key, "item": item_key}
    if raw.get("dateAdded") is not None:
        record["dateAdded"] = _date(raw["dateAdded"], f"{path}.dateAdded")
    if raw.get("quantity") is not None:
        record["quantity"] = _bounded_int(raw["quantity"], f"{path}.quantity")
    return record


def validate_batch(batch) -> dict:
    """Validate and normalize a version-1 account-import batch.

    The input is never modified. A ``BatchValidationError`` (a ``ValueError``)
    names the offending field path. Unknown fields are rejected so adapters
    cannot accidentally pass sensitive page data such as prices, addresses,
    order numbers or session identifiers into the app.
    """
    _check_keys(batch, "batch", TOP_LEVEL_KEYS, TOP_LEVEL_OPTIONAL_KEYS)
    if batch.get("schemaVersion") != SCHEMA_VERSION or isinstance(batch.get("schemaVersion"), bool):
        _fail("batch.schemaVersion", f"must be {SCHEMA_VERSION}")
    batch_id = batch.get("batchId")
    if not isinstance(batch_id, str) or not BATCH_ID_PATTERN.match(batch_id):
        _fail("batch.batchId", "must be 8-100 characters of letters, digits, '.', '_', ':' or '-'")
    source = batch.get("source")
    if not isinstance(source, str) or source not in SOURCE_SPECS:
        _fail("batch.source", f"must be one of: {', '.join(SOURCE_SPECS)}")
    collected_at = _timestamp(batch.get("collectedAt"), "batch.collectedAt")

    context_raw = batch.get("context", {})
    if context_raw is None:
        context_raw = {}
    _check_keys(context_raw, "batch.context", (), ("profile",))
    context = {}
    profile = _optional_string(context_raw.get("profile"), "batch.context.profile", MAX_PROFILE)
    if profile is not None:
        context["profile"] = profile

    flows_raw = batch.get("flows")
    if not isinstance(flows_raw, list) or not flows_raw:
        _fail("batch.flows", "must be a non-empty list")
    if len(flows_raw) > MAX_FLOWS:
        _fail("batch.flows", f"may contain at most {MAX_FLOWS} flows")

    normalized_flows = []
    canonical = {}
    seen_flows = set()
    seen_interactions = {}
    seen_memberships = {}
    defined_types = SOURCE_SPECS[source]["flows"]

    for index, flow_raw in enumerate(flows_raw):
        path = f"batch.flows[{index}]"
        _check_keys(
            flow_raw, path, ("flow", "status"),
            ("stopReason", "warnings", "dateRange", "resources", "interactions", "memberships"),
        )
        flow_name = flow_raw.get("flow")
        if not isinstance(flow_name, str) or flow_name not in defined_types:
            _fail(f"{path}.flow", f"must be a flow supported for {source}: {', '.join(defined_types)}")
        if flow_name in seen_flows:
            _fail(f"{path}.flow", f"appears more than once in this batch")
        seen_flows.add(flow_name)
        flow_spec = defined_types[flow_name]

        status = flow_raw.get("status")
        if status not in FLOW_STATUSES:
            _fail(f"{path}.status", f"must be one of: {', '.join(FLOW_STATUSES)}")
        stop_reason = _optional_string(
            flow_raw.get("stopReason"), f"{path}.stopReason", MAX_REASON, multiline=True,
        )
        if status in ("partial", "failed") and stop_reason is None:
            _fail(f"{path}.stopReason", f"is required when status is {status}")
        warnings = _string_list(flow_raw.get("warnings"), f"{path}.warnings", MAX_WARNINGS, MAX_WARNING)

        date_range = None
        range_raw = flow_raw.get("dateRange")
        if range_raw is not None:
            _check_keys(range_raw, f"{path}.dateRange", ("first", "last"))
            first = _date(range_raw.get("first"), f"{path}.dateRange.first")
            last = _date(range_raw.get("last"), f"{path}.dateRange.last")
            _validate_calendar_range(first, last, f"{path}.dateRange")
            date_range = {"first": first, "last": last}

        resources_raw = _record_list(flow_raw, "resources", path)
        interactions_raw = _record_list(flow_raw, "interactions", path)
        memberships_raw = _record_list(flow_raw, "memberships", path)
        if status in ("skipped", "failed") and (resources_raw or interactions_raw or memberships_raw):
            _fail(path, f"a {status} flow must not contain records")
        if memberships_raw and not flow_spec["memberships"]:
            _fail(f"{path}.memberships", f"membership records are not allowed in {flow_name}")

        resources = [
            _validate_flow_resource(record, f"{path}.resources[{record_index}]", source, flow_spec, canonical)
            for record_index, record in enumerate(resources_raw)
        ]
        # Interactions and memberships may refer to a resource that is declared in
        # another (or a later) flow of the same batch. Their fields are checked here;
        # all key and type references are checked after every flow is known.
        interactions = [
            _validate_interaction(
                record, f"{path}.interactions[{record_index}]", source, flow_spec,
                seen_interactions,
            )
            for record_index, record in enumerate(interactions_raw)
        ]
        memberships = [
            _validate_membership(
                record, f"{path}.memberships[{record_index}]", source, seen_memberships,
            )
            for record_index, record in enumerate(memberships_raw)
        ]

        normalized_flows.append({
            "flow": flow_name, "status": status, "stopReason": stop_reason,
            "warnings": warnings, "dateRange": date_range,
            "resources": resources, "interactions": interactions, "memberships": memberships,
        })

    # Check references once every resource in the batch is known. A batch can put
    # the series stub after the episode that points to it in another flow.
    for flow_index, flow in enumerate(normalized_flows):
        for res_index, record in enumerate(flow["resources"]):
            if record["partOf"] is None:
                continue
            path = f"batch.flows[{flow_index}].resources[{res_index}].partOf"
            target = canonical.get(record["partOf"])
            if target is None:
                _fail(path, "must refer to a series resource declared in this batch")
            if target["node"] != "Resource" or target["record"]["type"] != "series":
                _fail(path, "must refer to a series resource")
        for int_index, record in enumerate(flow["interactions"]):
            path = f"batch.flows[{flow_index}].interactions[{int_index}].resource"
            target = canonical.get(record["resource"])
            if target is None:
                _fail(path, "must refer to a resource declared in this batch")
            target_record = target["record"]
            if record["kind"] == "purchased":
                if target["node"] != "Item":
                    _fail(path, "a purchased interaction must target an Item node")
            else:
                allowed_targets = {
                    "watched": ("movie", "series", "episode", "video"),
                    "rated": ("movie", "series", "video"),
                }[record["kind"]]
                target_type = target_record["type"]
                if target["node"] != "Resource" or target_type not in allowed_targets:
                    _fail(
                        path,
                        f"a {record['kind']} interaction cannot target {target_type!r} resources "
                        f"(allowed: {', '.join(allowed_targets)})",
                    )
        for mem_index, record in enumerate(flow["memberships"]):
            path = f"batch.flows[{flow_index}].memberships[{mem_index}]"
            list_resource = canonical.get(record["list"])
            item_resource = canonical.get(record["item"])
            if list_resource is None:
                _fail(f"{path}.list", "must refer to a list resource declared in this batch")
            if item_resource is None:
                _fail(f"{path}.item", "must refer to an Item declared in this batch")
            if list_resource["node"] != "Resource" or list_resource["record"]["type"] != "productList":
                _fail(f"{path}.list", "must refer to a productList resource")
            if item_resource["node"] != "Item":
                _fail(f"{path}.item", "must refer to an Item node")

    return {
        "schemaVersion": SCHEMA_VERSION,
        "batchId": batch_id,
        "source": source,
        "collectedAt": collected_at,
        "context": context,
        "flows": normalized_flows,
    }


# ---------------------------------------------------------------------------
# Planning


def _collect_resource_definitions(batch):
    """Merge the resource declarations of all flows into one keyed definition."""
    merged = {}
    flows = SOURCE_SPECS[batch["source"]]["flows"]
    for flow in batch["flows"]:
        resource_labels = flows[flow["flow"]]["resources"]
        for record in flow["resources"]:
            node_label = resource_labels[record["type"]]
            existing = merged.get(record["key"])
            if existing is None:
                entry = copy.deepcopy(record)
                entry["node"] = node_label
                merged[record["key"]] = entry
                continue
            for field in ("url", "description", "partOf"):
                if existing[field] is None and record[field] is not None:
                    existing[field] = record[field]
            for field in ("genres", "categories"):
                if not existing.get(field) and record.get(field):
                    existing[field] = list(record[field])
    return merged


def _existing_resources_by_source_id(nodes, source):
    index = {}
    for node in nodes:
        labels = node.get("labels", ())
        if not any(label in labels for label in IMPORTED_NODE_LABELS):
            continue
        props = node.get("props") or {}
        if props.get("source") != source:
            continue
        source_id = props.get("sourceId")
        if not isinstance(source_id, str) or not source_id.strip():
            continue
        if source_id in index:
            raise ValueError(
                f"Two imported nodes already use source {source!r} and sourceId {source_id!r}; "
                "resolve the duplicate before importing."
            )
        index[source_id] = node
    return index


def _person_node(nodes, person_id):
    if not isinstance(person_id, str) or not person_id:
        raise ValueError("Choose a Person for the account data before planning interactions.")
    person = next((node for node in nodes if node.get("id") == person_id), None)
    if person is None:
        raise ValueError(f"The chosen Person {person_id!r} is not in the graph.")
    if "Person" not in person.get("labels", ()):
        raise ValueError(f"Node {person_id!r} is not a Person.")
    return person


def _add_relationship_change(target_list, kind, rel_type, props, **refs):
    change = {"operation": "add", "kind": kind, "type": rel_type}
    change.update(refs)
    change["props"] = copy.deepcopy(props)
    target_list.append(change)


def _update_or_unchanged_relationships(
    bucket_update, bucket_unchanged, kind, rel_type, matching, desired_props, **refs
):
    """Compare the first matching existing relationship with desired properties."""
    if not matching:
        return False
    existing = matching[0]
    before = copy.deepcopy(existing.get("props") or {})
    after = copy.deepcopy(before)
    for name, value in desired_props.items():
        if after.get(name) != value:
            after[name] = value
    base = {"kind": kind, "type": rel_type}
    base.update(refs)
    if after != before:
        change = {"operation": "update", **base, "before": before, "after": after}
        bucket_update.append(change)
    else:
        bucket_unchanged.append({"operation": "unchanged", **base, "props": before})
    return True


def plan_import(nodes, relationships, batch, person_id=None) -> dict:
    """Return a deterministic, non-mutating import plan for a validated batch.

    ``person_id`` is the Person used as the source of interaction/purchase edges.
    It is required when the batch contains interactions; a lists-only batch does
    not need one. The graph lists are only read. Pass the returned plan to
    ``apply_plan`` after review.
    """
    batch = validate_batch(batch)
    source = batch["source"]
    resource_defs = _collect_resource_definitions(batch)
    existing = _existing_resources_by_source_id(nodes, source)
    nodes_by_id = {node.get("id"): node for node in nodes}
    warnings = []

    interaction_records = [
        record for flow in batch["flows"] for record in flow["interactions"]
    ]
    if interaction_records:
        _person_node(nodes, person_id)

    nodes_add, nodes_update, nodes_unchanged = [], [], []
    key_to_existing_id = {}

    for key, definition in resource_defs.items():
        node_label = definition["node"]
        current = existing.get(key)
        desired = {
            "source": source,
            "sourceId": key,
            "type": definition["type"],
            "name": definition["name"],
        }
        if definition["url"] is not None:
            desired["url"] = definition["url"]
        if definition["description"] is not None:
            desired["description"] = definition["description"]
        if node_label == "Resource":
            if definition.get("genres"):
                desired["genres"] = list(definition["genres"])
        elif node_label == "Item":
            categories = list(definition.get("categories") or [])
            if categories and current is not None:
                old_categories = (current.get("props") or {}).get("categories")
                if isinstance(old_categories, list):
                    extras = [
                        category for category in old_categories[len(categories):]
                        if isinstance(category, str) and category not in categories
                    ]
                    categories.extend(extras)
            if categories:
                desired["categories"] = categories
            if definition["type"] == "other" and current is not None:
                old_type = (current.get("props") or {}).get("type")
                if old_type in ITEM_TYPES and old_type != "other":
                    desired["type"] = old_type

        if current is None:
            nodes_add.append({"key": key, "labels": [node_label], "props": desired})
            continue

        key_to_existing_id[key] = current["id"]
        before = copy.deepcopy(current.get("props") or {})
        after = copy.deepcopy(before)
        for name, value in desired.items():
            if after.get(name) != value:
                after[name] = value
        if after != before:
            nodes_update.append({
                "key": key, "id": current["id"],
                "labels": tuple(current.get("labels", (node_label,))),
                "before": before, "after": after,
            })
        else:
            nodes_unchanged.append({"key": key, "id": current["id"]})
    relationship_add, relationship_update, relationship_unchanged = [], [], []

    # Interactions are aggregated by (Person, resource key, kind). An existing
    # edge of that shape is updated in place; extra fields such as dateTime are kept.
    for record in interaction_records:
        key = record["resource"]
        target_id = key_to_existing_id.get(key)
        node_label = resource_defs[key]["node"]
        relation_type = (
            PURCHASED_TYPE if node_label == "Item" and record["kind"] == "purchased"
            else INTERACTION_TYPE
        )
        if relation_type == PURCHASED_TYPE:
            desired = {}
            for field in ("count", "first", "last"):
                if field in record:
                    desired[field] = record[field]
        else:
            desired = {"kind": record["kind"]}
            for field in ("count", "first", "last", "date", "rating"):
                if field in record:
                    desired[field] = record[field]
        matching = []
        if target_id is not None:
            if relation_type == PURCHASED_TYPE:
                matching = [
                    rel for rel in relationships
                    if rel.get("type") == PURCHASED_TYPE
                    and rel.get("source") == person_id
                    and rel.get("target") == target_id
                ]
            else:
                kind = record["kind"]
                matching = [
                    rel for rel in relationships
                    if rel.get("type") == INTERACTION_TYPE
                    and rel.get("source") == person_id
                    and rel.get("target") == target_id
                    and (rel.get("props") or {}).get("kind") == kind
                ]
            if len(matching) > 1:
                if relation_type == PURCHASED_TYPE:
                    warnings.append(
                        f"Multiple purchased links already exist between {person_id} and {key}; "
                        "the first one was used."
                    )
                else:
                    warnings.append(
                        f"Multiple {record['kind']} interactions already exist between "
                        f"{person_id} and {key}; the first one was used."
                    )
        refs = {"person": person_id, "target_key": key}
        change_kind = "purchase" if relation_type == PURCHASED_TYPE else "interaction"
        if matching:
            _update_or_unchanged_relationships(
                relationship_update, relationship_unchanged, change_kind,
                relation_type, matching, desired, **refs,
            )
        else:
            _add_relationship_change(
                relationship_add, change_kind, relation_type, desired, **refs,
            )
    # List memberships. The complete-list absence check below is separate because
    # an absent membership must never be applied unless the caller asks for it.
    membership_records = [
        record for flow in batch["flows"] for record in flow["memberships"]
    ]
    for record in membership_records:
        list_key = record["list"]
        item_key = record["item"]
        list_id = key_to_existing_id.get(list_key)
        item_id = key_to_existing_id.get(item_key)
        desired = {}
        if "dateAdded" in record:
            desired["dateAdded"] = record["dateAdded"]
        if "quantity" in record:
            desired["quantity"] = record["quantity"]
        matching = []
        if list_id is not None and item_id is not None:
            matching = [
                rel for rel in relationships
                if rel.get("type") == MEMBERSHIP_TYPE
                and rel.get("source") == list_id
                and rel.get("target") == item_id
            ]
            if len(matching) > 1:
                warnings.append(
                    f"Multiple CONTAINS links already exist from {list_key} to {item_key}; "
                    "the first one was used."
                )
        refs = {"source_key": list_key, "target_key": item_key}
        if matching:
            _update_or_unchanged_relationships(
                relationship_update, relationship_unchanged, "membership",
                MEMBERSHIP_TYPE, matching, desired, **refs,
            )
        else:
            _add_relationship_change(
                relationship_add, "membership", MEMBERSHIP_TYPE, desired, **refs,
            )

    # Episode -> series links.
    for key, definition in resource_defs.items():
        parent_key = definition["partOf"]
        if parent_key is None:
            continue
        series_id = key_to_existing_id.get(parent_key)
        episode_id = key_to_existing_id.get(key)
        desired = {}
        existing_parent_links = []
        if episode_id is not None:
            existing_parent_links = [
                rel for rel in relationships
                if rel.get("type") == PART_OF_TYPE
                and rel.get("source") == episode_id
                and "Resource" in nodes_by_id.get(rel.get("target"), {}).get("labels", ())
            ]
        matching = [rel for rel in existing_parent_links if rel.get("target") == series_id]
        other_parents = [rel for rel in existing_parent_links if rel.get("target") != series_id]
        if other_parents:
            warnings.append(
                f"{key} already has a PART_OF link to another series; a second link was added."
            )
        refs = {"source_key": key, "target_key": parent_key}
        if matching:
            _update_or_unchanged_relationships(
                relationship_update, relationship_unchanged, "partOf",
                PART_OF_TYPE, matching, desired, **refs,
            )
        else:
            _add_relationship_change(
                relationship_add, "partOf", PART_OF_TYPE, desired, **refs,
            )

    # Lists reported by a *complete* amazon.lists flow are snapshots. Anything
    # previously imported as a product membership of that list but absent from
    # the snapshot is reported as no longer present. It is not removed by planning
    # or by apply_plan unless the caller explicitly opts in.
    desired_memberships_by_list = {}
    for record in membership_records:
        desired_memberships_by_list.setdefault(record["list"], set()).add(record["item"])
    complete_lists = set()
    for flow in batch["flows"]:
        if flow["flow"] != "amazon.lists" or flow["status"] != "complete":
            continue
        for record in flow["resources"]:
            if record["type"] == "productList":
                complete_lists.add(record["key"])
    absent_memberships = []
    seen_absent = set()
    for list_key in sorted(complete_lists):
        list_node = existing.get(list_key)
        if list_node is None:
            continue
        list_id = list_node["id"]
        desired_items = desired_memberships_by_list.get(list_key, set())
        for rel in relationships:
            if rel.get("type") != MEMBERSHIP_TYPE or rel.get("source") != list_id:
                continue
            target = nodes_by_id.get(rel.get("target"))
            if target is None or "Item" not in target.get("labels", ()):
                continue
            props = target.get("props") or {}
            target_key = props.get("sourceId")
            if props.get("source") != source or not isinstance(target_key, str):
                continue
            if not target_key.startswith("product:"):
                continue
            if target_key in desired_items or (list_key, target_key) in seen_absent:
                continue
            seen_absent.add((list_key, target_key))
            absent_memberships.append({
                "list_key": list_key,
                "list_id": list_id,
                "item_key": target_key,
                "item_id": target.get("id"),
                "name": props.get("name") or target_key,
            })

    flow_summaries = []
    for flow in batch["flows"]:
        flow_summaries.append({
            "flow": flow["flow"],
            "status": flow["status"],
            "stopReason": flow["stopReason"],
            "warnings": list(flow["warnings"]),
            "dateRange": copy.deepcopy(flow["dateRange"]),
            "recordCount": (
                len(flow["resources"]) + len(flow["interactions"]) + len(flow["memberships"])
            ),
        })

    return {
        "schemaVersion": SCHEMA_VERSION,
        "batchId": batch["batchId"],
        "source": source,
        "collectedAt": batch["collectedAt"],
        "context": dict(batch["context"]),
        "flows": flow_summaries,
        "nodes": {
            "add": nodes_add, "update": nodes_update, "unchanged": nodes_unchanged,
        },
        "relationships": {
            "add": relationship_add, "update": relationship_update,
            "unchanged": relationship_unchanged,
        },
        "absentMemberships": absent_memberships,
        "warnings": warnings,
        "summary": {
            "nodesAdded": len(nodes_add),
            "nodesUpdated": len(nodes_update),
            "nodesUnchanged": len(nodes_unchanged),
            "relationshipsAdded": len(relationship_add),
            "relationshipsUpdated": len(relationship_update),
            "relationshipsUnchanged": len(relationship_unchanged),
            "absentMemberships": len(absent_memberships),
        },
    }


# ---------------------------------------------------------------------------
# Applying a reviewed plan


def _resolve_source(changes, key_to_id):
    if "person" in changes:
        return changes["person"]
    source_key = changes.get("source_key")
    if source_key not in key_to_id:
        raise ValueError(f"Plan refers to an unknown resource {source_key!r}.")
    return key_to_id[source_key]


def _resolve_target(changes, key_to_id):
    target_key = changes.get("target_key")
    if target_key not in key_to_id:
        raise ValueError(f"Plan refers to an unknown resource {target_key!r}.")
    return key_to_id[target_key]


def _matching_plan_relationship(relationships, changes, key_to_id):
    source_id = _resolve_source(changes, key_to_id)
    target_id = _resolve_target(changes, key_to_id)
    rel_type = changes["type"]
    kind = (changes.get("before") or {}).get("kind")
    for rel in relationships:
        if rel.get("source") == source_id and rel.get("type") == rel_type and rel.get("target") == target_id:
            if rel_type == INTERACTION_TYPE and (rel.get("props") or {}).get("kind") != kind:
                continue
            return rel
    return None


def apply_plan(
    nodes, relationships, next_id, plan, *, remove_absent_memberships=False,
) -> dict:
    """Apply a reviewed plan to the in-memory Data-tab graph.

    The plan is not changed. New nodes receive ``n<next_id>`` identifiers in the
    same style as the rest of the app. Existing extra properties are preserved by
    replacing only the properties recorded in the plan. When
    ``remove_absent_memberships`` is true, only the CONTAINS links listed in the
    plan's ``absentMemberships`` are removed; unrelated links are left alone.
    """
    key_to_id = {}
    for bucket in plan["nodes"].values():
        for change in bucket:
            if change.get("id") is not None:
                key_to_id[change["key"]] = change["id"]

    nodes_added = 0
    for change in plan["nodes"]["add"]:
        node_id = f"n{next_id}"
        next_id += 1
        nodes.append({
            "id": node_id,
            "labels": tuple(change["labels"]),
            "props": copy.deepcopy(change["props"]),
        })
        key_to_id[change["key"]] = node_id
        nodes_added += 1

    nodes_updated = 0
    nodes_by_id = {node.get("id"): node for node in nodes}
    for change in plan["nodes"]["update"]:
        node = nodes_by_id.get(change["id"])
        if node is None:
            raise ValueError(f"Plan refers to a node that is no longer present: {change['id']}")
        node["props"] = copy.deepcopy(change["after"])
        nodes_updated += 1

    relationships_added = 0
    for change in plan["relationships"]["add"]:
        relationships.append({
            "source": _resolve_source(change, key_to_id),
            "type": change["type"],
            "target": _resolve_target(change, key_to_id),
            "props": copy.deepcopy(change["props"]),
        })
        relationships_added += 1

    relationships_updated = 0
    for change in plan["relationships"]["update"]:
        existing = _matching_plan_relationship(relationships, change, key_to_id)
        if existing is None:
            raise ValueError(
                f"Plan refers to a relationship that is no longer present: {change['type']}"
            )
        existing["props"] = copy.deepcopy(change["after"])
        relationships_updated += 1

    memberships_removed = 0
    if remove_absent_memberships and plan["absentMemberships"]:
        absent = {(item["list_id"], item["item_id"]) for item in plan["absentMemberships"]}
        kept = []
        for rel in relationships:
            if rel.get("type") == MEMBERSHIP_TYPE and (rel.get("source"), rel.get("target")) in absent:
                memberships_removed += 1
            else:
                kept.append(rel)
        relationships[:] = kept

    return {
        "nodesAdded": nodes_added,
        "nodesUpdated": nodes_updated,
        "relationshipsAdded": relationships_added,
        "relationshipsUpdated": relationships_updated,
        "membershipsRemoved": memberships_removed,
        "nextId": next_id,
    }

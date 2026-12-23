import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS node (
    id INTEGER PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS node_label (
    node_id INTEGER NOT NULL REFERENCES node(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    UNIQUE (node_id, label)
);

CREATE TABLE IF NOT EXISTS node_property (
    node_id INTEGER NOT NULL REFERENCES node(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    value TEXT NOT NULL,
    value_num REAL,
    value_date TEXT,
    UNIQUE (node_id, name)
);

CREATE TABLE IF NOT EXISTS relationship (
    id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES node(id) ON DELETE CASCADE,
    type TEXT NOT NULL,
    target_id INTEGER NOT NULL REFERENCES node(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS relationship_property (
    relationship_id INTEGER NOT NULL REFERENCES relationship(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    value TEXT NOT NULL,
    value_num REAL,
    value_date TEXT,
    UNIQUE (relationship_id, name)
);

CREATE INDEX IF NOT EXISTS node_label_label ON node_label (label);
CREATE INDEX IF NOT EXISTS node_property_name ON node_property (name, value);
CREATE INDEX IF NOT EXISTS relationship_source ON relationship (source_id, type);
CREATE INDEX IF NOT EXISTS relationship_target ON relationship (target_id, type);
"""

TABLES = ("relationship_property", "relationship", "node_property", "node_label", "node")
# Columns added after the first version of the schema, added to existing files on open.
ADDED_COLUMNS = {"value_num": "REAL", "value_date": "TEXT"}
PROPERTY_TABLES = ("node_property", "relationship_property")


def connect(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.executescript(SCHEMA)
    for table in PROPERTY_TABLES:
        present = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        for column, kind in ADDED_COLUMNS.items():
            if column not in present:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    connection.execute("CREATE INDEX IF NOT EXISTS node_property_num ON node_property (name, value_num)")
    connection.execute("CREATE INDEX IF NOT EXISTS node_property_date ON node_property (name, value_date)")
    connection.commit()
    return connection


def property_type(ontology, labels, name):
    for label in labels:
        try:
            node_type = ontology.node_type(label)
        except KeyError:
            continue
        for prop in node_type.properties:
            if prop.name == name:
                return prop.type
    return "str"


def relationship_property_type(ontology, rel_type, labels, name):
    for rt in ontology.relationship_types:
        if rt.name == rel_type and rt.source in labels:
            for prop in rt.properties:
                if prop.name == name:
                    return prop.type
    return "str"


def encode(value, prop_type):
    if prop_type == "list":
        return json.dumps(value)
    return str(value)


def typed_columns(value, prop_type):
    """Return (value_num, value_date) for a value of the given type."""
    if prop_type in ("int", "float"):
        try:
            return float(value), None
        except (TypeError, ValueError):
            return None, None
    if prop_type == "date":
        text = str(value)
        return None, text
    return None, None


def decode(text, prop_type, number=None):
    """Return the value in its typed form; text is kept as it is when it does not fit the type."""
    if prop_type == "list":
        try:
            return json.loads(text)
        except ValueError:
            return [text]
    if prop_type in ("int", "float"):
        if number is not None:
            return int(number) if prop_type == "int" else float(number)
        try:
            return int(text) if prop_type == "int" else float(text)
        except ValueError:
            return text
    return text


def save_graph(path, nodes, relationships, ontology):
    """Replace everything in the database file with the given nodes and relationships."""
    connection = connect(path)
    try:
        with connection:
            for table in TABLES:
                connection.execute(f"DELETE FROM {table}")
            row_ids = {}
            node_labels = {}
            for node in nodes:
                cursor = connection.execute("INSERT INTO node DEFAULT VALUES")
                row_id = cursor.lastrowid
                row_ids[node["id"]] = row_id
                node_labels[node["id"]] = node["labels"]
                for label in node["labels"]:
                    connection.execute(
                        "INSERT INTO node_label (node_id, label) VALUES (?, ?)", (row_id, label)
                    )
                for name, value in node["props"].items():
                    prop_type = property_type(ontology, node["labels"], name)
                    number, dated = typed_columns(value, prop_type)
                    connection.execute(
                        "INSERT INTO node_property (node_id, name, value, value_num, value_date) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (row_id, name, encode(value, prop_type), number, dated),
                    )
            for rel in relationships:
                if rel["source"] not in row_ids or rel["target"] not in row_ids:
                    continue
                cursor = connection.execute(
                    "INSERT INTO relationship (source_id, type, target_id) VALUES (?, ?, ?)",
                    (row_ids[rel["source"]], rel["type"], row_ids[rel["target"]]),
                )
                rel_id = cursor.lastrowid
                source_labels = node_labels[rel["source"]]
                for name, value in rel["props"].items():
                    prop_type = relationship_property_type(ontology, rel["type"], source_labels, name)
                    number, dated = typed_columns(value, prop_type)
                    connection.execute(
                        "INSERT INTO relationship_property "
                        "(relationship_id, name, value, value_num, value_date) VALUES (?, ?, ?, ?, ?)",
                        (rel_id, name, encode(value, prop_type), number, dated),
                    )
    finally:
        connection.close()


def load_graph(path, ontology):
    """Return (nodes, relationships) read from the database file."""
    connection = connect(path)
    try:
        nodes = []
        for (row_id,) in connection.execute("SELECT id FROM node ORDER BY id"):
            labels = tuple(
                row[0]
                for row in connection.execute(
                    "SELECT label FROM node_label WHERE node_id = ? ORDER BY rowid", (row_id,)
                )
            )
            props = {}
            for name, value, number, _ in connection.execute(
                "SELECT name, value, value_num, value_date FROM node_property WHERE node_id = ? ORDER BY rowid",
                (row_id,),
            ):
                props[name] = decode(value, property_type(ontology, labels, name), number)
            nodes.append({"id": f"n{row_id}", "labels": labels, "props": props})
        session_ids = {}
        labels_by_id = {}
        for node in nodes:
            row_id = int(node["id"][1:])
            session_ids[row_id] = node["id"]
            labels_by_id[row_id] = node["labels"]
        relationships = []
        for rel_id, source_id, rel_type, target_id in connection.execute(
            "SELECT id, source_id, type, target_id FROM relationship ORDER BY id"
        ):
            source_labels = labels_by_id.get(source_id, ())
            props = {}
            for name, value, number, _ in connection.execute(
                "SELECT name, value, value_num, value_date FROM relationship_property WHERE relationship_id = ?",
                (rel_id,),
            ):
                props[name] = decode(
                    value, relationship_property_type(ontology, rel_type, source_labels, name), number
                )
            relationships.append(
                {
                    "source": session_ids.get(source_id),
                    "type": rel_type,
                    "target": session_ids.get(target_id),
                    "props": props,
                }
            )
        relationships = [r for r in relationships if r["source"] and r["target"]]
        return nodes, relationships
    finally:
        connection.close()

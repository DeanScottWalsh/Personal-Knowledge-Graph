import json
import sqlite3
import struct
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

-- Sidecar cache for local topic/genre generation. Not part of the graph data and
-- deliberately left out of TABLES so save_graph never clears it. Keyed by a hash of
-- the normalised text so node renumbering on save does not invalidate it.
CREATE TABLE IF NOT EXISTS embedding_cache (
    text_hash TEXT NOT NULL,
    model TEXT NOT NULL,
    vector BLOB NOT NULL,
    PRIMARY KEY (text_hash, model)
);
"""

SEARCH_INDEX = "CREATE VIRTUAL TABLE IF NOT EXISTS search_index USING fts5(node_id UNINDEXED, title, text)"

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
    try:
        connection.execute(SEARCH_INDEX)
    except sqlite3.OperationalError:
        pass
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


def update_search_index(connection, nodes, ontology, row_ids):
    """Rebuild the FTS search index from the given nodes; silently skips when FTS5 is missing."""
    try:
        connection.execute("DELETE FROM search_index")
    except sqlite3.OperationalError:
        return
    rows = []
    for node in nodes:
        title = ""
        text_parts = []
        for name, value in node["props"].items():
            text = encode(value, property_type(ontology, node["labels"], name))
            if name in ("name", "is") and not title:
                title = text
            else:
                text_parts.append(text)
        rows.append((row_ids[node["id"]], title, " ".join(text_parts)))
    connection.executemany(
        "INSERT INTO search_index (node_id, title, text) VALUES (?, ?, ?)", rows
    )


def save_graph(path, nodes, relationships, ontology):
    """Replace everything in the database file with the given nodes and relationships."""
    connection = connect(path)
    try:
        with connection:
            for table in TABLES:
                connection.execute(f"DELETE FROM {table}")
            row_ids = {}
            node_labels = {}
            label_rows = []
            prop_rows = []
            for position, node in enumerate(nodes, start=1):
                row_ids[node["id"]] = position
                node_labels[node["id"]] = node["labels"]
                for label in node["labels"]:
                    label_rows.append((position, label))
                for name, value in node["props"].items():
                    prop_type = property_type(ontology, node["labels"], name)
                    number, dated = typed_columns(value, prop_type)
                    prop_rows.append((position, name, encode(value, prop_type), number, dated))
            connection.executemany(
                "INSERT INTO node (id) VALUES (?)", ((i,) for i in range(1, len(nodes) + 1))
            )
            connection.executemany(
                "INSERT INTO node_label (node_id, label) VALUES (?, ?)", label_rows
            )
            connection.executemany(
                "INSERT INTO node_property (node_id, name, value, value_num, value_date) "
                "VALUES (?, ?, ?, ?, ?)",
                prop_rows,
            )
            rel_rows = []
            rel_prop_rows = []
            rel_id = 0
            for rel in relationships:
                if rel["source"] not in row_ids or rel["target"] not in row_ids:
                    continue
                rel_id += 1
                rel_rows.append((rel_id, row_ids[rel["source"]], rel["type"], row_ids[rel["target"]]))
                source_labels = node_labels[rel["source"]]
                for name, value in rel["props"].items():
                    prop_type = relationship_property_type(ontology, rel["type"], source_labels, name)
                    number, dated = typed_columns(value, prop_type)
                    rel_prop_rows.append((rel_id, name, encode(value, prop_type), number, dated))
            connection.executemany(
                "INSERT INTO relationship (id, source_id, type, target_id) VALUES (?, ?, ?, ?)",
                rel_rows,
            )
            connection.executemany(
                "INSERT INTO relationship_property "
                "(relationship_id, name, value, value_num, value_date) VALUES (?, ?, ?, ?, ?)",
                rel_prop_rows,
            )
            update_search_index(connection, nodes, ontology, row_ids)
    finally:
        connection.close()


def _pack_vector(vector):
    return struct.pack(f"<{len(vector)}f", *(float(value) for value in vector))


def _unpack_vector(blob):
    return list(struct.unpack(f"<{len(blob) // 4}f", blob))


def load_embedding_cache(path, model):
    """Return {text_hash: vector} cached for the model, or {} when unavailable."""
    connection = connect(path)
    try:
        rows = connection.execute(
            "SELECT text_hash, vector FROM embedding_cache WHERE model = ?", (model,)
        ).fetchall()
    finally:
        connection.close()
    vectors = {}
    for text_hash, blob in rows:
        try:
            vectors[text_hash] = _unpack_vector(blob)
        except (struct.error, TypeError):
            continue
    return vectors


def save_embedding_cache(path, model, entries):
    """Store {text_hash: vector} for the model, replacing existing rows."""
    if not entries:
        return
    connection = connect(path)
    try:
        with connection:
            connection.executemany(
                "INSERT OR REPLACE INTO embedding_cache (text_hash, model, vector) VALUES (?, ?, ?)",
                [(text_hash, model, _pack_vector(vector)) for text_hash, vector in entries.items()],
            )
    finally:
        connection.close()


def search(path, query, limit=50):
    """Return node ids matching the query in the FTS search index."""
    words = [word.replace('"', '""') for word in query.split()]
    if not words:
        return []
    match = " ".join(f'"{word}"' for word in words)
    connection = connect(path)
    try:
        return [
            f"n{row[0]}"
            for row in connection.execute(
                "SELECT node_id FROM search_index WHERE search_index MATCH ? ORDER BY rank LIMIT ?",
                (match, limit),
            )
        ]
    except sqlite3.OperationalError as error:
        raise ValueError(f"search is unavailable: {error}") from None
    finally:
        connection.close()


def load_persons(path, ontology):
    """Return only Person nodes from the database (skips loading relationships)."""
    connection = connect(path)
    try:
        nodes = []
        for (row_id,) in connection.execute(
            "SELECT n.id FROM node n JOIN node_label l ON l.node_id = n.id "
            "WHERE l.label = 'Person' GROUP BY n.id ORDER BY n.id"
        ):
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
        return nodes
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
        # Legacy databases represented YouTube channels with a Channel node label;
        # if the ontology no longer defines that label, migrate them to Resource type 'channel'.
        if not any(nt.name == "Channel" for nt in ontology.node_types):
            for node in nodes:
                if "Channel" not in node["labels"]:
                    continue
                mapped_labels = []
                for label in node["labels"]:
                    mapped = "Resource" if label == "Channel" else label
                    if mapped not in mapped_labels:
                        mapped_labels.append(mapped)
                node["labels"] = tuple(mapped_labels)
                node["props"]["type"] = "channel"
                node["props"].pop("platform", None)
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

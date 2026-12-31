# SQLite schema reference

The graph data is stored in `graph.db`, a SQLite database created in the `data` folder the first time data is saved. `ontology.json` is not stored in the database; it is the model the program uses to interpret the rows.

The schema is a generic property-graph layout, so the ontology can change without changing the tables. It is defined once, as the `SCHEMA` string in `src/storage.py`, and created automatically with `CREATE TABLE IF NOT EXISTS`.

## Tables

| Table | Purpose | Columns |
|---|---|---|
| `node` | One row per node. The `id` is the number the rest of the schema refers to. | `id` (integer primary key) |
| `node_label` | Labels attached to a node. A node can have several rows here. | `node_id`, `label` |
| `node_property` | One row per property of a node. | `node_id`, `name`, `value`, `value_num`, `value_date` |
| `relationship` | One row per relationship, from a source node to a target node. | `id`, `source_id`, `type`, `target_id` |
| `relationship_property` | One row per property of a relationship. | `relationship_id`, `name`, `value`, `value_num`, `value_date` |
| `search_index` | An SQLite FTS5 full-text index over node properties, rebuilt every time the data is saved. | `node_id`, `title`, `text` |
| `embedding_cache` | Sidecar cache for **Generate topics and genres**: one row per embedded text (keyed by a hash of the normalised text) and embedding model. It is not graph data, is never cleared by *Save changes to database* and can be deleted safely at any time. | `text_hash`, `model`, `vector` (little-endian float32 blob) |

Rules that hold in every table:

- Every `node_id`, `source_id` and `target_id` must point at a row in `node`, and every `relationship_id` at a row in `relationship`.
- Deleting a node or relationship removes its label, property and relationship rows with it (`ON DELETE CASCADE`).
- A node cannot have the same label twice, and a node or relationship cannot have the same property name twice.

## How the ontology maps onto the tables

| Ontology concept | Stored as |
|---|---|
| Node type (for example `Topic`) | A row in `node_label` |
| Node with several labels | Several `node_label` rows with the same `node_id` |
| Node property (for example `name`) | A `node_property` row: `name` is the property name, `value` is the text |
| Relationship type (for example `INTERESTED_IN`) | The `type` text on a `relationship` row |
| Relationship property (for example `Resource SUPPORTS Idea: strength*`) | A `relationship_property` row: `name` is the property name, `value` is the text |
| Allowed source and target of a relationship | Not stored. The ontology in the program is what limits the From and To choices |

Property values are stored as text whatever their type:

Every value is kept as text in `value`. Number and date properties are also written to a typed column, so plain SQL can sort and compare them correctly:

| Type | `value` | `value_num` | `value_date` | Example |
|---|---|---|---|---|
| `str` | The text as typed | NULL | NULL | `video` |
| `int` | The number | The number | NULL | `3` |
| `float` | The number | The number | NULL | `0.8` |
| `date` | The date | NULL | The date | `2026-01-31` |
| `list` | A JSON array | NULL | NULL | `["alpha", "beta"]` |

Dates are in YYYY-MM-DD form. The type of a property is not stored in the database; it comes from the ontology when the value is saved and read. For a node property the program uses the first label of the node that defines that property, and for a relationship property the relationship type whose source label is on the source node. A property the ontology does not define is saved and read as plain text.

## When the ontology type and the saved data disagree

Because the type lives in the ontology and not in the database, the two can disagree: a type can be added or changed after data was saved, or a file was saved before the typed columns existed. The program handles this in three ways:

- A value saved as plain text before a type existed is converted when it is loaded, if the text fits the type. A stored `0.8` becomes the number `0.8` once the property is a `float`. The typed columns are filled in the next time the data is saved.
- A value that does not fit its type is loaded unchanged as text. It is not converted or dropped.
- Saving to the database is refused until every value fits its type. The message names the node or relationship, the property and the value at fault. Applying a changed ontology shows the same message in the Ontology tab when data already listed in the Data tab no longer fits.

- A number outside the range given in the ontology is loaded as it is and reported in the same way.
- To correct a value, click the node or relationship in the Data tab, correct the property and choose *Save changes*. Some changes of type need no correction: `int` to `float` and any type to `str` keep every value, and `float` to `int` keeps whole numbers.

## Saving and loading

- **Save changes to database** replaces the whole content of `graph.db` with the data currently listed in the Data tab. Anything in the file from an earlier save is overwritten. If the save fails with an error part way through, the file keeps its previous content.
- **Load from database** replaces the data in the Data tab with the content of `graph.db`.
- Saving is refused if the data does not fit the current ontology: a node has a label the ontology does not define, a required property is empty, a required-property identity conflicts with another node of the same label, a value does not fit its type, or a relationship joins two labels the ontology does not allow.
- After loading, the node numbers in the tab (`n1`, `n2`) are the `node.id` values in the database.
- Each save also rebuilds `search_index`, a full-text (FTS5) index of every node's properties: `title` holds the `name` or `is` value and `text` holds the rest. `storage.search(path, query)` returns matching node ids, word by word (for example `x.com/12345`).

## Editing existing data

Click a row in the Data tab list to load that node or relationship into the form with its current values. Change the fields and choose *Save changes* to update it.

## Example queries

All nodes with the label `Topic` and their names:

```sql
SELECT node.id, node_property.value
FROM node
JOIN node_label ON node_label.node_id = node.id
JOIN node_property ON node_property.node_id = node.id
WHERE node_label.label = 'Topic' AND node_property.name = 'name';
```

Every relationship leaving a node, with the labels of the nodes at each end:

```sql
SELECT relationship.type, source_label.label AS from_label, target_label.label AS to_label
FROM relationship
JOIN node_label AS source_label ON source_label.node_id = relationship.source_id
JOIN node_label AS target_label ON target_label.node_id = relationship.target_id
WHERE relationship.source_id = 1;
```

Every resource that supports an idea:

```sql
SELECT source_name.value AS resource, target_name.value AS idea
FROM relationship
JOIN node_label AS source_label ON source_label.node_id = relationship.source_id AND source_label.label = 'Resource'
JOIN node_label AS target_label ON target_label.node_id = relationship.target_id AND target_label.label = 'Idea'
JOIN node_property AS source_name ON source_name.node_id = relationship.source_id AND source_name.name = 'name'
JOIN node_property AS target_name ON target_name.node_id = relationship.target_id AND target_name.name = 'is'
WHERE relationship.type = 'SUPPORTS';
```

The strongest support for each idea, using the numeric column:

```sql
SELECT target_name.value AS idea, relationship_property.value_num AS strength
FROM relationship_property
JOIN relationship ON relationship.id = relationship_property.relationship_id
JOIN node_label AS target_label ON target_label.node_id = relationship.target_id AND target_label.label = 'Idea'
JOIN node_property AS target_name ON target_name.node_id = relationship.target_id AND target_name.name = 'is'
WHERE relationship_property.name = 'strength'
ORDER BY relationship_property.value_num DESC;
```

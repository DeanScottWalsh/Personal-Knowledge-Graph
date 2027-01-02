# Account import — Phase 2 contract and graph model

Status: **implemented and covered by unit tests**. This is the browser-independent
half of the account importer. It does not yet receive batches from the extension or
show a review window; those arrive in the transport and UI phases.

The implementation is in `src/account_import.py`. Valid synthetic batches are in
`tests/fixtures/account_import/batches/`.

## What Phase 2 provides

1. A versioned, strict JSON batch contract.
2. Validation and normalisation that reject unexpected fields before they reach the
   graph.
3. An idempotent ontology migration for the account-import model.
4. A pure import planner that produces new, updated, unchanged and absent results
   without changing the graph.
5. An apply function that writes a reviewed plan into the Data-tab node and
   relationship lists.
6. Tests for validation, planning, reapplying, updates, list snapshots, provenance
   identity and SQLite round-tripping.

No live account data is used by this module.

## Batch format, version 1

A batch is one JSON object. All adapters, whether browser extensions or import
files, emit this shape.

```json
{
  "schemaVersion": 1,
  "batchId": "example-netflix-0001",
  "source": "netflix",
  "collectedAt": "2027-01-01T10:00:00Z",
  "context": {"profile": "Synthetic Profile"},
  "flows": [
    {
      "flow": "netflix.viewing_history",
      "status": "complete",
      "resources": [
        {
          "key": "title:80000001",
          "type": "movie",
          "name": "Synthetic Movie",
          "url": "https://www.netflix.com/title/80000001"
        }
      ],
      "interactions": [
        {
          "resource": "title:80000001",
          "kind": "watched",
          "count": 2,
          "first": "2026-01-01",
          "last": "2026-01-02"
        }
      ]
    }
  ]
}
```

See `tests/fixtures/account_import/batches/netflix-example.json` and
`amazon-example.json` for complete examples covering every supported flow.

### Top-level fields

| Field | Required | Meaning |
|---|---|---|
| `schemaVersion` | yes | Must be integer `1`. |
| `batchId` | yes | Stable identifier for this collection run, 8–100 characters of letters, digits, `.`, `_`, `:` or `-`. A UUID is suitable. |
| `source` | yes | `netflix` or `amazon.co.uk`. |
| `collectedAt` | yes | ISO 8601 timestamp with a time zone, for example `2027-01-01T10:00:00Z`. |
| `context` | no | Object with an optional `profile` string (maximum 200 characters). It is shown during review and is not written to the graph. |
| `flows` | yes | Non-empty list of flow results, at most 20. |

Unknown top-level fields are rejected. This is intentional: sensitive page data such
as prices, addresses, order numbers, session identifiers and cookies must be removed
at collection time rather than reaching the app and being ignored later.

### Flows and coverage

Each flow result describes what one collection flow actually covered. Its fields are:

| Field | Required | Meaning |
|---|---|---|
| `flow` | yes | One of the supported flow names below. |
| `status` | yes | `complete`, `partial`, `skipped` or `failed`. |
| `stopReason` | for `partial`/`failed` | Short explanation of why collection stopped or failed. |
| `warnings` | no | Up to 20 short strings. |
| `dateRange` | no | `{ "first": "YYYY-MM-DD", "last": "YYYY-MM-DD" }` covering the records in the flow. |
| `resources` | no | Resource/Item declarations (default empty). |
| `interactions` | no | Aggregated activity records (default empty). |
| `memberships` | no | Product-list membership records (default empty). |

Rules:

- A `complete` flow reached its normal end condition. It may legitimately contain no
  records (for example, an empty list or no ratings).
- A `partial` flow may contain the records collected before it stopped and must carry
  a `stopReason`.
- `failed` and `skipped` flows must contain no records. `failed` must carry a
  `stopReason`.
- Flow names cannot repeat within a batch.
- Unknown flow fields are rejected.

Supported flows and what they may carry:

| Source | Flow | Resource/Item records | Interactions | Other records |
|---|---|---|---|---|
| `netflix` | `netflix.viewing_history` | Resource: `movie`, `series`, `episode`, `video` | `watched` | - |
| `netflix` | `netflix.ratings` | Resource: `movie`, `series`, `video` | `rated` | - |
| `amazon.co.uk` | `amazon.orders` | Item: `device`, `clothing`, `health`, `household`, `grocery`, `book`, `other` | `purchased` (Item target) | - |
| `amazon.co.uk` | `amazon.prime_video.watch_history` | Resource: `movie`, `series`, `episode` | `watched` | - |
| `amazon.co.uk` | `amazon.lists` | Resource: `productList`; Item: `device`, `clothing`, `health`, `household`, `grocery`, `book`, `other` | - | `memberships` |

### Resource and Item records

Required fields: `key`, `type`, `name`. Optional fields: `url`, `description`,
`partOf`, `genres`, `categories`.

`Resource` is reserved for digitally accessible/informational things. `Item` is used
for physical/purchasable things such as products from Amazon orders. The flow that
declares a record determines its node label from its `type`:

- Resource flows: `movie`, `series`, `episode`, `video`, `productList`.
- Item flows (`amazon.orders` and product entries in `amazon.lists`): `device`,
  `clothing`, `health`, `household`, `grocery`, `book`, `other`.

- **Keys are namespaced and source-specific.** The same key always identifies the same
  source entity, so an item imported from orders and from a list is one item.
  - Netflix keys: `title:<id>`.
  - Amazon.co.uk keys: `product:<ASIN>` (exactly ten uppercase letters/digits),
    `list:<listId>`, `video:<gti>`.
- `type` must be allowed by the flow that declares it. `video` is a generic
  moving-image title used when the source only exposes a display title and title link;
  it avoids guessing film/series/episode from display text. Netflix viewing-history
  rows are collected this way in Phase 5, and Netflix ratings in Phase 6. Amazon
  product items use the broad Item type derived from the product page's main category
  (falling back to `other`).
- `name` is non-empty, at most 500 characters.
- `url`, when present, must be an `http` or `https` URL with a host, no embedded
  credentials, no whitespace, and at most 2048 characters.
- `description`, when present, is at most 8000 characters. It is meant for a short
  source description, not raw page content.
- `genres`, when present (Resource only), is a list of up to 12 non-empty source genre
  labels (each at most 80 characters, no duplicates), such as Netflix's `Comedies` or
  `Sci-Fi Series`. It is stored on the Resource as the list property `genres` and is
  used by **Generate topics and genres** to add evidence for the existing controlled
  canonical genres. Unknown labels remain stored but do not create Genre nodes.
- `categories`, when present (Item only), is a list of up to 8 non-empty source
  category labels (each at most 80 characters, no duplicates). Ordinary items carry
  the first two product-page breadcrumb levels (for example `["Grocery", "Drinks"]`);
  book items carry the full breadcrumb path (up to 8) so deeper subject labels such as
  `Neuroscience` can be used for topic/genre generation. It is stored on the Item as
  the list property `categories`; deeper levels can be added manually later.
- `partOf` is only allowed on an `episode` Resource and must name a `series` Resource
  declared in the same batch. This creates one `PART_OF` link from episode to series.
  A series is never invented from missing data; if a series/season row is all the
  source provides, the adapter emits only a `series` resource.

The same resource key may be declared in several flows of one batch (for example a
film in both viewing history and ratings, or an item in both orders and a list).
The declarations must agree on node label, `type` and `name`, and must not supply
conflicting optional fields. A missing optional field in one declaration may be
filled in by another. Every interaction, membership and `partOf` target must be
declared somewhere in the batch, so a batch is self-contained and ordering of flows
does not change validation.

### Interaction records

Interactions are aggregated records linked to the selected `Person`. They are not a
log of every individual event.

| Field | Required | Meaning |
|---|---|---|
| `resource` | yes | A resource key declared in the batch. |
| `kind` | yes | `watched`, `rated` or `purchased`, and allowed by the flow. |
| `count` | for `watched`/`purchased` | Whole number from 1 to 1,000,000. |
| `first`, `last` | no | Dates in `YYYY-MM-DD` form for `watched`/`purchased`; `first` cannot be after `last`. |
| `rating` | for `rated` | `thumbsDown`, `thumbsUp` or `twoThumbsUp`. |
| `date` | for `rated` only, optional | Date in `YYYY-MM-DD` form. |

Allowed targets: `watched` → Resource `movie`/`series`/`episode`/`video`, `rated` →
Resource `movie`/`series`/`video`, and `purchased` → any Item type. Netflix viewing
history and ratings both use the generic `video` type because their pages expose only
a display title and a title link, not a reliable film/series/episode type. A
`purchased` interaction is planned as a `Person -[PURCHASED]-> Item` relationship
(not an `INTERACTION` edge). An interaction pair `(resource, kind)` may appear only
once in a batch. Do not invent missing dates or a rating type: omit a field the page
did not show.

### List membership records

Only `amazon.lists` may carry memberships.

| Field | Required | Meaning |
|---|---|---|
| `list` | yes | A `productList` Resource key declared in the batch. |
| `item` | yes | An Item key declared in the batch. |
| `dateAdded` | no | Date in `YYYY-MM-DD` form. |
| `quantity` | no | Whole number from 1 to 1,000,000. |

There may be only one membership for a given list/product pair in a batch. Notes,
gift comments and priority have no fields in the contract and are therefore excluded.

### Validation limits

The full limits live as constants in `src/account_import.py`: at most 20 flows, 50,000
records of each kind per flow, 500-character names/reasons/warnings, 2048-character
URLs and 8000-character descriptions. Dates must be real calendar dates; numbers must
be actual integers rather than booleans; strings are trimmed. Validation errors name
the field path (for example `batch.flows[0].resources[2].key`).

## Graph model

`ensure_account_import_ontology(ontology)` adds the required ontology pieces while
preserving all existing node types, custom Resource type choices, relationship
definitions and property order. It returns `(ontology, changed)` and is idempotent.
`upgrade_ontology_file(path)` loads, upgrades and saves a file when needed.
`data/ontology.json` has already been upgraded.

### Resource/Item provenance and identity

`Resource` gains two optional text properties:

- `source`: `netflix` or `amazon.co.uk`;
- `sourceId`: the full namespaced batch key, such as `list:EXAMPLELIST1`,
  `title:80000001` or `video:<gti>`;
- `genres`: optional list of source genre labels (for example Netflix genre names).

The new `Item` node type has:

- `name` (required), `type` (required; `device`, `clothing`, `health`, `household`,
  `grocery`, `book`, `other`), `url`, `description`, `categories` (list), `source`,
  `sourceId`.
- Imported Items use `source="amazon.co.uk"` and `sourceId="product:<ASIN>"`.

A Resource or Item carrying both `source` and `sourceId` is identified by that
provenance. Otherwise the existing required-property uniqueness rule still applies.
This is implemented in `ontology.node_identity`, so two imported titles/items with
the same display name from different sources can coexist, and a manual resource/item
with the same name is not silently merged with an imported one. Imported nodes are
only matched by `(source, sourceId)`.

`Resource.type` choices gain `series`, `episode`, `video` and `productList` (plus
`movie` where an older ontology did not already list it); the obsolete `product`
choice is removed from Resource and historical product nodes are migrated to Item.
An ontology whose `type` choices are empty stays unrestricted.

### Interactions and purchases

The `Person -[INTERACTION]-> Resource` relationship keeps its existing fields and
gains:

- new `kind` choices: `purchased` and `rated` (generic Resource interaction; `purchased`
  is retained for compatibility/manual Resource purchases);
- `count` (integer) - number of watches or purchases;
- `first` and `last` (date) - first and last known occurrence;
- `rating` (text; `thumbsDown`, `thumbsUp`, `twoThumbsUp`).

The new `Person -[PURCHASED]-> Item` relationship has optional `count` (integer),
`first` (date) and `last` (date). It is the relationship created by `amazon.orders`
imports.

Existing fields such as `date`, `dateTime` and extra kind choices are preserved.
Older interactions that only have `date` remain valid and are enriched in place.

### List membership, purchases and episodes

- `Resource -[CONTAINS]-> Resource` and `Resource -[CONTAINS]-> Item` with optional
  `dateAdded` (date) and `quantity` (integer), from a product list to an item.
- `Resource -[PART_OF]-> Resource` with no properties, from an episode to a series.
  The existing `Project -[PART_OF]-> Activity` definition is left untouched.
- `Person -[PURCHASED]-> Item` with `count`, `first`, `last`, as above.
- `Item -[ABOUT]-> Topic` and `Item -[BELONGS_TO]-> Genre` with `strength` (float)
  and `origin`, matching the Resource links used by topic/genre generation.

`migrate_legacy_product_nodes(nodes, relationships)` converts historical
`Resource(type="product")` nodes to `Item` (type set to `other`) and their
`INTERACTION(kind="purchased")` edges to `PURCHASED`, retaining provenance, URL,
names and counts/dates.

## Planning

```python
plan = plan_import(nodes, relationships, batch, person_id="n1")
```

- `batch` is validated again inside `plan_import`; passing raw JSON is safe.
- `person_id` is required when the batch contains interactions and must identify an
  existing `Person` node. It is the source of every `INTERACTION` edge. A lists-only
  batch does not need one. The person is chosen in the review UI in a later phase; this
  function never creates or guesses a Person.
- `plan_import` is pure: it does not modify `nodes`, `relationships`, the batch or the
  ontology.

Matching rules in the returned plan:

- **Resources and Items** match existing nodes by `source` and `sourceId`. New ones
  are placed in `plan["nodes"]["add"]` with labels `Resource` or `Item` as determined
  by the flow resource type. Existing ones are updated in place (`nodes.update`) or
  listed unchanged (`nodes.unchanged`). Controlled fields are `source`, `sourceId`,
  `type`, `name`, and `url`/`description` when supplied, plus `genres` for Resources
  and `categories` for Items. Other user or importer properties such as `keywords`,
  `savedDate`, `folder`, `watchCount` and `lastVisited` are preserved. Missing optional
  fields in a new batch do not erase values already in the graph. For Items, extra
  manual categories beyond the imported list are preserved on re-import, and a manual
  non-`other` type is not replaced when a later import only knows `other`.
- **Interactions** match by Person, target resource and `kind`. Existing edges are
  updated with the supplied count/date/rating fields; other properties such as
  `dateTime` are kept. If duplicate matching edges already exist, the first is used
  and the plan includes a warning. **Purchases** (`purchased` targeting an Item) match
  by Person, target Item and relationship type `PURCHASED`, and update `count`/`first`/
  `last` in place.
- **Memberships** match by list, item and `CONTAINS`. The date/quantity fields are
  merged and other properties kept. Re-importing an item never creates a second Item
  node.
- **Episode links** add a `PART_OF` edge where missing. If an episode already points
  to a different series, both links are retained and a warning is added.
- If the graph already contains two imported Resource/Item nodes with the same
  `source`/`sourceId`, or `person_id` is missing/invalid, planning raises `ValueError`
  instead of guessing.

The plan shape is:

```text
{
  schemaVersion, batchId, source, collectedAt, context,
  flows: [{flow, status, stopReason, warnings, dateRange, recordCount}],
  nodes: {add: [...], update: [...], unchanged: [...]},
  relationships: {add: [...], update: [...], unchanged: [...]},
  absentMemberships: [...],
  warnings: [...],
  summary: {
    nodesAdded, nodesUpdated, nodesUnchanged,
    relationshipsAdded, relationshipsUpdated, relationshipsUnchanged,
    absentMemberships
  }
}
```

New nodes are represented by their resource key and properties; no ID is assigned
until apply. Existing node changes carry their current ID. Each relationship change
carries its type and either `person` + `target_key` (interactions) or `source_key` +
`target_key` (memberships and episode links).

### Complete list snapshots and removals

For a `complete` `amazon.lists` flow, every `productList` resource in that flow is
treated as a snapshot of the list. Existing `CONTAINS` links from that imported list
to imported Items (`source` matches and `sourceId` begins `product:`) that are not in
the new snapshot are reported in `plan["absentMemberships"]` with the list key/item
key, node IDs and item name.

- A `partial`, `failed` or `skipped` lists flow reports no absent memberships.
- A complete flow containing only the list resource and no memberships means the list
  is empty, so all previously imported product memberships are reported.
- Items no longer present are **never removed by planning or by default apply**.
  `apply_plan(..., remove_absent_memberships=True)` is an explicit choice that removes
  only the reported imported links. The Item nodes and all unrelated links remain in
  the graph.
- Links from the list to nodes that are not imported Items (for example a manually
  added website or note Resource) are not considered absent items and are left alone.

## Applying a reviewed plan

```python
result = apply_plan(nodes, relationships, next_id, plan)
```

- Mutates the in-memory node and relationship lists used by the Data tab, assigning
  new node IDs as `n<next_id>` in the existing style.
- Applies only what is in the plan; call `plan_import` again to re-plan after applying.
- Returns counts (`nodesAdded`, `nodesUpdated`, `relationshipsAdded`,
  `relationshipsUpdated`, `membershipsRemoved`) and the next free node ID
  (`nextId`).
- Does not save to SQLite. The existing **Save changes to database** action remains
  the only persistence step.
- `remove_absent_memberships` defaults to `False`.

The tests in `tests/test_account_import.py` verify that applying an Amazon batch,
saving it with `storage.save_graph`, and loading it back preserves integer counts and
date fields, and that re-planning the same batch reports everything as unchanged.

## Using this in later phases

- **Phase 3 (transport):** the extension should send exactly this batch shape; the
  loopback receiver should validate it with `validate_batch` before showing a plan.
- **Phases 5–9 (flows):** each browser flow builds the resource declarations, then
  aggregated interactions or memberships for that flow. The browser collector is
  responsible for extracting only the fields listed here; it must not send raw page
  HTML or excluded fields.
- **Review UI:** receives the plan, chooses `Person`, displays flow coverage and plan
  counts, and calls `apply_plan` only after confirmation. A complete list snapshot
  gets an explicit opt-in for removals.

## Verification

`test_account_import.py` contains 32 tests. The full test suite runs with:

```text
venv\Scripts\python.exe -m unittest discover -s tests
```

Repository-wide checks at the end of Phase 2: 68 tests passing, including one test
that loads the two JSON example batches and validates them. (The exact count can grow
as later phases add tests.)

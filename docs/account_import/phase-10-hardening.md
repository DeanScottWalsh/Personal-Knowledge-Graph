# Account import - Phase 10 hardening and Chromium release

> **Phase 11 update:** Firefox MV3 support, Firefox smoke verification and Firefox XPI
> packaging are now implemented in `phase-11-firefox.md` (extension version 1.0.0).

Status: **implemented**. Extension manifest version **0.9.0**. Firefox packaging and
Firefox automation remain deferred to the next phase.

This phase closes the non-Firefox gaps left after Phase 9:

1. Legacy graph data migrates on startup and database load/switch, not only when a
   pending batch opens the review dialog.
2. Prime Video series rows without a numeric badge count their visible expanded
   episode rows without creating episode resources or episode IDs.
3. Amazon lists keep conservative partial coverage when an Alexa Shopping List is
   skipped; this policy is documented and covered by review tests.
4. Rejected topic/genre suggestions can be viewed and allowed again from Settings.
5. Review/apply coverage tests were added for Prime Video history and Amazon lists,
   including membership display and opt-in absent-membership removal.
6. A deterministic Edge/Chrome release ZIP can be built with a script.

## Legacy migration on load and startup

`DataTab.ensure_account_import_ontology()` was previously reachable only from
`AccountImportReviewDialog.__init__`, so an old database with
`Resource(type="product")` and `INTERACTION(kind="purchased")` data could remain
unmigrated when no batch was waiting.

The load paths now run the ontology upgrade and migration directly:

- `DataTab.ensure_account_import_ontology_file()` upgrades `data/ontology.json` and
  refreshes the Ontology tab without touching graph data.
- `DataTab.migrate_account_import_nodes()` converts legacy Amazon product Resources
  to `Item` nodes (`type="other"`), converts their purchase `INTERACTION` links to
  `PURCHASED`, and converts legacy `Item(type="food")` to `grocery`.
- `App.switch_database()` upgrades the ontology before loading and migrates the
  loaded graph immediately after setting `saved_data`. Startup (`load_startup_database`)
  and owner/assigned database switches use this path.
- `DataTab.read_database()` (used by Load full database and imports that load an
  empty Data tab first) upgrades and migrates as well.
- Because `saved_data` is taken before migration, the Data tab reports unsaved
  changes and the status line says to use **Save changes to database** to keep the
  migration. Saving clears the pending migration note.
- The existing review-dialog call still works and remains idempotent.

## Prime Video series expander counts

`extension/lib/prime_flow.js` now counts visible expanded episode rows for series
that do not show a numeric episode count:

- A numeric badge such as `3 episodes watched` remains authoritative; no expander is
  opened in that case.
- For a series row with no numeric count, the flow clicks only the control inside
  `[data-testid^="wh-episodes-watched-"]` (checkbox, button/role control, or the
  badge itself; delete/account controls are never targeted).
- It waits briefly for adjacent rows with
  `[data-testid="activity-history-item-episode"]` to appear, then counts them as
  watch units for that row. If expansion does not happen, the row falls back to one
  watch.
- No episode resources, episode IDs or detail URLs are created or invented; the
  series stays one `series` Resource and the units are summed into its `watched`
  interaction count.
- The fixture now models the live expander for both occurrences of the repeated
  series row: 2 episode rows on the first page and 3 on the second page, producing
  total count 5 in the smoke test.

## Amazon lists and Alexa: conservative partial coverage

The decision for Phase 10 is to **keep** the conservative coverage policy:

- Any skipped Alexa Shopping List link keeps the `amazon.lists` flow `partial` with
  the explicit stop reason/warning, because Alexa contents were not read and the
  flow therefore cannot claim a complete snapshot of every list.
- Standard lists still import and update all memberships in place.
- Complete-list absent-membership reporting (`absentMemberships` and the review
  dialog's opt-in removal checkbox) only applies to complete `amazon.lists` runs.
  For accounts that include an Alexa list, that cleanup is deliberately not offered
  for the run.
- Alexa list parsing remains deferred until a non-empty sanitized DOM sample exists.

## Rejected-suggestions management

`data/settings.json` → `rejected_suggestions` remains the storage format. The
Settings tab now has a **Rejected topic and genre suggestions** section that lists
the stored kind, name and identity and offers **Allow selected again** and **Allow
all again**. These call pure helpers in `src/gui.py`:

- `load_rejected_suggestions(path=None)`
- `save_rejected_suggestions(entries, path=None)`
- `remove_rejected_suggestions(keys, path=None)`
- `clear_rejected_suggestions(path=None)`

Saving preserves unrelated settings such as `negative_preferences`,
`generation_feedback`, owner and database choices. Legacy string/dict entries are
normalized on read. Generation continues to filter rejected Topic, Genre and
order-independent Related Topic identities and reports them as previously rejected.

## Review/apply automated coverage

`tests/test_account_import_review.py` now covers:

- **Prime Video history**: batch label/coverage, profile/date range, `Film`/`Series`
  preview rows, watched counts (including expanded count 5), apply result and the
  absence of episode nodes.
- **Amazon lists**: coverage counts, `Product list`/`Item` preview rows with
  type/categories, `List membership` rows with date/quantity, apply result
  (productList Resource, Item nodes, `CONTAINS` links), complete-snapshot absent
  membership reporting, default no-removal behavior, explicit opt-in removal, and
  an Alexa-skipped partial run producing no absent-membership cleanup.
- **Legacy load paths**: `App.switch_database()` and `DataTab.read_database()` migrate
  an old SQLite database without any pending batch and leave `saved_data` pre-migration
  so the user is prompted to save.

## Chromium release packaging

`src/extension_package.py` and `scripts/package_extension.py` build a deterministic
Edge/Chrome ZIP:

```text
venv\Scripts\python.exe scripts\package_extension.py
```

- Output: `dist/graph-knowledge-account-importer-0.9.0.zip` (the manifest version is
  read at build time; `dist/` is ignored by Git).
- The ZIP has `manifest.json` at its root, includes `README.md`, `LICENSE`, `lib/`,
  `popup/` and `runner/`, and excludes hidden files, `__pycache__`, `.pyc` and `.map`
  files.
- Manifest validation requires MV3, a numeric version and existing popup/icon files.
- Fixed archive timestamps/order make repeated builds byte-identical.
- `tests/test_extension_package.py` verifies determinism, root manifest, required
  files, exclusion of cache/hidden files and invalid-manifest rejection.
- Firefox packaging and Firefox smoke tests are not part of this phase.

## Verification

- `venv\Scripts\python.exe -m unittest discover -s tests -q` → **121 tests OK**
- `venv\Scripts\python.exe tests\extension_smoke.py --browser edge` → **PASS**
- `venv\Scripts\python.exe tests\extension_smoke.py --browser chrome` → **PASS**
- `venv\Scripts\python.exe scripts\package_extension.py` → writes the 0.9.0 ZIP

See `live-verification-checklist.md` for the remaining manual account checks.

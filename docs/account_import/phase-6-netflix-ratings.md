# Account import - Phase 6 Netflix ratings

Status: **implemented**. The **Netflix history & ratings** flow (extension 0.5.0)
reads the viewing history and the Rated tab of the same confirmed Netflix profile,
then delivers both as one batch with two contract flows: `netflix.viewing_history`
and `netflix.ratings`. The app review/apply path handles ratings with no new dialog
code; rated interactions are shown as **Rated** rows with `rating` and optional
`date` in the preview. Only Netflix is extended in this phase; Amazon and Prime Video
remain later phases.

## Live Rated-tab check

The Rated tab at `/settings/rated/<profile-token>` was re-inspected in the browser
before implementation. The structure matches the Phase 1 fixture:

- page root: `[data-uia="rating-history-page+page"]`
- tabs: `role="tab"` with text `Watched` / `Rated` and `aria-selected`
- row: `[data-uia="rating-history-page+list-item"]`
- description: `[data-uia="rating-history-page+list-item+description"]` with the
  date and title adjacent in `textContent` (`DD/MM/YYTitle`), like the history rows
- title link: `[data-uia="rating-history-page+list-item+description+title-link"]`
  with a `/title/<id>` href
- pager: `[data-uia="rating-history-page+show-more-btn"]`
- rating buttons inside each row:
  - `data-uia="...thumbs-down-btn"` (`aria-label="Thumbs down rating"`)
  - `data-uia="...thumbs-up-btn"` (`aria-label="Thumbs up rating"`)
  - `data-uia="...thumbs-way-up-btn"` (`aria-label="Thumbs up two rating"`)

There is still no `aria-pressed` on the buttons. In the rendered page the selected
button's inner `span` has a non-transparent computed background (black with a white
icon in the observed theme), while the other two chips are transparent with black
icons. The flow therefore decides selected/unselected from `getComputedStyle` of the
chip, never from the build-generated class names. If a future theme marks selection
only by icon colour, the extractor has a fallback: when exactly one chip's computed
icon colour differs from the other two in the same row, that chip is treated as the
selected rating. It never reads or clicks the rating buttons; clicking them would
change the user's Netflix ratings and is deliberately excluded.

A check of the extraction logic on the live Rated page returned one parsed rating
for every row, along with parsed date, title ID and title text.

## Flow changes (`extension/lib/netflix_flow.js`)

The flow is still created by `makeNetflixViewingHistoryFlow(site, ...)` (the name and
component ID `netflix.viewing_history` are kept for compatibility). Its user-facing
label is **Netflix history & ratings**. One run now does:

1. Existing entry, sign-in/profile-selection pauses and active-profile confirmation.
   The confirmation message now says it will read the profile's viewing history and
   ratings.
2. Read the Watched tab exactly as in Phase 5, including the 100-page history limit
   and **Get 100 more pages**, **Get all remaining pages** and **Finish & export
   current selection**.
3. If the run did not finish at the history page limit, navigate to the same
   profile's Rated URL by replacing `/settings/viewed/` with `/settings/rated/` in the
   confirmed history URL. Sign-in, profile-selection and unexpected-page pauses work
   as on the history page. The flow waits up to 15 seconds for rating rows; if none
   appear it records a warning and treats the ratings list as empty. The Rated tab is
   clicked only if a visible `role="tab"` named Rated is not already selected.
4. Click **Show more** on the Rated list with the same settle/25-second timeout
   logic as history, re-reading and deduplicating the visible rows. The ratings list
   also pauses at a 100-page boundary with the same three choices; if the user chose
   **Get all remaining pages** during history, ratings inherit the unrestricted
   limit for the run.
5. Genre enrichment runs after both lists (or after a graceful history finish),
   and now includes titles that appear only in ratings. The same 30-title-group limit
   and series-prefix grouping apply.

### Ratings parsing and records

Each rating row is parsed as:

- `titleId` from the `/title/<id>` link and `title` from its text;
- `date` from the leading `DD/MM/YY` in the description, converted to ISO `YYYY-MM-DD`;
- the selected rating mapped from the button `data-uia`:
  - `thumbs-down-btn` → `thumbsDown`
  - `thumbs-up-btn` → `thumbsUp`
  - `thumbs-way-up-btn` → `twoThumbsUp`

Rows whose title link, title, selected rating or date cannot be read are skipped and
force partial ratings coverage with a warning. A row without a parseable date is
skipped rather than given an invented date. Ratings are keyed by Netflix title ID;
if the same title also appeared in history, the shared resource keeps the history
title name, genres and URL. A title that appears only in ratings still becomes a
resource (type `video`, key `title:<id>`) in the ratings flow.

### Multi-part flow output

The flow now returns `parts` instead of a single flat resource/interaction list:

```json
{
  "context": {"profile": "NAME"},
  "parts": [
    {
      "flow": "netflix.viewing_history",
      "status": "complete",
      "stopReason": null,
      "warnings": [],
      "dateRange": {"first": "2025-01-01", "last": "2026-12-31"},
      "resources": [{"key": "title:81000001", "type": "video", "name": "...", "url": "...", "genres": ["..."]}],
      "interactions": [{"resource": "title:81000001", "kind": "watched", "count": 2, "first": "...", "last": "..."}],
      "memberships": []
    },
    {
      "flow": "netflix.ratings",
      "status": "complete",
      "stopReason": null,
      "warnings": [],
      "dateRange": {"first": "2025-02-02", "last": "2027-01-02"},
      "resources": [{"key": "title:81000001", "type": "video", "name": "...", "url": "...", "genres": ["..."]}],
      "interactions": [{"resource": "title:81000001", "kind": "rated", "rating": "twoThumbsUp", "date": "2027-01-02"}],
      "memberships": []
    }
  ]
}
```

Part statuses are independent:

- history can be `complete`/`partial` (page limit finish, unreadable rows, stop);
- ratings can be `complete`, `partial` (ratings page-limit finish, unreadable rows,
  stop), `failed` (unexpected ratings error after history succeeded, with no
  records), or `skipped` (user finished at the history page limit, or stopped before
  ratings). A failed or skipped part has no records and carries a reason.

The overall run is `completed` only when neither part is partial/failed; otherwise it
is `partial` with the combined reason. Stopping during history keeps the history part
and marks ratings `skipped`. Stopping during ratings keeps history and the ratings
read so far (ratings `partial`). Stopping during genre enrichment keeps both data
parts and adds a genre warning. A stop before any data exists still produces no
batch.

## Runner, batch and contract changes

- `RunController._finish` in `extension/lib/runner_core.js` accepts `output.parts`.
  The runner result `coverage` keeps a `parts` array for the batch and an aggregate
  view for display: unique resources by key, all interactions/memberships, overall
  date range and warnings. Single-part flows still work unchanged.
- `buildBatchFromResult` in `extension/lib/batch.js` turns each part into one
  contract flow (name, status, optional stopReason/dateRange, warnings, resources,
  interactions, memberships) and sends both in the same batch with the shared
  `context.profile`. The combination `netflix.viewing_history` + `netflix.ratings` is
  valid in the Phase 2 contract.
- The runner result card continues to show unique resource count and total
  interaction count, and its trimmed JSON preview now trims each part's arrays too.
  The popup Last run summary uses the same counts.
- `src/account_import.py` extends `netflix.ratings` to allow the generic `video`
  resource type and allows `rated` interactions to target `movie`, `series` or
  `video`. `episode` is still rejected as a rating target, and all other Phase 2
  validation/planning rules are unchanged. `docs/account_import/phase-2-contract.md`
  and its flow tables were updated to match.
- The graph planner already had `kind=rated` and `rating`/`date` fields. Rating a
  title updates/creates the `INTERACTION` edge of kind `rated` keyed by
  `(Person, Resource, kind)`; it coexists with a `watched` edge on the same title.
  Re-importing an unchanged rating is a no-op; changing a rating or its date updates
  the existing edge in place. The ontology needed no further migrations because
  `video`, `rated`, and the `rating` choices were added in Phase 2/5.
- Review dialog coverage, batch label, preview and Apply needed no special-casing:
  `netflix.ratings` already had a flow label, rated interaction rows show
  `date=... , rating=...` (in field order) and the preview shows a ratings-only
  `video` resource with its genres/URL. Applying still changes only the Data tab;
  **Save changes to database** remains the explicit SQLite step.
- The extension manifest version is **0.5.0**, so the popup's versioned runner URL
  refreshes an older open runner tab after reload.

## Fixtures and verification

- New `tests/fixtures/netflix_fixture/rated.html` reproduces the live Rated-tab
  structure: asynchronous initial rows (450 ms), three `Show more` pages delayed by
  350 ms, date/title adjacency in `textContent`, all three rating buttons with
  `data-uia` hooks, selected-chip styling and a rating-only title not present in
  history.
- The fixture handler routes `/settings/rated/token-synthetic` to that page and has
  synthetic title genres for the rating-only title.
- `tests/extension_smoke.py` now expects the complete flow to read 3 history pages
  and 3 ratings pages (6 pages visited), 7 unique titles (6 history + 1 rating-only),
  12 interactions (6 watched + 6 rated), and one delivered batch with two flows:
  - `netflix.viewing_history`: complete, 6 `video` resources, 6 watched interactions,
    date range 2025-01-01 to 2026-12-31, existing genres;
  - `netflix.ratings`: complete, 6 resources including the rating-only title with
    `["Thrillers", "Mysteries"]` genres, 6 `rated` interactions with the three
    rating values and dates, date range 2025-02-02 to 2027-01-02.
- Existing page-limit, continue, get-all, Stop & export, popup delivery and unpaired
  scenarios were kept and updated: finishing at the history page limit marks ratings
  `skipped` with zero records; continuing reads both lists to completion.
- Python tests now cover generic `video` resources and rated targets in
  `netflix.ratings`, in-place rating updates, and review label/coverage/preview rows
  for ratings.

Verification results:

- `venv\Scripts\python.exe -m unittest discover -s tests -q` → **104 tests OK**
- `venv\Scripts\python.exe tests\extension_smoke.py --browser edge` → **PASS**
- `venv\Scripts\python.exe tests\extension_smoke.py --browser chrome` → **PASS**
- Live Rated-page DOM extraction check returned one selected rating, date, title ID
  and title for every loaded row.

## Manual check after reload

The extension manifest changed to 0.5.0. In Edge/Chrome open the extensions page and
reload the unpacked extension; then restart the app so the Python contract change is
loaded (existing pairing in `data/account_bridge.json` is preserved). Run **Netflix
history & ratings**, confirm the profile, let both lists finish, then use **Data tab →
Review**. The preview should show both flow coverage sections and `Rated` rows in
addition to `Watched` rows. Apply, inspect Data tab changes, and use **Save changes
to database** when satisfied.

## Deliberate boundaries

- Only the confirmed profile's Watched and Rated lists are read. Profile switching,
  My List, downloads, playback, account/payment settings and devices are not read or
  changed.
- The flow never clicks rating buttons, Clear all, delete, Hide, Report or other
  account actions. Rating extraction is read-only from visible row state.
- No hidden Netflix APIs, cookies, passwords or background collection are used.
- The extension does not persist a sent batch; the existing unsent-draft and batch
  file fallback handles delivery failure.
- Applying still requires explicit review and **Save changes to database**.

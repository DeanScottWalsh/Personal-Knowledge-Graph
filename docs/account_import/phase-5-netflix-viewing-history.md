# Account import — Phase 5 Netflix viewing history, end to end

Status: **implemented** (Phase 6 later added the same profile's ratings to this flow;
see `phase-6-netflix-ratings.md`). The Chromium extension collects the viewing history
of one confirmed Netflix profile, builds a Phase 2 batch, delivers it to the app, and
the app reviews and applies it to the Data tab. The same flow logic is verified
against synthetic fixture pages in Edge and Chrome; the production selectors come
from the Phase 1 live DOM inspection. An interactive run against a real Netflix
account remains a manual check by the user because it needs their login and profile
selection.

No Amazon data is collected in this phase. Netflix ratings and the My List page were
not read in Phase 5; ratings were added in Phase 6.

## Extension flow

`extension/lib/netflix_flow.js` defines `makeNetflixViewingHistoryFlow(site, ...)` and
the production `NETFLIX_VIEWING_HISTORY_FLOW`.

### Permission and start

- The runner now lists flows as radio options. **Netflix viewing history** is an
  account flow; **Developer test flows** contains the harmless runner test (and a
  developer Netflix fixture only when the runner URL includes a test
  `netflixFixtureBase`).
- Selecting a flow shows its description and note. Start reads the selected flow.
- When Start is clicked for the Netflix flow, the runner synchronously calls
  `chrome.permissions.request({origins: ["https://www.netflix.com/*"]})` inside the
  click gesture. The optional host permission is declared in the manifest; nothing
  is granted at install. If the user denies it, the run does not start and the
  runner explains why.
- The app pairing is checked again before any working tab is opened.

### Entry, sign-in and profile selection

1. The runner opens one visible working tab at `https://www.netflix.com/browse`.
   The page allowlist is limited to Netflix (`https://www.netflix.com`) and these
   path families: `/`, `/browse`, `/account/profiles`, `/settings/`, `/login*`,
   `/account/login*`, `/signin*`, `/ProfilesGate` and `/whoiswatching`. Other
   origins or paths are blocked before navigation or pause as an unexpected page.
2. A page-state function recognises:
   - the logged-in home page: `[data-uia="navigation+profile-menu+trigger"]` with
     `img[data-uia="navigation+profile-menu+Avatar"]`;
   - a sign-in page: `/login`, `/account/login`, `/signin`, or a visible
     password/user-login field;
   - a Netflix profile chooser: `ProfilesGate` / `whoiswatching`, profile-gate
     markers, or a page that otherwise does not show the home profile trigger.
3. Sign-in shows the pause banner **Sign-in needed**. The user signs in in the
   working tab and clicks Resume. The flow returns to `/browse` and continues.
4. Profile selection shows **Choose a profile**. The user picks the desired profile
   normally in Netflix and clicks Resume. The extension never switches profiles by
   itself.
5. On the home page the extension reads the active profile name from the avatar
   `alt` on the profile-menu trigger. It shows the pause **Confirm profile**:

   > Active Netflix profile: "NAME". Confirm this is the profile you want to import,
   > then click Resume to read only this profile's viewing history. Click Stop to cancel.

   After Resume it reads the active name again. If the name changed in the working
   tab, it pauses for confirmation again with the new name. If the name cannot be
   read, it returns to `/browse` and retries the recognised-page process.

### Opening the confirmed profile's history

1. The flow navigates to `/account/profiles` (still allowlisted).
2. It finds the profile card button whose `aria-label` equals the confirmed name
   (`button[data-uia^="menu-card+account-profiles-page+profiles-menu-card+"]`). It
   does not pick another profile and fails visibly if the confirmed name is absent.
3. Clicking that button opens the profile settings page (Netflix's client-side
   navigation). The flow waits for the page with
   `[data-uia="profile-settings-page+preferences-card+activity"]` ("Watch history").
4. `followLink` reads the actual anchor `href` (a `/settings/viewed/<token>` URL),
   checks it against the allowlist, and navigates there. Thus the profile token in
   the URL is the one belonging to the profile button the user confirmed.
5. If sign-in, profile selection or a wrong page appears during any of these steps,
   the flow pauses with the matching message and restarts from the appropriate step
   after Resume. An explicit Stop ends the run.

### Reading the Watched tab

- **Wait for asynchronous content.** Netflix renders the history page shell before
  its rows. The flow waits up to 15 seconds after the root appears for at least one
  history row to load. If still none appear it records a warning and treats the
  profile's history as empty; it does not silently claim an empty complete result
  while the list is still loading. Before treating an absent/disabled Show more
  control as the end of the history, it waits a short 450 ms settle interval and
  re-reads the page once; this catches a control that renders slightly after the
  final row batch. The synthetic fixture deliberately delays its rows and Show more
  button by 450 ms to regression-test this case.
- The page root is `[data-uia="viewing-activity-page+page"]`. Rows are
  `[data-uia="viewing-activity-page+list-item"]`, with:
  - description (`data-uia="...list-item+description"`): the date and title text;
  - title link (`data-uia="...description+title-link"`): its text is used as the
    resource name and its `/title/<id>` href is the stable Netflix title ID.
- The Watched tab is selected if needed (`role="tab"` text `Watched`). That is the
  only tab read; the Rated tab is ignored.
- The description's `textContent` concatenates the date and title **without
  whitespace** (`31/12/26Some Title`), even though they look separated visually. The
  date extractor therefore matches the leading `DD/MM/YY` with
  `/^(\d{2})\/(\d{2})\/(\d{2})(?!\d)/` (no word-boundary requirement). Using `\b`
  after the year failed on the real page because letters are also word characters,
  which caused every row to be treated as unreadable even though rows were present.
  If rows are visible but none at all can be parsed on the first page, the flow now
  fails immediately with a clear format-change message instead of clicking Show more
  for 100 pages and producing an empty result.
- Each row's leading `DD/MM/YY` is converted to an ISO date (`20YY-MM-DD`) after a
  real-calendar-date check. The flow does not invent a missing date. Rows whose date
  or title link cannot be read are skipped and force partial coverage with a
  warning.
- Rows are deduplicated by title ID plus ISO date. The same title appearing on
  several dates is one `Resource` (key `title:<id>`, type `video`) with one
  aggregated watched interaction:
  - `count` = number of distinct visible viewing rows,
  - `first` and `last` = earliest and latest visible dates.
  Distinct episode title IDs remain separate resources.
- **Show more:** the button is
  `[data-uia="viewing-activity-page+show-more-btn"]`. The flow clicks it with a DOM
  click only when visible/enabled, waits for the row count to increase or the button
  to leave the DOM (a briefly hidden/disabled button during loading is not mistaken
  for the end), re-reads the full list (deduplicating against what was already
  read), and repeats. A short 300 ms pause separates expansions to avoid rapid-fire
  clicking. It never clicks Clear all, delete, Hide, Report or any other control.
- **End condition:** the Show more control is gone/hidden after the last page.
- **Page limit and choice:** after `100` history pages have been read and Show more
  is still available, the flow pauses with title **Page limit reached**. The pause
  message reports how many titles and entries have been collected so far and offers
  three explicit actions in place of the normal controls:
  - **Get 100 more pages** (the Resume button) raises the threshold by 100 and
    continues reading. It pauses again at the next 100-page boundary.
  - **Get all remaining pages** (a third button shown only at this pause) removes
    the page-limit threshold for this run, so the flow reads through Show more until
    the history genuinely ends without pausing again, then completes and sends a
    complete batch.
  - **Finish & export current selection** (the Stop button at this pause) resolves
    the pause as a graceful `finish` action rather than a hard stop. The flow leaves
    the loop, enriches genres for the collected titles, marks the result partial and
    returns everything collected so far as a **partial** batch.

  In the observed account each Show more click loaded six rows, so 100 pages is
  roughly 600 rows. A test-only `fixturePageLimit` parameter overrides the initial
  threshold for the synthetic fixture flow only (the fixture uses three rows per
  page, so `fixturePageLimit=2` pauses after five unique titles/six entries).
- If Show more causes a redirect to sign-in, profile selection or another page, the
  flow pauses with the matching reason; after Resume it navigates back to the same
  confirmed history URL, re-selects Watched if needed and continues expanding from
  the page it can see. Already-read rows remain in the aggregate.
- A Show more click that produces no growth within 25 seconds fails visibly rather
  than guessing.
- The date range for the batch is the minimum `first` and maximum `last` across the
  aggregated interactions.

### Flow output

The flow returns a normal `RunContext` output consumed by `RunController`:

```json
{
  "context": {"profile": "NAME"},
  "resources": [
    {
      "key": "title:81000001",
      "type": "video",
      "name": "Title as displayed",
      "url": "https://www.netflix.com/title/81000001",
      "genres": ["Comedies", "Action & Adventure Movies"]
    }
  ],
  "interactions": [
    {
      "resource": "title:81000001",
      "kind": "watched",
      "count": 2,
      "first": "2026-12-20",
      "last": "2026-12-31"
    }
  ],
  "memberships": [],
  "dateRange": {"first": "2025-01-01", "last": "2026-12-31"}
}
```

`video` is a Phase 2 generic moving-image type added for rows where Netflix's
history exposes only a display title and title link; the flow does not guess
film/series/episode from the text. The full Netflix account/profile name is kept
only in the batch context for the review screen and is not written to graph nodes.

### Genre enrichment

After the history pages have been read (including when the user chooses **Finish &
export current selection** at a page limit), the flow reads genres from the visible
title detail pages:

- The title pages are reached through `/title/<id>` URLs, which are now allowed by
  the Netflix URL allowlist. `site.titlePageUrl` uses the working site origin so the
  same logic works against the fixture site.
- Episode rows are grouped by their displayed series prefix (for example
  `Series: Season 1: "Episode"` → `series:series`). One representative title page is
  visited per series group, and the genres read there are assigned to every episode
  resource in that group. Standalone films and other titles use one lookup each.
- On a rendered title page the flow unions genre names from visible
  `[data-uia="previewModal--tags-genre"]` containers whose text starts with `Genres:`.
  Only `/browse/genre/` anchors inside those containers are used; navigation links
  such as the header's Series/Films links are ignored. The known "This series is:"
  micro-tag containers are not treated as primary genres.
- Raw labels such as `Sitcoms,`, `Sci-Fi Series,` and
  `Action & Adventure Series` are trimmed of trailing commas and deduplicated.
- Up to **30 title groups** are looked up per run by default, most recent history
  first (`DEFAULT_GENRE_LOOKUP_LIMIT`). This bounds the added time because each title
  page is a normal navigation. If more groups exist, the run records a warning:
  `Genres were read for the 30 most recent title groups; N older groups were not
  enriched.` This is a warning on a complete/partial history, not a failure. Failed
  lookups are also warned individually (`Genres could not be read for N of M title
  lookups.`).
- A title page showing sign-in or profile selection pauses with the same messages;
  a title page that never shows genre metadata is skipped after its lookup timeout.
- Genres are written on each resource as the optional list field `genres` in the
  Phase 2 batch. The review dialog shows them in the resource details, and the graph
  stores them in the new `Resource.genres` list property (ontology migration and
  `data/ontology.json` updated).
- Genre lookups are skipped during a hard **Stop & export** while running (the run
  returns immediately with whatever was collected, with whatever genres were already
  fetched if stop occurs during enrichment). The graceful **Finish & export current
  selection** action at the page limit is deliberately different: it lets the flow
  finish genre enrichment before returning the partial batch.

### How genres reach topic generation

`src/generate_topics.py` previously excluded `Resource.type = "video"` and only
looked for genre cues in titles. It now:

- maps the generic `video` type to the entertainment `video` kind in
  `DIRECT_TYPES` (so Netflix history resources participate in topic and genre
  generation at all);
- reads optional `Resource.genres`, includes them in the embedding text for
  entertainment resources (`Title. Genres: ...`) and matches each label through
  `SOURCE_GENRE_CUES` to the existing controlled canonical genre list.

Examples of source-label mapping: `Comedies`/`Comedy Series`/`Sitcoms` → Comedy;
`Sci-Fi Series` → Science Fiction; `Action & Adventure Series` → Action and
Adventure; `Documentaries` → Documentary. Unrecognised labels such as `Surreal` or
`Absurd` stay stored on the resource but do not create Genre nodes. The existing
rule remains: a canonical genre needs evidence from at least two entertainment
resources and still produces a `BELONGS_TO` link with `origin="generated"`.

## Runner changes and batch delivery

The popup's **Open import runner** button opens the runner with a `?v=<manifest
version>` query parameter. An existing runner tab from an older extension version is
navigated to the current versioned URL once, so reloading the unpacked extension and
reopening the runner cannot keep executing stale scripts from a previous tab.

### Partial coverage

`RunContext.markPartial(reason)` records a partial-coverage reason and warning.
`RunController` now has a terminal `partial` state alongside `completed`, `stopped`
and `failed`; it maps to coverage status `partial` and keeps the collected records.

**Stop keeps collected data for real flows.** The explicit **Finish & export
current selection** action at the page-limit pause uses a graceful `finish` resume
action (not a hard stop): the flow leaves its loop, enriches genres, marks partial
with `Finished at the N-page limit; T titles and E entries were kept.` and returns
normally.

A hard **Stop & export** while running still raises `RunStopped`. During the history
collection phase the flow catches it, builds the same output from every event
collected so far, marks partial with:

> Stopped by user after reading N history pages; T titles and E entries kept.

and returns normally. A hard Stop during genre enrichment is caught through the
partial-output provider below. The controller detects a stopped flow that returned
output and finishes as `partial` (not the empty `stopped` state). The runner then
builds and delivers a partial batch.

As a second safety net the flow registers a non-throwing partial-output provider via
`ctx.setPartialOutputProvider(...)`. If a stop unwinds through the controller's own
catch path instead (for example an unexpected error while handling the stop), the
controller calls that provider and still finishes `partial` with everything collected
so far. A Stop before any data exists, or in another flow without this behaviour
(such as the developer test flow), still ends in `stopped` with no batch. Failed runs
never send a batch. If no batch can be built, the Send card now includes the run
status and stop reason in its message rather than only saying the run did not
complete. While running, the Stop
button for a batch-producing flow is labelled **Stop & export**; at the page-limit
pause it reads **Finish & export current selection**.

### Building a batch

`extension/lib/batch.js` exposes `buildBatchFromResult(result)`. It only builds a
batch when the flow has a contract `batchFlow` name and `source`:

- `schemaVersion: 1`
- fresh UUID `batchId`
- `source` and completion `collectedAt`
- optional `context` (`profile`)
- one flow entry `{flow, status, stopReason?, warnings, dateRange?, resources,
  interactions, memberships}`

The runner writes the Phase 2 shape directly; bridge validation remains the final
check. The standalone developer test flow has no batch flow and never calls this.

### Sending and fallback

- After a real or developer-Netflix fixture run finishes with coverage `complete` or
  `partial`, the runner builds a batch and posts it to the paired app at
  `POST /v1/batches` with the stored bearer token (`deliverBatch` in
  `bridge_client.js`).
- The **Send to app** card shows Sending, Accepted, Not sent or Saved to file.
  - Accepted: the batch is in the app's pending inbox for review.
  - A duplicate response is shown as accepted/already present without queuing again.
  - Failure shows the reason and offers **Retry send** (same batch ID, so retry-safe)
    and **Save batch file** (downloads
    `graph-knowledge-batch-<batchId>.json`). That file is imported in the app with
    **Settings → Import batch file...**, which uses the Phase 3 fallback path and the
    same validation.
- While an unsent failed batch exists, Start is disabled so a second run cannot
  overwrite it; choosing Save batch file or a successful retry clears the block.
- A failed run, or a stopped run with no collected output, does not send a batch and
  shows that none was sent. A Netflix run stopped after collecting data finishes as
  `partial`, so it does send its kept records through the normal path.
- **Unsent batches are kept across runner closure.** A built batch is saved as an
  `unsentBatch` draft in `chrome.storage.local` before delivery and cleared after
  acceptance or after Save batch file. Opening the runner restores any draft, shows
  Retry send and Save batch file, and blocks a new run until it is sent or saved, so
  closing the runner after an offline app does not lose collected data.
- **Last run card shows delivery.** The popup stores the delivery state in its last
  run summary and shows one of:
  - `Sent to the app. Open the Data tab and click Review to import it.`
  - `Saved as a batch file in your browser's Downloads folder...` (then Settings →
    Import batch file..., then Review),
  - `Not sent to the app. Open the runner to retry or save...` (the restored draft is
    available there),
  - or No batch was sent, with the runner log as the place for the reason.
- **Where the fallback file goes:** **Save batch file** downloads
  `graph-knowledge-batch-<batchId>.json` to the browser's normal Downloads folder
  (`C:\\Users\\<you>\\Downloads` on a default Windows setup). The runner message now
  names that folder, and the app's import dialog is titled
  `Select account import batch file (usually in Downloads)`. This file path is only
  needed when direct delivery to the open app fails; normally the batch travels over
  the loopback API and the file is never created.
- The runner result card now shows resource/interaction counts, and its JSON view
  shortens arrays longer than 12 entries for display only. The delivered batch still
  carries every record.

## App-side review and apply

### Entry point

The Data tab Import panel gained a fifth row:
`Review data collected by the browser extension` with a **Review** button. The label
shows the count of waiting batches, for example `... (1 waiting)`. The app's bridge
poll updates this label when a batch arrives/is removed and opens
`AccountImportReviewDialog`; if nothing is waiting, a message explains the runner
and Import batch file paths.

### Review dialog

`AccountImportReviewDialog` in `src/gui.py` (shown for the current Data tab and its
loaded/unsaved graph) provides:

1. **Waiting batch selector** — one entry per pending batch (collection time, flow
   labels/statuses, profile). Multiple batches can be reviewed one at a time. A
   batch removed after import disappears from this list.
2. **Coverage** — source, profile context if present, each flow's status, date range,
   record counts, stop/partial reason and warnings (`account_coverage_text`).
3. **Person** — a dropdown of `Person` nodes currently in the Data tab, defaulting
   to the current app owner `Person` when present, otherwise the first Person. Every
   interaction in the batch is attached to the chosen `Person`. If the batch has
   interactions and no Person exists, preview explains what is missing and Apply is
   disabled.
4. **Live preview** — calls `account_import.plan_import` read-only and shows:
   - new/updated/unchanged resource and relationship counts (`plan["summary"]`),
   - the person interactions will belong to,
   - plan warnings,
   - a sample table of up to 200 new/updated records with Action (`New`/`Update`),
     Kind (Video/Watched/...), Item and Details. Resource rows show key/URL or
     changed fields; watched rows show `count`, `first`, `last`; updates show
     before → after values. `account_plan_preview` builds these rows.
5. **Optional removal** — only when an `amazon.lists` complete snapshot reports
   absent memberships, a checkbox offers to remove those imported links. It is off
   by default; absent items are kept otherwise. Phase 5 Netflix batches never show
   it.
6. **Apply to Data tab** — enabled only when there is something to add/update (or
   absent links are explicitly ticked). It:

   - re-runs `plan_import` against the current graph and selected Person;
   - calls `apply_plan`, updates `DataTab.next_id`, marks new items visible, refreshes
     the tree/quick suggestions and cancels any stale form edit;
   - removes the applied batch from the bridge inbox with
     `AccountBridge.remove_pending(batchId)`; the accepted-batch fingerprint stays,
     so a late retry with the same ID is still acknowledged as a duplicate without
     reappearing in the queue;
   - leaves changes **unsaved in the Data tab** and tells the user to use *Save
     changes to database*. It never writes SQLite itself;
   - flags generation data as changed so the existing scheduled topic generation
     can run when due;
   - updates the Data tab button label and Settings bridge status.

Applying an all-unchanged batch is disabled with a message; nothing is duplicated.
After the user saves and sends the same content again under a new batch ID, the
review shows zero new/updated records and no apply is possible. Re-importing an
already applied batch ID is handled by the bridge duplicate rule before review.

### Ontology model

Phase 2's contract/model was extended with the generic `video` Resource.type choice
for Netflix viewing history. `account_import.py`, the migration function,
`data/ontology.json` and the Phase 2 documentation are updated. `Resource.source`,
`Resource.sourceId`, `INTERACTION` (`kind=watched`, `count`, `first`, `last`, ...)
and provenance identity are used as designed in Phase 2.

## Verification

Python suite: **101 tests pass** (`venv\\Scripts\\python.exe -m unittest discover -s tests`).
New tests cover the `video` resource type, optional explicit `genres` validation and
planning, generator inclusion of generic video resources and source-genre mapping to
canonical genres, bridge `remove_pending` semantics, formatted coverage/batch labels
and preview rows for new/updated/unchanged Netflix records.

The real-browser smoke test (`tests/extension_smoke.py`) additionally verifies in
Edge 159 and Chrome 159:

- the Phase 4 runner scenarios (auto pause/resume, stop, manual pause, unexpected
  page, blocked link, unpaired start);
- the shared Netflix flow against synthetic Netflix-structure fixture pages:
  - reads the active synthetic profile name and pauses for confirmation;
  - opens `/account/profiles`, clicks the confirmed profile, follows the Watch
    history link, and reads only the Watched tab;
  - expands Show more across three pages, deduplicates/aggregates a rewatched title
    into `count=2` with the correct first/last dates, reports six titles from seven
    rows and delivers a batch with date range 2025-01-01 to 2026-12-31;
  - the delivered batch appears in the actual Phase 3 bridge inbox with source
    `netflix`, profile context, six `video` resources, six watched interactions and
    no memberships;
  - genre enrichment reads visible synthetic title pages: the film receives
    `["Comedies", "Action & Adventure Movies"]`, both episodes of the synthetic
    series receive the representative series genres
    `["Sitcoms", "Sci-Fi Series", "Comedy Series", "Action & Adventure Series"]`
    from one grouped lookup, and the two documentary films each receive
    `["Documentaries"]`;
- the synthetic Netflix fixture builds its description text with the date adjacent
  to the title (exactly as the live page does), so the date/title extraction is
  regression-tested against the real text shape rather than a convenient spaced
  version;
- a page-limited run (`fixturePageLimit=2`) pauses with **Page limit reached** after
  two pages/five titles/six entries; the pause reports that progress and offers
  **Get 100 more pages**, **Get all remaining pages** and
  **Finish & export current selection**;
- choosing **Finish & export current selection** performs genre enrichment for the
  collected titles, then ends as `partial` and delivers a batch containing all five
  titles and five aggregated interactions read so far, with date range
  2026-10-05 to 2026-12-31, genres on the collected titles, and the stop
  reason/warning
  `Finished at the 2-page limit; 5 titles and 6 entries were kept.`;
- choosing **Get 100 more pages** continues to the final fixture page and completes
  with six resources, six interactions and date range 2025-01-01 to 2026-12-31;
- choosing **Get all remaining pages** at a page-limit pause reads through to the end
  of the fixture in one go and delivers a complete batch;
- clicking **Stop & export** while the flow is still running (the fixture delays its
  Show more update by 350 ms to leave a deterministic window) ends as `partial` and
  delivers the pages already read instead of an empty file;
- after an accepted batch, reopening the popup shows resource counts plus a Last run
  delivery line saying it was sent to the app and to click Review in the Data tab;
- the test/developer flows do not build a batch, and the runner does not store an
  unsent-batch draft for them.

A separate GUI smoke run (temporary data directory, withdrawn Tk window) verified
the app review path: a Netflix-shaped batch loaded into the bridge made the Data tab
label show one waiting batch; the dialog displayed coverage, the person and four
new sample rows; applying added two `video` resources and two watched interactions
to the Data tab, removed the batch from the inbox and reset the label; loading the
same records under a new batch ID produced two unchanged resources/two unchanged
interactions, no sample rows and a disabled Apply button.

### Manual real-account check still recommended

The production flow was developed against the DOM observed in Phase 1 and the
fixture pages replicate that structure, but an actual Netflix account was not driven
by the automated smoke test. Before relying on it, load `extension/` unpacked, pair
with the app, select **Netflix viewing history**, confirm your profile and let one
run finish; then review/apply it in the Data tab and save. Netflix page changes can
break selectors; the flow's response is to pause or fail visibly, not to guess.

## Deliberate boundaries

- Only the Watched tab of one confirmed profile is read. Rated, My List, downloads,
  playback, account payment/settings, devices and profiles are not read or changed.
- The flow does not switch profiles, does not click Clear all/delete/report actions,
  and does not use Netflix's Download all control.
- Titles are aggregated from visible history rows only; episode/series relationships
  are not inferred by text. A future phase can enrich `video` resources with
  film/series/episode links.
- No batch is persisted by the extension after a failed delivery unless the user
  saves the fallback file; closing the runner discards it.
- The app still requires an explicit **Save changes to database** after applying.

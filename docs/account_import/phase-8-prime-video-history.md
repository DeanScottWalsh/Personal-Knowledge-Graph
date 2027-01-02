# Account import - Phase 8 Prime Video watch history

Status: **implemented**. The extension now provides a **Prime Video history** flow
(extension 0.7.0) alongside **Netflix history & ratings** and **Amazon orders**. It
reads the visible Prime Video watch-history page for the active Prime Video profile,
follows the page's infinite-scroll loading, aggregates watched movies/series, and
delivers one `amazon.prime_video.watch_history` flow for review/apply.

Amazon product lists were added in Phase 9 (see `phase-9-amazon-product-lists.md`).
Phase 10 added expander-row counting for series without a numeric badge and moved
the extension to version 0.9.0 (see `phase-10-hardening.md`).

## Live watch-history check

The Prime Video watch-history page at
`https://www.amazon.co.uk/gp/video/settings/watch-history` was re-inspected live:

- The page is on `www.amazon.co.uk` and has the Prime Video header with
  `button[data-testid="pv-nav-account-and-profiles-dropdown-trigger"]`.
- The active profile is exposed as a `data-testid^="active-profile-"` element whose
  suffix is the profile name (URL-decoded if encoded). More than one marker can be
  present (one visible, one hidden); the flow prefers the visible marker, then falls
  back to the first.
- The list root is `[data-testid="activity-history-items"]`.
- Date groups are group `<li>` elements containing
  `div[data-testid="wh-date-<DD Month YYYY>"]` (with the heading inside) and an inner
  list of items with `[data-testid="activity-history-item"]`.
- Each item has a detail link `/gp/video/detail/<gti>?ref=...` (the GTI is a
  26-character alphanumeric id compatible with the `video:<id>` contract key), an
  image with `alt` text, link text, and a form/button for deleting the item. The flow
  never clicks the delete button or any account/settings action.
- Series items carry a badge `[data-testid^="wh-episodes-watched-"]`. In the current
  live page that badge is an expander labelled **Episodes watched**; some fixtures
  and variations show a numeric label such as `3 episodes watched`. Clicking the
  live expander reveals per-episode rows with text only (no episode GTI or detail
  link). The flow uses a numeric badge count when present; otherwise it clicks only
  that badge's expander, counts the visible expanded episode rows, and keeps the
  count on the series `watched` interaction without creating episode nodes or IDs.
- Movie items have no episodes-watched badge. The classification fallback treats a
  `Season <n>` title or episode-related control text as series, otherwise movie.
- `[data-testid="infinite-scroll-trigger"]` sits after the list. The inspected page
  initially showed 20 items across 14 date groups and loads more when scrolled; the
  history was not exhausted. The flow therefore uses its own end detection rather
  than relying on a visible end marker.
- Delete controls are visible in each item's form and ignored; only the item's
  detail link, title/alt text, date group and episodes-watched badge are read.

## Flow implementation

`extension/lib/prime_flow.js` defines `createPrimeVideoSite`,
`makeAmazonPrimeHistoryFlow`, and the production `AMAZON_PRIME_HISTORY_FLOW`.

### Site adapter and permissions

- Origin: `https://www.amazon.co.uk`; optional host permission
  `https://www.amazon.co.uk/*` is the same one declared for Amazon orders. The runner
  requests it for the production flow.
- Resource URLs use `https://www.amazon.co.uk/gp/video/detail/<gti>` even when the
  fixture flow navigates a local fixture origin.
- Allowed paths: `/gp/video/settings/watch-history`, `/gp/video/storefront`,
  `/gp/video/profiles`, `/ap/*`, `/gp/sign-in`, `/gp/register` and
  `/errors/validateCaptcha`. Other Amazon paths are blocked/paused as unexpected.

### Entry, sign-in/check pauses and profile confirmation

1. The flow opens one visible working tab at
   `/gp/video/settings/watch-history`.
2. Recognized page states: **challenge** (captcha), **sign_in** (`/ap/...`, password
   field), **history** (`activity-history-items` root or the watch-history path/title),
   and **other** (unexpected pause).
3. Sign-in/check pauses show the same pause reasons as the other Amazon flow; after
   Resume the flow returns to the target watch-history URL.
4. The flow reads the active Prime Video profile from the visible
   `active-profile-<name>` marker and pauses with **Confirm profile**:
   `Active Prime Video profile: "NAME"...`. After Resume it reads the name again; if
   it changed it pauses again for the new name. The flow never switches profiles
   itself. The user can change profile normally in the working tab before Resume.
5. After confirmation the flow navigates back to the watch-history URL, waits for the
   history root and treats zero items after a short settle as a warning/empty history.

### Infinite-scroll loading and end detection

1. The flow reads all currently rendered date groups and items.
2. It scrolls to the bottom of the page, scrolls the infinite-scroll trigger into view
   and dispatches a scroll event. It then waits up to 5 seconds for the item count to
   grow.
3. When the count grows it re-reads the entire visible list, deduplicating rows by
   `(GTI, date, title)` occurrence so earlier rows are never counted twice. It continues
   until:
   - the trigger disappears and the count stays stable after a short settle window; or
   - two consecutive scroll waits produce no new rows while the trigger remains; or
   - the configured item limit is reached; or
   - the user stops the run.
4. The default cap is **1000 history rows** (`DEFAULT_PRIME_HISTORY_ITEM_LIMIT`). If
   the cap is reached, the flow stops scrolling, keeps everything read and finishes as
   **partial** with `Stopped at the N-item history limit; R rows and T titles were
   kept.`. A test-only `fixtureItemLimit` overrides the cap for the fixture flow.
5. The flow never removes items, never submits the delete forms and never clicks
   profile/settings links.

### Item parsing and aggregation

For each visible row:

- `titleId` = `/gp/video/detail/<gti>` path segment;
- `title` = best non-empty link text, aria-label or image `alt`;
- `date` = nearest preceding `wh-date-<DD Month YYYY>` group, parsed with the shared
  en-GB `DD Month YYYY` date parser into ISO `YYYY-MM-DD`;
- `isSeries` if an episodes-watched badge exists, a `Season <n>` appears in the
  title, or episode-related button text appears; otherwise `movie`;
- `badgeCount` = numeric `N episodes watched` text when present;
- `expandedEpisodeCount` = visible `activity-history-item-episode` rows in the adjacent
  expanded container after the flow opens the badge expander for a series row that has
  no numeric badge. Only the episodes-watched badge is clicked; delete and account
  controls are never touched. If the expander cannot be opened, the row falls back to
  one watch.

Resources are aggregated by GTI across dates/pages:

- Resource: `key="video:<gti>"`, type `series` or `movie`, name = first parsed title,
  URL `https://www.amazon.co.uk/gp/video/detail/<gti>`.
- Interaction: one `watched` record per GTI with:
  - `count` = sum of the row watch counts (numeric badge count when present, else the
    expanded visible episode-row count when available, else 1 per row);
  - `first` / `last` = earliest and latest parsed dates across rows.
- Rows with unreadable title link/date are skipped and counted in the partial reason
  (`N history rows were skipped...`).

The date range is the min `first`/max `last` over the aggregated interactions. No
episode resources are created because the visible expander exposes no episode GTI or
detail URL; the series row remains a `series` resource with its watched count.

### Flow output

```json
{
  "flow": "amazon.prime_video.watch_history",
  "status": "complete",
  "stopReason": null,
  "warnings": [],
  "dateRange": {"first": "2026-08-01", "last": "2026-12-31"},
  "resources": [
    {
      "key": "video:10000000000000000000000001",
      "type": "movie",
      "name": "Synthetic Prime Film One",
      "url": "https://www.amazon.co.uk/gp/video/detail/10000000000000000000000001"
    },
    {
      "key": "video:10000000000000000000000002",
      "type": "series",
      "name": "Synthetic Prime Series - Season 1",
      "url": "https://www.amazon.co.uk/gp/video/detail/10000000000000000000000002"
    }
  ],
  "interactions": [
    {
      "resource": "video:10000000000000000000000001",
      "kind": "watched",
      "count": 2,
      "first": "2026-08-05",
      "last": "2026-12-31"
    }
  ],
  "memberships": []
}
```

While running, **Stop & export** catches `RunStopped` during scroll/reading and
returns the titles/rows collected so far as a **partial** batch (if any title exists);
a stop before any title exists still ends in `stopped` with no batch. The partial
output provider is also registered for unexpected unwinds. Unreadable rows and the
item cap produce explicit partial coverage reasons/warnings.

## Runner integration

- `extension/runner/runner.js` lists **Prime Video history** as an account flow.
  **Developer test flows** includes **Prime Video fixture flow** only when the runner
  URL contains a local loopback `primeFixtureBase` (same validation as the Netflix and
  Amazon fixture bases).
- A test-only `fixtureItemLimit` URL parameter (1..10000) overrides the item cap for
  the fixture flow.
- Flow notes/permission host handling and the runner privacy text cover the new flow.
  Manifest version is **0.7.0**, so the popup's versioned runner URL refreshes stale
  runner tabs.

## Review and apply

No new contract/app schema change was needed: Phase 2 already supports
`amazon.prime_video.watch_history` with Resource types `movie`/`series`/`episode` and
`watched` interactions. The app bridge validates the delivered batch, and the Data tab
review preview shows `Film`/`Series` resources and `Watched` interactions with
`count`, `first`, `last`; applying creates/updates Resource nodes with source
`amazon.co.uk`, sourceId `video:<gti>`, and Person `INTERACTION` edges of kind
`watched`. Nothing is saved to SQLite until **Save changes to database**.

## Fixtures and verification

`tests/fixtures/prime_fixture/prime_history.html` reproduces the live structure:

- header with dropdown trigger and visible
  `active-profile-Synthetic%20Profile` marker (decoded to `Synthetic Profile`);
- date groups with `wh-date-...` markers and watch-history items with duplicate
  image/title links and delete buttons;
- a movie and a series row (plain `Episodes watched` expander that reveals 2 episode
  rows) initially, then a scroll-triggered second page with a repeated movie, a
  repeated series (plain `Episodes watched` expander that reveals 3 episode rows) and
  another movie, after which the trigger is removed.

`tests/extension_smoke.py` verifies in Edge and Chrome:

- selecting the Prime Video fixture flow, profile confirmation pause with the decoded
  profile name, scrolling to load the second page and delivering a complete batch;
- 2 scroll batches, 4 unique titles, 4 resources, 4 interactions and date range
  2026-08-01 to 2026-12-31;
- `Synthetic Prime Film One` aggregated count 2 (2026-08-05 to 2026-12-31), series
  `Synthetic Prime Series - Season 1` count 5 (2 expanded episode rows on the first
  page plus 3 expanded episode rows on the second page), and single watches for the
  other movies;
- resource types movie/series and live-style detail URLs;
- a fixture item limit (`fixtureItemLimit=3`) stopping after the first page with
  partial coverage, 3 titles, date range 2026-12-30 to 2026-12-31 and the item-limit
  reason/warning;
- all existing Netflix, Amazon orders, runner, popup and unpaired scenarios remain
  green.

Live DOM checks confirmed the profile marker, item/date structure, episode badge
expander, delete controls to ignore and infinite-scroll trigger. A full production run
against the live Prime Video account remains a manual user check because it uses the
user's signed-in session and profile.

Verification:

- `venv\Scripts\python.exe -m unittest discover -s tests -q` -> **121 tests OK**
- `venv\Scripts\python.exe tests\extension_smoke.py --browser edge` → **PASS**
- `venv\Scripts\python.exe tests\extension_smoke.py --browser chrome` → **PASS**

## Manual check after reload

Reload the unpacked extension (now 0.9.0). Choose **Prime Video history**, allow
access to `amazon.co.uk`, confirm the active Prime Video profile, let it scroll/load
the history, then use **Data tab → Review**, apply, and **Save changes to database**
when satisfied.

## Deliberate boundaries

- Reads only the visible Prime Video watch-history page; never deletes history, opens
  individual title details, changes profiles/settings or clicks account actions.
- Opens a series row's episodes-watched expander only to count visible episode rows;
  never creates episode resources or invents stable episode IDs or detail links.
- Does not use hidden APIs, cookies, passwords, background workers or bot-check
  bypass.
- Series watch counts use numeric badge text when shown, else the count of visible
  expanded episode rows, else one watch per visible row; the 1000-row cap reports
  partial coverage rather than claiming full history.

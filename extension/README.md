# Graph Knowledge Account Importer extension (Edge, Chrome and Firefox)

This folder is the unpacked Manifest V3 extension for Edge, Chrome and Firefox
(Firefox 128 or later). It contains pairing with the local app, a visible-tab runner,
a **Netflix history & ratings** flow, an **Amazon orders** flow, a **Prime Video
history** flow, an **Amazon lists** flow, and harmless developer test flows.

## Load it unpacked

### Edge or Chrome

1. Start the Graph Knowledge app and open **Settings → Account import connection**.
2. Open `edge://extensions` (or `chrome://extensions`) and enable **Developer mode**.
3. Choose **Load unpacked** and select this `extension` folder.
4. Click the extension toolbar icon. Enter the app address shown in Settings
   (default `http://127.0.0.1:48765`) and the pairing code created there, then choose
   **Pair with app**.
5. Choose **Open import runner**.

### Firefox

1. Start the app and open **Settings → Account import connection**.
2. Open `about:debugging#/runtime/this-firefox` → **This Firefox** → **Load Temporary
   Add-on...** and select `extension/manifest.json`. A temporary add-on is removed
   when Firefox closes; a released XPI needs signing for permanent installation.
3. Click the extension toolbar icon (or open the `moz-extension://` popup from the
   temporary add-on card), enter the app address and pairing code, then choose
   **Pair with app** → **Open import runner**.

## Netflix history & ratings

1. Select **Netflix history & ratings** in the runner and click Start. The first run
   asks the browser for access to `https://www.netflix.com/*` (optional host
   permission declared in the manifest).
2. A visible working tab opens at Netflix. Sign in there if needed and choose the
   profile you want normally in Netflix. The flow pauses for sign-in or profile
   selection and waits for you to click Resume.
3. The runner shows the active profile name and pauses for confirmation. Click
   Resume only if it is the profile you want. The flow then opens that profile's
   Watch history and reads the Watched tab.
4. It clicks **Show more** until the control disappears. After 100 history pages it
   pauses with **Page limit reached** and shows how much has been collected. Choose
   **Get 100 more pages** to continue in 100-page batches, **Get all remaining
   pages** to read through to the end without pausing again, or **Finish & export
   current selection** to keep what has been read so far as partial data. Rows are
   aggregated into one watched interaction per title (count plus first/last visible
   date). While the flow is running, **Stop & export** also keeps everything
   collected so far.
   After the history has been read (unless you chose Finish at the history page
   limit), the flow opens the same profile's Rated tab and reads its rows across
   **Show more** pages. Each row becomes one `rated` interaction with the visible
   rating (`thumbsDown`, `thumbsUp` or `twoThumbsUp`) and optional date. The Rated
   list has the same 100-page pause choices. The extension never changes settings,
   removes history or ratings, or clicks other account actions.
   After history and ratings have been read (including the graceful Finish action),
   the flow reads genres from up to 30 of the most recent title groups' Netflix
   title pages. Episodes with the same series prefix share one lookup. Genres are
   attached to each imported Resource and used by Graph Knowledge's
   topic/genre generation.

5. When the run finishes, the runner builds a schema-version-1 batch (complete or
   partial) and posts it to the open paired app. The normal path is direct: the
   **Send to app** card should say **Accepted**, and the popup's **Last run** card
   says **Sent to the app**.
   If direct delivery fails, **Retry send** and **Save batch file** are offered. A
   built batch is also kept as an unsent draft in extension storage, so closing and
   reopening the runner restores it for retry/save. **Save batch file** downloads
   `graph-knowledge-batch-<batchId>.json` to the browser's Downloads folder.
6. In the app, open the **Data** tab. The Import row
   `Review data collected by the browser extension (1 waiting)` appears when a batch
   has been accepted. Click **Review**, choose the `Person`, check coverage and the
   sample preview, then **Apply to Data tab**. Nothing is saved to SQLite until
   **Save changes to database**.
   **Settings -> Import batch file...** is only the fallback for a batch saved to
   Downloads; choose that file there, then use **Review** in the Data tab.

## Amazon orders

1. Select **Amazon orders** in the runner and click Start. The first run asks the
   browser for access to `https://www.amazon.co.uk/*` (optional host permission in
   the manifest).
2. A visible working tab opens at the Amazon.co.uk orders page. If Amazon asks you to
   sign in or complete a check, the runner pauses with **Sign-in needed** or **Check
   needed**; finish that step in the working tab and click Resume.
3. The flow reads the enabled year filters (`year-YYYY`) from the orders page, then
   visits each year in turn and follows **Next** pagination. It skips empty years,
   ignores order numbers/totals/recipients and all order-action links, and never
   opens order details.
4. Each `/dp/<ASIN>` product link becomes an **`Item`** node; products are counted
   once per order card and aggregated into a `PURCHASED` link with first/last order
   dates. After the order pages are read, the flow visits up to 30 unique product
   pages and stores category breadcrumb levels (first two for ordinary items, up to
   eight for books) plus a broad item type
   (`device`, `clothing`, `health`, `household`, `grocery`, `book`, `other`); missing
   categories warn and fall back to `other`. Unreadable cards/links are skipped and
   reported as partial coverage. After 100 pages it pauses with **Page limit reached**
   and the same Get 100 more pages / Get all remaining pages / Finish & export
   choices; **Stop & export** while running keeps items collected so far.
5. When finished, the runner sends one validated batch with flow `amazon.orders` to
   the app for review. Use **Review** in the Data tab, choose the Person, preview,
   apply, then **Save changes to database**.

## Prime Video history

1. Select **Prime Video history** in the runner and click Start. The browser asks once
   for access to `https://www.amazon.co.uk/*` if it is not already granted.
2. A visible working tab opens at the Prime Video watch-history page. If Amazon asks
   you to sign in or complete a check, the runner pauses and waits for you in the
   working tab.
3. The runner shows the active Prime Video profile name and pauses for confirmation.
   Change profile normally in the working tab first if needed; click Resume only when
   it is the profile you want. The flow re-checks the active profile name after Resume.
4. It reads the visible watch-history rows by date, scrolls to trigger more history
   loads, and stops when the list stops growing, the trigger disappears, 1000 rows are
   reached, or you stop the run. Movie rows become `movie` resources; rows with an
   episodes-watched badge or season title become `series` resources. Repeated titles
   aggregate into one `watched` interaction with count and first/last dates. Delete
   buttons and profile/settings links are never clicked. When a series row has no
   numeric episode count, the flow opens only its **Episodes watched** expander to
   count the visible episode rows it reveals, then keeps the count on the series
   `watched` interaction; it never creates episode resources or invents episode IDs.
   If the expander cannot be opened, the row contributes one watch.
5. When finished, the runner sends one validated batch with flow
   `amazon.prime_video.watch_history` to the app for **Data tab → Review → Apply →
   Save changes to database**.

## Amazon lists

1. Select **Amazon lists** in the runner and click Start. The browser asks once for
   access to `https://www.amazon.co.uk/*` if not already granted.
2. A visible working tab opens at Your Lists. Sign in or complete checks in that tab
   if the runner pauses.
3. The flow reads standard wishlist links from the lists page, visits each standard
   wishlist, and reads product links, names, added dates and quantities. Visible
   Load more/Show more or pagination links are followed when present; delete buttons
   and hidden widgets are ignored.
4. **Alexa Shopping Lists are not parsed.** Their links are counted and skipped, the
   run is marked partial with an explicit warning, and no Alexa content is read.
   Product page categories are read for up to 30 unique products (same item types as
   orders). Because an Alexa skip makes the flow partial, complete-list
   absent-membership reporting is conservatively skipped for that run; standard
   memberships still add or update in place. A complete snapshot with no skipped lists
   can report absent memberships for the explicit opt-in removal checkbox in review.
5. When finished, the runner sends one `amazon.lists` batch (product lists, Items,
   `CONTAINS` memberships). Review it in the Data tab, choose a Person if needed,
   apply, then **Save changes to database**.

The flows use the page structures recorded in
`docs/account_import/phase-1-feasibility.md`. Netflix and Amazon can change their
pages; when a recognised page or control does not appear the runner pauses or fails
with a visible reason instead of guessing. If the pairing is revoked or the app is
offline, no batch is accepted and the fallback file remains available.

## Developer fixture flows

`tests/extension_smoke.py` starts temporary app bridge and fixture servers and runs
the extension in Edge, Chrome or Firefox:

```text
venv\Scripts\python.exe tests\extension_smoke.py --browser edge
venv\Scripts\python.exe tests\extension_smoke.py --browser chrome
venv\Scripts\python.exe tests\extension_smoke.py --browser firefox
```

It covers the standalone runner test flow and developer Netflix, Amazon orders,
Prime Video and Amazon lists fixture flows that use the same production logic against
local synthetic pages. The same standard-library harness also runs in Firefox via
`--browser firefox` using Marionette to install the temporary add-on and drive all
scenarios. Fixture flows are registered only when the runner URL includes
a `netflixFixtureBase`, `amazonFixtureBase`, `primeFixtureBase` or `listsFixtureBase`
query parameter; normal use never contacts those pages. The test flow is developer-only and requires the fixture server started
by the smoke script.

Google Chrome 137+ ignores `--load-extension` from the command line. The smoke test
loads this folder through DevTools `Extensions.loadUnpacked` for Chrome; for manual
use, load it unpacked on `chrome://extensions` as above.

## Package releases

Build deterministic Chromium and Firefox release archives (manifest at the archive
root, with `manifest.json`, `README.md`, `LICENSE`, `lib/`, `popup/` and `runner/`):

```text
venv\Scripts\python.exe scripts\package_extension.py
```

By default this writes both:

- `dist/graph-knowledge-account-importer-1.0.0.zip` for Edge/Chrome.
- `dist/graph-knowledge-account-importer-1.0.0-firefox.xpi` for Firefox (includes
  `browser_specific_settings.gecko` with id and minimum version 128.0).

Use `--target chromium` or `--target firefox` to build just one archive. Unzip the
Chromium ZIP and use **Load unpacked**; the Firefox XPI is unsigned, so use it for
temporary loading or submit/sign it for permanent distribution.

## Files

| Path | Purpose |
|---|---|
| `manifest.json` | MV3 permissions, loopback host permission, optional account-site permissions, pinned Chromium unpacked key, and Firefox Gecko id/minimum version. |
| `lib/platform.js` | Shared `browser`/`chrome` API entry point. |
| `lib/bridge_client.js` | Pairing, status, batch delivery and storage calls to the app's loopback bridge. |
| `lib/batch.js` | Builds a Phase 2 version-1 batch from a completed flow result. |
| `lib/runner_core.js` | Run lifecycle, visible-tab primitives, pause/resume/stop, partial coverage and result. |
| `lib/netflix_flow.js` | Netflix viewing-history and ratings flow plus pure date parsing and testable page functions. |
| `lib/amazon_flow.js` | Amazon.co.uk orders flow, order-date/category parsing, year-filter/pagination and product-page enrichment, and testable page functions. |
| `lib/prime_flow.js` | Prime Video watch-history flow, profile check, infinite-scroll loading, movie/series aggregation and item cap. |
| `lib/amazon_lists_flow.js` | Amazon standard wishlist flow, Load more/pagination, memberships, category enrichment and Alexa-list skipping. |
| `lib/test_flow.js` | Developer-only fixture flow for the runner lifecycle; no account pages or data. |
| `popup/` | Pairing and connection popup. |
| `runner/` | Import runner with flow selection, controls, progress, coverage and batch delivery. |

No background service worker is registered; collection runs only in the visible
runner and working tab. The extension does not read passwords, cookies, browsing
history or network traffic.

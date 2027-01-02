# Account import - live verification checklist

Use this after reloading the unpacked extension (version 1.0.0) and restarting the
app. Automated smoke tests cover synthetic fixtures; these checks use the real
account pages and stay manual because they depend on your signed-in session.

## Before each check

- Start the app and open **Settings → Account import connection**; confirm the
  receiver is listening and paired with the extension.
- Use the visible runner tab. Complete any sign-in or check prompt yourself; never
  paste passwords or codes into another page.
- After a run reaches **Accepted**, open the app **Data** tab → **Review**, inspect
  coverage/preview, apply only what you want, then choose **Save changes to database**
  to persist.

## Netflix history and ratings

1. Start **Netflix history & ratings**; sign in and choose a profile normally.
2. Confirm the runner shows the profile name you intend to collect. Try switching to
   a second profile before Resume to verify the name is re-read and confirmed again.
3. Expected: only that profile's Watched and Rated tabs are read; multi-page runs
   pause at the 100-page limit with the 100-more / all-remaining / finish choices.
4. Fallback: sign-in/profile pauses repeat; Stop & export keeps collected rows as
   partial data; no SQLite write happens until Save changes to database.

## Prime Video history

1. Start **Prime Video history**; switch profiles in the working tab if desired and
   confirm the runner shows the chosen active profile after Resume.
2. Let infinite scrolling load multiple pages.
3. Expected: movie rows become `movie` Resources; series rows with a numeric badge
   use that count; series rows with an **Episodes watched** expander count the visible
   expanded episode rows without creating episode Resources; repeated titles aggregate
   into one `watched` interaction with count/first/last. Check that no delete button
   or account/settings link was activated.
4. Watch for the 1000-row cap: it ends partial with the item-limit stop reason.
5. Fallback: an expander that does not open leaves one watch for that row; Stop &
   export keeps titles collected so far as partial data.

## Amazon orders

1. Start **Amazon orders**; complete sign-in/check in the working tab.
2. Let it read the enabled year filters and paginate. Include a year with mixed
   ordinary products and, if present, a subscription/digital order card.
3. Expected: each `/dp/` product becomes an `Item` with `PURCHASED` link; product-page
   categories enrich up to 30 products (first two breadcrumb levels; up to eight for
   books); missing category pages warn and fall back to `other`.
4. Fallback: unreadable order cards/links make the run partial; page-limit pause
   offers continue/all-remaining/finish; Stop & export keeps collected Items.

## Amazon standard wishlists

1. Start **Amazon lists**. If the account has an Alexa Shopping List, leave it in
   place; also have a standard list with more than 10 items and, ideally, a custom
   list.
2. Expected: standard lists become `productList` Resources; products become `Item`
   nodes; memberships become `CONTAINS` links with added date/quantity when visible.
   Visible **Load more/Show more** or next pagination is followed; hidden widgets
   are ignored.
3. Expected for Alexa accounts: the flow is **partial** with the explicit
   “Alexa Shopping List link was skipped” reason/warning. Memberships still import or
   update, but the review dialog does **not** offer complete-snapshot absent-member
   cleanup for that run.
4. Fallback: if Load more does not grow the list, the list ends with a warning; if a
   next link would leave the allowed pages, collection stops partial; delete/reorder
   controls are never clicked.

## App migration and rejected suggestions

1. Open an older database containing Amazon product Resources. Expected on startup or
   database switch: ontology upgrades, the status reports the migration to `Item` /
   `PURCHASED`, and Save changes to database is required to keep it. No pending batch
   is needed.
2. Open **Settings → Rejected topic and genre suggestions**. Expected: previously
   removed Topic/Genre/Related Topic entries are listed; **Allow selected again** or
   **Allow all again** removes them from `data/settings.json` without changing other
   settings, and a later generation run may propose them again.
3. Confirm `data/settings.json` and `data/account_bridge.json` retain existing
   unrelated values after these actions.

## Firefox manual check

1. Open `about:debugging#/runtime/this-firefox` in Firefox 128 or later, choose
   **Load Temporary Add-on...**, and select `extension/manifest.json`.
2. Open the extension popup, pair with the app, and confirm the app Settings shows the
   client as `Graph Knowledge Firefox extension`.
3. Start the Netflix flow once. Expected: Firefox prompts for `netflix.com` access
   (optional host permission); allow it and continue. If access is denied, the runner
   explains that access was not granted and opens no working tab.
4. Start the Amazon flows once and allow `amazon.co.uk` access. Run through the same
   checks above; the visible working tab should navigate normally (no initial
   `about:blank` unexpected-page pause), and batches should accept into the app for
   review.
5. Temporary add-ons disappear when Firefox closes; for permanent local use, sign or
   load the packaged XPI through an appropriate distribution path.

## Release packaging check

1. Run `venv\Scripts\python.exe scripts\package_extension.py`.
2. Expected: `dist/graph-knowledge-account-importer-1.0.0.zip` (Edge/Chrome) and
   `dist/graph-knowledge-account-importer-1.0.0-firefox.xpi` (Firefox) are created,
   each with `manifest.json` at the archive root.
3. Unzip the Chromium ZIP and load it unpacked on `edge://extensions` or
   `chrome://extensions` (Developer mode). Confirm the popup opens and the runner
   lists Netflix, Amazon orders, Prime Video and Amazon lists flows.
4. Extracting the Firefox XPI gives the same extension files with Gecko metadata; an
   unsigned XPI is for temporary loading or signing, not permanent release-channel
   installation.

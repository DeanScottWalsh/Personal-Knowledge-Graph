# Account import - Phase 9 Amazon product lists

Status: **implemented** (introduced in extension 0.8.0; current release 0.9.0).
The extension provides an **Amazon lists** flow alongside **Netflix history & ratings**, **Amazon orders** and **Prime Video
history**. It reads standard Amazon.co.uk wishlist pages, records each standard list as
a `productList` Resource, each product as an `Item` (including product-page category
enrichment), and each membership as a `CONTAINS` relationship with optional added date
and quantity.

Alexa Shopping Lists are **explicitly deferred**: their non-empty item DOM was never
observed or verified, so the flow does not attempt to parse them. They are counted,
skipped and reported in coverage.

## Live lists-page check

The live pages were inspected before implementation:

- `/hz/wishlist/ls` showed the account's default wishlist plus sidebar list links
  `a[id^="wl-list-link-"]`:
  - a standard list link `/hz/wishlist/ls/<listId>?ref=...` with title span
    `[id^="wl-list-entry-title-"]` and privacy span
    `[id^="wl-list-entry-privacy-"]`;
  - an Alexa Shopping List link `/gp/alexa-shopping-list?externalId=<listId>&...`.
- The standard list page has `#profile-list-name` (list name) and `#listPrivacy`.
- Product rows are visible `[data-itemid]` list items. Each row has:
  - duplicate image/title links to `/dp/<ASIN>/?coliid=...&colid=...&psc=1&...`;
  - product title text in `[id^="itemName_"]`;
  - added date in `[id^="itemAddedDate_"]` (text like `Item added 30 December 2026`);
  - quantity in `[id^="itemQuantityRow_"]` (text like `Quantity: 1`);
  - price (`itemPrice_...`/`data-price`), priority (`itemPriority...`), comments
    (`itemComment...`), `data-reposition-action-params` (with a session `sid`) and
    delete/action buttons, all excluded from the batch.
- The observed list had 10 items. The only live "Load more" button found was inside a
  hidden Rufus chat widget (`#rufus-load-history-button-container`,
  `display: none`), not the wishlist. The flow scopes to visible controls inside
  `#wishlist-page`, so hidden widget buttons are ignored.
- A custom wishlist page and lists longer than one page were not verified live.
  Phase 1 notes as much; the flow handles visible in-page **Load more / Show more**
  buttons and pagination next links if present, with a safety cap of 100 pages per
  list reported as partial coverage if reached.

## Flow implementation

`extension/lib/amazon_lists_flow.js` defines `createAmazonListsSite`,
`makeAmazonListsFlow`, and the production `AMAZON_LISTS_FLOW`.

### Site adapter and permissions

- Origin: `https://www.amazon.co.uk`; the existing optional host permission covers
  all Amazon flows and is requested in the Start click gesture.
- Allowed paths: `/hz/wishlist/ls`, `/hz/wishlist/ls/<listId>`, product detail paths
  `/dp/<ASIN>` / `/gp/product/<ASIN>` for category enrichment, plus the shared
  `/ap/*`, `/gp/sign-in`, `/gp/register` and `/errors/validateCaptcha` sign-in/check
  paths. Alexa list URLs are never navigated.
- Canonical URLs stored in resources use `https://www.amazon.co.uk` even when the
  fixture flow reads local fixture pages.

### Entry, hub targets and interruptions

1. The flow opens a visible working tab at `/hz/wishlist/ls`.
2. Sign-in, check/captcha and unexpected-page pauses work as in the Amazon orders
   flow; after Resume the flow returns to the target URL.
3. The page function reads `wl-list-link` anchors:
   - `/hz/wishlist/ls/<listId>` links become standard list targets (deduplicated by
     list ID, preserving the displayed list title as fallback name);
   - `/gp/alexa-shopping-list` links increment `alexaCount` and are skipped.
4. If no standard links are present but the current page itself is a wishlist page
   (`#wishlist-page`/`#profile-list-name`), the flow derives the list ID from the URL
   path or item `colid` parameter and reads that list.
5. If there are no standard lists and no Alexa links, the flow records a warning and
   returns an empty complete `amazon.lists` flow.

### Reading each standard list

For each standard list:

1. Navigate to `/hz/wishlist/ls/<listId>` and wait for the wishlist page.
2. Extract the visible list name (`#profile-list-name`) and visible `[data-itemid]`
   rows.
3. For each row:
   - ASIN from the first `/dp/<ASIN>` or `/gp/product/<ASIN>` link; fallback to the
     `ASIN:<asin>` part of `data-reposition-action-params` if the link is absent (the
     raw attribute is never stored or returned);
   - name from `[id^="itemName_"]`, then link text/aria-label/image `alt`, longest
     non-empty value;
   - added date from `[id^="itemAddedDate_"]` (or an `Item added ...` match in row
     text), parsed with the shared en-GB `DD Month YYYY` date parser;
   - quantity parsed from `Quantity: N` / `Qty: N` in `[id^="itemQuantityRow_"]`;
   - price, priority, comments and delete buttons are ignored.
4. Rows to the same list are deduplicated by `data-itemid`; products are unique by
   ASIN globally across lists. Missing ASIN/title rows are skipped and counted as
   partial coverage. An added date that cannot be parsed is omitted and warned.
5. **Load more / Show more:** if a visible enabled button inside `#wishlist-page`
   has text `Load more` or `Show more`, the flow clicks it and waits up to 6 seconds
   for the visible item count to grow, then re-reads the list. If no growth occurs the
   list ends there with a warning. Hidden page widgets are never considered.
6. **Pagination:** a visible `.a-pagination li.a-last:not(.a-disabled) a[href]` next
   link is followed after checking the allowlist. A next link outside the allowed
   pages ends collection with partial coverage instead of navigating away.
7. At 100 pages for one list (`DEFAULT_LIST_PAGE_LIMIT`), the flow stops that list
   and marks the run partial (`Stopped at the ...-page wishlist limit`).

### Product page category enrichment

After all lists are read, unique products are enriched from their `/dp/<ASIN>` pages
using the shared Amazon flow helper, up to 30 products (`DEFAULT_LIST_CATEGORY_LOOKUP_LIMIT`):

- first two breadcrumb labels are stored for ordinary items; book items keep up to 8
  labels (same rule as Amazon orders);
- category-to-Item-type mapping is the same as Phase 7
  (`device`/`clothing`/`health`/`household`/`grocery`/`book`/`other`);
- missed lookups and products beyond the lookup limit produce warnings, not partial
  coverage;
- a hard Stop during lists keeps the lists/items collected so far (without category
  enrichment); a stop during enrichment keeps data collected so far and adds a
  warning. The shared partial-output provider covers unexpected unwinds.

### Flow output

```json
{
  "flow": "amazon.lists",
  "status": "partial",
  "stopReason": "1 Alexa Shopping List link was skipped because Alexa lists are not supported.",
  "warnings": [
    "1 Alexa Shopping List link was skipped because Alexa lists are not supported."
  ],
  "dateRange": {"first": "2025-11-20", "last": "2026-12-30"},
  "resources": [
    {
      "key": "list:EXAMPLELIST1",
      "type": "productList",
      "name": "Synthetic Wish List",
      "url": "https://www.amazon.co.uk/hz/wishlist/ls/EXAMPLELIST1"
    },
    {
      "key": "product:B000000001",
      "type": "grocery",
      "name": "Synthetic Product One",
      "url": "https://www.amazon.co.uk/dp/B000000001",
      "categories": ["Grocery", "Drinks"]
    }
  ],
  "interactions": [],
  "memberships": [
    {
      "list": "list:EXAMPLELIST1",
      "item": "product:B000000001",
      "dateAdded": "2026-12-30",
      "quantity": 1
    }
  ]
}
```

`dateRange` is the min/max of supplied `dateAdded` values (or null). Memberships omit
`dateAdded`/`quantity` when not present/unparseable.

### Partial coverage rules

- **Alexa link(s) skipped:** status partial with reason
  `N Alexa Shopping List link(s) were skipped because Alexa lists are not supported.`
  (the warning and reason are included in flow warnings).
- **Unreadable rows:** skipped rows count toward partial coverage.
- **Load-more/pagination cap or blocked next link:** partial reason.
- **Unreadable added dates:** warning only; membership still imported without date.
- **Category lookup misses/limit:** warnings only, item `type` falls back to `other`.
- Stop during lists or category enrichment: partial with collected data.
- Because a flow with a skipped Alexa list is `partial`, the planner's
  complete-list-snapshot absent-membership reporting is conservatively not applied
  for that run; standard list memberships still import/update in place.

## Runner integration

- `extension/runner/runner.js` lists **Amazon lists** as an account flow.
- **Developer test flows** includes **Amazon lists fixture flow** only when the
  runner URL contains a local loopback `listsFixtureBase`.
- Flow notes and the runner privacy text cover the new flow; the manifest version is
  **0.8.0** so the popup's versioned runner URL refreshes stale runner tabs.

## Review and apply

No new app contract/planner changes were needed; Phase 2 already supports
`amazon.lists` with `productList` Resources, Item products and `CONTAINS`
memberships. The review dialog shows:
- **Product list** resources (name + URL),
- **Item** resources with type/categories,
- **List membership** rows with `dateAdded`/`quantity`.
Applying adds/updates lists, Item nodes and `Resource -[CONTAINS]-> Item` links;
previously imported product memberships absent from a complete list snapshot are
reported and removable only with the explicit opt-in checkbox. Saving remains the
explicit **Save changes to database** step.

## Fixtures and verification

New fixtures in `tests/fixtures/amazon_fixture/`:

- `lists_hub.html` — two standard wishlist links (default and custom) plus one Alexa
  Shopping List link.
- `wishlist_main.html` — standard wishlist with title/price/added date/quantity rows,
  duplicate image/title links, excluded priority/comment/session/price fields, delete
  buttons and a visible **Load more** button that appends a third item after 350 ms.
- `wishlist_custom.html` — second standard list with a shared product and another
  product, different added dates/quantities.

`tests/extension_smoke.py` verifies in Edge and Chrome:

- selecting the Amazon lists fixture flow and running it against the synthetic hub;
- reading 2 standard lists, 3 list pages (`Load more` expansion on the first list,
  second list), 4 unique products and 5 memberships;
- skipping the Alexa link: partial coverage with the exact stop reason/warning;
- categories for four products via the shared product-page fixture;
- memberships with dates/quantities:
  - list1: B1 `2026-12-30` qty 1, B2 `2026-01-05` qty 2, B3 `2025-11-20` qty 1;
  - list2: B2 `2026-01-07` qty 4, B4 `2026-02-01` qty 3;
- batch date range 2025-11-20 to 2026-12-30;
- excluded price/priority/comment/order/session strings absent from the batch;
- all previous Netflix, Amazon orders, Prime Video, runner, popup and unpaired
  scenarios remain green.

Verification:

- `venv\Scripts\python.exe -m unittest discover -s tests -q` → **113 tests OK**
- `venv\Scripts\python.exe tests\extension_smoke.py --browser edge` → **PASS**
- `venv\Scripts\python.exe tests\extension_smoke.py --browser chrome` → **PASS**

## Manual check after reload

Reload the unpacked extension (now 0.9.0). Choose **Amazon lists**, allow access to
`amazon.co.uk`, let it read your standard wishlists (Alexa lists will be skipped and
reported), then use **Data tab → Review**, choose a Person if needed (memberships do
not require one; interactions would), apply, and **Save changes to database**.

## Deliberate boundaries

- Standard wishlist pages only; **Alexa Shopping Lists are not parsed** until a
  non-empty, sanitized DOM sample is available.
- Never edits/removes/reorders list items or clicks delete buttons; only visible
  Load more/Show more and allowed pagination next links may be used.
- Excludes prices, priority, comments, session IDs and other raw list metadata.
- Only up to 30 unique product pages are looked up for category enrichment.
- Product-list flow is partial when any Alexa list is skipped; complete-snapshot
  absent-membership cleanup is therefore conservative. Phase 10 keeps this policy as
  an explicit decision (see `phase-10-hardening.md`).

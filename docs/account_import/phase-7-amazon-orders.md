# Account import - Phase 7 Amazon.co.uk orders

Status: **implemented**. The extension provides an **Amazon orders** flow (extension
0.6.0) alongside **Netflix history & ratings**. It reads the visible Amazon.co.uk order
history for the signed-in account, traverses the year filters and pagination,
aggregates purchased products, enriches each unique product from its product page with
its category path and broad item type, and delivers one `amazon.orders` flow that the
review/apply path imports.

Prime Video history was added in Phase 8 (see `phase-8-prime-video-history.md`); Amazon product lists were added in Phase 9 (see `phase-9-amazon-product-lists.md`).

## Model correction: Item, not Resource

Products from Amazon orders are physical/purchasable things rather than information
artifacts, so they are stored as **`Item`** nodes, not `Resource` nodes. `Resource`
remains for digitally accessible/informational things (videos, articles, PDFs, books,
ebooks, websites, notes, etc.).

- New node `Item`: `name` (required), `type` (required; `device`, `clothing`, `health`,
  `household`, `grocery`, `book`, `other`), optional `url`, `description`, `categories`
  list, `source` and `sourceId`.
- New relationship `Person -[PURCHASED]-> Item` with optional `count` (int), `first`
  and `last` (date). Orders no longer create `INTERACTION` edges with
  `kind="purchased"`.
- `Resource.type` no longer includes `product`; `productList` remains a Resource type
  for the later lists phase. `CONTAINS` also has a `Resource -> Item` definition for
  list memberships.
- Imported `Item` identity uses the same provenance pair as Resources:
  `source="amazon.co.uk"` + `sourceId="product:<ASIN>"`.
- Physical books become `Item` with `type="book"` when the category maps to Book;
  ebooks/audiobooks can be represented as `Resource` with type `book` manually. The
  order list does not reliably reveal physical vs digital format, so the importer does
  not guess beyond the category.

`src/ontology.py` and `data/ontology.json` contain the `Item` node type and
`PURCHASED` relationship; `account_import.ensure_account_import_ontology` adds them to
older ontology files. Existing legacy Phase 7 data (Resource with `type="product"` and
`INTERACTION` with `kind="purchased"`) can be converted in place with
`account_import.migrate_legacy_product_nodes(nodes, relationships)`, which is also
called when the Data tab prepares account-import review. Converted nodes get
`Type="other"` until classified again.

## Live orders-page check

The Amazon.co.uk orders pages were re-inspected in the browser before
implementation. The structure matches and extends the Phase 1 findings:

- `/gp/css/order-history` is the entry page. It shows `.order-card.js-order-card`
  cards (10 on the observed first page) and a year filter
  `select#time-filter[name="timeFilter"]` inside `form.js-time-filter-form` with
  `action="/your-orders/orders"`. Enabled option values observed included `last30`,
  `months-3`, and `year-2027` down through `year-2006`.
- Selecting a year opens `/your-orders/orders?timeFilter=year-YYYY`. Page 2 is
  requested with `page=1` (zero-based page parameter). The `li.a-last a[href]` Next
  link on `year-2026` included both `timeFilter=year-2026` and `page=1`.
- Pagination is the standard `.a-pagination` list. An enabled next page is
  `li.a-last:not(.a-disabled) a[href]`; the last page uses a disabled next item with
  no link.
- A year with no orders (`year-2006` was checked) still shows `#time-filter` and no
  cards, with an empty-state element (`.a-section.a-spacing-top-medium.a-text-center`)
  whose text says the account didn't place an order in that period.
- Each order card has:
  - an order header `.order-header`; the order date is in a row sibling after the
    `Order placed` label (`span.a-color-secondary.a-text-caps`), shown as
    `30 December 2026`. Two cards on the observed 2026 page were subscription orders
    and used the label `Subscription charged on` instead; their date is still in the
    same header row and is parsed by the header-date fallback;
  - one or more `.delivery-box` product sections;
  - in each product section, an image link (`.product-image` with `img[alt]`) and a
    product title link (`.yohtmlc-product-title`) pointing to `/dp/<ASIN>`. Both
    links carry the same ASIN, so extraction must deduplicate by ASIN;
  - sensitive/irrelevant header text (Order #, Total, Ship to/recipient) and action
    links (Buy it again, Track package, Return or Replace Items, View order details).
    None of these are collected or sent in a batch.
- A card can contain several products and each product shares the card's order date.
  Quantity was not present on the observed cards.

## Live product-page check

Product links from the orders list open the product page at `/dp/<ASIN>` (the
observed navigation kept the `/dp/<ASIN>` path). The category breadcrumb is inside
`#wayfinding-breadcrumbs_feature_div` with links under `ul.a-unordered-list li a`.
The observed product had five levels, for example:

```text
Grocery › Drinks › Hot Chocolate & Malted Drinks › Cocoa › Ceremonial Cacao
```

The first **two** levels are stored (`["Grocery", "Drinks"]`); deeper levels are not
read, though the `categories` list can be extended manually later. A missing
breadcrumb leaves the item's type as `other` rather than guessing.

## Extraction and flow

`extension/lib/amazon_flow.js` defines `createAmazonSite`, `parseAmazonOrderDate`,
`mapAmazonItemType`, `makeAmazonOrdersFlow`, and the production `AMAZON_ORDERS_FLOW`.

### Site adapter and permissions

- Page origin: `https://www.amazon.co.uk`. The manifest already declares
  `https://www.amazon.co.uk/*` as an optional host permission; the runner requests it
  inside the Start click gesture for the production flow.
- Allowed path families are only the order-history pages, product pages and
  sign-in/check pages: `/gp/css/order-history`, `/your-orders/orders`, paths
  containing `/dp/<ASIN>` or `/gp/product/<ASIN>`, `/ap/*`, `/gp/sign-in`,
  `/gp/register` and `/errors/validateCaptcha`. Order-details and action links are
  not navigated.
- Product resource URLs use the live origin `https://www.amazon.co.uk/dp/<ASIN>` even
  when the developer fixture flow runs against a local fixture server.

### Entry, sign-in and check pauses

1. The flow opens one visible working tab at `/gp/css/order-history`.
2. The recognized page states are:
   - **challenge**: a captcha path/form field is present → pause kind `challenge`
     with a message to complete the check in the working tab, then Resume. The flow
     retries the target URL after Resume.
   - **sign_in**: `/ap/...`, a sign-in path, or a password/`#ap_password`/`#signInSubmit`
     field → pause kind `sign_in`, re-navigate to the target URL after Resume.
   - **orders**: `#time-filter` / `form.js-time-filter-form`, an order card, or a
     `/gp/css/order-history` / `/your-orders/orders` page whose title/heading is
     Your Orders.
   - **other**: pause kind `unexpected` with a visible message.
3. The flow does not sign in itself, does not switch Amazon accounts and does not
   read cookies, passwords or network traffic.
4. An unexpected page during navigation is paused the same way; after Resume the
   flow returns to the target URL.

### Year filters and pagination

1. From the initial orders page the flow reads enabled `#time-filter` option values
   matching `year-YYYY`. These are traversed in page order (newest year first), using
   `GET /your-orders/orders?timeFilter=<value>` for each year.
2. Within each year the flow reads the visible cards, then follows the enabled
   `li.a-last a[href]` Next link until there is no next link. The href is checked
   against the allowlist before navigation. If it points elsewhere, the flow stops
   adding pages, keeps what was collected, and marks the flow partial with a warning.
3. If no year filter options are found, the flow reads only the current default
   orders view (including its pagination), warns, and marks coverage partial because
   older orders may be missing.
4. The shared page limit is `100` pages across all year views and pages (a
   test-only `fixturePageLimit` overrides it for the fixture flow). At the limit with
   more pages/years remaining the runner shows **Page limit reached** with:
   - **Get 100 more pages** — raises the limit by 100 and continues;
   - **Get all remaining pages** — removes the limit for the run;
   - **Finish & export current selection** — finishes gracefully as a partial batch
     with the products and order cards collected so far.
5. Every visited empty year counts as a page read and is treated as an empty complete
   view, not an error.

### Order-card extraction

- Order date: find a leaf element whose trimmed text is `Order placed`, then look at
  its parent row's next sibling for a `DD Month YYYY` date. If that label/date is not
  found (for example the observed subscription cards labelled `Subscription charged
  on`), fall back to the first `DD Month YYYY` date inside the `.order-header`, then
  to the old `Order placed` text pattern over the card. `parseAmazonOrderDate` accepts
  full or common shortened English month names, validates a real calendar date, and
  returns ISO `YYYY-MM-DD`. Dates are never guessed.
- Products: look for links inside `.delivery-box` elements (fallback: the whole card)
  whose href contains `/dp/<ASIN>` or `/gp/product/<ASIN>` with a 10-character
  uppercase alphanumeric ASIN. For each ASIN, candidates are ranked:
  link text, then `aria-label`, then `img[alt]`; the best non-empty title is kept.
  Duplicate image/title links for the same ASIN are merged. Empty/overlong title
  candidates are trimmed or counted as unreadable links.
- A card with no parseable date or no titled product link is skipped and counted in
  the partial coverage reason/warning. Missing product titles on otherwise readable
  cards are also counted. Summary: `N order card(s) were skipped...` or
  `N product link(s) were skipped...`.
- No order number, total, recipient, address, price, quantity or comment is read or
  put into the batch.

### Product-page category enrichment

After the order pages have been read (including after a graceful page-limit finish or
an empty-year completion), the flow visits each unique product's `/dp/<ASIN>` page,
up to **30 most recent unique products** by default (`DEFAULT_CATEGORY_LOOKUP_LIMIT`):

- It waits for a product-page marker (`#wayfinding-breadcrumbs_feature_div`,
  `#wayfinding-breadcrumbs_container`, `#productTitle`, `#dp-container` or
  `#centerCol`). Sign-in/check pages pause with the same reasons as orders pages.
- Categories are taken from the first breadcrumb container with links, up to eight
  non-empty labels. Ordinary items keep only the first two labels; items mapped to
  `book` keep the whole (up to eight) breadcrumb path so the subject label is available.
- `mapAmazonItemType(categories)` maps the first breadcrumb category to the broad
  `Item.type`: Electronics/Computers/Cameras/Audio → `device`; Clothing/Fashion/
  Shoes/Jewellery → `clothing`; Health/Beauty/Personal care → `health`; Home/Kitchen/
  Garden/Furniture/Appliances → `household`; Grocery/Food/Drink → `grocery`; Books/
  Kindle/Audible → `book`; otherwise `other`. The raw `categories` list is also sent,
  so the source labels remain available.
- Products beyond the lookup limit, or pages where categories could not be read, keep
  `type="other"` (or their previous type on re-import) and generate a warning; these
  are warnings, not partial coverage, matching the genre-enrichment behaviour.
- A hard Stop during order pages returns immediately with what was collected and
  skips category lookups. Stop during category lookups keeps the enriched items so
  far and adds a warning.

### Book Items in topic and genre generation

`Item` nodes with `type="book"` are treated as book evidence by **Generate topics
and genres** in addition to `Resource` books:

- The whole category list is included in the book's embedding text and checked
  against the existing controlled genre cues/labels (`Item -[BELONGS_TO]-> Genre`,
  still requiring the existing two-evidence rule for a new Genre).
- The deepest non-generic category label is used as an explicit subject label. For
  example, the stored path ending in `Neuroscience` yields a new `Neuroscience` Topic
  (or links to an existing matching Topic) with `Item -[ABOUT {strength, origin}]-> Topic`.
  Generic path fragments such as Books, University Textbooks, Kindle Store and
  Audible are ignored as labels.
- A single book can therefore seed a new topic from its category subject label,
  without waiting for a multi-book cluster; Title/keywords/owner interest generation
  continues through the normal generator rules.
- Ontology has `ABOUT Item -> Topic` and `BELONGS_TO Item -> Genre` with `strength`
  and `origin`, matching the Resource equivalents so the review/apply path accepts
  the generated links.

### Purchase aggregation

Products are aggregated by ASIN across all visited year views and pages:

- Item resource: key `product:<ASIN>`, type = mapped item type (`other` fallback),
  name = first parsed product title, URL `https://www.amazon.co.uk/dp/<ASIN>`, and
  optional `categories` list of the first two breadcrumb levels (or the full path, up to 8, for books).
- Purchase interaction: one batch `purchased` record per ASIN with:
  - `count` = number of distinct order cards containing that ASIN (not link count;
    duplicate image and title links in one card count once);
  - `first` / `last` = earliest and latest order-card dates for that ASIN.
  The graph planner turns this into one `Person -[PURCHASED]-> Item` edge with
  `count`, `first`, `last`.

The card date is shared by all products in that order card. Because the observed page
does not show per-item quantity, `count` means orders containing the product, not
units purchased.

### Flow output

The flow returns one Phase 2 flow object:

```json
{
  "flow": "amazon.orders",
  "status": "complete",
  "stopReason": null,
  "warnings": [],
  "dateRange": {"first": "2025-11-20", "last": "2026-12-30"},
  "resources": [
    {
      "key": "product:B000000001",
      "type": "grocery",
      "name": "Synthetic Product One",
      "url": "https://www.amazon.co.uk/dp/B000000001",
      "categories": ["Grocery", "Drinks"]
    }
  ],
  "interactions": [
    {
      "resource": "product:B000000001",
      "kind": "purchased",
      "count": 2,
      "first": "2026-01-15",
      "last": "2026-12-30"
    }
  ],
  "memberships": []
}
```

Partial reasons cover the page-limit finish, skipped cards/links, missing year
filters and blocked next links. While running, **Stop & export** keeps the products
already read (if any) through the shared partial-output provider; a hard stop before
any product was found ends in `stopped` with no batch.

## Runner integration

- `extension/runner/runner.js` imports `AMAZON_ORDERS_FLOW` and lists **Amazon
  orders** as an account flow. The **Developer test flows** group contains an
  **Amazon orders fixture flow** only when the runner URL includes a local
  `amazonFixtureBase` (validated as a loopback `http://127.0.0.1` origin, same rule
  as the Netflix fixture).
- Flow selection shows the Amazon-specific description/note; a denied optional host
  permission now reports the host (for example `amazon.co.uk`) rather than hardcoding
  Netflix.
- `extension/runner/runner.html` privacy text was updated for both account flows.
- Manifest version is **0.6.0** so the popup's versioned runner URL refreshes an old
  open runner after reload.

## Review and apply

The contract now distinguishes Resource and Item record type mappings per flow:

- `amazon.orders` resources use `Item` type values
  (`device`, `clothing`, `health`, `household`, `grocery`, `book`, `other`) and optional
  `categories` (up to 8 labels; ordinary items use 2, books use the breadcrumb path);
  `genres` and `partOf` are only for Resources.
- `netflix.viewing_history`/`netflix.ratings` and Prime Video history resources remain
  Resources (`movie`, `series`, `episode`, `video`).
- `amazon.orders` batch interaction `kind="purchased"` must target an `Item`; it is
  planned as `PURCHASED`. `amazon.lists` memberships will connect a `productList`
  Resource to an `Item`.
- `plan_import` creates/updates `Item` nodes with `source`, `sourceId`, `type`,
  `name`, optional `url`, `description`, `categories`; extra manual categories beyond
  the imported ones are preserved on re-import once merged, and a manual non-`other` type
  is not downgraded when a later lookup produces `other`.
- In the Data tab review preview, Item resources display as kind **Item** with
  `Type: ...` and `Categories: ...` in details; purchases display as kind
  **Purchased** with `count`, `first`, `last`.
- Applying creates a `Person -[PURCHASED]-> Item` edge (updating in place on
  re-import). Nothing is written to SQLite until **Save changes to database**.

## Fixtures and verification

New fixtures live in `tests/fixtures/amazon_fixture/`:

- `orders_shell.html` — entry page with the filter select and synthetic year options
  (`year-2026`, `year-2025`, `year-2006`).
- `orders_2026_page0.html` — two order cards (the second uses the subscription-style
  `Subscription charged on` label to exercise the header-date fallback), two products
  on the first card, duplicate image/title `/dp/` links, sensitive order header fields
  and action links, and an enabled pagination Next link.
- `orders_2026_page1.html` — second 2026 page with a two-product order and disabled
  next link.
- `orders_2025.html` — a 2025 order for a repeated product.
- `orders_empty.html` — an empty year with the no-orders empty-state message.
- Synthetic product pages are served by the smoke handler at `/dp/<ASIN>` with
  breadcrumbs matching the live structure and multiple levels so truncation to two labels and the book full-path exception are verified.

`tests/extension_smoke.py` now verifies in Edge and Chrome:

- selecting the Amazon fixture flow and completing it against the synthetic pages;
- reading 4 views (2026 page 0, 2026 page 1, 2025, empty 2006), 5 unique items and
  5 purchased interactions, with `product:B000000001` count 2
  (2026-01-15 to 2026-12-30), `product:B000000003` count 2
  (2025-11-20 to 2026-12-30), and single purchases for products 2, 4 and 5;
- category enrichment: `B000000001` becomes `grocery` with `["Grocery", "Drinks"]`
  (truncated from 4 levels), `B000000002` `device`/`["Electronics & Photo",
  "Headphones"]`, `B000000003` `clothing`/`["Clothing", "Men's Clothing"]`,
  `B000000004` `household`/`["Home & Kitchen", "Bedding"]`, and
  `B000000005` `book` with all six levels including `Neuroscience`;
- deduplicating image/title links, aggregating across pages/years, parsing `DD Month
  YYYY` dates into ISO dates, and treating the empty year as empty;
- delivering a validated `amazon.co.uk` batch with flow `amazon.orders`, date range
  2025-11-20 to 2026-12-30, correct resource URLs/types/categories, and no order
  number/recipient/total strings;
- a page-limited run (`fixturePageLimit=1`) pausing at the 1-page limit with
  3 products from 2 order cards, then **Finish & export current selection** producing
  a partial batch with 3 items/interactions, enriched types/categories, date
  2026-12-30 and the partial reason/warning;
- the existing Netflix, runner, popup and unpaired scenarios remain green.

Live page checks confirmed the order header/date structure, product link duplication,
filter option values, preserved `timeFilter` in pagination links, the empty-year
message, and the product breadcrumb structure/labels. A full production run against
the live account remains a manual user check because it uses their signed-in Amazon
session.

Python verification:

- `venv\Scripts\python.exe -m unittest discover -s tests -q` → **113 tests OK**
- `venv\Scripts\python.exe tests\extension_smoke.py --browser edge` → **PASS**
- `venv\Scripts\python.exe tests\extension_smoke.py --browser chrome` → **PASS**

New Python tests cover Item categories/type validation and planning, preservation of
manual extra categories, legacy Resource/product → Item and INTERACTION/purchased →
PURCHASED migration, Item provenance identity, review preview rows for Item /
Purchased, and generator support for book Item category labels creating/attaching
Topics and controlled Genres.

## Manual check after reload

Reload the unpacked extension (now 0.6.0) from the browser extensions page. Choose
**Amazon orders** in the runner, allow access to `amazon.co.uk`, let it read the year
filters/pages and product categories, then use **Data tab → Review** and apply/save
when satisfied. Existing saved Resource/product data is migrated when opening the
review dialog; save the Data tab to persist it.

## Deliberate boundaries

- Reads order-history list pages and product pages only; never opens order details,
  invoices, returns, tracking, buy-again, cart or account settings and never clicks
  any action button.
- Excludes order numbers, totals, payees/recipients, addresses, prices, comments,
  quantities and payment information.
- Ordinary Items keep the first two product breadcrumb levels; books keep up to 8
  for subject labels. More can be added manually. Only up to 30 unique product pages
  are read per run by default.
- No hidden APIs, cookies, passwords, background worker or bot-check bypass.
- Quantity per line is not inferred; purchase count is the number of order cards
  containing the product.
- Applying still requires the explicit review step and **Save changes to database**.

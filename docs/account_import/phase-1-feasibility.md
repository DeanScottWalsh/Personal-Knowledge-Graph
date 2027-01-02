# Account import — Phase 1 feasibility findings

Status: **complete for the primary flows, with the limitations listed below**.  
Observed on 31 December 2026 in desktop Edge, English (UK), while signed in to the
test accounts. Nothing in this document or in the fixtures is copied from a live
account: account names, titles, identifiers, addresses and dates in the fixtures are
synthetic. Live identifiers are written as placeholders such as `<asin>`,
`<listId>` and `<profile-token>`.

This phase records what the account pages expose and the DOM hooks available for
read-only collection. It does not add production code.

## Scope covered

- Netflix: viewing history and ratings for a profile.
- Amazon.co.uk: order history.
- Amazon.co.uk Prime Video: watch history.
- Amazon.co.uk Your Lists: standard wishlist pages and the Alexa Shopping List entry.

All four sources are reachable through the visible account interface with the logged-in
session. No hidden account API, cookie access or request capture was used.

## 1. Netflix — viewing history and ratings

### Navigation observed

1. Profile menu → **Account** (`/account`).
2. Account navigation → **Profiles** (`/account/profiles`).
3. Select the profile from **Profile Settings**. The profile page is
   `/settings/<profile-token>`.
4. Select **Watch history**. The history page offers two tabs:
   - **Watched**: `/settings/viewed/<profile-token>`
   - **Rated**: `/settings/rated/<profile-token>`

The profile token is opaque and must not be stored as a fixture value. The inspected
account has only one Netflix profile, so selecting between multiple profiles was not
exercised. The extension must not switch profiles itself; the user selects the profile
and the extension confirms the profile it is about to read.

### Watched tab

- Rows use semantic hooks that are much more stable than their generated CSS classes:
  - row: `[data-uia="viewing-activity-page+list-item"]`
  - description (date and title): `[data-uia="viewing-activity-page+list-item+description"]`
  - title link: `[data-uia="viewing-activity-page+list-item+description+title-link"]`
  - pager: `[data-uia="viewing-activity-page+show-more-btn"]`
- The description starts with a `DD/MM/YY` date followed by the title. A title can be a
  film or a series/episode label such as `Series: Season 1: "Episode"`.
- The title link resolves to `https://www.netflix.com/title/<numeric-id>`. The list does
  not reliably say whether that ID is a film, a series or an episode; the series and
  episode text is display text only.
- Initial load produced 6 rows. Each click of **Show more** added 6 more. After nine
  additional clicks there were 60 rows and **Show more** was still present; we did not
  reach the end of the account's history.
- Each row also has **Report problem** and **Hide series** controls. These are actions,
  not data, and must never be activated by the collector.
- The tab also exposes **Clear all** and **Download all**. Neither is needed for DOM
  collection. A single click of **Download all** in the automation tab closed that tab
  and no new file appeared in the default Downloads folder within the observation
  window. That behaviour is unresolved and the download control is not part of the
  proposed collection flow.

### Rated tab

- Rows use the same pattern with `rating-history-page` in place of
  `viewing-activity-page`:
  - row: `[data-uia="rating-history-page+list-item"]`
  - description: `[data-uia="rating-history-page+list-item+description"]`
  - title link: `[data-uia="rating-history-page+list-item+description+title-link"]`
  - pager: `[data-uia="rating-history-page+show-more-btn"]`
- Each row exposes three buttons with accessible names:
  - **Thumbs down rating** (`thumbs-down-btn`)
  - **Thumbs up rating** (`thumbs-up-btn`)
  - **Thumbs up two rating** (`thumbs-way-up-btn`)
- The date is part of the description and uses `DD/MM/YY`. The selected rating has no
  `aria-pressed` or equivalent semantic state. In the observed DOM the selected chip had
  a black chip background with a white icon while the other two chips were transparent
  with black icons. The wrapper class names also differed, but they are build-generated
  and must not be treated as stable selectors. Phase 6 resolves this by reading the
  chip's computed background/icon colour (with the class names ignored), and the
  synthetic fixture exercises the same styling.
- Initial load produced 6 rows and **Show more** again added 6. We loaded 12 rows and
  did not reach the end.

### Profile and interruption notes

- The page is account-scoped and uses the normal Netflix session. A signed-out or
  expired session redirects to sign-in; a profile gate is possible.
- The profile name is the accessible name of the profile control. The extension should
  display the active profile for confirmation rather than silently reading every
  profile.
- Netflix CSS classes are generated and change between builds. Prefer `data-uia` and
  document structure.

## 2. Amazon.co.uk — orders

### Navigation observed

1. **Returns & Orders** in the top navigation, or Account & Lists → **Your Orders**.
2. `/gp/css/order-history` opens the orders view; filtered and paged views then use
   `/your-orders/orders` URLs.

### Filters and pagination

- `#time-filter` is a GET form control named `timeFilter` targeting
  `/your-orders/orders`. Observed option values:
  - `last30`
  - `months-3` (selected by default)
  - `year-2026` down through `year-2006`
- The default three-month view had 10 order cards and pagination links for pages 0 and
  1, labelled `1`, `2` and `Next`. Page numbers are zero-based:
  `/your-orders/orders?page=1&...`.
- Selecting `year-2025` produced `/your-orders/orders?timeFilter=year-2025`, 10 cards
  and no pagination links. Older years were not traversed in this phase.
- Each order card is `.order-card.js-order-card`. Some cards contained several distinct
  product links; up to three were observed on one card.

### Card contents and extraction hooks

- Product links contain `/dp/<ASIN>` and generally carry the product title as their
  link text. A card can contain several products.
- The card contains visible **Order placed**, **Total**, **Ship to** and **Order #**
  areas. Order number, total, recipient and address must not be sent to the app.
- The purchase date is attached to the order card, not to each individual item. Items
  from the same card therefore share the visible order date.
- The card text is in English (UK) and uses a date form like `30 December 2026`.
- Some actions inside a card (**Buy it again**, **Track package**, **Return or Replace
  Items**, **View order details**, invoice and support links) navigate or start an
  action. The collector must ignore them.
- Quantity and the exact handling of non-product lines (for example digital content or
  orders without a `/dp/` link) were not characterised on this account. No digital
  order tab or digital-only card was visible. These are Phase 7 details; the initial
  flow should skip a card it cannot identify and report it as uncollected rather than
  guessing.

## 3. Amazon.co.uk Prime Video — watch history

### Navigation observed

1. Amazon top navigation → **Prime Video** (`/gp/video/storefront`), or Account &
   Lists → **Your Prime Video**.
2. The Prime Video header has a
   `button[data-testid="pv-nav-account-and-profiles-dropdown-trigger"]` menu.
   The visible active-profile marker is an element whose `data-testid` starts with
   `active-profile-`; the suffix is the profile name. Other profiles appear as
   `[data-testid^="pv-nav-change-profile-"]`.
3. **Account & Settings** (`/gp/video/settings`) → **Watch History**
   (`/gp/video/settings/watch-history`).

The inspected account had more than one Prime Video profile. Profile switching was not
performed. The active profile is exposed in the DOM, so the extension can read it and
ask the user to confirm before collection.

### History DOM and loading behaviour

- The page is still within `www.amazon.co.uk`.
- The history is grouped by date. Within
  `[data-testid="activity-history-items"]`, the repeated structure is:
  - a date group `<li>` containing `div[data-testid="wh-date-<date>"]` and an inner
    `<ul>`;
  - items inside that inner list with `data-testid="activity-history-item"`.
- An element with `data-testid="infinite-scroll-trigger"` sits after the list.
- The initial load showed 20 items across 14 date groups. Scrolling to the bottom twice
  raised the count to 67 and then 207 items; the earliest visible date had moved back to
  5 August 2026. The history was **not exhausted** and no end-of-history marker was
  observed. The collector needs its own end detection (no new items after repeated
  scroll/load waits, or the trigger disappearing) and must report a cap as partial.
- Each item has a detail link `/gp/video/detail/<gti>?ref=...`, an image with `alt`
  text, link text, and often a `wh-episodes-watched-<uuid>` badge (for example a count
  of episodes watched). Series rows can represent several episodes; movie rows have no
  episodes-watched badge. The classification should use the observed badge and
  accessible control text, with a fallback for rows that have neither.
- Every item also contains a delete/remove form button with accessible text such as
  `Delete … from Watch History`. The collector must never click these. The date comes
  from the nearest preceding `wh-date-<date>` group. Only a date is shown, not a time
  of day.
- Date headings use forms such as `30 December 2026` (no leading zero on the day).

## 4. Amazon.co.uk — product lists

### Navigation observed

1. Account & Lists flyout → **Your Lists** (`/hz/wishlist/ls`). The top navigation
   **Wish Lists** link is a general discovery entry and was not used as the list index.
2. The Your Lists page shows list cards as `a[id^="wl-list-link-"]`; the ID suffix
   carries the list ID. Cards include a title and privacy text such as **Default List**
   or **Public** / **Private**.
3. Two list templates appeared on the inspected account:
   - a standard wishlist at `/hz/wishlist/ls/<listId>`;
   - an **Alexa Shopping List** at
     `/gp/alexa-shopping-list?externalId=<listId>`.

### Standard wishlist page

- The list name is rendered in `#profile-list-name`; `#listPrivacy` is also present.
- Items are `[data-itemid]`. The `data-itemid` value is an internal list-item ID, not
  the ASIN. Product links use `/dp/<ASIN>?...&coliid=<itemId>&colid=<listId>`.
- `data-reposition-action-params` is a JSON attribute containing the list type and an
  `itemExternalId` beginning `ASIN:<asin>|…`. It also contains a session identifier
  (`sid`) which must be discarded and never sent to the app. The product link is the
  safer ASIN source.
- Per-item fields present in the DOM:
  - title link and image;
  - price (`itemPrice_<itemId>` and `data-price`) — excluded by policy;
  - added date (`itemAddedDate_<itemId>`, text like `Item added 30 December 2026`);
  - quantity, priority and comment rows (`itemQuantityRow_<itemId>`,
    `itemPriorityRow_<itemId>`, `itemCommentRow_<itemId>`). Notes/comments and priority
    are excluded by default; only date added and quantity are candidate fields.
- The inspected list had 10 items and no visible pagination or load-more control. Lists
  longer than one page and removal/edit controls were not exercised.
- Only the default wishlist and the Alexa list existed. A custom wishlist was not
  created, so its page was not verified directly; it is expected to use the same
  `/hz/wishlist/ls/<listId>` template.

### Alexa Shopping List

- This is a separate web app with a different DOM from wishlist pages. The inspected
  list was empty: the page exposed active/completed selectors with counts of zero and
  an add-item button, but no item rows.
- The non-empty item structure, quantity representation and pagination are therefore
  **unverified**. Phase 9 must not ship an Alexa-list parser until a non-empty,
  sanitized sample is available (from another account or a consented test). If that is
  not available, standard wishlist pages are the deliverable and the Alexa list is
  deferred explicitly.

## Cross-cutting findings

- **Stable hooks differ by source.** Netflix and Prime Video expose helpful
  `data-uia` / `data-testid` attributes. Amazon orders and wishlists rely more on
  stable-looking class names, element IDs and link shapes. All extraction code should
  use ordered fallbacks and fail a flow as partial when none match.
- **Read-only boundary.** The account pages contain many destructive or state-changing
  controls (remove from history, delete list item, reorder, cancel, return, buy again).
  The runner must allowlist navigation and reading only.
- **No hidden data source was used.** Everything above is visible page structure.
- **Interruptions are expected.** Signed-out states, profile gates and bot checks can
  appear. The runner should pause, not retry around them.
- **Date formats are en-GB in this observation.** Use the visible locale formats only
  as observed; do not infer missing dates or times.
- **Action research is not production behaviour.** Clicking **Download all** was a
  one-off feasibility probe; no live data file was downloaded or added to fixtures.

## Sanitized fixtures

All fixtures live under `tests/fixtures/account_import/`. They are hand-built structural
copies using synthetic values, not raw page dumps. They preserve only the attributes
needed to exercise extraction and the controls that must be ignored.

| Fixture | Purpose |
|---|---|
| `netflix_watch_history.html` | watched rows, date/title parsing, Show more, action buttons that must be ignored |
| `netflix_ratings.html` | rated rows, the three rating buttons and the selected-chip state caveat |
| `amazon_orders.html` | order cards, product links, time filter, pagination, sensitive fields to exclude |
| `prime_video_watch_history.html` | date groups, movie and series rows, active profile, infinite-scroll trigger, delete controls to ignore |
| `amazon_lists_hub.html` | standard wishlist card and Alexa Shopping List card |
| `amazon_wishlist.html` | item rows, ASIN links, date added, excluded price/comment/priority fields |
| `amazon_alexa_list_empty.html` | separate Alexa list template, empty-state only |

## Open limitations to carry into later phases

1. **Netflix multiple profiles:** not exercised because the account has one profile.
   Validate profile selection and the profile-name confirmation on a multi-profile
   account before Phase 5 is considered done.
2. **Netflix rating selected state:** no semantic selected attribute was found. Phase 6
   resolves it from computed chip styling with a tested fallback; see
   `phase-6-netflix-ratings.md`.
3. **Netflix history end:** neither the watched nor rated list was exhausted. The
   collector needs an end-of-list rule and partial-coverage reporting. Phase 5 added
   the Show more expansion/end-of-list rule for Watched; Phase 6 applies the same rule
   to Rated.
4. **Prime Video history end:** not exhausted after 207 items. Phase 8 implements
   scroll-stability end detection and a 1000-row partial-cap (see
   `phase-8-prime-video-history.md`).
5. **Amazon orders:** older years and multi-page years were not traversed in Phase 1;
   Phase 7 implements year-filter and pagination traversal plus skipping unreadable
   cards/product links with partial coverage (see `phase-7-amazon-orders.md`). Quantity
   is still not present on the observed cards and is not guessed.
6. **Amazon lists:** custom wishlist page and lists longer than 10 items were unverified in
   Phase 1; Phase 9 implements standard wishlist pages with pagination/Load more support
   and explicitly defers Alexa Shopping Lists (see `phase-9-amazon-product-lists.md`).
7. **Netflix Download all:** purpose and outcome of the control were not established and
   are not part of this plan.

## Exit condition for Phase 1

The primary flows (Netflix watched/rated, Amazon orders, Prime Video history and
standard Amazon wishlist pages) each have an observed entry path, extraction hooks,
coverage behaviour and at least one sanitized fixture. The unverified items above are
explicit inputs to Phase 2 and the relevant implementation phases rather than hidden
assumptions.

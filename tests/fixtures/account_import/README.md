# Account import page fixtures

These files are hand-built, sanitized structural copies of the account pages observed
during Phase 1 (December 2026, desktop Edge, English UK). They are **not raw page
dumps** and contain only synthetic names, dates and identifiers.

They are intended for parser and flow tests in later phases. Preserve the attributes
that production extraction can reasonably rely on (`data-uia`, `data-testid`,
stable-looking IDs, link patterns and relative DOM structure). Do not add real account
data here.

The findings and known gaps behind these fixtures are documented in
`docs/account_import/phase-1-feasibility.md`.

- `netflix_watch_history.html`
- `netflix_ratings.html`
- `amazon_orders.html`
- `prime_video_watch_history.html`
- `amazon_lists_hub.html`
- `amazon_wishlist.html`
- `amazon_alexa_list_empty.html`

`batches/netflix-example.json` and `batches/amazon-example.json` are valid version-1
account-import batches. They are contract examples for the extension and are loaded
by `tests/test_account_import.py`.

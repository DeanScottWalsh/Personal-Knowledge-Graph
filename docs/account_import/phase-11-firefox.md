# Account import - Phase 11 Firefox support and final release

Status: **implemented**. Extension manifest version **1.0.0**. Firefox 128 or later
is supported along with Edge and Chrome.

## Firefox manifest and API compatibility

The shared extension already used the `browser`/`chrome` entry point in
`extension/lib/platform.js`, ES modules, promise-based `storage`, and no
Chrome-only side panels or background workers. Phase 11 added the Firefox-specific
manifest metadata and fixed the one navigation race found by real Firefox testing:

- `extension/manifest.json` now includes:

  ```json
  "browser_specific_settings": {
    "gecko": {
      "id": "account-importer@graph-knowledge.local",
      "strict_min_version": "128.0"
    }
  }
  ```

  Firefox 128 is the minimum because it is the first release that supports MV3
  `optional_host_permissions`, which the extension uses to request `amazon.co.uk`
  and `netflix.com` access only when a flow starts. The Chromium `key` remains for the
  stable Edge/Chrome unpacked extension ID; Firefox uses the Gecko id above.

- **Navigation wait fix in `extension/lib/runner_core.js`:**
  Firefox can emit a `tabs.onUpdated` `status: "complete"` event for the initial
  `about:blank` tab after the navigation waiter is attached and before
  `tabs.update(tabId, { url })` starts the target navigation. The previous waiter
  resolved on that stale event, so the flow immediately saw `about:blank` (displayed
  as `nullblank` by the safe URL label) and paused as an unexpected page. The waiter
  now records the tab's previous URL and ignores completion until the tab URL has
  moved off that previous URL (or the target is a same-URL reload). This preserves
  redirect handling while preventing the premature completion. Edge and Chrome smoke
  tests remain green with the change.

## Firefox smoke test

`tests/extension_smoke.py` now accepts `--browser firefox` alongside `edge` and
`chrome`, and runs the full scenario suite:

```text
venv\Scripts\python.exe tests\extension_smoke.py --browser firefox
```

The harness remains standard-library-only and needs no geckodriver or npm package:

- Launches the installed Firefox with `--headless --no-remote --marionette` and a
  temporary profile.
- Speaks the length-prefixed Marionette JSON protocol directly (`MarionetteClient`).
- Installs the unpacked `extension/` folder as a temporary add-on using
  `Addon:Install` (with `MOZ_REMOTE_ALLOW_SYSTEM_ACCESS=1` for the temporary test
  process).
- Pins the extension's `moz-extension` UUID in the temporary profile's `user.js`
  (`extensions.webextensions.uuids`) so tests can open the popup and runner pages
  directly; the extension manifest's Gecko id must match
  `account-importer@graph-knowledge.local`.
- Drives pages through a Marionette adapter matching the Chromium CDP page interface.
  Expressions are executed as async script bodies (no `eval`), and commands preserve
  the currently active browser tab so a backgrounded working tab keeps loading.
- Closes the extra versioned runner tab opened by the popup check so the primary
  runner tab stays active.
- Cleans up Firefox's launcher/child processes using the temporary profile path on
  Windows, avoiding leftover test profiles.

The Firefox run exercises popup pairing, versioned runner opening, automatic/manual
pause and stop, unexpected-page recovery, blocked-link rejection, Netflix two-flow
collection with genres and page limits, Amazon orders, Prime Video expander counts,
Amazon lists/Alexa partial coverage, batch delivery and unpaired blocking.

## Firefox packaging

`src/extension_package.py` and `scripts/package_extension.py` now build both release
formats:

```text
venv\Scripts\python.exe scripts\package_extension.py
```

- Edge/Chrome: `dist/graph-knowledge-account-importer-1.0.0.zip`
- Firefox: `dist/graph-knowledge-account-importer-1.0.0-firefox.xpi`

Both archives are deterministic and have `manifest.json` at the root with the same
`lib/`, `popup/`, `runner/`, README and LICENSE files. Firefox packaging validates
that `browser_specific_settings.gecko.id` and `strict_min_version` exist. Use
`--target chromium` or `--target firefox` to build one format, or `--output` with a
single target for an explicit path.

The Firefox XPI is unsigned. It can be loaded temporarily or submitted for signing
before permanent release-channel installation; manual temporary loading uses
`about:debugging#/runtime/this-firefox` -> Load Temporary Add-on... and selects
`extension/manifest.json` (or extracts the XPI). Edge/Chrome can load the unzipped
Chromium archive with **Load unpacked**.

## Verification

- `venv\Scripts\python.exe -m unittest discover -s tests -q` -> **124 tests OK**
- `venv\Scripts\python.exe tests\extension_smoke.py --browser edge` -> **PASS**
- `venv\Scripts\python.exe tests\extension_smoke.py --browser chrome` -> **PASS**
- `venv\Scripts\python.exe tests\extension_smoke.py --browser firefox` -> **PASS**
- `venv\Scripts\python.exe scripts\package_extension.py` -> builds both archives
- The generated Firefox XPI was also installed as a temporary add-on in Firefox 162;
  its popup opened and reported manifest version `1.0.0`.

Live signed-in account checks remain manual as described in
`live-verification-checklist.md`; the smoke tests use synthetic fixture pages and
never contact Netflix or Amazon account pages.

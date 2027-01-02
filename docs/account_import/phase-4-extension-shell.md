# Account import — Phase 4 extension shell and visible-tab runner

Status: **implemented and verified in Edge and Chrome** (Phase 4 shell). The unpacked
Manifest V3 extension is in `extension/`. It pairs with the Phase 3 loopback bridge,
provides a visible-tab run controller, and includes a harmless developer test flow.
Phase 4 on its own did **not** open Amazon or Netflix pages, read account data, or
submit a batch.

> **Phase 5 update:** the extension now also provides the Netflix viewing-history
> flow, partial coverage, batch building/delivery and the app review dialog. Some
> shell details changed (flow selection, partial terminal state, delivery card); the
> current behaviour is documented in `phase-5-netflix-viewing-history.md`. The
> lifecycle primitives and Phase 4 test-flow guarantees described below remain.

## Layout

| Path | Purpose |
|---|---|
| `extension/manifest.json` | MV3 manifest, pinned unpacked key, permissions and pages. |
| `extension/lib/platform.js` | Shared `browser`/`chrome` API entry point and storage helpers. |
| `extension/lib/bridge_client.js` | App address validation, pairing, authenticated status calls and storage keys. |
| `extension/lib/runner_core.js` | `RunController`, `RunContext`, lifecycle states, tab primitives, pause/resume/stop, coverage result. |
| `extension/lib/test_flow.js` | Developer-only fixture flow and its URL allowlist. |
| `extension/popup/` | Pairing popup and last-run summary. |
| `extension/runner/` | Import runner page with flow card, controls, progress/log and coverage result. |
| `tests/extension_smoke.py` | Real-browser smoke test (Edge and Chrome), fixture server and temporary app bridge. |
| `tests/fixtures/extension_fixture/` | Harmless fixture pages used only by the test flow. |

## Permissions and data boundaries

The manifest requests at install time:

- `storage`: keep the app endpoint/token in browser-local extension storage and the
  last-run summary.
- `tabs`: create, focus, navigate, observe and close the one visible working tab.
- `scripting`: run small read-only page functions in that working tab after load.
- `host_permissions: http://127.0.0.1/*`: talk to the local app bridge and the local
  fixture server.

It declares **optional** host permissions for `https://www.amazon.co.uk/*` and
`https://www.netflix.com/*` for later phases. They are not granted at install and no
content scripts are declared for those sites. There is no `cookies`, `webRequest`,
`history`, `downloads`, `webNavigation` or background service-worker permission.
The extension does not read passwords, cookies, browsing history or network traffic.

No background worker is registered. Collection happens only in the visible runner tab
started by the user; closing the runner stops its work. Phase 4 originally left
Firefox compatibility for a later port; **Phase 11 now implements Firefox 128+ support,
Marionette smoke verification and XPI packaging** (see `phase-11-firefox.md`).

## Popup: pairing and entry point

The toolbar popup is `popup/popup.html`.

- On first open it shows the app address (default `http://127.0.0.1:48765`) and a
  pairing-code field. The address is validated as `http://127.0.0.1:<port>` with no
  path/query/credentials; the code is sent to `POST /v1/pair` with a client label
  such as `Graph Knowledge Edge extension`.
- On success the token and endpoint are stored as `bridgeConfig` in
  `chrome.storage.local`, the pairing code field is cleared, and the popup shows
  **Open import runner**. **Forget this browser** clears the local token; it does not
  revoke the app-side pairing, which is done in the app's Settings.
- On later opens it calls `GET /v1/status` with the stored token and shows Paired,
  Revoked, App offline or Checking. A revoked token is not silently replaced.
- **Open import runner** reuses an already-open runner tab when one exists, otherwise
  creates `runner/runner.html`.
- The last completed/stopped/failed run summary is shown when present. It contains
  only flow name, status, stop reason, finish time and page count — never page content.

## Runner UI and lifecycle

The runner page shows the app connection, one available flow, Start, Pause, Resume
and Stop controls, a pause banner, progress message, pages/records counters, a run
log and a coverage result card with a JSON view.

### Lifecycle states

`RunController` in `extension/lib/runner_core.js` has these states:

| State | Meaning |
|---|---|
| `idle` | No run has started in this runner page. |
| `running` | A flow is executing. |
| `pausing` | Pause was requested; waiting for the flow's next safe checkpoint. |
| `paused` | The flow is stopped at a checkpoint or an automatic pause condition. |
| `stopping` | Stop was requested; waiting for the flow to unwind safely. |
| `completed` | Flow returned normally; coverage is `complete`. |
| `stopped` | User stopped the run; coverage is `partial` with stop reason `Stopped by user.` |
| `failed` | The flow threw, the tab was closed, a navigation was blocked, or a wait timed out; coverage is `failed`. |

The UI polls nothing: `RunController` emits state changes to the runner page on the
main thread. Start is disabled while a run is active or the connection check is in
flight; Pause is enabled only while running; Resume only while paused; Stop while
running, pausing or paused.

### Visible working tab and allowlist

1. Before a run starts, the runner calls `GET /v1/status` with the stored token. If the
   browser is unpaired, revoked, or the app is offline, no working tab is opened and
   the status message tells the user to pair from the popup.
2. A run opens **one** visible tab. It starts at `about:blank`, then navigates through
   `chrome.tabs.update` to each flow URL. This lets the runner observe the navigation
   completion event reliably.
3. Every `openWorkingTab`/`navigate`/`followLink` checks the target against the flow's
   `isAllowedUrl(url, options)` function before navigating. `followLink` first reads
   the anchor's actual `href` and then applies the same check. A disallowed target
   throws a visible `Blocked navigation outside this flow: <safe label>` failure and
   does not navigate.
4. After a page loads, the flow can call `ctx.guardCurrentUrl()`. If a redirect or
   manual navigation took the tab outside the allowlist, the runner pauses with kind
   `unexpected`, shows only the safe `origin + pathname` label, and reads nothing from
   that page. When the user returns the tab to an allowed page and clicks Resume, the
   flow rechecks and continues.
5. The flow calls `ctx.waitForSelector(...)`/`ctx.waitFor(...)` for content. These
   poll through `chrome.scripting.executeScript` on the working tab and call
   `ctx.checkpoint()` between attempts, so Pause and Stop take effect while waiting.
6. The run ends with status complete/stopped/failed. The runner closes the working tab
   in every terminal case, not when merely paused. If the user closes the working tab
   during a run or pause, the run fails with `The working tab was closed.` and cleanup
   is safe.
7. No cookies, headers, network responses or storage from account sites are requested.
   Only DOM values returned by the flow's own page functions enter the runner.

### Pause types

- **Manual pause:** Pause sets a flag and moves to `pausing`; the flow hits its next
  `ctx.checkpoint()` and enters `paused` with kind `manual`. Resume returns it to
  `running`. On the waiting page this happens within one poll interval (150 ms).
- **Automatic pause:** a flow detects a page condition and calls
  `await ctx.pause(kind, message)`. Pause kinds used by the shell are `sign_in`,
  `challenge`, `unexpected` and `manual`. The pause banner shows a human title and the
  message. Resume resolves the pause so the flow can re-inspect; if the condition is
  still present the flow pauses again. This leaves sign-in, 2FA and security checks
  entirely to the user.
- **Stop** while paused rejects the pause, unwinds the flow as `Stopped by user.` and
  closes the working tab. Stop while running is checked at every primitive wait and
  checkpoint; the status shows `stopping...` until the flow returns.

### Coverage result

`RunController.start()` resolves with a result object once a terminal state is reached:

```json
{
  "runStatus": "completed",
  "flowId": "test.fixture",
  "flowLabel": "Test flow (no account data)",
  "source": "fixture",
  "startedAt": "2027-01-01T17:00:00.000Z",
  "finishedAt": "2027-01-01T17:00:03.000Z",
  "stopReason": null,
  "warnings": [],
  "pagesVisited": 3,
  "recordsRead": 0,
  "coverage": {
    "flow": "test.fixture",
    "status": "complete",
    "stopReason": null,
    "warnings": [],
    "dateRange": null,
    "resources": [],
    "interactions": [],
    "memberships": []
  }
}
```

Mapping from run state to coverage status is `completed → complete`,
`stopped → partial` with `Stopped by user.`, and `failed → failed` with the failure
message. The runner UI displays the flow, status, stop reason, warnings, times,
page/record counters and the JSON above. Real flows in Phases 5–9 will fill the
resources/interactions/memberships arrays and use Phase 2 flow IDs; the test flow's
`test.fixture` is intentionally not a submittable flow and no batch is sent.

## Developer test flow (no account data)

`TEST_FLOW` opens only bundled local fixture pages served from
`http://127.0.0.1:<port>/fixture/` by `tests/extension_smoke.py`. The allowlist
permits `http://127.0.0.1` on the fixture server's origin and only paths under the
fixture base path. The runner URL accepts optional developer-only query parameters
`fixtureBase` and `fixtureMode` (`auto`, `manual`, `unexpected`, `blocked`); they are
only used to point the test flow at a temporary fixture server. Normal users start the
default test flow from the runner.

The fixture sequence covers:

- `auto`: start page → synthetic sign-in page (`data-runner-state="sign_in"` pauses the
  run; the page's own button clears the synthetic state) → final page. Coverage
  completes with 3 pages visited.
- `manual`: start → waiting page. The flow waits for a synthetic page-ready flag; the
  user can press Pause while waiting, Resume, then finish by clicking the page button.
- `unexpected`: an allowed fixture link redirects to `/outside.html`, which is outside
  the allowed `/fixture/` prefix. The runner pauses as `unexpected` without reading it;
  after the tab is returned to an allowed page and Resume is clicked, the run
  completes.
- `blocked`: the start page contains a link to `/outside.html`; `followLink` blocks it
  before navigation and the run fails with `Blocked navigation outside this flow`.
- Full auto-pause flow can be stopped while paused; it ends as coverage `partial` with
  stop reason `Stopped by user.` and the working tab is closed.
- With no saved pairing, Start does not open a working tab and explains that the
  browser must be paired.

No fixture page asks for credentials, contacts an account site or carries real data.

## Browser smoke verification

`tests/extension_smoke.py` is a standard-library-only real-browser check. It:

1. Starts a temporary Phase 3 `AccountBridge` on a random loopback port and a
   fixture HTTP server on another random loopback port.
2. Launches a temporary browser profile with the unpacked extension, in headless
   Chromium mode.
3. Pairs through the real popup UI with a generated app code.
4. Runs the scenarios above by driving the runner and fixture tabs through the
   DevTools protocol, checking DOM state, coverage fields, working-tab cleanup and
   that no batch was sent.
5. Closes the browser and servers.

Run it from the repository root:

```text
venv\Scripts\python.exe tests\extension_smoke.py --browser edge
venv\Scripts\python.exe tests\extension_smoke.py --browser chrome
```

Both runs passed against the installed Microsoft Edge 159 and Google Chrome 159 on
2027-01-01: popup pairing, automatic pause/resume/complete, stop while paused, manual
pause/resume/complete, unexpected-page pause/recover/complete, disallowed-link block
and unpaired-start block.

On Microsoft Edge the test uses the usual `--load-extension` switch with a temporary
profile. Stock Google Chrome 137+ ignores `--load-extension`; the harness loads the
extension through the DevTools `Extensions.loadUnpacked` command with
`--enable-unsafe-extension-debugging` on the temporary test profile, and verifies the
returned extension ID. For manual Chrome use, load `extension/` unpacked from
`chrome://extensions` (Developer mode), as with Edge. Chrome for Testing also works
with `--executable` if preferred.

## Boundaries for later phases

- Only the developer test flow is selectable. No Amazon or Netflix page is opened and
  no optional account-site permission is requested.
- No real flow, DOM adapter, selector library or item extraction is present.
- No batch is built, queued or submitted by the extension yet; `runStatus`/coverage
  are the only output. The Phase 3 bridge inbox is untouched.
- The file-download fallback button in the extension is deferred with real batch
  building; the app-side **Import batch file...** path is already available.
- Firefox packaging and real-account flows come in later phases.

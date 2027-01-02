# Account import — Phase 3 loopback bridge and pairing

Status: **implemented and covered by unit tests**. The app now has a loopback-only
receiver, a pairing UI in Settings, an in-memory inbox for validated batches, and a
file fallback. The browser extension itself is not part of this phase.

Implementation: `src/account_bridge.py`, wired into `src/gui.py`.
Tests: `tests/test_account_bridge.py`.

## Using it in the app

Open **Settings → Account import connection (browser extension)**.

- The first line shows whether the receiver is listening and its loopback address,
  for example `http://127.0.0.1:48765`, plus the paired extension name or
  `Not paired.` If the port is busy, the app tries the next nine ports
  (`48766`–`48774`) and displays the one it obtained.
- **Create pairing code** creates a single-use 8-character code shown in the window
  (for example `K7PM-2XQD`). It is valid for five minutes and allows five attempts.
  Creating another code replaces the previous uncompleted code. If a browser was
  already paired, the old pairing remains active until the new code is successfully
  redeemed; a successful pairing replaces the old token.
- **Revoke pairing** asks for confirmation, removes the stored token hash and clears
  the pairing. The extension must then be paired again.
- **Import batch file...** is the app side of the fallback for when direct delivery
  is unavailable. Choose a batch JSON file downloaded by the extension. It receives
  the same validation, size limit and duplicate-batch-ID checks as the HTTP route,
  but needs no token because the user picked the local file.
- The last line shows how many validated batches are waiting for import review and
  the result of the last pairing/file action.

The UI is refreshed by polling the bridge's thread-safe snapshot once a second on
the Tk main thread; background HTTP threads never touch Tk.

## Endpoints

Base URL: `http://127.0.0.1:<port>`. The receiver binds only to IPv4 loopback
`127.0.0.1`; it never binds to `0.0.0.0`, a LAN interface or IPv6 wildcard.

The pair and batch POST endpoints require `Content-Type: application/json` and a
`Content-Length` header. Chunked transfer encoding is rejected. Responses are compact
JSON with `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`.

### `GET /v1/status`

No token is needed for basic presence. Sending a valid `Authorization: Bearer <token>`
adds `authenticated: true`; sending an invalid/revoked token returns `401`.

```json
{
  "ok": true,
  "service": "graph-knowledge-account-import",
  "protocolVersion": 1,
  "paired": true,
  "authenticated": false,
  "pendingBatches": 0,
  "revision": 4
}
```

The public status never includes the active pairing code, a token or its hash.

### `POST /v1/pair`

Request body, at most 4096 bytes:

```json
{"code": "K7PM-2XQD", "client": "Graph Knowledge Edge extension"}
```

`code` is required. `client` is an optional display label (trimmed, printable,
maximum 80 characters). The code is case-insensitive and hyphens/spaces are ignored.

Success returns the **raw token once**:

```json
{
  "ok": true,
  "service": "graph-knowledge-account-import",
  "protocolVersion": 1,
  "paired": true,
  "token": "<43-character token>",
  "client": "Graph Knowledge Edge extension",
  "pairedAt": "2027-01-01T10:00:00+00:00"
}
```

Errors:

| Status | Meaning |
|---|---|
| `400` | Invalid JSON/shape, missing code, or an unsupported extra field. |
| `403` | No active code, expired code, or incorrect code. Earlier wrong attempts return `attemptsRemaining`. |
| `413` | Body larger than 4096 bytes. |
| `415` | Content type is not `application/json`. |
| `429` | Fifth wrong attempt; the code is invalidated and a new one must be created in the app. |
| `500` | The pairing state file could not be written; the code remains active. |

A code is consumed when pairing succeeds. Wrong attempts are counted per active code;
creating a new code resets the count. Pairing state is saved as an atomic replacement
of `data/account_bridge.json` (ignored by Git). Only this is stored:

```json
{
  "version": 1,
  "pairing": {
    "tokenHash": "<sha256 hex>",
    "client": "Graph Knowledge Edge extension",
    "pairedAt": "2027-01-01T10:00:00+00:00"
  }
}
```

The raw token is returned once and never stored by the app. A saved hash lets a
paired extension keep working across app restarts without re-pairing. Revoking or
corrupting that file invalidates/removes the pairing; a corrupt file starts the
bridge unpaired with a warning in the UI.

### `POST /v1/batches`

Requires `Authorization: Bearer <token>`. The body is one schema-version-1 batch
in the format from `docs/account_import/phase-2-contract.md`.

- At most **25 MiB** per request. The body-size check happens before reading the
  body or parsing JSON; an oversized request is rejected with `413`.
- Authentication is checked before the body is read.
- A malformed body is `400`; a batch that fails contract validation is `422` and is
  not queued. Rejected payloads do not reserve their batch ID.
- A new valid batch is queued in memory and returns `202`:

```json
{
  "ok": true,
  "accepted": true,
  "duplicate": false,
  "batchId": "example-netflix-0001",
  "pendingBatches": 1
}
```

- Re-sending the same batch ID with the same normalized content returns `200` with
  `duplicate: true` and does not queue it again. "Same content" means the same
  validated/normalized batch, so whitespace or JSON key-order differences still
  deduplicate.
- Reusing a batch ID for different content returns `409` and leaves the queue
  unchanged.
- Up to **100** pending batches are accepted. When the inbox is full, a new batch
  receives `503`; retries of already accepted batch IDs still return their normal
  duplicate response.
- The in-memory inbox is intentionally not persisted in this phase: there is no
  review/import screen yet. If the app closes before a batch is imported, the batch
  is gone and may be sent again on the next run. Batch-ID deduplication covers
  retries while the receiver is running; the graph planner is independently
  idempotent for later re-imports.
- The duplicate-ID ledger covers the most recent 500 accepted batch IDs. A random
  UUID per run avoids accidental reuse.

Accepted batches are available to later phases through
`AccountBridge.pending_batches()`, which returns deep copies of entries shaped like:

```text
{
  "batch": <validated version-1 batch>,
  "receivedAt": "2027-01-01T10:00:00+00:00",
  "delivery": "bridge" | "file",
  "bytes": <raw request/file size>
}
```

No graph node, ontology entry, database write or SQLite operation happens here.

`AccountBridge.remove_pending(batchId)` removes a waiting batch after the user has
applied it in the review dialog. It does not forget the accepted batch ID/fingerprint,
so a late retry of that same batch is answered as a duplicate and is not queued again.
The accepted-batch ledger and pending inbox remain in memory for the running app
instance.

## Loopback and browser protections

- **Bind address:** only `127.0.0.1`. The constructor rejects anything else.
- **Host header:** must be `127.0.0.1:<actual-port>` or `localhost:<actual-port>`.
  A foreign Host header (DNS-rebinding style request) gets `403`.
- **Origin:** requests with an `Origin` header are accepted only when it is a
  browser-extension origin (`chrome-extension://…`, `moz-extension://…` or
  `safari-web-extension://…` with a non-empty host and no path/query/credentials).
  Ordinary web origins (`https://…`, `http://localhost:…`, `null`, `file://…`) are
  rejected with `403` before pairing attempts or batch processing. Requests from
  native local clients (tests, the app's own file fallback, curl) have no Origin and
  still need the pairing token for `/v1/batches`.
- **CORS:** responses carry `Access-Control-Allow-Origin` only when the caller
  presented an allowed extension origin. `OPTIONS` preflight is answered (`204`
  with allowed methods and `Authorization, Content-Type` headers) only for those
  origins; a normal web page gets `403` and no CORS headers.
- **Pairing code:** 8 characters from a 32-symbol unambiguous alphabet, about 40
  bits; five-minute TTL; one active code; five attempts then invalidation; code is
  kept only in memory and never stored or returned by the status API.
- **Token:** 32 random bytes encoded URL-safe; compared by SHA-256 hash with
  `hmac.compare_digest`. A successful new pairing revokes the previous token.
- **Request size:** 25 MiB for batches, 4 KiB for pair requests, 100 waiting
  batches. The HTTP handler sets a 15-second socket timeout and closes connections
  after each response. It never reads an oversized/unauthorised body into memory.
- **Server:** `ThreadingHTTPServer` binds only loopback; default request logging is
  suppressed so paths, headers and batch contents are never written to a log.
- **No network exposure:** no UPnP, no external binding, no remote calls, no
  analytics.

Limitations of this local design: localhost HTTP is not TLS, so a local process
with enough privileges could observe loopback traffic; the code/token design protects
against ordinary web pages and casual local access, not a compromised user account.
Only loopback IPv4 is used; the extension must call `127.0.0.1`.

## File-download fallback

`AccountBridge.load_batch_file(path)` is the app-side implementation:

1. Reads a local `.json` file (maximum 25 MiB).
2. Parses and validates it with the Phase 2 contract.
3. Applies the same duplicate-ID/fingerprint rules as HTTP.
4. Queues it with `delivery: "file"`.

The Settings **Import batch file...** button calls this function. No token is
required because the user explicitly chooses the file. The extension's
"Save batch file" button will be added with the extension in a later phase; it
should write the exact version-1 batch JSON so this path accepts it unchanged.

## Tests

`tests/test_account_bridge.py` contains 24 tests covering:

- Unpaired status and batch rejection; valid status after token pairing.
- Single-use codes, case/hyphen tolerance, wrong-attempt lockout, expiry and
  replacement of an existing token on re-pairing.
- Persisted token hash across receiver restart; raw tokens and codes absent from
  the state file; corrupt state recovery; unpair/revocation.
- Malformed JSON vs contract-invalid batches, unchanged inbox on rejection, and
  reuse of a rejected batch ID.
- Duplicate delivery, semantic JSON deduplication, conflicting content for the same
  batch ID, queue copy isolation, inbox limit.
- Body size, content-type and auth-before-body checks.
- Rejection of ordinary web origins, extension-origin CORS and preflight, invalid
  Host headers, loopback-only binding, strict pairing bodies.
- File fallback validation, deduplication, conflict and size rejection.

Full suite after Phase 3: **92 tests passing** (68 existing + 24 bridge tests).

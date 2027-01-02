"""Local loopback connection for the browser account-import extension.

The receiver listens on IPv4 loopback only (127.0.0.1) and exposes a small JSON
API:

- ``GET /v1/status``  — service and pairing status; a valid token also reports
  authenticated status.
- ``POST /v1/pair``   — redeem the short-lived code shown in the app for a token.
- ``POST /v1/batches`` — submit one validated account-import batch, authenticated
  with ``Authorization: Bearer <token>``.

Accepted batches wait in this bridge's in-memory inbox for the review/import UI.
Nothing is written to the graph or SQLite here. Only a hash of the paired token
is stored on disk, so an existing pairing survives an app restart without keeping
the raw token in app state.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import math
import os
import secrets
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import account_import


SERVICE_NAME = "graph-knowledge-account-import"
PROTOCOL_VERSION = 1
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 48765
DEFAULT_PORT_ATTEMPTS = 10

MAX_REQUEST_BYTES = 25 * 1024 * 1024
PAIR_REQUEST_LIMIT = 4096
MAX_TRACKED_BATCHES = 500
MAX_PENDING_BATCHES = 100

PAIRING_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PAIRING_CODE_LENGTH = 8
PAIRING_TTL_SECONDS = 300
PAIRING_MAX_ATTEMPTS = 5

ALLOWED_ORIGIN_SCHEMES = ("chrome-extension", "moz-extension", "safari-web-extension")
ALLOWED_METHODS = ("GET", "POST", "OPTIONS")


def _utc_now():
    return datetime.now(timezone.utc)


def _utc_now_iso():
    return _utc_now().isoformat(timespec="seconds")


def _iso_from_epoch(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")


def format_pairing_code(code):
    """Return a normalized code in XXXX-XXXX form for display."""
    if not isinstance(code, str):
        return ""
    compact = "".join(ch for ch in code.upper() if ch.isalnum())
    if len(compact) == PAIRING_CODE_LENGTH:
        return compact[:4] + "-" + compact[4:]
    return compact


def _normalize_pairing_code(value):
    if not isinstance(value, str):
        return ""
    return "".join(ch for ch in value.upper() if ch.isalnum())


def _token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _clean_client(value):
    if value is None:
        return "Browser extension", None
    if not isinstance(value, str):
        return None, "client must be text"
    text = "".join(ch for ch in value if ch.isprintable()).strip()
    if not text:
        return "Browser extension", None
    return text[:80], None


def _is_extension_origin(origin):
    """True only for browser-extension origins, never an ordinary web page."""
    if not isinstance(origin, str) or not origin:
        return False
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    return (
        parsed.scheme in ALLOWED_ORIGIN_SCHEMES
        and bool(parsed.netloc)
        and parsed.path in ("", "/")
        and not parsed.query
        and not parsed.fragment
        and parsed.username is None
        and parsed.password is None
    )


def _bearer_token(header):
    if not isinstance(header, str):
        return None
    parts = header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def _reject_json_constant(value):
    raise ValueError(f"invalid JSON constant: {value}")


def _parse_json_body(raw):
    text = raw.decode("utf-8")
    return json.loads(text, parse_constant=_reject_json_constant)


class _BridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, bridge):
        self.bridge = bridge
        super().__init__(address, _BridgeRequestHandler)


class AccountBridge:
    """Loopback HTTP receiver and pairing state for the account importer."""

    def __init__(
        self,
        state_path,
        *,
        host=DEFAULT_HOST,
        port=DEFAULT_PORT,
        port_attempts=DEFAULT_PORT_ATTEMPTS,
        max_request_bytes=MAX_REQUEST_BYTES,
        max_pending_batches=MAX_PENDING_BATCHES,
        pairing_ttl_seconds=PAIRING_TTL_SECONDS,
        pairing_max_attempts=PAIRING_MAX_ATTEMPTS,
    ):
        if host != DEFAULT_HOST:
            raise ValueError("The account bridge must bind to the IPv4 loopback address 127.0.0.1.")
        if not isinstance(port, int) or isinstance(port, bool) or not 0 <= port <= 65535:
            raise ValueError("port must be a whole number from 0 to 65535.")
        if not isinstance(port_attempts, int) or isinstance(port_attempts, bool) or port_attempts < 1:
            raise ValueError("port_attempts must be at least 1.")
        if not isinstance(max_request_bytes, int) or isinstance(max_request_bytes, bool) or max_request_bytes < 1:
            raise ValueError("max_request_bytes must be a positive whole number.")
        if not isinstance(max_pending_batches, int) or isinstance(max_pending_batches, bool) or max_pending_batches < 1:
            raise ValueError("max_pending_batches must be a positive whole number.")

        self.state_path = Path(state_path)
        self.host = host
        self.port = port
        self.port_attempts = port_attempts
        self.max_request_bytes = max_request_bytes
        self.max_pending_batches = max_pending_batches
        self.pairing_ttl_seconds = pairing_ttl_seconds
        self.pairing_max_attempts = pairing_max_attempts

        self._lock = threading.RLock()
        self._pairing = None
        self._state_warning = ""
        self._load_pairing_state()

        self._pairing_code = None
        self._pairing_expires_at = None
        self._pairing_attempts = 0

        self._server = None
        self._thread = None
        self._actual_port = None
        self._listening = False
        self._error = ""
        self._revision = 0

        self._pending = []
        self._accepted = OrderedDict()

    # ------------------------------------------------------------------
    # Persisted pairing state

    def _load_pairing_state(self):
        if not self.state_path.exists():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            pairing = data.get("pairing")
            if pairing is None:
                self._pairing = None
                return
            if not isinstance(pairing, dict):
                raise ValueError("pairing is not an object")
            token_hash = pairing.get("tokenHash")
            client = pairing.get("client")
            paired_at = pairing.get("pairedAt")
            if (
                not isinstance(token_hash, str) or len(token_hash) != 64
                or not all(ch in "0123456789abcdef" for ch in token_hash)
                or not isinstance(client, str) or not client.strip()
                or not isinstance(paired_at, str) or not paired_at.strip()
            ):
                raise ValueError("pairing record is incomplete")
            self._pairing = {
                "tokenHash": token_hash,
                "client": client[:80],
                "pairedAt": paired_at,
            }
        except (OSError, ValueError, TypeError) as error:
            self._pairing = None
            self._state_warning = (
                f"Could not read the saved pairing state ({error}); the browser will need to be paired again."
            )

    def _save_state_locked(self):
        payload = {
            "version": 1,
            "pairing": copy.deepcopy(self._pairing),
        }
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_name(self.state_path.name + ".tmp")
        temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, self.state_path)

    # ------------------------------------------------------------------
    # Server lifecycle

    def start(self):
        """Bind the loopback receiver and start its background thread."""
        with self._lock:
            if self._listening:
                return self._actual_port
            candidates = [0] if self.port == 0 else [
                self.port + offset for offset in range(self.port_attempts)
                if self.port + offset <= 65535
            ]
            server = None
            last_error = None
            for candidate in candidates:
                try:
                    server = _BridgeHTTPServer((self.host, candidate), self)
                    break
                except OSError as error:
                    last_error = error
            if server is None:
                self._error = (
                    f"Could not listen on {self.host}:{self.port}"
                    + (f" (last error: {last_error})" if last_error is not None else "")
                )
                raise OSError(self._error) from last_error
            self._server = server
            self._actual_port = server.server_address[1]
            self._listening = True
            self._error = ""
            self._revision += 1
            self._thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.1},
                name="account-bridge",
                daemon=True,
            )
            self._thread.start()
            return self._actual_port

    def stop(self):
        """Stop listening. Does not erase pairing state or accepted batches."""
        with self._lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None
            self._listening = False
            self._actual_port = None
            self._pairing_code = None
            self._pairing_expires_at = None
            self._pairing_attempts = 0
            if server is not None or thread is not None:
                self._revision += 1
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3)

    @property
    def listening(self):
        with self._lock:
            return self._listening

    @property
    def actual_port(self):
        with self._lock:
            return self._actual_port

    @property
    def base_url(self):
        with self._lock:
            if not self._listening or self._actual_port is None:
                return ""
            return f"http://{self.host}:{self._actual_port}"

    # ------------------------------------------------------------------
    # Pairing and token checks

    def _expire_code_locked(self):
        if self._pairing_code is not None and time.time() >= (self._pairing_expires_at or 0):
            self._pairing_code = None
            self._pairing_expires_at = None
            self._pairing_attempts = 0
            self._revision += 1

    def create_pairing_code(self):
        """Create or replace the one active pairing code and return it."""
        with self._lock:
            if not self._listening:
                raise RuntimeError("The account import receiver is not listening.")
            code = "".join(
                secrets.choice(PAIRING_CODE_ALPHABET) for _ in range(PAIRING_CODE_LENGTH)
            )
            self._pairing_code = code
            self._pairing_expires_at = time.time() + float(self.pairing_ttl_seconds)
            self._pairing_attempts = 0
            self._revision += 1
            return {
                "code": format_pairing_code(code),
                "expiresAt": _iso_from_epoch(self._pairing_expires_at),
                "attempts": self.pairing_max_attempts,
            }

    def unpair(self):
        """Forget the paired browser and remove the token hash from disk."""
        with self._lock:
            if self._pairing is None:
                return False
            old = self._pairing
            self._pairing = None
            try:
                self._save_state_locked()
            except OSError:
                self._pairing = old
                raise
            self._revision += 1
            return True

    def verify_token(self, token):
        with self._lock:
            if not self._pairing or not isinstance(token, str) or not token:
                return False
            return hmac.compare_digest(
                _token_hash(token), self._pairing.get("tokenHash", "")
            )

    def pair(self, code, client=None):
        """Redeem a pairing code. Returns ``(http_status, response_dict)``."""
        if not isinstance(code, str) or not code.strip():
            return 400, {"ok": False, "error": "code is required"}
        client_name, client_error = _clean_client(client)
        if client_error:
            return 400, {"ok": False, "error": client_error}
        normalized = _normalize_pairing_code(code)
        with self._lock:
            self._expire_code_locked()
            if self._pairing_code is None:
                return 403, {"ok": False, "error": "Incorrect or expired pairing code."}
            if not hmac.compare_digest(normalized, self._pairing_code):
                self._pairing_attempts += 1
                if self._pairing_attempts >= self.pairing_max_attempts:
                    self._pairing_code = None
                    self._pairing_expires_at = None
                    self._pairing_attempts = 0
                    self._revision += 1
                    return 429, {
                        "ok": False,
                        "error": "Too many incorrect attempts. Create a new pairing code in the app.",
                    }
                self._revision += 1
                remaining = self.pairing_max_attempts - self._pairing_attempts
                return 403, {
                    "ok": False,
                    "error": "Incorrect or expired pairing code.",
                    "attemptsRemaining": remaining,
                }

            token = secrets.token_urlsafe(32)
            new_pairing = {
                "tokenHash": _token_hash(token),
                "client": client_name,
                "pairedAt": _utc_now_iso(),
            }
            old_pairing = self._pairing
            self._pairing = new_pairing
            try:
                self._save_state_locked()
            except OSError as error:
                self._pairing = old_pairing
                return 500, {"ok": False, "error": f"Could not save pairing state: {error}"}
            self._pairing_code = None
            self._pairing_expires_at = None
            self._pairing_attempts = 0
            self._state_warning = ""
            self._revision += 1
            return 200, {
                "ok": True,
                "service": SERVICE_NAME,
                "protocolVersion": PROTOCOL_VERSION,
                "paired": True,
                "token": token,
                "client": client_name,
                "pairedAt": new_pairing["pairedAt"],
            }

    # ------------------------------------------------------------------
    # Batches and fallback files

    def _accept_batch_bytes(self, raw, delivery):
        """Validate one raw batch and put it in the pending inbox.

        Returns ``(http_status, response_dict)``. The caller has already checked
        authentication/Origin; this method is shared by the HTTP endpoint and the
        local file fallback.
        """
        if not isinstance(raw, (bytes, bytearray)):
            return 400, {"ok": False, "error": "batch body must be bytes"}
        raw = bytes(raw)
        if len(raw) > self.max_request_bytes:
            return 413, {
                "ok": False,
                "error": f"Batch is larger than the {self.max_request_bytes} byte limit.",
            }
        try:
            parsed = _parse_json_body(raw)
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
            return 400, {"ok": False, "error": "Batch body is not valid JSON."}
        try:
            validated = account_import.validate_batch(parsed)
        except account_import.BatchValidationError as error:
            return 422, {"ok": False, "error": str(error)}
        canonical = json.dumps(
            validated, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        fingerprint = hashlib.sha256(canonical).hexdigest()
        batch_id = validated["batchId"]
        with self._lock:
            previous = self._accepted.get(batch_id)
            if previous is not None:
                if previous != fingerprint:
                    return 409, {
                        "ok": False,
                        "error": "A different batch was already accepted with this batchId.",
                        "batchId": batch_id,
                    }
                return 200, {
                    "ok": True,
                    "accepted": True,
                    "duplicate": True,
                    "batchId": batch_id,
                    "pendingBatches": len(self._pending),
                }
            if len(self._pending) >= self.max_pending_batches:
                return 503, {
                    "ok": False,
                    "error": "The app's import inbox is full. Review or clear waiting batches first.",
                }
            self._pending.append({
                "batch": validated,
                "receivedAt": _utc_now_iso(),
                "delivery": delivery,
                "bytes": len(raw),
            })
            self._accepted[batch_id] = fingerprint
            while len(self._accepted) > MAX_TRACKED_BATCHES:
                self._accepted.popitem(last=False)
            self._revision += 1
            return 202, {
                "ok": True,
                "accepted": True,
                "duplicate": False,
                "batchId": batch_id,
                "pendingBatches": len(self._pending),
            }

    def submit_batch_bytes(self, raw, delivery="bridge"):
        """Accept a raw batch payload. Used by the HTTP handler and tests."""
        return self._accept_batch_bytes(raw, delivery)

    def load_batch_file(self, path):
        """Fallback import from a saved batch JSON file.

        This is the local-app side of the file-download fallback: the user picks
        a batch downloaded by the extension. It uses the same validation, size
        limit and duplicate rules as the loopback endpoint. Raises ValueError for
        a rejected file and OSError for a file that cannot be read.
        """
        path = Path(path)
        if path.stat().st_size > self.max_request_bytes:
            raise ValueError(
                f"Batch file is larger than the {self.max_request_bytes} byte limit."
            )
        raw = path.read_bytes()
        status, payload = self._accept_batch_bytes(raw, "file")
        if status in (200, 202):
            return payload
        raise ValueError(payload.get("error", "Batch file was not accepted."))

    # ------------------------------------------------------------------
    # Status

    def status_payload(self, authenticated=False):
        """Public status safe to send over the loopback API.

        The active pairing code and other UI-only details are deliberately absent.
        """
        snapshot = self.snapshot()
        return {
            "ok": True,
            "service": SERVICE_NAME,
            "protocolVersion": PROTOCOL_VERSION,
            "paired": bool(snapshot["paired"]),
            "authenticated": bool(authenticated),
            "pendingBatches": snapshot["pendingBatches"],
            "revision": snapshot["revision"],
        }

    def snapshot(self):
        """Thread-safe state for the app's Settings display."""
        with self._lock:
            self._expire_code_locked()
            code = self._pairing_code
            expires_at = self._pairing_expires_at
            seconds_remaining = 0
            expires_iso = None
            if code is not None and expires_at is not None:
                seconds_remaining = max(0, int(math.ceil(expires_at - time.time())))
                expires_iso = _iso_from_epoch(expires_at)
            port = self._actual_port
            return {
                "service": SERVICE_NAME,
                "protocolVersion": PROTOCOL_VERSION,
                "listening": self._listening,
                "host": self.host,
                "port": port,
                "baseUrl": f"http://{self.host}:{port}" if self._listening and port else "",
                "paired": self._pairing is not None,
                "client": self._pairing.get("client") if self._pairing else None,
                "pairedAt": self._pairing.get("pairedAt") if self._pairing else None,
                "pairingCode": format_pairing_code(code) if code else None,
                "pairingExpiresAt": expires_iso,
                "pairingSecondsRemaining": seconds_remaining,
                "pairingAttemptsRemaining": (
                    max(0, self.pairing_max_attempts - self._pairing_attempts)
                    if code else 0
                ),
                "pendingBatches": len(self._pending),
                "revision": self._revision,
                "error": self._error,
                "warning": self._state_warning,
            }

    def pending_batches(self):
        """Return a deep copy of the in-memory inbox entries."""
        with self._lock:
            return copy.deepcopy(self._pending)

    def remove_pending(self, batch_id):
        """Remove one waiting batch after it has been applied to the Data tab.

        The accepted-batch fingerprint is deliberately kept: a late retry of the
        same batch ID is still acknowledged as a duplicate and is not queued again.
        Returns True when a waiting batch was removed.
        """
        with self._lock:
            for index, entry in enumerate(self._pending):
                if entry["batch"]["batchId"] == batch_id:
                    del self._pending[index]
                    self._revision += 1
                    return True
            return False


# ----------------------------------------------------------------------
# HTTP handler


class _BridgeRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "GraphKnowledgeImport/1"
    sys_version = ""

    @property
    def bridge(self):
        return self.server.bridge

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        # Deliberately quiet: never log request paths, headers or batch content.
        return

    def setup(self):
        super().setup()
        try:
            self.connection.settimeout(15)
        except OSError:
            pass
        self._cors_origin = None
        self._host_ok = False

    def _allowed_hosts(self):
        port = self.bridge.actual_port
        if port is None:
            return set()
        return {f"127.0.0.1:{port}", f"localhost:{port}"}

    def _check_host_and_origin(self):
        self._host_ok = self.headers.get("Host", "").strip().lower() in self._allowed_hosts()
        origin = self.headers.get("Origin")
        if origin is not None:
            self._cors_origin = origin if _is_extension_origin(origin) else None
        else:
            self._cors_origin = None
        return self._host_ok, (origin is None or self._cors_origin is not None)

    def _response_headers(self, extra=None):
        headers = {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Connection": "close",
        }
        if self._cors_origin:
            headers["Access-Control-Allow-Origin"] = self._cors_origin
            headers["Vary"] = "Origin"
        if extra:
            headers.update(extra)
        return headers

    def _send(self, status, body=b"", content_type="application/json", extra=None, headers_only=False):
        headers = self._response_headers(extra)
        if content_type:
            headers["Content-Type"] = content_type
        headers["Content-Length"] = str(len(body))
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if body and not headers_only:
            try:
                self.wfile.write(body)
            except OSError:
                pass
        self.close_connection = True

    def _send_json(self, status, payload, extra=None, headers_only=False):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", extra, headers_only)

    def _reject(self, status, message, extra=None):
        self._send_json(status, {"ok": False, "error": message}, extra)

    def _guard(self):
        host_ok, origin_ok = self._check_host_and_origin()
        if not host_ok:
            self._reject(403, "Invalid Host header.")
            return False
        if not origin_ok:
            self._reject(403, "Requests are accepted only from the app or a browser extension.")
            return False
        return True

    def _discard_small_body(self, limit=65536):
        """Drain a bounded body so a rejection response is not lost to a TCP reset."""
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            return
        remaining = min(max(length, 0), limit)
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 8192))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass

    def _read_json(self, limit):
        transfer_encoding = self.headers.get("Transfer-Encoding")
        if transfer_encoding:
            self._reject(411, "Chunked request bodies are not supported; send Content-Length.")
            return None
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            self._reject(411, "Content-Length is required.")
            return None
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            self._reject(400, "Invalid Content-Length.")
            return None
        if length < 0:
            self._reject(400, "Invalid Content-Length.")
            return None
        if length > limit:
            self._discard_small_body()
            self._reject(413, f"Request body is larger than the {limit} byte limit.")
            return None
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            self._discard_small_body()
            self._reject(415, "Content-Type must be application/json.")
            return None
        try:
            raw = self.rfile.read(length)
        except OSError:
            self._reject(400, "Could not read the request body.")
            return None
        if len(raw) != length:
            self._reject(400, "Request body ended early.")
            return None
        try:
            return _parse_json_body(raw)
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
            self._reject(400, "Request body is not valid JSON.")
            return None

    def _bearer(self):
        return _bearer_token(self.headers.get("Authorization"))

    def do_OPTIONS(self):
        host_ok, origin_ok = self._check_host_and_origin()
        if not host_ok:
            self._reject(403, "Invalid Host header.")
            return
        if not origin_ok or self._cors_origin is None:
            self._reject(403, "CORS preflight is allowed only for browser-extension origins.")
            return
        extra = {
            "Access-Control-Allow-Methods": ", ".join(ALLOWED_METHODS),
            "Access-Control-Allow-Headers": "Authorization, Content-Type",
            "Access-Control-Max-Age": "600",
            "Allow": ", ".join(ALLOWED_METHODS),
        }
        if self.headers.get("Access-Control-Request-Private-Network", "").strip().lower() == "true":
            extra["Access-Control-Allow-Private-Network"] = "true"
        self._send(204, b"", None, extra=extra)

    def do_GET(self):
        if not self._guard():
            return
        if urlsplit(self.path).path != "/v1/status":
            self._reject(404, "Not found.")
            return
        auth_header = self.headers.get("Authorization")
        authenticated = False
        if auth_header is not None:
            token = self._bearer()
            if token is None or not self.bridge.verify_token(token):
                self._reject(401, "Pairing token is missing, invalid or revoked.")
                return
            authenticated = True
        self._send_json(200, self.bridge.status_payload(authenticated=authenticated))

    def do_POST(self):
        if not self._guard():
            return
        path = urlsplit(self.path).path
        if path == "/v1/pair":
            payload = self._read_json(PAIR_REQUEST_LIMIT)
            if payload is None:
                return
            if not isinstance(payload, dict):
                self._reject(400, "Pairing request must be a JSON object.")
                return
            extra_fields = set(payload) - {"code", "client"}
            if extra_fields:
                self._reject(400, "Pairing request contains an unsupported field.")
                return
            status, response = self.bridge.pair(payload.get("code"), payload.get("client"))
            self._send_json(status, response)
            return

        if path == "/v1/batches":
            token = self._bearer()
            if token is None or not self.bridge.verify_token(token):
                self._discard_small_body()
                self._reject(401, "Pairing token is missing, invalid or revoked.")
                return
            # Do not read an oversized body into memory. _read_batch_raw checks the
            # header and returns bytes only within the limit.
            raw, error_status, error_message = self._read_batch_raw()
            if raw is None:
                self._reject(error_status, error_message)
                return
            status, response = self.bridge._accept_batch_bytes(raw, "bridge")
            self._send_json(status, response)
            return

        self._reject(404, "Not found.")

    def _read_batch_raw(self):
        transfer_encoding = self.headers.get("Transfer-Encoding")
        if transfer_encoding:
            return None, 411, "Chunked request bodies are not supported; send Content-Length."
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return None, 411, "Content-Length is required."
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            return None, 400, "Invalid Content-Length."
        if length < 0:
            return None, 400, "Invalid Content-Length."
        if length > self.bridge.max_request_bytes:
            self._discard_small_body()
            return None, 413, (
                f"Batch is larger than the {self.bridge.max_request_bytes} byte limit."
            )
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            self._discard_small_body()
            return None, 415, "Content-Type must be application/json."
        try:
            raw = self.rfile.read(length)
        except OSError:
            return None, 400, "Could not read the request body."
        if len(raw) != length:
            return None, 400, "Request body ended early."
        return raw, None, None

    def _method_not_allowed(self):
        self._reject(405, "Method not allowed.", extra={"Allow": ", ".join(ALLOWED_METHODS)})

    def do_PUT(self):
        if not self._guard():
            return
        self._method_not_allowed()

    def do_DELETE(self):
        if not self._guard():
            return
        self._method_not_allowed()

    def do_PATCH(self):
        if not self._guard():
            return
        self._method_not_allowed()

    def do_HEAD(self):
        if not self._guard():
            return
        if urlsplit(self.path).path != "/v1/status":
            self._reject(404, "Not found.")
            return
        auth_header = self.headers.get("Authorization")
        if auth_header is not None:
            token = self._bearer()
            if token is None or not self.bridge.verify_token(token):
                self._send(401, b"", "application/json; charset=utf-8", headers_only=True)
                return
        body = json.dumps(
            self.bridge.status_payload(authenticated=auth_header is not None),
            separators=(",", ":"),
        ).encode("utf-8")
        self._send(200, body, "application/json; charset=utf-8", headers_only=True)

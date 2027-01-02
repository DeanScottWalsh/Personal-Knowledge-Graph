import copy
import http.client
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import account_bridge  # noqa: E402

BATCH_DIR = ROOT / "tests" / "fixtures" / "account_import" / "batches"
NETFLIX_BATCH_PATH = BATCH_DIR / "netflix-example.json"
AMAZON_BATCH_PATH = BATCH_DIR / "amazon-example.json"
EXTENSION_ORIGIN = "chrome-extension://abcdefghijklmnopabcdefghijklmnop"


class BridgeTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.state_path = self.tmp_path / "account_bridge.json"
        self.bridge = None
        self._start_bridge()

    def _start_bridge(self, **kwargs):
        bridge = account_bridge.AccountBridge(self.state_path, port=0, **kwargs)
        bridge.start()
        if self.bridge is not None:
            self.bridge.stop()
        self.bridge = bridge
        self.port = bridge.actual_port
        self.addCleanup(self._stop_bridge, bridge)
        return bridge

    @staticmethod
    def _stop_bridge(bridge):
        try:
            bridge.stop()
        except Exception:
            pass

    def request(self, method, path, *, body=None, json_body=None, headers=None, port=None):
        headers = dict(headers or {})
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            headers.setdefault("Content-Type", "application/json")
        if isinstance(body, str):
            body = body.encode("utf-8")
        connection = http.client.HTTPConnection("127.0.0.1", port or self.port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            response_headers = dict(response.getheaders())
        finally:
            connection.close()
        payload = None
        if raw and response_headers.get("Content-Type", "").startswith("application/json"):
            payload = json.loads(raw.decode("utf-8"))
        return response.status, payload, response_headers

    def post_json(self, path, payload, *, headers=None, port=None):
        return self.request(
            "POST", path, json_body=payload, headers=headers, port=port,
        )

    def pair(self, client="Synthetic Test Extension"):
        code = self.bridge.create_pairing_code()["code"]
        # Codes are accepted case-insensitively and without the display hyphen.
        status, payload, _ = self.post_json(
            "/v1/pair", {"code": code.replace("-", "").lower(), "client": client},
        )
        self.assertEqual(status, 200, payload)
        return payload["token"]

    def post_batch(self, token=None, raw=None, *, headers=None, port=None):
        headers = dict(headers or {})
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        headers["Content-Type"] = "application/json"
        if raw is None:
            raw = NETFLIX_BATCH_PATH.read_bytes()
        return self.request("POST", "/v1/batches", body=raw, headers=headers, port=port)

    @staticmethod
    def example_batch(name="netflix-example.json"):
        return json.loads((BATCH_DIR / name).read_text(encoding="utf-8"))

    def snapshot(self):
        return self.bridge.snapshot()


class PairingTests(BridgeTestBase):
    def test_unpaired_status_and_batch_are_rejected(self):
        status, payload, _ = self.request("GET", "/v1/status")
        self.assertEqual(status, 200)
        self.assertEqual(payload, {
            "ok": True,
            "service": account_bridge.SERVICE_NAME,
            "protocolVersion": 1,
            "paired": False,
            "authenticated": False,
            "pendingBatches": 0,
            "revision": payload["revision"],
        })
        self.assertNotIn("pairingCode", payload)

        status, payload, _ = self.post_batch()
        self.assertEqual(status, 401)
        self.assertFalse(payload["ok"])
        self.assertEqual(self.snapshot()["pendingBatches"], 0)

        status, payload, _ = self.post_batch(token="not-a-real-token")
        self.assertEqual(status, 401)
        self.assertEqual(self.bridge.pending_batches(), [])

    def test_pairing_issues_a_token_once_and_shows_no_secrets_in_status(self):
        self.assertFalse(self.state_path.exists())
        code_info = self.bridge.create_pairing_code()
        code = code_info["code"]
        self.assertRegex(code, r"^[A-Z2-9]{4}-[A-Z2-9]{4}$")
        snapshot = self.snapshot()
        self.assertEqual(snapshot["pairingCode"], code)
        self.assertFalse(snapshot["paired"])
        self.assertGreater(snapshot["pairingSecondsRemaining"], 0)
        self.assertEqual(snapshot["pairingAttemptsRemaining"], 5)

        status, payload, _ = self.post_json(
            "/v1/pair", {"code": code.replace("-", "").lower(), "client": "Edge extension"},
        )
        self.assertEqual(status, 200, payload)
        token = payload["token"]
        self.assertEqual(payload["client"], "Edge extension")
        self.assertGreater(len(token), 30)
        self.assertEqual(self.snapshot()["pairingCode"], None)
        self.assertTrue(self.snapshot()["paired"])

        state_text = self.state_path.read_text(encoding="utf-8")
        self.assertNotIn(token, state_text)
        self.assertIn(account_bridge._token_hash(token), state_text)
        self.assertNotIn(code, state_text)

        status, payload, _ = self.request(
            "GET", "/v1/status", headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["paired"])
        self.assertTrue(payload["authenticated"])
        self.assertNotIn("token", payload)
        self.assertNotIn("pairingCode", payload)

        # A pairing code is single-use.
        status, payload, _ = self.post_json("/v1/pair", {"code": code})
        self.assertEqual(status, 403)
        self.assertIn("Incorrect or expired", payload["error"])

    def test_pairing_with_valid_code_replaces_previous_token(self):
        first_token = self.pair("First extension")
        first_snapshot = self.snapshot()
        second_code = self.bridge.create_pairing_code()["code"]
        status, payload, _ = self.post_json(
            "/v1/pair", {"code": second_code, "client": "Second extension"},
        )
        self.assertEqual(status, 200, payload)
        second_token = payload["token"]
        self.assertNotEqual(first_token, second_token)
        self.assertEqual(self.snapshot()["client"], "Second extension")
        self.assertTrue(first_snapshot["paired"])

        status, _, _ = self.request(
            "GET", "/v1/status", headers={"Authorization": f"Bearer {first_token}"},
        )
        self.assertEqual(status, 401)
        status, payload, _ = self.request(
            "GET", "/v1/status", headers={"Authorization": f"Bearer {second_token}"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["authenticated"])

    def test_wrong_pairing_attempts_invalidate_the_code(self):
        code = self.bridge.create_pairing_code()["code"]
        for attempt in range(1, 5):
            status, payload, _ = self.post_json("/v1/pair", {"code": "WRONG-CODE"})
            self.assertEqual(status, 403)
            self.assertEqual(payload["attemptsRemaining"], 5 - attempt)
            self.assertEqual(self.snapshot()["pairingAttemptsRemaining"], 5 - attempt)

        status, payload, _ = self.post_json("/v1/pair", {"code": "WRONG-CODE"})
        self.assertEqual(status, 429)
        self.assertIn("Too many incorrect attempts", payload["error"])
        self.assertIsNone(self.snapshot()["pairingCode"])

        status, _, _ = self.post_json("/v1/pair", {"code": code})
        self.assertEqual(status, 403)
        new_code = self.bridge.create_pairing_code()["code"]
        status, payload, _ = self.post_json("/v1/pair", {"code": new_code})
        self.assertEqual(status, 200)
        self.assertNotIn("attemptsRemaining", payload)

    def test_expired_pairing_code_is_rejected(self):
        self._start_bridge(pairing_ttl_seconds=0.05)
        code = self.bridge.create_pairing_code()["code"]
        time.sleep(0.09)
        status, payload, _ = self.post_json("/v1/pair", {"code": code})
        self.assertEqual(status, 403)
        self.assertIn("Incorrect or expired pairing code", payload["error"])
        self.assertIsNone(self.snapshot()["pairingCode"])

    def test_pairing_survives_restart_without_storing_the_raw_token(self):
        token = self.pair("Persistent extension")
        old_bridge = self.bridge
        old_bridge.stop()
        self.assertFalse(old_bridge.listening)
        # A new bridge reading the same state accepts the previously issued token.
        self._start_bridge()
        status, payload, _ = self.request(
            "GET", "/v1/status", headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["paired"])
        self.assertTrue(payload["authenticated"])
        status, payload, _ = self.post_batch(token=token)
        self.assertEqual(status, 202, payload)
        self.assertTrue(self.snapshot()["paired"])

    def test_unpair_revokes_the_token_and_persists(self):
        token = self.pair()
        self.assertTrue(self.bridge.unpair())
        self.assertFalse(self.bridge.unpair())
        status, payload, _ = self.request(
            "GET", "/v1/status", headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(status, 401)
        self.assertFalse(self.snapshot()["paired"])
        self._start_bridge()
        self.assertFalse(self.snapshot()["paired"])
        status, _, _ = self.post_batch(token=token)
        self.assertEqual(status, 401)

    def test_corrupt_state_starts_unpaired_with_a_warning(self):
        self.bridge.stop()
        self.state_path.write_text("{not json", encoding="utf-8")
        bridge = self._start_bridge()
        snapshot = bridge.snapshot()
        self.assertFalse(snapshot["paired"])
        self.assertIn("Could not read the saved pairing state", snapshot["warning"])
        # Pairing again still works and clears the warning.
        code = bridge.create_pairing_code()["code"]
        status, payload, _ = self.post_json("/v1/pair", {"code": code})
        self.assertEqual(status, 200)
        self.assertFalse(self.snapshot()["warning"])


class BatchTests(BridgeTestBase):
    def test_batch_requires_authentication(self):
        status, payload, _ = self.post_batch()
        self.assertEqual(status, 401)
        status, payload, _ = self.post_batch(token="bogus")
        self.assertEqual(status, 401)
        self.assertEqual(self.snapshot()["pendingBatches"], 0)

    def test_malformed_and_invalid_batches_are_rejected_without_using_a_batch_id(self):
        token = self.pair()
        status, payload, _ = self.post_batch(token, raw=b"{not json")
        self.assertEqual(status, 400)
        self.assertIn("not valid JSON", payload["error"])

        invalid = self.example_batch()
        invalid["flows"][0]["resources"][0]["price"] = "GBP 9.99"
        raw = json.dumps(invalid).encode("utf-8")
        status, payload, _ = self.post_batch(token, raw=raw)
        self.assertEqual(status, 422)
        self.assertIn("unsupported field", payload["error"])
        self.assertEqual(self.snapshot()["pendingBatches"], 0)

        # The same batchId is still usable after a rejected payload.
        corrected = self.example_batch()
        corrected["batchId"] = invalid["batchId"]
        status, payload, _ = self.post_batch(token, raw=json.dumps(corrected).encode("utf-8"))
        self.assertEqual(status, 202, payload)
        self.assertFalse(payload["duplicate"])
        self.assertEqual(self.snapshot()["pendingBatches"], 1)

    def test_duplicate_delivery_is_accepted_once(self):
        token = self.pair()
        raw = NETFLIX_BATCH_PATH.read_bytes()
        status, payload, _ = self.post_batch(token, raw=raw)
        self.assertEqual(status, 202, payload)
        self.assertFalse(payload["duplicate"])
        self.assertEqual(payload["batchId"], "example-netflix-0001")
        self.assertEqual(payload["pendingBatches"], 1)

        # Identical bytes retry.
        status, payload, _ = self.post_batch(token, raw=raw)
        self.assertEqual(status, 200)
        self.assertTrue(payload["duplicate"])
        self.assertEqual(payload["pendingBatches"], 1)

        # Semantically identical JSON with different whitespace/key order also dedupes.
        reformatted = json.dumps(self.example_batch(), indent=4, sort_keys=True).encode("utf-8")
        status, payload, _ = self.post_batch(token, raw=reformatted)
        self.assertEqual(status, 200)
        self.assertTrue(payload["duplicate"])
        self.assertEqual(payload["pendingBatches"], 1)

        # Reusing the batch id for different content is a conflict, not an overwrite.
        changed = self.example_batch()
        for flow in changed["flows"]:
            for resource in flow["resources"]:
                if resource["key"] == "title:80000001":
                    resource["name"] = "Synthetic Movie Changed"
        status, payload, _ = self.post_batch(token, raw=json.dumps(changed).encode("utf-8"))
        self.assertEqual(status, 409)
        self.assertIn("different batch", payload["error"])
        self.assertEqual(self.snapshot()["pendingBatches"], 1)

        entries = self.bridge.pending_batches()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["batch"]["batchId"], "example-netflix-0001")
        self.assertEqual(entries[0]["delivery"], "bridge")
        self.assertEqual(entries[0]["bytes"], len(raw))
        self.assertIn("receivedAt", entries[0])

    def test_a_second_batch_with_a_new_id_is_added_separately(self):
        token = self.pair()
        first = self.post_batch(token)
        self.assertEqual(first[0], 202)
        second = self.post_batch(token, raw=AMAZON_BATCH_PATH.read_bytes())
        self.assertEqual(second[0], 202)
        self.assertFalse(second[1]["duplicate"])
        self.assertEqual(second[1]["pendingBatches"], 2)
        ids = [entry["batch"]["batchId"] for entry in self.bridge.pending_batches()]
        self.assertEqual(ids, ["example-netflix-0001", "example-amazon-0001"])

    def test_pending_batches_returns_a_copy(self):
        token = self.pair()
        self.assertEqual(self.post_batch(token)[0], 202)
        entries = self.bridge.pending_batches()
        entries[0]["batch"]["flows"] = []
        self.assertEqual(len(self.bridge.pending_batches()[0]["batch"]["flows"]), 2)

    def test_remove_pending_after_apply_keeps_retry_duplicate_semantics(self):
        token = self.pair()
        self.assertEqual(self.post_batch(token)[0], 202)
        self.assertTrue(self.bridge.remove_pending("example-netflix-0001"))
        self.assertFalse(self.bridge.remove_pending("example-netflix-0001"))
        self.assertEqual(self.bridge.pending_batches(), [])
        self.assertEqual(self.snapshot()["pendingBatches"], 0)
        # A late retry is acknowledged as a duplicate and is not queued again.
        status, payload, _ = self.post_batch(token)
        self.assertEqual(status, 200)
        self.assertTrue(payload["duplicate"])
        self.assertEqual(self.bridge.pending_batches(), [])
        self.assertEqual(self.snapshot()["pendingBatches"], 0)

    def test_batch_size_and_content_type_are_enforced(self):
        token = self.pair()
        raw = NETFLIX_BATCH_PATH.read_bytes()
        status, payload, _ = self.request(
            "POST", "/v1/batches", body=raw,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "text/plain"},
        )
        self.assertEqual(status, 415)
        self.assertEqual(self.snapshot()["pendingBatches"], 0)
        self.bridge.stop()
        self._start_bridge(max_request_bytes=256)
        status, payload, _ = self.post_batch(token, raw=raw)
        self.assertEqual(status, 413)
        self.assertIn("larger than", payload["error"])
        self.assertEqual(self.snapshot()["pendingBatches"], 0)

    def test_inbox_limit_rejects_new_batches_but_not_retries(self):
        token = self.pair()
        self.bridge.stop()
        self._start_bridge(max_pending_batches=1)
        first = self.post_batch(token)
        self.assertEqual(first[0], 202)
        duplicate = self.post_batch(token)
        self.assertEqual(duplicate[0], 200)
        self.assertTrue(duplicate[1]["duplicate"])
        second = self.post_batch(token, raw=AMAZON_BATCH_PATH.read_bytes())
        self.assertEqual(second[0], 503)
        self.assertIn("inbox is full", second[1]["error"])
        self.assertEqual(self.snapshot()["pendingBatches"], 1)


class SecurityTests(BridgeTestBase):
    def test_ordinary_web_page_origins_are_rejected(self):
        token = self.pair()
        code = self.bridge.create_pairing_code()["code"]
        for origin in ("https://example.com", "http://localhost:3000", "null", "file://"):
            with self.subTest(origin=origin):
                headers = {"Origin": origin}
                status, payload, _ = self.request("GET", "/v1/status", headers=headers)
                self.assertEqual(status, 403)
                status, payload, _ = self.post_json(
                    "/v1/pair", {"code": code}, headers=headers,
                )
                self.assertEqual(status, 403)
                status, payload, _ = self.post_batch(token=token, headers=headers)
                self.assertEqual(status, 403)
        self.assertEqual(self.snapshot()["pendingBatches"], 0)
        # Rejected web requests also leave the active pairing code untouched.
        self.assertEqual(self.snapshot()["pairingCode"], code)
        self.assertEqual(self.snapshot()["pairingAttemptsRemaining"], 5)

    def test_rejected_web_origin_does_not_consume_the_pairing_code(self):
        code = self.bridge.create_pairing_code()["code"]
        status, _, _ = self.post_json(
            "/v1/pair", {"code": code}, headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(self.snapshot()["pairingAttemptsRemaining"], 5)
        status, payload, _ = self.post_json("/v1/pair", {"code": code})
        self.assertEqual(status, 200, payload)

    def test_extension_origin_and_preflight_are_allowed(self):
        token = self.pair()
        status, payload, headers = self.request(
            "GET", "/v1/status", headers={
                "Origin": EXTENSION_ORIGIN, "Authorization": f"Bearer {token}",
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["authenticated"])
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), EXTENSION_ORIGIN)
        self.assertEqual(headers.get("Vary"), "Origin")

        status, payload, headers = self.request(
            "OPTIONS", "/v1/batches", headers={
                "Origin": EXTENSION_ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization, content-type",
            },
        )
        self.assertEqual(status, 204)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), EXTENSION_ORIGIN)
        self.assertIn("Authorization", headers.get("Access-Control-Allow-Headers", ""))
        self.assertIn("POST", headers.get("Access-Control-Allow-Methods", ""))

        status, _, headers = self.request(
            "OPTIONS", "/v1/batches", headers={"Origin": "https://example.com"},
        )
        self.assertEqual(status, 403)
        self.assertNotIn("Access-Control-Allow-Origin", headers)

        for origin in ("moz-extension://12345678-1234-1234-1234-1234567890ab", EXTENSION_ORIGIN):
            status, _, headers = self.request("GET", "/v1/status", headers={"Origin": origin})
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("Access-Control-Allow-Origin"), origin)

    def test_foreign_host_headers_are_rejected(self):
        for host in ("evil.example", f"127.0.0.1:{self.port + 1}", "", "localhost.evil.example"):
            with self.subTest(host=host):
                status, payload, _ = self.request(
                    "GET", "/v1/status", headers={"Host": host},
                )
                self.assertEqual(status, 403)
                self.assertIn("Invalid Host", payload["error"])

    def test_receiver_binds_only_to_ipv4_loopback(self):
        self.assertEqual(self.bridge.host, "127.0.0.1")
        self.assertEqual(self.bridge._server.server_address[0], "127.0.0.1")
        self.assertEqual(self.bridge.base_url, f"http://127.0.0.1:{self.port}")
        with self.assertRaises(ValueError):
            account_bridge.AccountBridge(self.state_path, host="0.0.0.0")
        with self.assertRaises(ValueError):
            account_bridge.AccountBridge(self.state_path, host="localhost")

    def test_pair_requests_are_strictly_shaped_and_limited(self):
        code = self.bridge.create_pairing_code()["code"]
        status, _, _ = self.post_json("/v1/pair", ["not", "an", "object"])
        self.assertEqual(status, 400)
        status, payload, _ = self.post_json("/v1/pair", {"code": code, "extra": "field"})
        self.assertEqual(status, 400)
        self.assertIn("unsupported field", payload["error"])
        status, payload, _ = self.request(
            "POST", "/v1/pair", body=b"{}",
            headers={"Content-Type": "text/plain"},
        )
        self.assertEqual(status, 415)
        status, payload, _ = self.request(
            "POST", "/v1/pair", body=b"x" * (account_bridge.PAIR_REQUEST_LIMIT + 1),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 413)
        # None of these reached the code comparison.
        self.assertEqual(self.snapshot()["pairingAttemptsRemaining"], 5)
        status, payload, _ = self.post_json("/v1/pair", {"code": code})
        self.assertEqual(status, 200, payload)

    def test_unknown_routes_and_unsupported_methods_return_json_errors(self):
        status, payload, _ = self.request("GET", "/not-a-route")
        self.assertEqual(status, 404)
        self.assertFalse(payload["ok"])
        status, payload, _ = self.post_json("/v1/not-a-route", {})
        self.assertEqual(status, 404)
        status, payload, headers = self.request("PUT", "/v1/status", body=b"")
        self.assertEqual(status, 405)
        self.assertEqual(headers.get("Allow"), "GET, POST, OPTIONS")


class FallbackFileTests(BridgeTestBase):
    def test_batch_file_fallback_validates_and_dedupes(self):
        # No pairing is needed for a file that the user explicitly selects in the app.
        self.assertFalse(self.snapshot()["paired"])
        result = self.bridge.load_batch_file(NETFLIX_BATCH_PATH)
        self.assertTrue(result["accepted"])
        self.assertFalse(result["duplicate"])
        self.assertEqual(result["pendingBatches"], 1)
        entry = self.bridge.pending_batches()[0]
        self.assertEqual(entry["delivery"], "file")
        self.assertEqual(entry["batch"]["batchId"], "example-netflix-0001")

        again = self.bridge.load_batch_file(NETFLIX_BATCH_PATH)
        self.assertTrue(again["duplicate"])
        self.assertEqual(again["pendingBatches"], 1)

        changed = self.example_batch()
        for flow in changed["flows"]:
            for resource in flow["resources"]:
                if resource["key"] == "title:80000001":
                    resource["name"] = "Synthetic Movie Changed"
        changed_path = self.tmp_path / "changed.json"
        changed_path.write_text(json.dumps(changed), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "different batch"):
            self.bridge.load_batch_file(changed_path)
        self.assertEqual(self.snapshot()["pendingBatches"], 1)

    def test_batch_file_fallback_rejects_bad_and_oversized_files(self):
        bad_path = self.tmp_path / "bad.json"
        bad_path.write_text("{not json", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "not valid JSON"):
            self.bridge.load_batch_file(bad_path)

        invalid = self.example_batch()
        invalid["flows"][0]["resources"][0]["price"] = "GBP 9.99"
        invalid_path = self.tmp_path / "invalid.json"
        invalid_path.write_text(json.dumps(invalid), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unsupported field"):
            self.bridge.load_batch_file(invalid_path)

        self.bridge.stop()
        self._start_bridge(max_request_bytes=100)
        with self.assertRaisesRegex(ValueError, "larger than"):
            self.bridge.load_batch_file(NETFLIX_BATCH_PATH)
        self.assertEqual(self.snapshot()["pendingBatches"], 0)


if __name__ == "__main__":
    unittest.main()

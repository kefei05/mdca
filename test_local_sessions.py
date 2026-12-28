"""从实际回环 HTTP 接口验收临时模型会话，全程使用合成文件。"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import patch

from mdca import local_server, model_sessions
from mdca.motorcad import parse_mot


MODEL = b"[Magnetics]\nDCBusVoltage=400\n"
OTHER = b"[Magnetics]\nDCBusVoltage=800\n"
TARGET = "params.U_bus"


class SessionHttpTest(unittest.TestCase):
    def setUp(self):
        self.server = local_server.create_server()
        self.worker = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        self.worker.start()
        self.addCleanup(self.stop)

    def stop(self):
        if self.worker.is_alive():
            self.server.shutdown()
            self.worker.join()
        self.server.server_close()

    def request(self, route, body, *, token=None, revision=None, media="application/json", headers=None):
        request_headers = {"Origin": self.server.origin, "X-MDCA-Request": "preview-v1", "Content-Type": media}
        if token is not None:
            request_headers["X-MDCA-Session"] = token
        if revision is not None:
            request_headers["If-Match"] = revision
        request_headers.update(headers if isinstance(headers, dict) else {})
        request_headers = [*request_headers.items(), *(headers if isinstance(headers, list) else [])]
        client = HTTPConnection("127.0.0.1", self.server.server_port, timeout=8)
        try:
            client.putrequest("POST", route, skip_host=any(k.lower() == "host" for k, _ in request_headers))
            if not any(k.lower() == "content-length" for k, _ in request_headers):
                client.putheader("Content-Length", str(len(body)))
            for name, value in request_headers:
                client.putheader(name, value)
            client.endheaders(body)
            response = client.getresponse()
            return response.status, dict(response.getheaders()), json.loads(response.read())
        finally:
            client.close()

    def upload(self, data=MODEL, *, token="create", revision=None):
        return self.request(local_server.PREVIEW_ROUTE, data, token=token, revision=revision,
                            media="application/octet-stream")

    def start_model(self, data=MODEL):
        status, headers, preview = self.upload(data)
        self.assertEqual(status, 200)
        self.assertEqual(preview["file_sha256"], sha256(data).hexdigest())
        self.assertEqual(headers["ETag"], '"1"')
        return headers["X-MDCA-Session"], headers["ETag"], preview

    def action(self, token, revision=None, action="state", *, headers=None, **fields):
        return self.request(local_server.SESSION_ROUTE, json.dumps({"action": action, **fields}).encode(),
                            token=token, revision=revision, headers=headers)

    def claim(self, preview, **updates):
        base = {"file_sha256": preview["file_sha256"], "mapping_version": preview["mapping_version"],
                "target": TARGET, "line_number": 2, "key": "DCBusVoltage", "source_unit": "V", "role": "input",
                "operating_point": "synthetic-op-1", "basis": "dc_bus",
                "physical_definition": "逆变器直流输入电压", "evidence_refs": ["PRIVATE_SOURCE_REF"]}
        return {**base, **updates}

    def target(self, preview, name=TARGET):
        return next(target for target in preview["targets"] if target["target"] == name)

    def test_import_confirm_revalidate_revoke_and_close(self):
        token, revision, raw = self.start_model()
        self.assertEqual(self.target(raw)["status"], "pending")
        self.assertIn(TARGET, {item["target"] for item in raw["evidence_requests"]})
        status, headers, state = self.action(token, revision, "confirm", confirmation=self.claim(raw))
        self.assertEqual(status, 200)
        self.assertEqual(state["revision"], 2)
        self.assertEqual(headers["ETag"], '"2"')
        self.assertEqual(state["confirmations"], [{"confirmation_id": 1, "confirmation_index": 1}])
        self.assertEqual(self.target(state["preview"])["status"], "confirmed")
        self.assertEqual(self.target(state["preview"])["selected"]["value"], 400)
        self.assertNotIn(TARGET, {item["target"] for item in state["preview"]["evidence_requests"]})
        self.assertNotIn("PRIVATE_SOURCE_REF", json.dumps(state))
        status, headers, checked = self.action(token, headers["ETag"], "revalidate")
        self.assertEqual((status, checked["revision"], checked["preview"]), (200, 3, state["preview"]))
        status, headers, reverted = self.action(token, headers["ETag"], "revoke", confirmation_id=1)
        self.assertEqual((status, reverted["revision"], reverted["confirmations"]), (200, 4, []))
        self.assertEqual(reverted["preview"], raw)
        status, _, result = self.action(token, headers["ETag"], "close")
        self.assertEqual((status, result), (200, {"closed": True}))
        self.assertEqual(self.action(token)[0], 404)

    def test_unit_palette_and_placeholder_use_mapping_engine_reasons(self):
        token, revision, original = self.start_model()
        invalid = (({"source_unit": "mV"}, "unit_mismatch"),
                   ({"palette": [["load_case", "PRIVATE_INVALID_ENUM"]]}, "invalid_palette"),
                   ({"operating_point": "unknown", "evidence_refs": ["N/A"]}, "missing_evidence"))
        for fields, reason in invalid:
            with self.subTest(reason=reason):
                status, headers, state = self.action(token, revision, "confirm", confirmation=self.claim(original, **fields))
                self.assertEqual(status, 200)
                target = self.target(state["preview"])
                self.assertEqual((target["status"], target["selected"]), ("pending", None))
                self.assertIn(reason, target["reason_codes"])
                self.assertIn(reason, next(item for item in state["preview"]["evidence_requests"]
                                           if item["target"] == TARGET)["reason_codes"])
                self.assertNotIn("PRIVATE_INVALID_ENUM", json.dumps(state))
                identity = state["confirmations"][0]["confirmation_id"]
                status, headers, state = self.action(token, headers["ETag"], "revoke", confirmation_id=identity)
                self.assertEqual((status, state["preview"]), (200, original))
                revision = headers["ETag"]

    def test_conflicting_sources_remain_distinguishable_and_revocable(self):
        source = b"[Miscellaneous]\nShaftSpeed=6000\nShaft_Speed=3000\n"
        token, revision, preview = self.start_model(source)
        name = "params.n_rpm"
        kwargs = {"target": name, "source_unit": "rpm", "basis": "shaft_speed", "physical_definition": "轴转速"}
        first = self.claim(preview, key="ShaftSpeed", disambiguates=[3], **kwargs)
        second = self.claim(preview, line_number=3, key="Shaft_Speed", disambiguates=[2], **kwargs)
        status, headers, state = self.action(token, revision, "confirm", confirmation=first)
        self.assertEqual((status, self.target(state["preview"], name)["status"]), (200, "confirmed"))
        status, headers, state = self.action(token, headers["ETag"], "confirm", confirmation=second)
        target = self.target(state["preview"], name)
        self.assertEqual((status, target["status"], target["selected"]), (200, "conflict", None))
        self.assertIn("source_conflict", target["reason_codes"])
        self.assertEqual([c["source"]["line_number"] for c in target["candidates"]], [2, 3])
        # 撤销最早的声明后，剩余记录的 ID 不变，内核证据序号重新编号。
        status, _, state = self.action(token, headers["ETag"], "revoke", confirmation_id=1)
        self.assertEqual((status, self.target(state["preview"], name)["selected"]["value"]), (200, 3000))
        self.assertEqual(state["confirmations"], [{"confirmation_id": 2, "confirmation_index": 1}])

    def test_duplicate_submissions_are_idempotent_and_revision_gated(self):
        token, revision, preview = self.start_model()
        claim = self.claim(preview, disambiguates=[1])
        status, headers, first = self.action(token, revision, "confirm", confirmation=claim)
        self.assertEqual(status, 200)
        self.assertEqual(self.action(token, revision, "confirm", confirmation=claim)[0], 412)
        current = headers["ETag"]
        status, headers, duplicate = self.action(token, current, "confirm", confirmation=deepcopy(claim))
        self.assertEqual((status, headers["ETag"], duplicate), (200, current, first))
        self.assertEqual(self.action(token, None, "revoke", confirmation_id=1)[0], 428)
        self.assertEqual(self.action(token, '"1"', "revoke", confirmation_id=1)[0], 412)
        # true 与 1 在 Python 相等，但不是同一个确认声明。
        status, _, state = self.action(token, current, "confirm", confirmation={**claim, "disambiguates": [True]})
        self.assertEqual(len(state["confirmations"]), 2)
        self.assertEqual((status, self.target(state["preview"])["status"]), (200, "pending"))
        self.assertIn("invalid_disambiguates", self.target(state["preview"])["reason_codes"])

    def test_duplicate_receipt_echoes_only_the_current_attempt(self):
        token, revision, preview = self.start_model()
        claim = self.claim(preview, evidence_refs=[])
        request_header = "X-MDCA-Confirm-Attempt"
        receipt_header = "X-MDCA-Duplicate-Attempt"
        status, headers, first = self.action(token, revision, "confirm", confirmation=claim,
                                             headers={request_header: "1" * 32})
        self.assertEqual(status, 200)
        self.assertNotIn(receipt_header, headers)
        self.assertEqual(self.target(first["preview"])["status"], "pending")
        current = headers["ETag"]
        status, headers, corrected = self.action(token, current, "confirm", confirmation=self.claim(preview),
                                                 headers={request_header: "2" * 32})
        self.assertEqual((status, corrected["revision"]), (200, first["revision"] + 1))
        self.assertEqual(self.target(corrected["preview"])["status"], "confirmed")
        self.assertNotIn(receipt_header, headers)
        current = headers["ETag"]
        for attempt in ("3" * 32, "4" * 32):
            status, headers, duplicate = self.action(token, current, "confirm", confirmation=claim,
                                                     headers={request_header: attempt})
            self.assertEqual((status, headers["ETag"], duplicate), (200, current, corrected))
            self.assertEqual(headers.get(receipt_header), attempt)
        self.assertNotIn(receipt_header, self.action(token, current, "confirm", confirmation=claim)[1])
        self.assertNotIn(receipt_header, self.action(token)[1])
        for tag, submitted, expected in ((revision, claim, 412),
                                         (current, {**claim, "mapping_version": 0}, 409)):
            status, headers, _ = self.action(token, tag, "confirm", confirmation=submitted,
                                             headers={request_header: "5" * 32})
            self.assertEqual(status, expected)
            self.assertNotIn(receipt_header, headers)

    def test_attempt_header_validation_preserves_session(self):
        token, revision, preview = self.start_model()
        baseline = self.action(token)[2]
        claim = self.claim(preview)
        name = "X-MDCA-Confirm-Attempt"
        attempt = "a" * 32
        invalid = [{name: value} for value in ("", "A" * 32, "a" * 31, "a" * 33, attempt + ", " + attempt)]
        invalid.append([(name, attempt), (name.lower(), attempt)])
        requests = [("confirm", headers, {"confirmation": claim}) for headers in invalid]
        requests.extend((action, {name: attempt}, fields) for action, fields in
                        (("state", {}), ("revalidate", {}), ("close", {}), ("revoke", {"confirmation_id": 1})))
        for action, headers, fields in requests:
            with self.subTest(action=action, headers=headers):
                status, response, payload = self.action(token, revision, action, headers=headers, **fields)
                self.assertEqual((status, payload), (400, {"error": "invalid_confirmation_attempt"}))
                self.assertNotIn("X-MDCA-Duplicate-Attempt", response)
        self.assertEqual(self.action(token)[2], baseline)

    def test_separate_sessions_and_model_replacement_with_stale_hash(self):
        a, revision, preview = self.start_model()
        b, _, _ = self.start_model()
        self.assertNotEqual(a, b)
        status, headers, _ = self.action(a, revision, "confirm", confirmation=self.claim(preview))
        self.assertEqual(status, 200)
        self.assertEqual(self.target(self.action(b)[2]["preview"])["status"], "pending")
        self.assertEqual(self.upload(b"bad file", token=a, revision=headers["ETag"])[0], 422)
        self.assertEqual(self.target(self.action(a)[2]["preview"])["status"], "confirmed")
        self.assertEqual(self.upload(OTHER, token=a, revision='"1"')[0], 412)
        status, target_headers, loaded = self.upload(OTHER, token=a, revision=headers["ETag"])
        self.assertEqual((status, target_headers["X-MDCA-Session"], target_headers["ETag"]), (200, a, '"3"'))
        self.assertEqual(self.target(loaded)["candidates"][0]["raw_value"], "800")
        self.assertEqual(self.action(a)[2]["confirmations"], [])
        for old in (self.claim(preview), self.claim(loaded, mapping_version=0)):
            status, _, error = self.action(a, '"3"', "confirm", confirmation=old)
            self.assertEqual((status, error), (409, {"error": "stale_confirmation"}))
        self.assertEqual(self.action(b)[2]["preview"]["file_sha256"], preview["file_sha256"])
        status, _, fresh = self.action(a, '"3"', "confirm", confirmation=self.claim(loaded))
        self.assertEqual((status, self.target(fresh["preview"])["selected"]["value"]), (200, 800))
        self.assertEqual(fresh["confirmations"], [{"confirmation_id": 2, "confirmation_index": 1}])

    def test_inflight_confirmation_cannot_overwrite_replacement(self):
        token, revision, preview = self.start_model()
        started, release = Event(), Event()
        actual = model_sessions.preview_mapping

        def delay(document, claims):
            started.set()
            if not release.wait(8):
                raise RuntimeError("synthetic delay timed out")
            return actual(document, claims)

        with patch("mdca.model_sessions.preview_mapping", side_effect=delay), ThreadPoolExecutor(1) as executor:
            old = executor.submit(self.action, token, revision, "confirm", confirmation=self.claim(preview))
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(self.upload(OTHER, token=token, revision=revision)[0], 200)
            finally:
                release.set()
            self.assertEqual(old.result(timeout=8)[0], 412)
        snapshot = self.action(token)[2]
        self.assertEqual(snapshot["preview"]["file_sha256"], sha256(OTHER).hexdigest())
        self.assertEqual(snapshot["confirmations"], [])

    def test_transport_security_and_client_cannot_override_status(self):
        token, revision, preview = self.start_model()
        plain = b'{"action":"state"}'
        for headers, expected in (({"Origin": "null"}, 403), ({"Host": "localhost"}, 403),
                                  ({"X-MDCA-Request": "forged"}, 403),
                                  ({"Content-Length": str(local_server.MAX_SESSION_REQUEST_BYTES + 1)}, 413)):
            status, response, _ = self.request(local_server.SESSION_ROUTE, plain, token=token, headers=headers)
            self.assertEqual(status, expected)
            self.assertNotIn("Access-Control-Allow-Origin", response)
        self.assertEqual(self.request(local_server.SESSION_ROUTE, plain, token="f" * 64)[0], 404)
        self.assertEqual(self.request(local_server.SESSION_ROUTE, plain, token=token, media="text/plain")[0], 415)
        self.assertEqual(self.request(local_server.SESSION_ROUTE, b'{"action":"state","action":"close"}', token=token)[0], 400)
        self.assertEqual(self.action(token, revision, "confirm", confirmation=self.claim(preview, status="confirmed"))[0], 400)
        self.assertEqual(self.action(token, revision, "confirm", confirmation=self.claim(preview), status="confirmed")[0], 400)
        self.assertEqual(self.action(token)[2]["revision"], 1)
        self.assertEqual(self.target(self.action(token)[2]["preview"])["status"], "pending")

    def test_model_original_and_temporary_upload_are_clean_and_session_expires(self):
        with TemporaryDirectory() as temp:
            original = Path(temp) / "original.mot"
            original.write_bytes(MODEL)
            initial_hash = sha256(original.read_bytes()).hexdigest()
            snapshots = []

            def parse(snapshot):
                snapshots.append(snapshot)
                self.assertNotEqual(snapshot, original)
                return parse_mot(snapshot)

            with patch("mdca.model_sessions.monotonic", return_value=100) as clock:
                with patch("mdca.local_server.parse_mot", side_effect=parse):
                    token, _, preview = self.start_model(original.read_bytes())
                self.assertEqual(preview["file_sha256"], initial_hash)
                self.assertFalse(snapshots[0].parent.exists())
                self.assertEqual(self.action(token)[0], 200)
                clock.return_value += model_sessions.SESSION_IDLE_SECONDS + 1
                self.assertEqual(self.action(token)[0], 404)
            self.assertEqual(sha256(original.read_bytes()).hexdigest(), initial_hash)
        active, _, _ = self.start_model()
        self.assertEqual(self.action(active)[0], 200)
        with patch.object(model_sessions, "MAX_SESSIONS", 1):
            self.assertEqual(self.upload()[0], 503)
        self.stop()
        with self.assertRaisesRegex(model_sessions.SessionError, "session_not_found"):
            self.server.sessions.get(active)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.server.server_port), timeout=1)


if __name__ == "__main__":
    unittest.main()

"""通过实际回环连接验收本地服务，模型输入均为合成片段。"""
from contextlib import redirect_stdout
from hashlib import sha256
from http.client import HTTPConnection
from io import StringIO
import json
from pathlib import Path
import socket
from threading import Thread
from urllib.parse import quote
import unittest
from unittest.mock import patch

from mdca import local_server
from mdca.motorcad import parse_mot
from mdca.motorcad_mapping import preview_mapping
from mdca.motorcad_native import preview_native_csv_bytes


MODEL = b"[Miscellaneous]\r\nShaft_Speed=6000\r\n[Through_Vent]\nShaft_Speed=3000\n"


RESULT_CSV = (
    '驱动\r\n"合成;字段";"跨行\r\n原值";V;\r\n'
    "电磁\r\n矢量图\r\n等效电路\r\n"
).encode("utf-8-sig")


class LocalServerTest(unittest.TestCase):
    def setUp(self):
        self.server = local_server.create_server()
        worker = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()

        def close():
            self.server.shutdown()
            self.server.server_close()
            worker.join()

        self.addCleanup(close)

    def request(self, method="POST", path=local_server.PREVIEW_ROUTE, body=MODEL, **overrides):
        headers = {"Host": self.server.host, "Origin": self.server.origin,
                   "Content-Type": "application/octet-stream", "X-MDCA-Request": "preview-v1"}
        for key, value in overrides.items():
            if value is None:
                headers.pop(key, None)
            else:
                headers[key] = value
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=4)
        try:
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            return response.status, dict(response.headers), response.read()
        finally:
            connection.close()

    def raw(self, payload: bytes, *, partial=False) -> bytes:
        with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=4) as conn:
            conn.sendall(payload)
            if not partial:
                conn.shutdown(socket.SHUT_WR)
            with conn.makefile("rb") as stream:
                return stream.read()

    def result_request(self, body=RESULT_CSV, **overrides):
        headers = {"X-MDCA-Result-Type": "EMagnetic", "X-MDCA-SHA256": sha256(body).hexdigest()}
        headers.update(overrides)
        return self.request(path=local_server.RESULTS_ROUTE, body=body, **headers)

    def test_results_match_native_preview_without_model_session_or_temporary_file(self):
        origin = {"result_origin": "existing_solution", "recalculation_run_id": "合成运行",
                  "recalculation_evidence_ref": "合成日志#L2"}
        with patch("mdca.local_server.TemporaryDirectory", side_effect=AssertionError), \
                patch("mdca.local_server.parse_mot", side_effect=AssertionError), \
                patch.object(self.server.sessions, "get", side_effect=AssertionError):
            default_status, default_headers, default_body = self.result_request()
            status, headers, body = self.result_request(
                **{"X-MDCA-Origin-Meta": quote(json.dumps(origin, ensure_ascii=False), safe="")})
        self.assertEqual((default_status, status), (200, 200))
        self.assertEqual(default_headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        self.assertEqual(json.loads(default_body)["result_origin"]["status"], "unknown")
        preview = json.loads(body)
        self.assertEqual(preview, preview_native_csv_bytes(
            RESULT_CSV, expected_sha256=sha256(RESULT_CSV).hexdigest(), result_type="EMagnetic", **origin,
        ))
        self.assertFalse(preview["result_origin"]["recalculation_record_complete"])
        self.assertIn("result_origin_conflict", preview["result_origin"]["reasons"])

    def test_results_reject_invalid_headers_or_metadata_without_echoing(self):
        examples = [
            ({"Host": "private.invalid"}, 403, "local_origin_required"),
            ({"Origin": None}, 403, "local_origin_required"),
            ({"X-MDCA-Request": None}, 403, "preview_header_required"),
            ({"X-MDCA-Result-Type": "private"}, 400, "invalid_result_type"),
            ({"X-MDCA-SHA256": sha256(RESULT_CSV).hexdigest().upper()}, 400, "invalid_result_sha256"),
            ({"Content-Type": "text/csv"}, 415, "invalid_result_media_type"),
            ({"X-MDCA-SHA256": "0" * 64}, 422, "result_hash_mismatch"),
        ]
        invalid_metadata = [
            "%FF", "%6", "", quote('{"result_origin":"private","result_origin":"unknown"}', safe=""),
            quote('{"status":"existing_solution"}', safe=""),
            quote('{"result_origin":"private"}', safe=""),
            quote('{"recalculation_run_id":3}', safe=""),
            quote(json.dumps({"recalculation_run_id": "x" * 129}), safe=""),
            quote(json.dumps({"recalculation_evidence_ref": "\nprivate"}), safe=""),
            quote(json.dumps({"recalculation_evidence_ref": "\ud800"}), safe=""),
            quote('["unknown"]', safe=""),
        ]
        examples.extend(({"X-MDCA-Origin-Meta": value}, 400, "invalid_result_origin_meta")
                        for value in invalid_metadata)
        for metadata, expected_status, code in examples:
            with self.subTest(code=code, metadata=metadata):
                status, headers, body = self.result_request(**metadata)
                self.assertEqual(status, expected_status)
                self.assertEqual(json.loads(body), {"error": code})
                self.assertEqual(headers["Cache-Control"], "no-store")
        raw_headers = (f"POST {local_server.RESULTS_ROUTE} HTTP/1.1\r\nHost: {self.server.host}\r\n"
                       f"Origin: {self.server.origin}\r\nX-MDCA-Request: preview-v1\r\n"
                       "X-MDCA-Result-Type: EMagnetic\r\nX-MDCA-Result-Type: EMagnetic\r\n"
                       "Content-Length: 0\r\n\r\n")
        self.assertIn(b'{"error": "invalid_result_type"}', self.raw(raw_headers.encode("ascii")))

    def test_results_reject_invalid_csv_and_enforce_independent_budgets(self):
        def check(body, expected_status, code, **headers):
            status, _, response = self.result_request(body, **headers)
            self.assertEqual(status, expected_status)
            self.assertEqual(json.loads(response), {"error": code})

        check(b"\xff", 422, "invalid_result_csv")
        check(RESULT_CSV, 422, "invalid_result_csv", **{"X-MDCA-Result-Type": "SteadyState"})
        check(RESULT_CSV, 413, "result_upload_too_large",
              **{"Content-Length": str(local_server.MAX_RESULT_BYTES + 1)})
        exact = RESULT_CSV + b"\r" * (local_server.MAX_RESULT_LINES - RESULT_CSV.count(b"\n"))
        self.assertEqual(self.result_request(exact)[0], 200)
        with patch("mdca.local_server.preview_native_csv_bytes", side_effect=AssertionError):
            check(exact + b"x", 413, "result_line_limit_exceeded")
        with patch("mdca.local_server.MAX_RESULT_RESPONSE_BYTES", 64):
            check(RESULT_CSV, 413, "result_response_too_large")

    def test_page_csp_response_only_and_fixed_routes(self):
        original = local_server.PAGE.read_bytes()
        status, headers, body = self.request("GET", "/mdca/", None, Origin=None)
        self.assertEqual(status, 200)
        self.assertEqual(body, original.replace(b"connect-src 'none';", b"connect-src 'self';", 1))
        self.assertEqual(local_server.PAGE.read_bytes(), original)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        self.assertEqual(self.request("HEAD", "/mdca/", None, Origin=None)[2], b"")
        self.assertEqual(self.request("GET", "/mdca/../docs/MDCA-graphite-review.html", None)[0], 404)
        self.assertEqual(self.request("GET", "/mdca/", None, Origin="https://example.invalid")[0], 403)

    def test_upload_matches_mapping_json_and_unlinks_temporary_copy(self):
        paths, expected = [], []

        def verify_snapshot(path):
            paths.append(Path(path))
            self.assertEqual(path.read_bytes(), MODEL)
            document = parse_mot(path)
            expected.append(preview_mapping(document).to_json().encode("utf-8"))
            return document

        with patch("mdca.local_server.parse_mot", side_effect=verify_snapshot):
            first = self.request()
            second = self.request()
        self.assertEqual(first[0], 200)
        self.assertEqual(first[2], expected[0])
        self.assertEqual(second[2], first[2])
        result = json.loads(first[2])
        self.assertEqual(result["file_sha256"], sha256(MODEL).hexdigest())
        target = next(t for t in result["targets"] if t["target"] == "params.n_rpm")
        self.assertEqual((target["status"], target["selected"]), ("pending", None))
        self.assertEqual([r["raw_value"] for r in target["candidates"]], ["6000"])
        self.assertEqual([r["raw_value"] for r in target["references"]], ["3000"])
        self.assertNotEqual(paths[0].parent, paths[1].parent)
        self.assertFalse(any(p.parent.exists() for p in paths))

    def test_host_origin_request_header_and_media_type(self):
        for overrides, status in (({"Host": "localhost:1234"}, 403), ({"Origin": "null"}, 403),
                                  ({"Origin": None}, 403), ({"Origin": "https://example.invalid"}, 403),
                                  ({"X-MDCA-Request": "other"}, 403), ({"X-MDCA-Request": None}, 403),
                                  ({"Content-Type": "application/json"}, 415)):
            with self.subTest(overrides=overrides):
                received, headers, _ = self.request(**overrides)
                self.assertEqual(received, status)
                self.assertNotIn("Access-Control-Allow-Origin", headers)
        self.assertEqual(self.request("OPTIONS", body=None, Origin="https://example.invalid")[0], 403)
        self.assertEqual(self.request(path=local_server.PREVIEW_ROUTE + "?path=private")[0], 404)

        # 客户端尚未送完 body 时，拒绝响应也应完整到达。
        with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=4) as conn:
            request = (f"POST {local_server.PREVIEW_ROUTE} HTTP/1.1\r\nHost: {self.server.host}\r\n"
                       "Origin: null\r\nContent-Length: 50\r\n\r\n")
            conn.sendall(request.encode("ascii"))
            with conn.makefile("rb") as stream:
                self.assertEqual(stream.readline().split()[1], b"403")
                conn.sendall(b"partial body")
                conn.shutdown(socket.SHUT_WR)
                self.assertIn(b"local_origin_required", stream.read())

    def test_invalid_or_excessive_files_and_incomplete_framing(self):
        for payload in (b"", b"[Magnetics]\nDCBusVoltage=\xff", b"not a motor file", b"[Unknown]\nkey=value"):
            with self.subTest(payload=payload):
                self.assertEqual(self.request(body=payload)[0], 422)
        self.assertEqual(self.request(**{"Content-Length": str(local_server.MAX_BYTES + 1)})[0], 413)
        raw_headers = (f"POST {local_server.PREVIEW_ROUTE} HTTP/1.1\r\nHost: {self.server.host}\r\n"
                       f"Origin: {self.server.origin}\r\nX-MDCA-Request: preview-v1\r\n"
                       "Content-Type: application/octet-stream\r\n").encode("ascii")
        for extra, status in ((b"\r\n", 411), (b"Content-Length: 50\r\n\r\nshort", 400),
                              (b"Content-Length: 1\r\nContent-Length: 2\r\n\r\nx", 400),
                              (b"Transfer-Encoding: chunked\r\n\r\n", 400),
                              (b"Host: private-example\r\nContent-Length: 1\r\n\r\nx", 403)):
            with self.subTest(extra=extra):
                response = self.raw(raw_headers + extra)
                self.assertEqual(response.split()[1], str(status).encode("ascii"))
                self.assertNotIn(b"private-example", response)
        with patch.object(local_server.PreviewHandler, "timeout", 0.1):
            response = self.raw(raw_headers + b"Content-Length: 10\r\n\r\nx", partial=True)
        self.assertEqual(response.split()[1], b"408")

    def test_failure_response_is_sanitized_and_temporary_copy_is_removed(self):
        paths = []

        def fail(path):
            paths.append(Path(path))
            raise RuntimeError("private model and absolute path")

        with patch("mdca.local_server.parse_mot", side_effect=fail):
            status, _, body = self.request()
        self.assertEqual(status, 500)
        self.assertEqual(json.loads(body), {"error": "preview_failed"})
        self.assertEqual(len(paths), 1)
        self.assertFalse(paths[0].parent.exists())
        self.assertEqual(self.request()[0], 200)


class LauncherTest(unittest.TestCase):
    def test_main_opens_browser_and_closes_listener_on_interrupt(self):
        server = local_server.create_server()
        with server, redirect_stdout(StringIO()), patch("mdca.local_server.create_server", return_value=server), \
                patch("mdca.local_server.webbrowser.open", return_value=True) as browser, \
                patch.object(server, "serve_until_idle", side_effect=KeyboardInterrupt):
            self.assertEqual(local_server.main([]), 0)
        browser.assert_called_once_with(server.url, new=2)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", server.server_port), timeout=1)

    def test_idle_exit_releases_port(self):
        with local_server.create_server() as server:
            self.assertEqual(server.server_address[0], "127.0.0.1")
            server.timeout = 0.01
            server.serve_until_idle(0.03)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", server.server_port), timeout=1)


if __name__ == "__main__":
    unittest.main()

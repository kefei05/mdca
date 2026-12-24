"""人工确认后的正式审计闭环回环验收。"""

from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from mdca.audit_loop import MAX_REQUEST
from mdca.local_server import AUDIT_LOOP_ROUTE, create_server
from test_replay import thermal_case


def _case(document, *, bom=False):
    text = ("\ufeff" if bom else "") + json.dumps(document, ensure_ascii=False)
    return {"text": text, "sha256": sha256(text.encode()).hexdigest()}


class AuditLoopTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "audit-runs"
        self.server = create_server(audit_root=self.root)
        thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": .01})
        thread.start()

        def close():
            self.server.shutdown()
            self.server.server_close()
            thread.join()

        self.addCleanup(close)

    def request(self, payload, *, headers=None):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=8)
        try:
            request_headers = {"Host": self.server.host, "Origin": self.server.origin,
                               "Content-Type": "application/json", "X-MDCA-Request": "preview-v1"}
            request_headers.update(headers or {})
            conn.request("POST", AUDIT_LOOP_ROUTE, json.dumps(payload).encode(), request_headers)
            response = conn.getresponse()
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def start(self, cases, **updates):
        payload = {"action": "run", "confirmed": True, "design_id": "合成设计",
                   "version": "v1", "point_id": "op-01", "cases": cases, **updates}
        status, data = self.request(payload)
        self.assertEqual(status, 200, data)
        return data["run"]

    def test_formal_run_retains_bom_report_and_replays_with_independent_receipt(self):
        form = _case(thermal_case(), bom=True)
        first = self.start([form])
        uri = first["ref"]
        folder = self.root / uri["run_id"]
        receipt = folder / "audit-loop.json"
        self.assertEqual(sha256(receipt.read_bytes()).hexdigest(), uri["sha256"])
        self.assertEqual((folder / "000001.input.json").read_bytes(), form["text"].encode())
        self.assertEqual(first["counts"]["archived"], 1)
        self.assertEqual(first["required_total"], 2)
        self.assertEqual(first["required_executed"], 2)
        self.assertEqual(self.request({"action": "open", "ref": uri}), (200, {"run": first}))
        status, data = self.request({"action": "report", "ref": uri, "sequence": 1})
        self.assertEqual(status, 200)
        self.assertEqual(data["report"]["engineering_audit"]["purpose"], "thermal")
        status, data = self.request({"action": "replay", "ref": uri, "confirmed": True})
        self.assertEqual(status, 200, data)
        self.assertNotEqual(data["run"]["ref"], uri)
        self.assertEqual(data["run"]["replayed_from"], uri)
        self.assertEqual(data["comparison"]["entries"][0]["comparison"], "same_engineering")
        self.assertEqual(sha256(receipt.read_bytes()).hexdigest(), uri["sha256"])

    def test_mixed_failure_is_independent_and_preview_never_runs(self):
        duplicate = _case(thermal_case("duplicate"))
        preview = _case({**thermal_case("preview"), "preview_version": 1})
        wrong_hash = {**_case(thermal_case("bad-hash")), "sha256": "0" * 64}
        source = thermal_case("unbound")
        source["sources"] = [{"path": "C:/synthetic-private-source.txt"}]
        run = self.start([duplicate, preview, wrong_hash, duplicate,
                          _case(source), _case(thermal_case("good"))])
        self.assertEqual(run["archive_status"], "partial")
        self.assertEqual([row["failure"]["code"] for row in run["cases"][:-1]],
                         ["duplicate_case_id", "not_formal_case", "case_hash_mismatch",
                          "duplicate_case_id", "missing_source_binding"])
        self.assertEqual(run["cases"][-1]["case_id"], "good")
        self.assertNotIn("synthetic-private-source", json.dumps(run))
        status, data = self.request({"action": "report", "ref": run["ref"], "sequence": 6})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["report"]["case_id"], "good")
        status, replayed = self.request({"action": "replay", "ref": run["ref"], "confirmed": True})
        self.assertEqual(status, 200, replayed)
        self.assertEqual(replayed["run"]["counts"], run["counts"])
        self.assertEqual(replayed["run"]["cases"][-1]["case_id"], "good")

    def test_user_file_read_failures_allow_following_inputs_and_survive_replay(self):
        run = self.start([{"read_error": "invalid_case_utf8"}, {"read_error": "case_too_large"},
                          {"read_error": "case_read_failed"}, {"read_error": "PASS"}, {"read_error": "case_too_large", "sha256": "a"*64},
                          _case(thermal_case("readable"))])
        self.assertEqual(run["counts"]["archived"], 1)
        self.assertEqual(run["counts"]["failed"], 5)
        codes = ["invalid_case_utf8", "case_too_large", "case_read_failed",
                 "invalid_case_payload", "invalid_case_payload"]
        for case, code in zip(run["cases"], codes):
            self.assertEqual(case["failure"], {"stage": "input", "code": code})
            self.assertIsNone(case["input_sha256"])
            self.assertIsNone(case["entry"])
            self.assertIsNone(case["engineering_status"])
        folder = self.root / run["ref"]["run_id"]
        self.assertEqual([p.name for p in folder.glob("*.input.json")], ["000001.input.json"])
        self.assertEqual(self.request({"action": "open", "ref": run["ref"]}), (200, {"run": run}))
        status, replayed = self.request({"action": "replay", "ref": run["ref"], "confirmed": True})
        self.assertEqual(status, 200, replayed)
        self.assertEqual(replayed["run"]["cases"], run["cases"])

    def test_comparison_lost_coverage_and_cross_context_no_value_comparison(self):
        first = self.start([_case(thermal_case(tw=50))])
        second = self.start([_case(thermal_case(tw=None))], version="v2")
        status, data = self.request({"action": "compare", "before": first["ref"], "after": second["ref"]})
        self.assertEqual(status, 200)
        row = data["comparison"]["entries"][0]
        self.assertTrue(any(x["code"] == "coverage_lost" and x["path"].startswith("/checks/")
                            for x in row["coverage_events"]))
        self.assertFalse(any(x["code"] == "anomaly_resolved" for x in row["coverage_events"]))
        other = self.start([_case(thermal_case(tw=None))], point_id="other")
        status, data = self.request({"action": "compare", "before": first["ref"], "after": other["ref"]})
        self.assertEqual(status, 200)
        self.assertFalse(data["comparison"]["comparable"])
        self.assertEqual(data["comparison"]["entries"][0]["changes"], [])
        self.assertEqual(data["comparison"]["entries"][0]["engineering_comparability"], "operating_context_changed")

    def test_compare_mixed_and_empty_runs_preserves_original_sequence(self):
        failed = _case({"schema": "1.0", "case_id": "not-formal", "preview_version": 1})
        mixed = self.start([failed, _case(thermal_case())])
        complete = self.start([_case(thermal_case())])
        empty = self.start([failed])
        self.assertIsNone(mixed["cases"][0]["entry"])
        self.assertEqual(mixed["cases"][1]["entry"], 1)
        for previous, subsequent in ((mixed, complete), (complete, empty), (empty, empty)):
            with self.subTest(before=previous["archive_status"], after=subsequent["archive_status"]):
                status, data = self.request({"action": "compare", "before": previous["ref"],
                                             "after": subsequent["ref"]})
                self.assertEqual(status, 200)
                self.assertFalse(data["comparison"]["comparable"])
                if previous is mixed:
                    trace = data["comparison"]["entries"][0]["before"]
                    self.assertEqual((trace["sequence"], trace["case_sequence"]), (1, 2))
                if previous is complete and subsequent is empty:
                    self.assertIn("coverage_lost", {
                        event["code"] for row in data["comparison"]["entries"]
                        for event in row["coverage_events"]
                    })

    def test_evidence_is_unverified_and_replayed_separately(self):
        form = _case(thermal_case())
        claim = {"result_type": "SteadyState", "sha256": "b" * 64, "line": 2, "section": "合成",
                 "field": "温度", "value": "0.00", "unit": "C", "result_origin": "existing_solution",
                 "recalculation_evidence_ref": "log#2"}
        first = self.start([form], evidence={"results": [claim]})
        row = first["evidence"]["results"][0]
        self.assertEqual(first["evidence"]["status"], "unverified")
        self.assertEqual(row["value"], "0.00")
        self.assertIn("result_origin_conflict", row["origin"]["reasons"])
        second = self.start([form], version="v2")
        self.assertEqual(first["cases"], second["cases"])
        status, data = self.request({"action": "compare", "before": first["ref"], "after": second["ref"]})
        self.assertEqual(status, 200)
        self.assertTrue(data["comparison"]["evidence_changed"])
        status, data = self.request({"action": "replay", "ref": first["ref"], "confirmed": True})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["run"]["evidence"], first["evidence"])

    def test_http_validation_limits_and_archive_tampering(self):
        payload = {"action": "run", "confirmed": True, "design_id": "test", "version": "v1",
                   "point_id": "point", "cases": [_case(thermal_case())]}
        for request, status, error in (
            ({**payload, "confirmed": 1}, 400, "audit_confirmation_required"),
            ({**payload, "root": "C:/synthetic-private"}, 400, "invalid_audit_request"),
            ({"action": "open", "ref": {"run_id": "../outside", "sha256": "a" * 64}}, 400, "invalid_audit_request"),
            ({"action": "open", "ref": {"run_id": "a" * 32, "sha256": "a" * 64}}, 404, "audit_run_not_found"),
        ):
            self.assertEqual(self.request(request), (status, {"error": error}))
        self.assertEqual(self.request(payload, headers={"Origin": "null"})[0], 403)
        self.assertEqual(self.request(payload, headers={"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.request(payload, headers={"Content-Length": str(MAX_REQUEST + 1)}),
                         (413, {"error": "audit_request_too_large"}))
        run = self.start(payload["cases"])
        opened = {"action": "open", "ref": run["ref"]}
        with patch("mdca.local_server.MAX_AUDIT_RESPONSE", 5):
            self.assertEqual(self.request(opened), (413, {"error": "audit_response_too_large"}))
        folder = self.root / run["ref"]["run_id"]
        artifact = folder / "000001.input.json"
        artifact.write_bytes(artifact.read_bytes() + b" ")
        self.assertEqual(self.request(opened), (409, {"error": "audit_archive_mismatch"}))

    def test_open_rejects_reissued_receipt_swapping_formal_case_identity(self):
        first = _case(thermal_case("case-A", tw=50))
        second = _case(thermal_case("case-B", tw=None))
        run = self.start([first, second])
        self.assertEqual([case["engineering_status"] for case in run["cases"]], ["BLOCK", "INCOMPLETE"])
        folder = self.root / run["ref"]["run_id"]
        path = folder / "audit-loop.json"
        receipt = json.loads(path.read_bytes())
        receipt["cases"][0]["entry"], receipt["cases"][1]["entry"] = 2, 1
        raw = json.dumps(receipt).encode()
        path.write_bytes(raw)
        ref = {**run["ref"], "sha256": sha256(raw).hexdigest()}
        self.assertEqual(self.request({"action": "open", "ref": ref}),
                         (409, {"error": "audit_archive_mismatch"}))

        # 即使完成标记也被替换，归档清单和正式输入仍能排除身份错配。
        original = {"case_id": "case-A", "input_sha256": first["sha256"], "entry": 1, "failure": None}
        other = {"case_id": "case-B", "input_sha256": second["sha256"], "entry": 2, "failure": None}
        for mutation in (
            [{**original, "entry": 2}, {**other, "entry": 1}],
            [{**original, "case_id": "case-X"}, other],
            [{**original, "input_sha256": second["sha256"]}, other],
            [original, {**other, "entry": 1}],
            [original],
            [{**original, "entry": True}, other],
        ):
            with self.subTest(cases=mutation):
                raw = json.dumps({**receipt, "cases": mutation}).encode()
                path.write_bytes(raw)
                digest = sha256(raw).hexdigest()
                (folder / ".audit-loop.complete").write_text(digest, encoding="ascii")
                self.assertEqual(self.request({"action": "open", "ref": {**ref, "sha256": digest}}),
                                 (409, {"error": "audit_archive_mismatch"}))

    def test_archive_rejects_directory_link(self):
        run = self.start([_case(thermal_case())])
        folder = self.root / run["ref"]["run_id"]
        moved = self.root / "synthetic-alias-target"
        folder.rename(moved)
        try:
            folder.symlink_to(moved, target_is_directory=True)
        except OSError:
            self.skipTest("当前系统没有创建测试符号链接的权限")
        self.assertEqual(self.request({"action": "open", "ref": run["ref"]}),
                         (409, {"error": "audit_archive_mismatch"}))

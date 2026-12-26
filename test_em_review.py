"""独立电磁复核的合成输入、闭合结果、来源门控和本机 HTTP。"""
from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection
import json
from threading import Thread
import unittest
from unittest.mock import patch

from mdca.em_review import EMReviewError, MAX_RESULT_LINES, review_em_csv_bytes
from mdca import local_server


_CSV = "\r\n".join([
    "驱动",
    "相电流有效值;+2.0000000E+00;Amps;",
    "转速[RPM];60;rpm;",
    "电磁",
    "系统效率;50;%;",
    "输出功率;6.283185307179586;Watts;",
    "轴转矩;1;Nm;",
    "总损耗(额定);6.283185307179586;Watts;",
    "矢量图",
    "输出功率;6000;Watts;",
    "总损耗(额定);1000;Watts;",
    "等效电路",
    "相电阻;200;Ohms;",
    "损耗",
    "总损耗(额定);1000;Watts;",
    "电枢直流铜耗 （带载）;3.00000000000000e+0;Watts;",
    "绕组",
    "相电阻;0.25;Ohms;",
    "",
])
_CONFIRMED = dict(result_origin="existing_solution", same_solution=True, basis_confirmed=True)


def _review(text=_CSV, **options):
    raw = text.encode("utf-8-sig")
    return review_em_csv_bytes(raw, expected_sha256=sha256(raw).hexdigest(), **{**_CONFIRMED, **options})


def _checks(result):
    return {row["id"]: row for row in result["checks"]}


def _field(result, name):
    return next(row for row in result["fields"] if row["key"] == name)


class EMReviewTests(unittest.TestCase):
    def test_exact_sections_preserve_original_precision_and_comparison_metrics(self):
        text = _CSV.replace("电磁\r\n", "其他分区\r\n合成无关字段;0;W;\r\n电磁\r\n", 1)
        result = _review(text)
        self.assertEqual(set(result), {"sha256", "origin", "ready", "fields", "checks"})
        self.assertTrue(result["ready"])
        self.assertEqual(result["origin"]["status"], "existing_solution_declared")
        self.assertIn("existing_solution_unverified", result["origin"]["reasons"])
        self.assertEqual(_field(result, "Pcu")["records"],
                         [{"line": 18, "raw_value": "3.00000000000000e+0", "unit": "Watts"}])
        self.assertEqual(_field(result, "I_rms")["records"][0]["raw_value"], "+2.0000000E+00")
        self.assertEqual(_field(result, "R_phase")["records"][0]["raw_value"], "0.25")
        checks = _checks(result)
        self.assertEqual(list(checks), ["C2a", "C3a", "C3b"])
        self.assertTrue(all(row["status"] == "EXECUTED" and row["findings"] == [] for row in checks.values()))
        self.assertEqual(checks["C2a"]["comparison"], {
            "reported": 3, "reference": 3, "residual": 0, "unit": "W", "residual_unit": "W",
            "metric": {"kind": "relative_error", "value": 0, "threshold": 0.03,
                       "unit": "ratio", "display_factor": 100, "operator": ">"},
        })
        self.assertEqual(checks["C3a"]["comparison"]["metric"]["threshold"], 0.015)
        self.assertEqual(checks["C3b"]["comparison"]["metric"], {
            "kind": "absolute_difference", "value": 0, "threshold": 0.08,
            "unit": "percentage_point", "display_factor": 1, "operator": ">",
        })
        self.assertEqual(checks["C3b"]["comparison"]["residual_unit"], "percentage_point")

    def test_missing_duplicate_and_unknown_unit_block_only_dependents(self):
        cases = (
            (_CSV.replace("相电阻;0.25;Ohms;\r\n", ""), "R_phase", "missing_field", {"C2a"}),
            (_CSV.replace("相电阻;0.25;Ohms;", "相电阻;0.25;Ohms;\r\n相电阻;0.25;Ohms;"),
             "R_phase", "duplicate_field", {"C2a"}),
            (_CSV.replace("输出功率;6.283185307179586;Watts;", "输出功率;6.283185307179586;kW-private;"),
             "P_out", "invalid_unit", {"C3a", "C3b"}),
            (_CSV.replace("系统效率;50;%;", "系统效率;110;%;"), "eta", "invalid_value", {"C3b"}),
            (_CSV.replace("系统效率;50;%;", "系统效率;1e-500;%;"), "eta", "invalid_value", {"C3b"}),
        )
        for text, key, reason, skipped in cases:
            with self.subTest(key=key, reason=reason):
                result = _review(text)
                self.assertTrue(result["ready"])
                affected = [row for row in result["checks"] if row["status"] == "SKIPPED"]
                self.assertEqual({row["id"] for row in affected}, skipped)
                self.assertTrue(all(reason in row["reasons"] and row["comparison"] is None for row in affected))
                self.assertIsNotNone(_field(result, key))
                self.assertNotIn("kW-private", json.dumps(result))

    def test_uses_kernel_findings_and_isolates_overflow(self):
        bad = _CSV.replace("3.00000000000000e+0", "2.9").replace("轴转矩;1;", "轴转矩;2;")
        bad = bad.replace("系统效率;50;", "系统效率;0;")
        checks = _checks(_review(bad))
        self.assertEqual([row["findings"][0]["code"] for row in checks.values()], [
            "C2_copper_loss_mismatch", "C3_mech_power_mismatch", "C3_efficiency_denom_bug",
        ])
        self.assertLess(checks["C2a"]["comparison"]["residual"], 0)
        overflow = _checks(_review(_CSV.replace("+2.0000000E+00", "1e308")))
        self.assertEqual(overflow["C2a"]["reasons"], ["numeric_comparison_unavailable"])
        self.assertEqual(overflow["C3a"]["status"], "EXECUTED")
        self.assertEqual(overflow["C3b"]["status"], "EXECUTED")

    def test_nonzero_reference_underflow_blocks_only_affected_check(self):
        copper = _CSV.replace("+2.0000000E+00", "2e-180").replace("3.00000000000000e+0", "0")
        mechanical = _CSV.replace("轴转矩;1;", "轴转矩;2e-180;").replace("转速[RPM];60;", "转速[RPM];2e-180;")
        efficiency = _CSV.replace("输出功率;6.283185307179586;", "输出功率;1e-308;")
        efficiency = efficiency.replace("总损耗(额定);6.283185307179586;", "总损耗(额定);1e308;")
        for code, text in (("C2a", copper), ("C3a", mechanical), ("C3b", efficiency)):
            with self.subTest(code=code):
                results = _checks(_review(text))
                self.assertEqual(results[code]["status"], "SKIPPED")
                self.assertEqual(results[code]["reasons"], ["numeric_comparison_unavailable"])
                self.assertIsNone(results[code]["comparison"])
                self.assertTrue(all(row["status"] == "EXECUTED" for key, row in results.items() if key != code))

    def test_zero_power_only_prevents_efficiency_comparison(self):
        text = _CSV.replace("输出功率;6.283185307179586;", "输出功率;0;").replace("轴转矩;1;", "轴转矩;0;")
        checks = _checks(_review(text))
        self.assertEqual(checks["C3a"]["status"], "EXECUTED")
        self.assertEqual(checks["C3b"]["reasons"], ["precondition_unmet"])

    def test_origins_and_explicit_confirmations_never_become_automatic(self):
        combinations = (
            ({"result_origin": "unknown"}, "result_origin_unknown"),
            ({"same_solution": False}, "same_solution_confirmation_required"),
            ({"basis_confirmed": False}, "basis_confirmation_required"),
            ({"result_origin": "export_recalculation"}, "export_recalculation_isolated"),
            ({"recalculation_run_id": "SYN-PRIVATE-RUN", "recalculation_evidence_ref": "C:/SYN-PRIVATE.csv"},
             "result_origin_conflict"),
        )
        with patch("mdca.em_review.audit_electromagnetic_chain", side_effect=AssertionError("unexpected audit")):
            for options, reason in combinations:
                with self.subTest(options=options):
                    result = _review(**options)
                    self.assertFalse(result["ready"])
                    self.assertTrue(all(reason in row["reasons"] and row["comparison"] is None
                                        for row in result["checks"]))
                    self.assertEqual(_field(result, "eta")["state"], "VALID")
                    self.assertNotIn("SYN-PRIVATE", json.dumps(result))

    def test_bound_hash_native_structure_and_limits(self):
        raw = _CSV.encode()
        with self.assertRaisesRegex(EMReviewError, "result_hash_mismatch"):
            review_em_csv_bytes(raw, expected_sha256="0" * 64)
        with self.assertRaisesRegex(EMReviewError, "invalid_result_csv"):
            _review(_CSV + _CSV)
        with self.assertRaisesRegex(EMReviewError, "result_line_limit_exceeded"):
            _review(_CSV + "\n" * MAX_RESULT_LINES)
        with patch("mdca.em_review.MAX_RESULT_BYTES", 32):
            with self.assertRaisesRegex(EMReviewError, "result_upload_too_large"):
                _review()


class EMReviewHTTPTests(unittest.TestCase):
    def test_route_uses_local_guards_and_returns_only_projected_rows(self):
        text = _CSV.replace("系统效率;50;%;", "系统效率;C:/SYN-PRIVATE.csv;%;")
        raw = text.encode("utf-8-sig")
        body = json.dumps({"text": raw.decode("utf-8"), "sha256": sha256(raw).hexdigest(), **_CONFIRMED}).encode()
        with local_server.create_server() as server:
            worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            worker.start()
            try:
                headers = {"Host": server.host, "Origin": server.origin,
                           "X-MDCA-Request": "preview-v1", "Content-Type": "application/json"}
                for status, overrides in ((200, {}), (403, {"Origin": "https://example.invalid"}),
                                          (403, {"X-MDCA-Request": "invalid"}),
                                          (415, {"Content-Type": "text/plain"})):
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=4)) as connection:
                        connection.request("POST", local_server.EM_REVIEW_ROUTE, body=body,
                                           headers={**headers, **overrides})
                        response = connection.getresponse()
                        data = response.read()
                        self.assertEqual(response.status, status)
                        self.assertNotIn(b"SYN-PRIVATE", data)
                        if status == 200:
                            self.assertEqual(response.getheader("Cache-Control"), "no-store")
                            self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
                            review = json.loads(data)
                            self.assertEqual(_field(review, "eta")["records"][0]["raw_value"], None)
                            self.assertEqual(_checks(review)["C3b"]["status"], "SKIPPED")
            finally:
                server.shutdown()
                worker.join()

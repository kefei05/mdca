"""独立报告文件的无歧义解码与原有 CLI 行为。"""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from mdca import grading, review
from mdca.cli import cmd_query
from mdca.review_compare import read_reference
from test_thermal_receipt import _audit
from test_thermal_receipt_consumers import _iteration_document


_REPORT_PATH = "SYN-SECRET-REPORT.json"
_DUPLICATE = "报告 JSON 包含重复键"
_LEGACY = {"schema": "1.0", "case_id": "SYN-LEGACY", "audit": {"overall_status": "AUDIT_PASS"},
           "consistency": {"coverage": {"audited": [], "skipped": [{"check": "I1_thermal_kcl", "missing": ["Tw"]}]}}}


def _text(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class BareReportJSONTests(unittest.TestCase):
    def collect(self, fn, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = fn(*args)
        return result, out.getvalue(), err.getvalue()

    def assert_private_failure(self, result, expected):
        code, out, err = result
        self.assertEqual((code, out), (2, ""))
        self.assertIn(expected, err)
        self.assertNotIn("SYN-SECRET", err)
        self.assertNotIn("Traceback", err)

    def test_queries_reject_nested_duplicate_keys_before_even_selected_batch_output(self):
        legacy = _text(_LEGACY)
        ambiguous = legacy[:-1] + r',"meta":{"SYN-SECRET-KEY":1,"SYN-\u0053ECRET-KEY":1}}'
        text = '{"schema":"1.0","reports":[' + legacy + ',' + ambiguous.replace("SYN-LEGACY", "SYN-SECOND") + ']}'
        for mode, args in (
            ("locate", ["--format", "json"]),
            ("explain", ["--format", "json", "--check", "I1_thermal_kcl"]),
            ("query-bundle", []),
        ):
            with self.subTest(mode=mode), patch.object(Path, "read_text", return_value=text):
                result = self.collect(cmd_query, mode, [_REPORT_PATH, "--case", "SYN-LEGACY", *args])
                self.assert_private_failure(result, _DUPLICATE)

    def test_duplicate_engineering_status_is_rejected_instead_of_reading_the_last_value(self):
        document = _audit(_iteration_document("SYN-REPORT"))
        text = _text(document)
        section = _text(document["engineering_audit"])
        self.assertEqual(text.count(section), 1)
        duplicate = text.replace(section, '{"status":"BLOCK",' + section[1:])
        with patch.object(Path, "read_text", return_value=duplicate):
            result = self.collect(cmd_query, "locate", [_REPORT_PATH, "--format", "json"])
        self.assert_private_failure(result, _DUPLICATE)

    def test_grading_rejects_an_ambiguous_thermal_mirror_before_output(self):
        healthy = _audit(_iteration_document("SYN-REPORT"))
        damaged = deepcopy(healthy)
        damaged["temperature"]["rotor_point_C"] = 999
        cfg = grading.load_config()
        with patch.object(Path, "read_text", return_value=_text(damaged)), patch.object(grading, "load_config", return_value=cfg):
            control = self.collect(grading.print_grades, Path(_REPORT_PATH))
        self.assertEqual(control[0], 0)
        self.assertIn("暂缓送审", control[1])
        temperature = _text(healthy["temperature"])
        duplicate = _text(healthy).replace(temperature, '{"rotor_point_C":999,' + temperature[1:])
        with patch.object(Path, "read_text", return_value=duplicate), patch.object(grading, "load_config", return_value=cfg):
            result = self.collect(grading.print_grades, Path(_REPORT_PATH))
        self.assert_private_failure(result, _DUPLICATE)

    def test_review_reference_failure_does_not_scan_or_publish_candidates(self):
        row = ('{"case_id":"SYN-REF","status":"AUDIT_PASS","tier":"external","class":"old",'
               '"checks_run":["I1_thermal_kcl"],"checks_run":[],"block_codes":[],"review_codes":[],'
               '"plugins":[],"fingerprints":[]}')
        reference = '{"schema":"1.0","generated_by":"review.py","rows":[' + row + ']}'
        with patch.object(Path, "read_text", return_value=reference), patch.object(review, "load_config", return_value={}):
            with patch.object(review, "collect_candidates") as collect, patch.object(review, "publish_reports") as publish:
                result = self.collect(review.main, ["synthetic-input.json", "--compare", _REPORT_PATH])
        self.assert_private_failure(result, _DUPLICATE)
        collect.assert_not_called()
        publish.assert_not_called()

    def test_missing_or_malformed_report_has_fixed_diagnostic_at_all_cli_boundaries(self):
        for failure, message in (
            (OSError("SYN-SECRET unavailable"), "无法读取报告文件"),
            (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "SYN-SECRET"), "报告 JSON 无效"),
            (None, "报告 JSON 无效"),
        ):
            with self.subTest(failure=failure), patch.object(Path, "read_text", side_effect=failure, return_value="{ invalid"):
                with patch.object(grading, "load_config", return_value={}), patch.object(review, "load_config", return_value={}):
                    results = (
                        self.collect(cmd_query, "query-bundle", [_REPORT_PATH]),
                        self.collect(grading.print_grades, Path(_REPORT_PATH)),
                        self.collect(review.main, ["synthetic-input.json", "--compare", _REPORT_PATH]),
                    )
                for result in results:
                    self.assert_private_failure(result, message)

    def test_utf8_bom_and_unique_legacy_documents_remain_accepted(self):
        row = {"case_id": "SYN-OLD", "status": "AUDIT_PASS", "tier": "external", "class": "old",
               "checks_run": [], "block_codes": [], "review_codes": [], "plugins": [], "fingerprints": []}
        reference = {"schema": "1.0", "generated_by": "review.py", "rows": [row]}
        cfg = grading.load_config()
        for payload, callback in (
            (_LEGACY, lambda: cmd_query("query-bundle", [_REPORT_PATH])),
            ([_LEGACY], lambda: grading.print_grades(Path(_REPORT_PATH))),
            (reference, lambda: read_reference(Path(_REPORT_PATH))),
        ):
            with self.subTest(payload=payload):
                raw = _text(payload).encode("utf-8-sig")
                with patch.object(Path, "read_text", side_effect=lambda *, encoding: raw.decode(encoding)):
                    with patch.object(grading, "load_config", return_value=cfg):
                        result, out, err = self.collect(callback)
                self.assertFalse(err)
                if payload is reference:
                    self.assertEqual(result, reference)
                else:
                    self.assertEqual(result, 0)
                    self.assertIn("SYN-LEGACY", out)


if __name__ == "__main__":
    unittest.main()

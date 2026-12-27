"""独立分级文件的有限数字、整批输出与旧档兼容。"""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from mdca import grading
from mdca.audit_result import ReportReadError, read_report_json
from test_thermal_receipt import _audit
from test_thermal_receipt_consumers import _iteration_document


_PATH = Path("SYN-PRIVATE-REPORT.json")
_LEGACY = {"case_id": "SYN-LEGACY", "audit": {}}


class GradeInputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = grading.load_config()
        cls.modern = _audit(_iteration_document("SYN-MODERN"))

    def grading_text(self, document, *, raw=False):
        text = document if raw else json.dumps(document)
        out, err = StringIO(), StringIO()
        with patch.object(Path, "read_text", return_value=text), patch.object(grading, "load_config", return_value=self.cfg):
            with redirect_stdout(out), redirect_stderr(err):
                code = grading.print_grades(_PATH)
        return code, out.getvalue(), err.getvalue()

    def assert_rejected(self, document, message="分级报告结构无效", *, raw=False):
        code, out, err = self.grading_text(document, raw=raw)
        self.assertEqual((code, out), (2, ""))
        self.assertIn(message, err)
        self.assertNotIn("SYN-PRIVATE", err)
        self.assertNotIn("Traceback", err)

    def test_shared_reader_rejects_nonfinite_literals_and_exponent_overflow(self):
        for token in ("NaN", "Infinity", "-Infinity", "1e309", "-1e309"):
            with self.subTest(token=token):
                payload = '{"reports":[{"audit":{},"evidence":{"value":' + token + '}}]}'
                with patch.object(Path, "read_text", return_value=payload):
                    with self.assertRaisesRegex(ReportReadError, "^报告 JSON 包含非有限数值$"):
                        read_report_json(_PATH)
                self.assert_rejected(payload, "报告 JSON 包含非有限数值", raw=True)

    def test_finite_json_and_non_numeric_strings_are_preserved(self):
        payload = '{"value":1e308,"labels":["NaN","-Infinity","1e309"]}'
        with patch.object(Path, "read_text", side_effect=lambda *, encoding: payload.encode("utf-8-sig").decode(encoding)):
            self.assertEqual(read_report_json(_PATH), {"value": 1e308, "labels": ["NaN", "-Infinity", "1e309"]})

    def test_wrong_root_reports_and_entries_do_not_emit_partial_output(self):
        for invalid in (None, 3, "SYN-PRIVATE", {"reports": None}, {"reports": {}}, {"reports": True},
                        {"reports": [self.modern, None]}, [self.modern, 17]):
            with self.subTest(payload=type(invalid).__name__):
                self.assert_rejected(invalid)

    def test_malformed_check_sections_and_archive_objects_cannot_look_passed(self):
        for key, value in (
            ("consistency", []), ("consistency", {"issues": None}), ("consistency", {"issues": [None]}),
            ("consistency", {"issues": [{"code": "SYN-PRIVATE", "severity": 3}]}),
            ("validation", []), ("validation", {"issues": ""}), ("validation", {"issues": [False]}),
            ("validation", {"issues": [{"code": [], "severity": "BLOCK"}]}),
            ("validation", {"blocked": 0}), ("model", []), ("stress_tests", []),
        ):
            with self.subTest(key=key, value=value):
                wrong = {**self.modern, key: value}
                self.assert_rejected({"reports": [self.modern, wrong]})

    def test_explicit_list_fields_and_flags_must_have_their_recorded_types(self):
        reviewed = deepcopy(self.modern)
        reviewed["audit"]["reasons"] = ["D1_out_of_domain"]
        code, out, err = self.grading_text(reviewed)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("按审计用途复核", out)
        self.assertNotIn("可评估送审", out)

        for section, key, value in (
            ("audit", "reasons", "D1_out_of_domain"),
            ("audit", "reasons", None), ("audit", "reasons", [False]),
            ("consistency", "checks_run", None), ("consistency", "checks_run", "I1_thermal_kcl"),
            ("consistency", "checks_run", [False]), ("consistency", "ran", 0),
            ("verdict_point", "reasons", "rotor_over_magnet_limit"),
            ("verdict_box", "reasons", [5]),
        ):
            with self.subTest(section=section, key=key, value=value):
                report = deepcopy(reviewed)
                report.setdefault(section, {})[key] = value
                self.assert_rejected({"reports": [self.modern, report]})

    def test_explicit_issue_rows_need_a_code_and_documented_severity(self):
        for section in ("validation", "consistency"):
            for issue in ({}, {"code": "SYN-ISSUE"}, {"severity": "INFO"},
                          {"code": "", "severity": "WARN"}, {"code": " ", "severity": "INFO"},
                          {"code": "SYN-ISSUE", "severity": "block"},
                          {"code": "SYN-ISSUE", "severity": "NOTICE"}):
                with self.subTest(section=section, issue=issue):
                    report = deepcopy(self.modern)
                    report[section]["issues"] = [issue]
                    self.assert_rejected({"reports": [self.modern, report]})

    def test_legacy_lists_are_optional_and_use_the_documented_severities(self):
        report = {
            **_LEGACY, "audit": {"reasons": []},
            "validation": {"blocked": False, "issues": []},
            "consistency": {"ran": False, "checks_run": [], "issues": []},
        }
        code, out, err = self.grading_text([_LEGACY, report])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.count("工程状态 UNKNOWN"), 2)
        for severity in ("INFO", "WARN", "REVIEW", "BLOCK"):
            with self.subTest(severity=severity):
                issue = {"code": "SYN-ISSUE", "severity": severity}
                report["validation"]["issues"] = [issue]
                report["consistency"]["issues"] = [issue]
                code, out, err = self.grading_text(report)
                self.assertEqual((code, err), (0, ""))
                self.assertIn("工程状态 UNKNOWN", out)
                self.assertNotIn("可评估送审", out)

    def test_existing_calibration_conversion_requires_a_finite_value_for_the_cli(self):
        for value in ("NaN", "Infinity", "-Infinity", "1e309", "SYN-PRIVATE", True, [], ""):
            with self.subTest(value=value):
                bad = {**self.modern, "calibration": {**self.modern["calibration"], "delta_cal_K": value}}
                self.assert_rejected({"reports": [self.modern, bad]})
        for value in (None, "0.0", "1e-3"):
            with self.subTest(value=value):
                report = {**_LEGACY, "calibration": {"delta_cal_K": value}}
                code, out, err = self.grading_text(report)
                self.assertEqual((code, err), (0, ""))
                self.assertIn("工程状态 UNKNOWN", out)

    def test_render_failure_on_a_later_item_has_no_normal_output_or_traceback(self):
        real = grading.thermal_interval_lines
        def render(result, *, hide_temperatures=False):
            if result is None:
                raise ValueError("SYN-PRIVATE rendered data")
            return real(result, hide_temperatures=hide_temperatures)
        with patch.object(grading, "thermal_interval_lines", side_effect=render):
            self.assert_rejected({"reports": [self.modern, _LEGACY]})

    def test_legacy_unknown_empty_batches_and_damaged_archive_warning_stay_compatible(self):
        reports = [
            _LEGACY,
            {"case_id": "SYN-OLD-TYPE", "audit": {"overall_status": None}, "engineering_audit": {"status": ["PASS"]}},
            {**self.modern, "case_id": "SYN-MISSING-COVERAGE",
             "engineering_audit": {**self.modern["engineering_audit"], "coverage": {}}},
        ]
        for envelope in (reports, {"reports": reports}):
            code, out, err = self.grading_text(envelope)
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(out.count(" · 工程状态 UNKNOWN"), 3)
            self.assertNotIn("可评估送审", out)
        for envelope in ([], {"reports": [], "failures": [{"source": "SYN-INPUT"}]}):
            code, out, err = self.grading_text(envelope)
            self.assertEqual((code, err), (0, ""))
            self.assertIn("工程状态汇总：PASS 0  BLOCK 0  INCOMPLETE 0  UNKNOWN 0", out)
        damaged = deepcopy(self.modern)
        damaged["temperature"]["rotor_point_C"] = 99
        code, out, err = self.grading_text(damaged)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("原记录工程状态 PASS", out)
        self.assertIn("暂缓送审，核对存档热证据", out)
        self.assertNotIn("可评估送审", out)

    def test_direct_grade_keeps_its_object_contract(self):
        report = {**self.modern, "calibration": {**self.modern["calibration"], "delta_cal_K": "NaN"}}
        result = grading.grade(report, self.cfg)
        self.assertEqual(result["tier"], "external")
        self.assertNotEqual(result["features"]["delta_cal_K"], result["features"]["delta_cal_K"])


if __name__ == "__main__":
    unittest.main()

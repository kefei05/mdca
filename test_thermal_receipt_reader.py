"""归档热凭据读取与分级相互独立，使用同一份核对结果。"""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from copy import deepcopy
from fractions import Fraction
import hashlib
from io import StringIO
import json
import unittest
from unittest.mock import patch

from mdca.grading import extract_features, grade, load_config, thermal_receipt_conflict
from mdca.thermal_receipt import read_thermal_receipt, thermal_receipt_warning
from test_box_failure_priority import _document as _pressure_document
from test_thermal_receipt import _audit, _box_document, _document, _rotor_document


_INVALID = "invalid_thermal_equilibrium"
_BASIS = "winding_temperature_type_mismatch"


def _mixed(alpha, interval):
    doc = _document()
    doc["params"]["alpha"].update(value=alpha, interval=interval)
    return _audit(doc)


def _with_winding_basis_conflict(doc):
    doc["reported"]["Tw"] = {"value": 42, "unit": "C", "palette": {"temp_basis": "hotspot"}}
    return _audit(doc)


def _receipts():
    legacy = {"audit": {"overall_status": "POINT_PASS"}, "limits": {"Tw_max": "100"},
              "calibration": {"present": True}, "temperature": {"winding_corrected_C": "42"}}
    legacy_box = deepcopy(legacy)
    legacy_box["audit"]["overall_status"] = "BOX_PASS"
    legacy_box["temperature"].update(winding_corrected_interval_C=[42, 44])
    legacy_box["temperature"]["winding_precision"] = {
        "interval": {"source": "box_corner_solvers", "corrected_C": [42.0, 44.0]},
    }
    return {
        "missing": {},
        "legacy_point": legacy,
        "legacy_box": legacy_box,
        "disabled": _audit(_document(), ()),
        "two_nodes": _audit(_document()),
        "three_nodes": _audit(_rotor_document()),
        "rotor_failed": _audit(_rotor_document(limit=43)),
        "box": _audit(_box_document()),
        "box_failed": _audit(_pressure_document(95)),
        "basis": _with_winding_basis_conflict(_rotor_document()),
        "point_exact": _mixed(0.004, [-0.002, 0.004]),
        "box_exact": _mixed(-0.002, [0, 0.004]),
    }


def _grade_bytes(reports):
    cfg = load_config()
    result = {name: [grade(report, cfg), extract_features(report, cfg)] for name, report in reports.items()}
    return json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


class ThermalReceiptReaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reports = _receipts()

    def test_normal_legacy_unexecuted_and_failed_reports_stay_quiet(self):
        for name, report in self.reports.items():
            with self.subTest(name=name):
                self.assertIsNone(thermal_receipt_warning(report))
                self.assertIsNone(read_thermal_receipt(report).warning)
        self.assertEqual(read_thermal_receipt(self.reports["legacy_point"]).margin_K, 58)
        self.assertEqual(read_thermal_receipt(self.reports["legacy_box"]).margin_K, 56)
        self.assertEqual(read_thermal_receipt(self.reports["box"]).exact_margin_K, Fraction(56))
        self.assertEqual(self.reports["box_failed"]["verdict_box"]["status"], "COUPLING_FAILED")

    def test_only_declared_evidence_requires_exact_receipts(self):
        legacy = deepcopy(self.reports["legacy_point"])
        cases = (
            (legacy, lambda r: r["temperature"].update(winding_corrected_C=True)),
            (self.reports["box"], lambda r: r["box_coupling"].pop("equilibrium_check")),
            (self.reports["box"], lambda r: r["box_coupling"]["equilibrium_check"].update(iteration={})),
            (self.reports["box"], lambda r: r["verdict_box"].update(status="MODEL_FAIL")),
            (self.reports["box"], lambda r: r["verdict_box"].update(Tw_corrected=[42, 130])),
            (self.reports["box"], lambda r: r["engineering_audit"]["thermal_equilibrium"].pop("version")),
            (self.reports["box"], lambda r: r["engineering_audit"]["thermal_interval_coverage"]["winding"].pop(
                "corrected_interval_exact_C")),
            (self.reports["box_failed"], lambda r: r["audit"].update(reasons=[])),
        )
        for original, damage in cases:
            report = deepcopy(original)
            damage(report)
            before = deepcopy(report)
            self.assertEqual(thermal_receipt_warning(report), _INVALID)
            self.assertIsNone(read_thermal_receipt(report).margin_K)
            self.assertEqual(report, before)

    def test_point_only_and_box_only_equilibrium_keep_original_eligibility(self):
        point_only, box_only = self.reports["point_exact"], self.reports["box_exact"]
        for report, branches in ((point_only, ["point"]), (box_only, ["interval"])):
            with self.subTest(branches=branches):
                self.assertEqual(report["engineering_audit"]["thermal_equilibrium"]["branches"], branches)
                self.assertIsNone(thermal_receipt_warning(report))
        self.assertEqual(thermal_receipt_conflict(point_only), _INVALID)
        self.assertEqual(read_thermal_receipt(point_only).source, _INVALID)
        self.assertIsNone(read_thermal_receipt(point_only).margin_K)
        self.assertEqual(read_thermal_receipt(box_only).source, "box_equilibrium")
        for original, verdict in ((point_only, "verdict_box"), (box_only, "verdict_point")):
            bad = deepcopy(original)
            bad[verdict]["Tw_corrected"] = None
            self.assertEqual(thermal_receipt_warning(bad), _INVALID)

    def test_winding_basis_suspension_does_not_hide_independent_rotor_conflict(self):
        for original in (self.reports["basis"], _with_winding_basis_conflict(_rotor_document(limit=43)),
                         _with_winding_basis_conflict(_box_document())):
            self.assertIsNone(thermal_receipt_warning(original))
            self.assertEqual(read_thermal_receipt(original).source, _BASIS)
            self.assertIsNone(read_thermal_receipt(original).margin_K)
        old = deepcopy(self.reports["three_nodes"])
        old["model"].pop("Tr_max_source")
        self.assertIsNone(thermal_receipt_warning(old))
        for damage in (
            lambda r: r["model"].update(Tr_max_source="params.Tr_max"),
            lambda r: r["verdict_point"]["rotor_equilibrium"].update(margin_exact_K="999"),
            lambda r: r["temperature"].update(rotor_point_C=70),
            lambda r: r["verdict_point"].update(reasons=["rotor_over_magnet_limit"]),
        ):
            bad = deepcopy(self.reports["basis"])
            damage(bad)
            self.assertEqual(thermal_receipt_warning(bad), _INVALID)
            self.assertIsNone(thermal_receipt_conflict(bad))
            self.assertEqual(grade(bad)["features"]["margin_source"], _BASIS)

    def test_pure_iteration_rotor_mirrors_and_limit_source_warn_without_altering_grade(self):
        for with_interval in (False, True):
            for basis_disabled in (False, True):
                doc = _rotor_document()
                doc["params"]["alpha"]["value"] = -0.002
                if with_interval:
                    doc["params"]["alpha"]["interval"] = [-0.004, -0.001]
                original = _with_winding_basis_conflict(doc) if basis_disabled else _audit(doc)
                self.assertNotIn("thermal_equilibrium", original["engineering_audit"])
                self.assertNotIn("rotor_equilibrium", original["verdict_point"])
                self.assertEqual(original["model"]["Tr_max_source"], "limits.Tr_max")
                self.assertEqual(original["verdict_point"]["Tr"], 43.519)
                self.assertIsNone(thermal_receipt_warning(original))
                saved_grade = grade(original)
                for group, key, value in (
                    ("temperature", "rotor_point_C", 99), ("verdict_point", "Tr", 89),
                    ("model", "Tr_max_source", "params.Tr_max"), ("model", "Tr_max_C", 199),
                ):
                    with self.subTest(with_interval=with_interval, basis_disabled=basis_disabled, field=key):
                        damaged = deepcopy(original)
                        damaged[group][key] = value
                        self.assertEqual(thermal_receipt_warning(damaged), _INVALID)
                        self.assertEqual(read_thermal_receipt(damaged).warning, _INVALID)
                        self.assertEqual(grade(damaged), saved_grade)
                        self.assertEqual(thermal_receipt_conflict(damaged), thermal_receipt_conflict(original))
                        historical = deepcopy(original)
                        historical[group].pop(key)
                        self.assertIsNone(thermal_receipt_warning(historical))

        # 迭代档既有的转子硬拦截来自正式判定，单凭显示值不编码新结论。
        doc = _rotor_document(limit=43)
        doc["params"]["alpha"]["value"] = -0.002
        failed = _audit(doc)
        self.assertEqual(failed["audit"]["overall_status"], "MODEL_FAIL")
        self.assertEqual(grade(failed)["tier"], "eliminate")
        self.assertIsNone(thermal_receipt_warning(failed))

    def test_reader_warning_agrees_with_shortcut_for_exact_and_pure_iteration_records(self):
        doc = _rotor_document()
        doc["params"]["alpha"]["value"] = -0.002
        pure_iteration = _audit(doc)
        inconsistent = deepcopy(pure_iteration)
        inconsistent["temperature"]["rotor_point_C"] = 99
        damaged_box = deepcopy(self.reports["box"])
        damaged_box["box_coupling"].pop("equilibrium_check")
        for report, expected in ((pure_iteration, None), (inconsistent, _INVALID),
                                 (self.reports["box"], None), (damaged_box, _INVALID)):
            before = deepcopy(report)
            self.assertEqual(read_thermal_receipt(report).warning, expected)
            self.assertEqual(thermal_receipt_warning(report), expected)
            self.assertEqual(read_thermal_receipt(report).warning, expected)
            self.assertEqual(report, before)

        # 旧档没有可回查原申报时，限值不进入模型输入解析。
        historical = deepcopy(pure_iteration)
        historical["engineering_audit"].pop("original_input")
        with patch("mdca.thermal_receipt._equilibrium_case", side_effect=AssertionError("旧档缺参数仍解析")) as parse:
            self.assertIsNone(read_thermal_receipt(historical).warning)
            self.assertIsNone(thermal_receipt_warning(historical))
            self.assertIsNone(thermal_receipt_conflict(historical))
            parse.assert_not_called()

    def test_reader_keeps_report_and_process_io_unchanged(self):
        report = deepcopy(self.reports["box"])
        before = deepcopy(report)
        output, errors = StringIO(), StringIO()
        with ExitStack() as stack:
            stack.enter_context(redirect_stdout(output))
            stack.enter_context(redirect_stderr(errors))
            for target in ("builtins.open", "pathlib.Path.open", "mdca.audit_core.audit",
                           "mdca.plugin_thermal.run", "mdca.thermal.solve_point", "mdca.thermal.solve_three",
                           "mdca.thermal.solve_box", "mdca.grading.load_config"):
                mock = stack.enter_context(patch(target, side_effect=AssertionError(target)))
                stack.callback(mock.assert_not_called)
            stdout_configuration = stack.enter_context(
                patch.object(output, "reconfigure", create=True, side_effect=AssertionError("stdout.reconfigure")))
            stack.callback(stdout_configuration.assert_not_called)
            self.assertIsNone(thermal_receipt_warning(report))
            self.assertEqual(read_thermal_receipt(report).margin_K, 56)
        self.assertEqual((output.getvalue(), errors.getvalue()), ("", ""))
        self.assertEqual(report, before)

    def test_grade_and_features_match_p519_v2_bytes(self):
        self.assertEqual(hashlib.sha256(_grade_bytes(self.reports)).hexdigest(), "d077ceec66962389de6b5c26c58ca92a7ad857cdd7b5bed40324dec270057e23")


if __name__ == "__main__":
    unittest.main()

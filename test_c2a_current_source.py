"""核对 C2a 实际采用的电流来源、换算及异常回查。"""

from copy import deepcopy
from fractions import Fraction
import json
import unittest

from mdca import audit, grading, parse_case_doc, review
from mdca.anatomy import locate as locate_anatomy
from mdca.audit_result import read_audit_cases
from mdca.locate import explain, locate

from test_cross_formula import motor


_CHECK = "C2a_copper_loss_ohm"
_FINDING = "C2_copper_loss_mismatch"


def _case(*, peak=True, rms=False):
    doc = motor()
    if peak:
        doc["params"]["I_peak"] = {"value": 1, "unit": "A", "verified": True}
    if not rms:
        del doc["params"]["I_rms"]
    return doc


def _audit(doc, plugins=()):
    return audit(parse_case_doc(doc, "synthetic-current"), plugins=plugins, purpose="thermal")


def _check(report):
    return next(row for row in report["engineering_audit"]["checks"] if row["check"] == _CHECK)


def _finding(report):
    return next(row for row in report["consistency"]["issues"] if row["code"] == _FINDING)


class CopperLossCurrentSourceTest(unittest.TestCase):
    def test_peak_fallback_records_exact_square_and_locates_original_input(self):
        raw = _case()
        report = _audit(raw)
        check = _check(report)
        evidence = check["evidence"]
        source = {
            "field": "I_peak", "path": "params.I_peak", "basis": "peak", "value_A": 1,
            "conversion": "sinusoidal_peak_to_rms", "waveform_assumption": "sinusoidal",
            "rms_squared_A2": 0.5, "rms_squared_exact_A2": "1/2",
        }
        self.assertEqual(report["engineering_audit"]["status"], "BLOCK")
        self.assertEqual(check["status"], "EXECUTED")
        self.assertEqual(check["depends_on"], ["I_peak", "Pcu", "R_phase"])
        self.assertEqual(evidence["current_input"], source)
        self.assertEqual(evidence["I_rms_A"], 0.707)
        self.assertEqual(evidence["comparison"]["reference"], 0.375)
        self.assertEqual(evidence["comparison"]["relative_error"], 7.0)
        self.assertEqual(evidence["comparison"]["threshold"], 0.03)
        self.assertEqual(report["engineering_audit"]["original_input"], raw)

        finding = _finding(report)
        self.assertEqual(finding["params"], ("Pcu", "I_peak", "R_phase"))
        self.assertIn("正弦波假设", finding["message"])
        self.assertIn("I_peak=1 A", finding["message"])
        self.assertEqual(locate_anatomy([finding])["primary"], "winding")
        entry, = read_audit_cases(report)
        located, = locate(entry, _FINDING)["findings"]
        self.assertEqual(located["params"], ("Pcu", "I_peak", "R_phase"))
        self.assertEqual(located["detail"]["current_input"], source)
        explained = explain(entry, _CHECK)
        self.assertEqual(explained["check"]["evidence"]["current_input"], source)
        explained_finding, = explained["findings"]
        self.assertEqual(explained_finding["params"], ("Pcu", "I_peak", "R_phase"))

    def test_peak_pre_review_groups_and_requests_actual_parameter(self):
        raw = _case()
        row = review.review_one("synthetic-current", parse_case_doc(raw, "synthetic-current"),
                                grading.load_config(), plugins=(), purpose="thermal")
        self.assertEqual(row["finding_fields"]["BLOCK:" + _FINDING], [["I_peak", "Pcu", "R_phase"]])
        task, = [item for item in row["tasks"] if item.get("code") == _FINDING]
        self.assertEqual(task["fields"], "Pcu、I_peak、R_phase")
        self.assertIn("I_peak=1 A", task["observation"])

    def test_direct_rms_and_dual_declaration_use_the_existing_priority(self):
        for peak, rms in ((False, 2), (True, 2), (True, 0)):
            with self.subTest(peak=peak, rms=rms):
                raw = _case(peak=peak, rms=True)
                raw["params"]["I_rms"]["value"] = rms
                report = _audit(raw)
                check = _check(report)
                source = check["evidence"]["current_input"]
                self.assertEqual(check["depends_on"], ["I_rms", "Pcu", "R_phase"])
                self.assertEqual(source, {"field": "I_rms", "path": "params.I_rms", "basis": "rms",
                                          "value_A": rms, "conversion": "none", "rms_squared_A2": rms ** 2,
                                          "rms_squared_exact_A2": str(rms ** 2)})
                self.assertEqual(check["evidence"]["comparison"]["reference"], 0.75 * rms ** 2)
                if rms == 0:
                    self.assertEqual(_finding(report)["params"], ("Pcu", "I_rms", "R_phase"))
                else:
                    self.assertEqual(report["engineering_audit"]["status"], "PASS")

    def test_source_record_does_not_change_unit_or_dual_declaration_gates(self):
        for defect, field, rms, expected in (("unit", "I_peak", False, "SKIPPED"),
                                             ("unit", "I_rms", True, "SKIPPED"),
                                             ("unit", "I_peak", True, "EXECUTED"),
                                             ("V3", "I_peak", True, "SKIPPED")):
            with self.subTest(defect=defect, field=field, rms=rms):
                raw = _case(rms=rms)
                if defect == "unit":
                    raw["params"][field]["unit"] = "W"
                else:
                    raw["params"]["I_peak"]["palette"] = {"current_basis": "peak"}
                    raw["params"]["I_rms"]["palette"] = {"current_basis": "rms"}
                report = _audit(raw)
                check = _check(report)
                self.assertEqual(report["engineering_audit"]["status"], "BLOCK")
                self.assertEqual(check["status"], expected)
                if expected == "SKIPPED":
                    self.assertIsNone(check["evidence"])
                else:
                    self.assertEqual(check["evidence"]["current_input"]["field"], "I_rms")

    def test_peak_threshold_is_still_strict_and_binary_projection_is_safe(self):
        for pcu, expected in ((1.545, False), (1.54500001, True)):
            with self.subTest(pcu=pcu):
                raw = _case()
                raw["params"]["I_peak"]["value"] = 2
                raw["params"]["Pcu"]["value"] = pcu
                check = _check(_audit(raw))
                self.assertEqual(check["evidence"]["comparison"]["reference"], 1.5)
                self.assertEqual(check["evidence"]["comparison"]["exceeds_threshold"], expected)

        tiny = _case()
        tiny["params"]["I_peak"]["value"] = 1e-180
        metadata = _check(_audit(tiny))["evidence"]["current_input"]
        self.assertIsNone(metadata["rms_squared_A2"])
        self.assertEqual(metadata["rms_squared_exact_A2"], str(Fraction("1e-180") ** 2 / 2))
        large = _case()
        large["params"]["I_peak"]["value"] = 1e200
        with self.assertRaises(OverflowError):
            _audit(large)

    def test_large_integer_preserves_declared_value_and_actual_projection(self):
        raw = _case(peak=False, rms=True)
        raw["params"]["I_rms"]["value"] = 9007199254740993
        report = _audit(raw)
        metadata = _check(report)["evidence"]["current_input"]
        self.assertEqual(metadata["value_A"], 9007199254740993)
        self.assertEqual(metadata["effective_value_A"], 9007199254740992)
        self.assertEqual(metadata["rms_squared_exact_A2"], str(9007199254740992 ** 2))

    def test_b_road_and_legacy_query_keep_the_recorded_scope(self):
        raw = _case()
        raw["calibration"] = {"source_type": "simulation_hifi", "delta_cal_K": 0}
        report = _audit(raw, plugins=("thermal",))
        self.assertEqual(report["audit"]["overall_status"], "POINT_PASS")
        self.assertEqual(report["temperature"]["winding_corrected_C"], 20)
        self.assertEqual(_check(report)["evidence"]["comparison"]["reference"], 0.375)
        legacy = json.loads(json.dumps(deepcopy(report)))
        for evidence in (_check(legacy)["evidence"], legacy["consistency"]["electromagnetic"][_CHECK],
                         _finding(legacy)["detail"]):
            del evidence["current_input"]
        _finding(legacy)["params"] = ["Pcu", "I_rms", "R_phase"]
        before = json.dumps(legacy, sort_keys=True)
        entry, = read_audit_cases(legacy)
        self.assertNotIn("current_input", explain(entry, _CHECK)["check"]["evidence"])
        located, = locate(entry, _FINDING)["findings"]
        self.assertEqual(located["params"], ["Pcu", "I_rms", "R_phase"])
        self.assertEqual(json.dumps(legacy, sort_keys=True), before)


if __name__ == "__main__":
    unittest.main()

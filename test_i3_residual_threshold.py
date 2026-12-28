"""I3 对照温度残差的精确判定与原工况位置。"""
import json
import math
import unittest

from mdca import audit, parse_case_doc
from mdca.audit_result import read_audit_cases
from mdca.inverter import audit_multipoint_consistency
from mdca.locate import explain, locate
from mdca.review import load_config, review_one
from test_audit_p0 import thermal_case


CHECK = "I3_multipoint_consistency"
UNDER = "I3_systematic_underestimation"
MISSED = "I3_missed_violation_detected"


def _point(calculated, reference, power):
    return {"Tw_calc": calculated, "Tw_exp": reference, "P_kW": power}


def _case(points, limit=155):
    doc = thermal_case()
    doc["calibration"] = {"source_type": "simulation_hifi", "delta_cal_K": 0}
    doc["limits"]["Tw_max"] = limit
    doc["operating_points"] = list(points)
    return parse_case_doc(doc, "synthetic-i3-residual")


def _check(report):
    return next(row for row in report["engineering_audit"]["checks"] if row["check"] == CHECK)


def _paths(index):
    return [f"operating_points[{index}].Tw_calc", f"operating_points[{index}].Tw_exp"]


class I3ResidualThresholdTest(unittest.TestCase):
    def test_exact_threshold_is_translation_invariant_and_strict_in_a_and_b(self):
        cases = ((30.002, 32.001999, "1999999/1000000", False),
                 (30.002, 32.002, "2", False),
                 (29.002, 31.002, "2", False),
                 (30.002, 32.002001, "2000001/1000000", True))
        for plugins in ((), "thermal"):
            for calculated, reference, residual, exceeded in cases:
                with self.subTest(plugins=plugins, calculated=calculated, reference=reference):
                    case = _case((_point(calculated, reference, 0.1), _point(25, 25.5, 0.2)))
                    report = audit(case, plugins=plugins, purpose="thermal")
                    check = _check(report)
                    self.assertEqual(check["status"], "EXECUTED")
                    self.assertEqual(check["finding_codes"], [UNDER] if exceeded else [])
                    summary = check["evidence"]["model_vs_reference"]
                    self.assertEqual(summary["max_underestimation_K"], 2.0)
                    self.assertEqual(summary["required_delta_cal_gamma2_K"], 4.0)
                    comparison = summary["comparison"]
                    self.assertEqual(comparison["exact"]["max_underestimation_K"], residual)
                    self.assertEqual(comparison["exact"]["threshold_K"], "2")
                    self.assertEqual(comparison["operator"], ">")
                    self.assertIs(comparison["exceeds_threshold"], exceeded)
                    self.assertEqual(summary["rows"][0]["comparison"]["exact"]["underestimation_K"], residual)

    def test_custom_bound_and_exact_ties_keep_the_first_worst_point_and_same_rank(self):
        points = [_point(29.002, 31.002, 0.1), _point(30.002, 32.002, 0.2), _point(25.1, 27.1, 0.3)]
        out, issues = audit_multipoint_consistency(points, delta_T_K=0.9)
        summary = out["model_vs_reference"]
        self.assertEqual(summary["comparison"]["exact"]["threshold_K"], "9/5")
        self.assertEqual(summary["worst_point"]["index"], 0)
        self.assertEqual(summary["residual_spearman_vs_x"], 0.0)
        self.assertEqual(summary["residual_direction_flips"], 0)
        finding, = issues
        self.assertEqual(finding.code, UNDER)
        self.assertEqual(finding.params, ("Tw_calc", "Tw_exp"))
        self.assertEqual(finding.detail["source_paths"], _paths(0))

    def test_exact_direction_flip_product_keeps_its_strict_threshold(self):
        for reference, flips in ((30.000999, 0), (30.001, 0), (30.001001, 1)):
            with self.subTest(reference=reference):
                out, _ = audit_multipoint_consistency([_point(30, 30, 0.1), _point(30, reference, 0.2),
                                                       _point(30, 30, 0.3)])
                self.assertEqual(out["model_vs_reference"]["residual_direction_flips"], flips)

    def test_limit_adjacent_temperatures_keep_actual_values_and_display_evidence(self):
        limit = 40.0
        below = math.nextafter(limit, -math.inf)
        above = math.nextafter(limit, math.inf)
        points = [_point(below, limit, 0.1), _point(above, limit, 0.2), _point(limit, above, 0.3),
                  _point(above, above, 0.4), _point(39, 41, 0.5)]
        result = audit(_case(points, limit), plugins=(), purpose="thermal")
        check = _check(result)
        summary = check["evidence"]["model_vs_reference"]
        self.assertEqual(summary["comparison"]["exact"]["tw_limit_C"], "40")
        self.assertEqual([(row["calc_pass"], row["exp_pass"]) for row in summary["rows"]],
                         [(True, True), (False, True), (True, False), (False, False), (True, False)])
        self.assertEqual(summary["missed_violation_count"], 2)
        self.assertEqual([row["index"] for row in summary["missed_violations"]], [2, 4])
        adjacent = summary["rows"][2]
        self.assertEqual((adjacent["Tw_calc_C"], adjacent["Tw_exp_C"]), (40.0, 40.0))
        self.assertEqual((adjacent["comparison"]["Tw_calc_C"], adjacent["comparison"]["Tw_exp_C"]),
                         (40.0, above))
        self.assertEqual(adjacent["comparison"]["exact"]["underestimation_K"], "1/100000000000000")
        self.assertEqual(adjacent["source_paths"], _paths(2))
        entry = next(iter(read_audit_cases(json.loads(json.dumps(result, allow_nan=False)))))
        finding, = locate(entry, MISSED)["findings"]
        self.assertEqual(finding["params"], ["Tw_calc", "Tw_exp"])
        self.assertEqual(finding["detail"]["source_paths"], _paths(2) + _paths(4))
        self.assertIn(f"对照 {above}℃ > 40.0℃", finding["message"])
        self.assertNotIn("实测", finding["message"])
        self.assertEqual(explain(entry, CHECK)["check"]["evidence"]["model_vs_reference"], summary)

    def test_review_uses_operating_point_fields_and_paths_for_systematic_underestimate(self):
        points = [_point({"value": 30.002, "unit": "C"}, 32.002001, 0.1), _point(26, 26.5, 0.2)]
        case = _case(points)
        row = review_one("memory", case, load_config(), plugins=(), purpose="thermal")
        self.assertEqual(row["finding_fields"]["REVIEW:" + UNDER], [["Tw_calc", "Tw_exp"]])
        task, = [item for item in row["tasks"] if item.get("code") == UNDER]
        self.assertEqual(task["fields"], "Tw_calc、Tw_exp")
        for path in _paths(0):
            self.assertIn(path, task["observation"])

    def test_rejected_residual_inputs_have_no_derived_evidence_even_with_another_branch(self):
        bad_value = {"value": 45, "unit": "kW"}
        first = dict(_point(30, 40, 0.1), R=1, x=1)
        second = dict(_point(30, bad_value, 0.2), R=1, x=2)
        result = audit(_case((first, second)), plugins=(), purpose="thermal")
        check = _check(result)
        self.assertEqual(check["status"], "PARTIAL")
        self.assertEqual(check["evidence"]["checks_run"], ["resistance_series"])
        self.assertNotIn("model_vs_reference", check["evidence"])
        self.assertNotIn(UNDER, check["finding_codes"])
        self.assertNotIn(MISSED, check["finding_codes"])
        blocked, = check["skipped_branches"]["residuals"]["inputs"]
        self.assertEqual(blocked["path"], "operating_points[1].Tw_exp")
        self.assertEqual(blocked["value"], bad_value)

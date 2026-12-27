"""I3 极端有限输入的精确判定与有限数值投影。"""
from fractions import Fraction
import json
import unittest
from unittest.mock import patch

from mdca import audit, parse_case_doc
from mdca.inverter import audit_multipoint_consistency
from mdca.precision import FLOAT_PROJECTION_UNAVAILABLE, finite_float_projection
from test_audit_p0 import thermal_case


CHECK = "I3_multipoint_consistency"
OUTSIDE = FLOAT_PROJECTION_UNAVAILABLE
LARGE = 10**308


def _report(points):
    doc = thermal_case()
    doc["operating_points"] = points
    result = audit(parse_case_doc(doc, "synthetic-i3-projection"), plugins=(), purpose="thermal")
    json.dumps(result, allow_nan=False)
    check = next(row for row in result["engineering_audit"]["checks"] if row["check"] == CHECK)
    return result, check


def _point(index, **changes):
    values = {"Ta": 20 + index, "Ts": 30 + index, "Tw": 31 + index,
              "Pcu": 1, "Ptot": 12, "Tw_calc": 30 + index, "Tw_exp": 30 + index,
              "R": 1, "x": index}
    return {**values, **changes}


class I3ProjectionTest(unittest.TestCase):
    def test_one_node_interval_endpoint_can_exceed_projection_without_losing_rows_or_branches(self):
        _, check = _report([_point(0, Pcu=1e-308), _point(1)])
        detail = check["evidence"]
        self.assertEqual(check["status"], "EXECUTED")
        self.assertEqual(detail["checks_run"], ["nodes", "residuals", "resistance_series"])
        first, second = detail["points"]
        self.assertEqual(first["Rws_KpW"], 1e308)
        self.assertEqual(first["Rws_interval_KpW"], [0, None])
        self.assertEqual(Fraction(first["Rws_interval_exact_KpW"][1]), Fraction(150 * LARGE, 49))
        self.assertEqual(first["projection_unavailable"], {"Rws_interval_KpW[1]": OUTSIDE})
        self.assertEqual(second["Rws_KpW"], 1)
        self.assertNotIn("projection_unavailable", second)
        self.assertEqual(detail["Rws_summary"]["max_KpW"], 1e308)

    def test_large_node_resistances_keep_the_exact_nonconstant_finding(self):
        report, check = _report([_point(0, Ptot=1e-308), _point(1)])
        detail = check["evidence"]
        self.assertEqual(check["finding_codes"], ["I3_rsa_non_constant"])
        self.assertEqual(report["engineering_audit"]["status"], "INCOMPLETE")
        first = detail["points"][0]
        self.assertIsNone(first["Rsa_KpW"])
        self.assertEqual(first["exact"]["Rsa_KpW"], str(10 * LARGE))
        self.assertEqual(first["projection_unavailable"]["Rsa_KpW"], OUTSIDE)
        summary = detail["Rsa_summary"]
        self.assertFalse(summary["set_intersection_non_empty"])
        self.assertIsNone(summary["intersection_bounds"][0])
        self.assertGreater(Fraction(summary["intersection_bounds_exact"][0]), LARGE)
        self.assertEqual(summary["projection_unavailable"]["intersection_bounds[0]"], OUTSIDE)
        self.assertEqual(summary["projection_unavailable"]["max_KpW"], OUTSIDE)
        self.assertIsNone(summary["half_gap_KpW"])
        self.assertEqual(summary["projection_unavailable"]["half_gap_KpW"], OUTSIDE)
        self.assertGreater(Fraction(summary["half_gap_exact_KpW"]), LARGE)

    def test_overflow_of_gamma_or_positive_residual_keeps_known_block(self):
        for reported, calculated, multiplier in ((1e308, 0, 1), (1e308, -1e308, 2)):
            with self.subTest(calculated=calculated):
                report, check = _report([_point(0, Tw_calc=calculated, Tw_exp=reported), _point(1)])
                detail = check["evidence"]
                self.assertEqual(detail["checks_run"], ["nodes", "residuals", "resistance_series"])
                self.assertEqual(report["engineering_audit"]["status"], "BLOCK")
                self.assertEqual(check["finding_codes"],
                                 ["I3_missed_violation_detected", "I3_systematic_underestimation"])
                residuals = detail["model_vs_reference"]
                self.assertIsNone(residuals["required_delta_cal_gamma2_K"])
                self.assertEqual(residuals["comparison"]["exact"]["required_delta_cal_gamma2_K"], str(2 * multiplier * LARGE))
                self.assertEqual(residuals["projection_unavailable"]["required_delta_cal_gamma2_K"], OUTSIDE)
                self.assertTrue(residuals["comparison"]["exceeds_threshold"])
                row = residuals["rows"][0]
                self.assertTrue(row["calc_pass"])
                self.assertFalse(row["exp_pass"])
                self.assertEqual(row["comparison"]["exact"]["underestimation_K"], str(multiplier * LARGE))
                if multiplier == 2:
                    self.assertIsNone(row["underestimation_K"])
                    self.assertEqual(row["projection_unavailable"]["underestimation_K"], OUTSIDE)
                    self.assertIsNone(residuals["max_underestimation_K"])
                    self.assertEqual(residuals["projection_unavailable"]["max_underestimation_K"], OUTSIDE)
                else:
                    self.assertEqual(row["underestimation_K"], reported)
                self.assertEqual(residuals["rows"][1]["underestimation_K"], 0)

    def test_large_negative_residual_is_not_a_low_bias_finding(self):
        _, check = _report([_point(0, Tw_calc=1e308, Tw_exp=-1e308), _point(1, Tw_exp=31.25)])
        detail = check["evidence"]["model_vs_reference"]
        self.assertEqual(check["finding_codes"], [])
        self.assertEqual(detail["rows"][0]["comparison"]["exact"]["underestimation_K"], str(-2 * LARGE))
        self.assertIsNone(detail["rows"][0]["underestimation_K"])
        self.assertEqual(detail["rows"][0]["projection_unavailable"], {"underestimation_K": OUTSIDE})
        self.assertEqual(detail["worst_point"]["index"], 1)
        self.assertEqual(detail["max_underestimation_K"], 0.25)
        self.assertFalse(detail["comparison"]["exceeds_threshold"])

    def test_resistance_ratio_retains_floor_and_unfloored_review_evidence(self):
        points = [_point(0, R=1e308), _point(1, R=1e-5), _point(2, R=1e-308)]
        raw, findings = audit_multipoint_consistency(points)
        json.dumps(raw, allow_nan=False)
        series = raw["resistance_series"]
        self.assertIsNone(series["ratio_max_to_min"])
        self.assertEqual(series["exact"]["ratio_max_to_min"], str(10**320))
        self.assertEqual(series["exact"]["unfloored_ratio_max_to_min"], str(10**616))
        self.assertEqual(series["projection_unavailable"]["ratio_max_to_min"], OUTSIDE)
        self.assertEqual(series["projection_unavailable"]["unfloored_ratio_max_to_min"], OUTSIDE)
        self.assertEqual([finding.code for finding in findings], ["I3_speed_dependent_resistance"])
        self.assertFalse(series["set_intersection_non_empty"])
        self.assertEqual(series["spearman_vs_x"], -1)
        _, check = _report(points)
        self.assertEqual(check["finding_codes"], ["I3_speed_dependent_resistance"])
        self.assertEqual(check["evidence"]["checks_run"], ["nodes", "residuals", "resistance_series"])

    def test_series_interval_endpoint_can_be_unavailable_without_losing_intersection(self):
        _, check = _report([_point(0, R=1.75e308), _point(1, R=1.76e308)])
        series = check["evidence"]["resistance_series"]
        self.assertTrue(series["set_intersection_non_empty"])
        self.assertIsNotNone(series["intersection_bounds"][0])
        self.assertIsNone(series["intersection_bounds"][1])
        self.assertEqual(series["projection_unavailable"], {"intersection_bounds[1]": OUTSIDE})
        self.assertEqual(Fraction(series["intersection_bounds_exact"][1]), Fraction(18375 * LARGE, 10000))

    def test_exact_subnormal_scale_survives_when_the_projector_rejects_underflow(self):
        def reject_underflow(value):
            projected = finite_float_projection(value)
            return None if value and projected == 0 else projected

        points = [{"Ta": 0, "Ts": 0, "Tw": rise, "Pcu": 1e308, "Ptot": 1e308}
                  for rise in (5e-324, 1e-323)]
        with patch("mdca.inverter.finite_float_projection", side_effect=reject_underflow):
            result, findings = audit_multipoint_consistency(points, delta_T_K=0)
        json.dumps(result, allow_nan=False)
        self.assertEqual(findings, [])
        self.assertEqual(result["checks_run"], ["nodes"])
        first = result["points"][0]
        self.assertIsNone(first["Rws_KpW"])
        self.assertEqual(first["Rws_interval_KpW"], [None, None])
        self.assertEqual(first["projection_unavailable"]["Rws_interval_KpW[0]"], OUTSIDE)
        self.assertEqual(Fraction(first["exact"]["Rws_KpW"]), Fraction("5e-632"))
        summary = result["Rws_summary"]
        self.assertFalse(summary["set_intersection_non_empty"])
        self.assertEqual(summary["intersection_bounds"], [None, None])
        self.assertEqual(summary["projection_unavailable"]["intersection_bounds[1]"], OUTSIDE)
        self.assertIsNone(summary["relative_span"])
        self.assertEqual(summary["projection_unavailable"]["relative_span"], OUTSIDE)
        self.assertEqual(Fraction(summary["exact"]["relative_span"]), Fraction("5e-620"))

    def test_prior_component_sum_and_zero_loss_guards_still_apply(self):
        with self.assertRaisesRegex(OverflowError, "non_finite_audit_calculation"):
            audit_multipoint_consistency([_point(0, Ptot=None, Pcu=1e308, Pfe=1e308), _point(1)])
        _, check = _report([_point(0, Pcu=0), _point(1)])
        self.assertEqual(check["status"], "PARTIAL")
        self.assertEqual(check["skipped_branches"]["nodes"]["reason"], "zero_loss_denominator")
        self.assertEqual(check["evidence"]["checks_run"], ["residuals", "resistance_series"])
        self.assertNotIn("points", check["evidence"])
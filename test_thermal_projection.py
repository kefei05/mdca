"""I1/I2 局部显示溢出仍保留可用的精确证据与独立判据。"""
from fractions import Fraction
import json
import unittest

from mdca import audit, parse_case_doc
from mdca.audit_result import read_audit_cases
from mdca.cli import _query_text
from mdca.grading import load_config
from mdca.locate import explain, locate
from mdca.precision import finite_float_projection
from mdca.review import review_one


I1 = "I1_thermal_kcl"
I2 = "I2_implied_resistance"
KCL = "I1_kcl_violation"
OUTSIDE = "outside_float_range"


def _param(value, unit):
    return {"value": value, "unit": unit, "verified": True}


def _case(pcu=1, pfe=1, tw=21, **params):
    base = {key: _param(value, unit) for key, value, unit in
            (("Pcu", pcu, "W"), ("Pfe", pfe, "W"), ("Ta", 20, "C"), ("alpha", 0, "1/K"))}
    return {"schema": "1.0", "case_id": "synthetic-projection", "source_type": "human",
            "params": base | params, "reported": {"Tw": tw}, "limits": {"Tw_max": 100}}


def _rotor():
    return _case(tw=25, Peddy=_param(2, "W"), Rws=_param(1, "K/W"), Rsa=_param(1, "K/W"),
                 Rrs=_param(1e308, "K/W"))


def _audit(raw):
    report = audit(parse_case_doc(raw, "synthetic-projection.json"), (), purpose="thermal")
    json.dumps(report, allow_nan=False)
    return report


def _check(report, name):
    check, = [row for row in report["engineering_audit"]["checks"] if row["check"] == name]
    return check


class ThermalProjectionTest(unittest.TestCase):
    def test_tiny_copper_loss_keeps_the_exact_upper_bound_and_valid_lower_bound(self):
        for copper in (1e-309, 5e-324):
            with self.subTest(copper=copper):
                report = _audit(_case(copper))
                i2 = _check(report, I2)
                detail = i2["evidence"]
                comp = detail["comparison"]
                exact_copper = Fraction(str(copper))
                self.assertEqual(i2["status"], "EXECUTED")
                self.assertEqual(comp["exact"]["Req_max_KpW"], str(1 / exact_copper))
                self.assertEqual(comp["exact"]["Req_min_KpW"], str(1 / (1 + exact_copper)))
                self.assertEqual(detail["Req_strict_bounds_KpW"], [1, None])
                self.assertEqual(comp["projection_unavailable"], {"Req_max_KpW": OUTSIDE})
                self.assertTrue(all(value is False for value in comp["nonpositive"].values()))
                self.assertEqual(_check(report, I1)["status"], "SKIPPED")
                self.assertEqual(report["engineering_audit"]["status"], "INCOMPLETE")

    def test_tiny_copper_loss_preserves_stator_inversion_and_negative_resistance(self):
        copper = Fraction("5e-324")
        for ts in (20.5, 22):
            with self.subTest(ts=ts):
                raw = _case(float(copper))
                raw["reported"]["Ts"] = ts
                report = _audit(raw)
                i2 = _check(report, I2)
                comparison = i2["evidence"]["comparison"]
                self.assertEqual(comparison["exact"]["Rws"], str((21 - Fraction(str(ts))) / copper))
                self.assertIsNone(comparison["Rws"])
                self.assertEqual(comparison["projection_unavailable"]["Rws"], OUTSIDE)
                self.assertEqual(comparison["exact"]["Rsa"], str((Fraction(str(ts)) - 20) / (1 + copper)))
                self.assertEqual(i2["nodes"]["Ts"]["status"], "EXECUTED")
                self.assertIs(comparison["nonpositive"]["Rws"], ts > 21)
                self.assertEqual("I2_negative_implied_R" in i2["finding_codes"], ts > 21)
                if ts > 21:
                    self.assertEqual(report["engineering_audit"]["status"], "BLOCK")

    def test_cooling_projection_does_not_hide_exact_range_comparison(self):
        raw = _case(A_case=_param(5e-324, "m2"))
        raw["reported"]["Ts"] = 20.5
        raw["meta"] = {"cooling_type": "natural"}
        report = _audit(raw)
        i2 = _check(report, I2)
        cooling = i2["evidence"]["comparison"]["cooling"]
        exact_multiplier = 1 / (Fraction(1, 4) * Fraction("5e-324") * Fraction("5.95"))
        self.assertEqual(cooling["exact"]["multiplier"], str(exact_multiplier))
        self.assertEqual(cooling["projection_unavailable"]["multiplier"], OUTSIDE)
        self.assertIsNone(cooling["multiplier"])
        self.assertIs(cooling["range"]["within"], False)
        self.assertEqual(i2["finding_codes"], ["I2_cooling_regime_mismatch"])

    def test_unreported_rotor_does_not_preempt_an_exact_winding_comparison(self):
        report = _audit(_rotor())
        i1 = _check(report, I1)
        detail = i1["evidence"]
        self.assertEqual(i1["status"], "EXECUTED")
        self.assertEqual(i1["nodes"]["Tw"]["evidence"]["Tw_residual_K"], 0)
        self.assertEqual(i1["nodes"]["Tr"]["status"], "NOT_APPLICABLE")
        self.assertIsNone(detail["Tr_kcl_true_C"])
        self.assertEqual(detail["comparison"]["Tr_model_exact_C"], str(Fraction("2e308") + 24))
        self.assertEqual(detail["comparison"]["Tr_projection_unavailable"]["model_C"], OUTSIDE)
        self.assertEqual(report["engineering_audit"]["status"], "PASS")

    def test_reported_rotor_keeps_a_known_exact_block_without_a_numeric_residual(self):
        raw = _rotor()
        raw["reported"]["Tr"] = 25
        report = _audit(raw)
        i1 = _check(report, I1)
        comparison = i1["evidence"]["comparison"]
        model = Fraction("2e308") + 24
        self.assertEqual(comparison["Tr_exact"]["model_C"], str(model))
        self.assertEqual(comparison["Tr_exact"]["residual_K"], str(25 - model))
        self.assertIsNone(comparison["Tr_model_C"])
        self.assertIsNone(comparison["Tr_residual_K"])
        self.assertIs(comparison["Tr_exceeded"], True)
        self.assertEqual(i1["nodes"]["Tr"]["status"], "EXECUTED")
        self.assertEqual(i1["finding_codes"], [KCL])
        self.assertEqual(report["engineering_audit"]["status"], "BLOCK")
        entry, = read_audit_cases(report)
        issue, = locate(entry, KCL)["findings"]
        self.assertIn("精确", issue["message"])
        self.assertEqual(explain(entry, I1)["comparison"]["Tr_exact"]["residual_K"], str(25 - model))
        case = parse_case_doc(raw, "synthetic-projection.json")
        review = review_one(case.case_id, case, load_config(), (), purpose="thermal")
        task, = [item for item in review["tasks"] if item.get("code") == KCL]
        self.assertIn("申报 Tr=25℃", task["observation"])
        self.assertIn("按精确残差判定超差", task["observation"])

    def test_unprojectable_rotor_within_exact_tolerance_is_not_an_engineering_pass(self):
        raw = _rotor()
        raw["reported"].update(Tr=1.79e308, Tr_unc=1e308)
        report = _audit(raw)
        i1 = _check(report, I1)
        self.assertEqual(i1["status"], "PARTIAL")
        self.assertEqual(i1["nodes"]["Tr"]["status"], "SKIPPED")
        self.assertEqual(i1["nodes"]["Tr"]["reason"], "numeric_projection_unavailable")
        self.assertEqual(i1["nodes"]["Tw"]["status"], "EXECUTED")
        self.assertEqual(report["engineering_audit"]["status"], "INCOMPLETE")

    def test_zero_feedback_large_resistances_preserve_independent_nonpositive_heat_flow(self):
        raw = _case(0, 0, tw=20, Rws=_param(1e308, "K/W"), Rsa=_param(1e308, "K/W"))
        report = _audit(raw)
        self.assertEqual(_check(report, I1)["evidence"]["comparison"]["gain_exact"], "0")
        self.assertEqual(_check(report, I2)["finding_codes"], ["I2_non_positive_temp_rise"])
        self.assertEqual(report["engineering_audit"]["status"], "BLOCK")

    def test_zero_feedback_large_resistances_isolate_unprojectable_winding_hypotheses(self):
        for copper in (0, 5e-324):
            with self.subTest(copper=copper):
                raw = _case(copper, 1, tw=21, Rws=_param(1e308, "K/W"), Rsa=_param(1e308, "K/W"))
                report = _audit(raw)
                i1 = _check(report, I1)
                comp = i1["evidence"]["comparison"]
                self.assertTrue(comp["Tw_exceeded"])
                self.assertEqual(i1["finding_codes"], [KCL])
                self.assertEqual(i1["nodes"]["Tw"]["status"], "EXECUTED")
                self.assertEqual(comp["Tw_model_C"], 1e308)
                i2 = _check(report, I2)
                self.assertEqual(i2["status"], "EXECUTED")
                expected = "I2_non_positive_temp_rise" if copper == 0 else "I2_negative_implied_Rws"
                self.assertIn(expected, i2["finding_codes"])
                window, = [w for w in comp["Tw_windows"] if w["fingerprint"] == "kcl_pfe_through_rws"]
                reference = Fraction("2e308") * (1 + Fraction(str(copper)))
                self.assertIsNone(window["low_C"])
                self.assertEqual(window["low_exact_C"], str(20 + reference - Fraction(".35")))
                self.assertEqual(window["projection_unavailable"]["low_C"], OUTSIDE)
                self.assertEqual(window["projection_unavailable"]["difference_K"], OUTSIDE)
                self.assertFalse(window["matched"])

    def test_within_tolerance_winding_needs_no_unrepresentable_diagnostic_hypothesis(self):
        report = _audit(_case(0, 1, tw=1e308, Ta=_param(0, "C"), Rws=_param(1e308, "K/W"),
                              Rsa=_param(1e308, "K/W")))
        i1 = _check(report, I1)
        comp = i1["evidence"]["comparison"]
        self.assertFalse(comp["Tw_exceeded"])
        self.assertEqual(comp["Tw_residual_K"], 0)
        self.assertNotIn("Tw_windows", comp)
        self.assertEqual(i1["nodes"]["Tw"]["status"], "EXECUTED")
        self.assertIn("I2_non_positive_temp_rise", _check(report, I2)["finding_codes"])

    def test_negative_winding_claim_can_have_a_known_exact_residual_above_float_range(self):
        raw = _case(0, 1, tw=-1e308, Rws=_param(1e308, "K/W"), Rsa=_param(1e308, "K/W"))
        report = _audit(raw)
        i1 = _check(report, I1)
        comp = i1["evidence"]["comparison"]
        self.assertIsNone(comp["Tw_residual_K"])
        self.assertEqual(comp["Tw_exact"]["residual_K"], str(Fraction("-2e308") - 20))
        self.assertTrue(comp["Tw_exceeded"])
        self.assertEqual(i1["nodes"]["Tw"]["status"], "EXECUTED")
        self.assertEqual(report["engineering_audit"]["status"], "BLOCK")
        self.assertIn("I2_non_positive_temp_rise", _check(report, I2)["finding_codes"])
        entry, = read_audit_cases(report)
        self.assertIn("按精确残差判定超差", locate(entry, KCL)["findings"][0]["message"])

    def test_nonzero_underflow_keeps_exact_positive_copper_loss_in_i2(self):
        raw = _case(5e-324, pfe=1, tw=21, Rws=_param(1, "K/W"), Rsa=_param(.9, "K/W"),
                    Tref=_param(80, "C"), alpha=_param(.01, "1/K"))
        report = _audit(raw)
        i2 = _check(report, I2)
        detail = i2["evidence"]
        comp = detail["comparison"]
        exact = str(Fraction("2.05e-324"))
        self.assertEqual(comp["exact"]["Pcu_W"], exact)
        self.assertIs(comp["nonpositive"]["Pcu_W"], False)
        self.assertIsNone(detail["Pcu_at_Tw_W"])
        self.assertIsNone(comp["Pcu_W"])
        self.assertEqual(comp["projection_unavailable"]["Pcu_W"], OUTSIDE)
        tw = i2["nodes"]["Tw"]
        self.assertEqual(tw["status"], "EXECUTED")
        self.assertIsNone(tw["evidence"]["Pcu_W"])
        self.assertEqual(tw["evidence"]["exact"]["Pcu_W"], exact)
        for loss in (Fraction("2.05e-324"), Fraction("-2.05e-324")):
            self.assertIsNone(finite_float_projection(loss))
        self.assertEqual(finite_float_projection(Fraction(0)), 0)
        self.assertEqual(finite_float_projection(Fraction("5e-324")), 5e-324)

    def test_subnormal_winding_residual_keeps_an_exact_within_tolerance_comparison(self):
        raw = _case(0, 5e-324, tw=0, Rws=_param(1, "K/W"), Rsa=_param(.4, "K/W"), Ta=_param(0, "C"))
        report = _audit(raw)
        i1 = _check(report, I1)
        comp = i1["evidence"]["comparison"]
        self.assertIsNone(comp["Tw_model_C"])
        self.assertIsNone(comp["Tw_residual_K"])
        self.assertEqual(comp["Tw_exact"]["residual_K"], str(Fraction("-2e-324")))
        self.assertIs(comp["Tw_exceeded"], False)
        self.assertEqual(i1["nodes"]["Tw"]["status"], "EXECUTED")

    def test_winding_diagnostics_keep_exact_matches_with_a_rounded_underflow_difference(self):
        expected_matches = ((.02, ["unconverged_cold"]), (.01, ["kcl_missing_pcu_in_rsa", "unconverged_cold"]))
        for alpha, expected in expected_matches:
            with self.subTest(alpha=alpha):
                report = _audit(_case(10, 0, 30, Rws=_param(.9, "K/W"), Rsa=_param(.1, "K/W"),
                                      Peddy=_param(5e-324, "W"), alpha=_param(alpha, "1/K"), Tref=_param(20, "C")))
                entry, = read_audit_cases(json.loads(json.dumps(report, allow_nan=False)))
                located = locate(entry, KCL)
                explained = explain(entry, I1)
                detail = explained["check"]["evidence"]
                windows = explained["comparison"]["Tw_windows"]
                self.assertEqual([window["fingerprint"] for window in windows if window["matched"]], expected)
                cold, = [window for window in windows if window["fingerprint"] == "unconverged_cold"]
                self.assertIsNone(cold["difference_K"])
                self.assertEqual(cold["difference_exact_K"], str(Fraction("5e-325")))
                self.assertEqual(cold["projection_unavailable"]["difference_K"], OUTSIDE)
                issue, = located["findings"]
                self.assertEqual([candidate["id"] for candidate in issue["candidates"]], expected)
                self.assertEqual([candidate["fingerprint"] for candidate in detail["Tw_fingerprint_candidates"]], expected)
                candidate, = [row for row in issue["candidates"] if row["id"] == "unconverged_cold"]
                self.assertEqual(candidate["match"]["diff_K"], 0.0)
                self.assertEqual(candidate["match"]["value_C"], 30.0)
                self.assertEqual(detail.get("Tw_fingerprint"), expected[0] if len(expected) == 1 else None)
                if len(expected) == 1:
                    self.assertEqual(detail["Tw_fingerprint_diff_K"], 0.0)
                locate_text = "\n".join(_query_text(located, entry))
                explain_text = "\n".join(_query_text(explained, entry))
                self.assertNotIn("零条候选线索命中", locate_text)
                for fingerprint in expected:
                    self.assertIn(f"· {fingerprint} ·", locate_text)
                    self.assertIn(f"[{fingerprint}]", explain_text)

    def test_rotor_diagnostic_keeps_exact_match_with_a_rounded_underflow_difference(self):
        raw = _case(10, 0, 30, Rws=_param(.9, "K/W"), Rsa=_param(.1, "K/W"), Rrs=_param(.1, "K/W"),
                    Peddy=_param(5e-324, "W"), alpha=_param(.02, "1/K"), Tref=_param(20, "C"))
        raw["reported"]["Tr"] = 30
        report = _audit(raw)
        entry, = read_audit_cases(json.loads(json.dumps(report, allow_nan=False)))
        located = locate(entry, KCL)
        explained = explain(entry, I1)
        rotor = explained["comparison"]["Tr_candidate_window"]
        self.assertTrue(rotor["matched"])
        self.assertIsNone(rotor["difference_K"])
        self.assertEqual(rotor["difference_exact_K"], str(Fraction("5e-325")))
        self.assertEqual(rotor["projection_unavailable"]["difference_K"], OUTSIDE)
        self.assertEqual(explained["check"]["evidence"]["Tr_fingerprint_diff_K"], 0.0)
        issue, = located["findings"]
        self.assertEqual({row["id"] for row in issue["candidates"]},
                         {"unconverged_cold", "topo_rotor_on_winding"})
        candidate, = [row for row in issue["candidates"] if row["id"] == "topo_rotor_on_winding"]
        self.assertEqual(candidate["match"]["diff_K"], 0.0)
        self.assertIn("· topo_rotor_on_winding ·", "\n".join(_query_text(located, entry)))
        self.assertIn("[topo_rotor_on_winding]", "\n".join(_query_text(explained, entry)))

    def test_nonzero_feedback_overflow_guard_remains_in_effect(self):
        raw = _case(1e308, 1, Rws=_param(1e308, "K/W"), Rsa=_param(1, "K/W"))
        raw["params"]["alpha"]["value"] = 0.004
        with self.assertRaises(OverflowError):
            _audit(raw)


if __name__ == "__main__":
    unittest.main()

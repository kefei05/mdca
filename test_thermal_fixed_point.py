"""独立消元验证当前收敛回执的固定点比较，不以迭代投影反推限值结论。"""
from copy import deepcopy
from dataclasses import replace
from fractions import Fraction
import json
import unittest
from unittest.mock import patch

from mdca.audit_core import audit, parse_case_doc
from mdca.thermal import (
    BoxCas, Cas, Cas3, judge_box, judge_point, judge_three, solve_box, solve_point, solve_three, stress_test,
)


def _power_model(Ta=20, **kwargs):
    values = dict(name="synthetic-fixed-point", Rws=1, Rsa=2, P0=25, Pfe=5, Ta=Ta,
                  Tref=20, alpha=0.004, Tw_max=220)
    values.update(kwargs)
    return values


def _winding_fraction(rsa, req, p0, pfe, ta, tref, alpha):
    # 直接以 Tw 为未知量消元，独立于产品的相对参考温度公式。
    q, s, p, loss, t, ref, a = map(lambda value: Fraction(str(value)), (rsa, req, p0, pfe, ta, tref, alpha))
    return (t + q*loss + s*p*(1-a*ref)) / (1-a*s*p)


class ThermalFixedPointTest(unittest.TestCase):
    def test_cold_iterate_cannot_block_a_valid_point(self):
        case = Cas(**_power_model(Tref=80, Rsa=1, P0=20, Tw_max=62.14285775642389))
        result = solve_point(case)
        exact = Fraction(435, 7)
        self.assertEqual(result["status"], "CONVERGED")
        self.assertGreater(result["Tw"], case.Tw_max)
        self.assertLess(exact, Fraction(str(case.Tw_max)))

        verdict = judge_point(result, case)
        self.assertEqual(verdict["status"], "POINT_PASS")
        precision = verdict["winding_precision"]
        margin = Fraction(str(case.Tw_max)) - exact
        self.assertEqual(precision["uncorrected_C"], result["Tw"])
        self.assertEqual(precision["corrected_C"], result["Tw"])
        self.assertEqual(precision["margin_K"], float(margin))
        self.assertEqual(precision["equilibrium"], {
            "version": 1, "uncorrected_exact_C": str(exact), "corrected_exact_C": str(exact),
            "limit_exact_C": str(Fraction(str(case.Tw_max))), "margin_exact_K": str(margin),
        })

    def test_warm_box_upper_crossing_ignores_iteration_underestimate(self):
        box = BoxCas("ordinary-positive-gain", (1, 1), (2, 2), (25, 25), (5, 5), (20, 50),
                     (0.004, 0.004), Tref=20, Tw_max=184.28570118948963)
        result = solve_box(box)
        self.assertEqual(result["status"], "CONVERGED")
        self.assertGreater(box.Tw_max, result["Tw_hi_raw"])
        self.assertGreater(result["error_bound_hi_K"], 0)
        lo, hi = Fraction(990, 7), Fraction(1290, 7)

        verdict = judge_box(result, box)
        self.assertEqual(verdict["status"], "MODEL_REVIEW")
        self.assertEqual(verdict["reasons"], ["temperature_bound_crosses_limit"])
        evidence = verdict["winding_precision"]
        self.assertEqual(evidence["uncorrected_C"], [result["Tw_lo_raw"], result["Tw_hi_raw"]])
        self.assertEqual(evidence["equilibrium"]["uncorrected_exact_C"], [str(lo), str(hi)])
        self.assertEqual(evidence["equilibrium"]["margin_exact_K"], str(Fraction(str(box.Tw_max)) - hi))
        roomy = replace(box, Tw_max=185)
        self.assertEqual(judge_box(result, roomy)["status"], "BOX_PASS")

    def test_zero_gain_decimal_equality_and_degenerate_box_with_rotor_loss(self):
        point = Cas("binary-roundoff", 0.12, 0.4, 10.2, 2.1, 20, alpha=0, Tw_max=26.144)
        solved = solve_point(point)
        self.assertGreater(solved["Tw"], point.Tw_max)
        self.assertEqual(solved["error_bound_K"], 0)
        self.assertEqual(judge_point(solved, point)["status"], "POINT_PASS")

        rotor = Cas3("same-thermal-condition", 0.12, 2, 0.1, 1.5, 25.3,
                     alpha=0, Tw_max=30.912, Peddy=1.2, Rrs=3)
        box = BoxCas("same-thermal-box", (0.12, 0.12), (2, 2), (0.1, 0.1), (1.5, 1.5), (25.3, 25.3),
                     (0, 0), Tw_max=30.912, Peddy=1.2)
        point_result, box_result = solve_three(rotor), solve_box(box)
        self.assertGreater(box_result["Tw_hi_raw"], rotor.Tw_max)
        point_verdict, box_verdict = judge_three(point_result, rotor), judge_box(box_result, box)
        self.assertEqual((point_verdict["status"], box_verdict["status"]), ("POINT_PASS", "BOX_PASS"))
        exact = str(Fraction("30.912"))
        self.assertEqual(point_verdict["winding_precision"]["equilibrium"]["uncorrected_exact_C"], exact)
        self.assertEqual(box_verdict["winding_precision"]["equilibrium"]["uncorrected_exact_C"], [exact, exact])
        self.assertEqual(box_verdict["winding_precision"]["margin_K"], 0)

    def test_uses_rotor_fixed_point_and_only_corrects_winding(self):
        case = Cas3(**_power_model(), Peddy=5, Rrs=3, Tr_max=132.14284993044356)
        solved = solve_three(case)
        self.assertLess(solved["Tr"], case.Tr_max)
        self.assertEqual(solved["status"], "CONVERGED")
        verdict = judge_three(solved, case, delta_cal=0.2)
        self.assertEqual(verdict["status"], "MODEL_FAIL")
        self.assertIn("rotor_over_magnet_limit", verdict["reasons"])
        self.assertEqual(verdict["winding_precision"]["equilibrium"]["corrected_exact_C"], str(Fraction(1090, 7) + Fraction("0.2")))
        self.assertEqual(verdict["rotor_equilibrium"], {
            "version": 1, "uncorrected_exact_C": "925/7", "limit_exact_C": str(Fraction(str(case.Tr_max))),
            "margin_exact_K": str(Fraction(str(case.Tr_max)) - Fraction(925, 7)),
        })

    def test_stress_conditions_compare_exact_winding_and_rotor_limits(self):
        for rotor in (False, True):
            with self.subTest(rotor=rotor):
                case = Cas3(**_power_model(), Peddy=5, Rrs=3) if rotor else Cas(**_power_model())
                altered = replace(case, Rsa=case.Rsa * 1.2)
                actual = solve_three(altered) if rotor else solve_point(altered)
                heat = altered.Pfe + getattr(altered, "Peddy", 0)
                tw = _winding_fraction(altered.Rsa, altered.Req, altered.P0, heat, altered.Ta, altered.Tref, altered.alpha)
                if rotor:
                    cu = Fraction(25) * (1 + Fraction(".004") * (tw - 20))
                    exact = 20 + Fraction("2.4") * (cu + 10) + 15
                    case.Tr_max = (float(exact) + actual["Tr"]) / 2
                    self.assertLess(actual["Tr"], case.Tr_max)
                else:
                    exact = tw
                    case.Tw_max = (float(exact) + actual["Tw"]) / 2
                    self.assertLess(actual["Tw"], case.Tw_max)
                self.assertEqual(stress_test(case, "POINT_PASS")["results"]["A-Rsa+20%"], "over_limit")

    def test_current_proof_can_be_rejudged_but_stale_or_legacy_inputs_cannot(self):
        case = Cas(**_power_model(Tref=80, Rsa=1, P0=20, Tw_max=62.14285775642389))
        result = solve_point(case)
        restored = json.loads(json.dumps(result, allow_nan=False))
        self.assertEqual(judge_point(restored, case)["status"], "POINT_PASS")
        lower_limit = replace(case, Tw_max=62)
        self.assertEqual(judge_point(restored, lower_limit)["status"], "MODEL_FAIL")
        just_inside_model = replace(case, Tw_max=41.4285718)
        self.assertEqual(judge_point(restored, just_inside_model)["status"], "MODEL_FAIL")

        old = {key: value for key, value in restored.items() if key != "equilibrium_check"}
        changed_point = dict(restored, Tw=100)
        changed_model = replace(case, Ta=21)
        bad_certificate = deepcopy(restored)
        bad_certificate["equilibrium_check"]["version"] = True
        bogus_fraction = deepcopy(restored)
        bogus_fraction["equilibrium_check"]["temperatures_exact_C"][0]["Tw"] = "9" * 5000
        inconsistent_nodes = deepcopy(restored)
        inconsistent_nodes["Tw"] = 100
        inconsistent_nodes["equilibrium_check"]["iteration"]["Tw"] = 100
        for saved, model in ((old, case), (changed_point, case), (restored, changed_model),
                             (bad_certificate, case), (bogus_fraction, case), (inconsistent_nodes, case)):
            with self.subTest(model=model.Ta, winding=saved["Tw"]):
                verdict = judge_point(saved, model)
                self.assertNotIn("equilibrium", verdict["winding_precision"])
                self.assertEqual(verdict["winding_precision"]["uncorrected_C"], saved["Tw"])

    def test_box_proof_requires_current_input_split_and_matching_iteration(self):
        box = BoxCas("loss-split", (0.12, 0.12), (2, 2), (0.1, 0.1), (1.5, 1.5), (25.3, 25.3),
                     (0, 0), Tw_max=30.912, Peddy=1.2)
        original = solve_box(box)
        # 合并损耗相同，但收敛凭据只能绑定本次原角点输入。
        other_loss_split = replace(box, Pfe=(1.2, 1.2), Peddy=1.5)
        self.assertEqual(judge_box(original, other_loss_split)["status"], "MODEL_FAIL")
        substituted = deepcopy(original)
        substituted["Tw_hi_raw"] = 35
        substituted["equilibrium_check"]["iteration"]["Tw_hi_raw"] = 35
        for saved, model in ((original, other_loss_split), (substituted, box)):
            with self.subTest(upper=saved["Tw_hi_raw"], iron_loss=model.Pfe):
                verdict = judge_box(saved, model)
                self.assertNotIn("equilibrium", verdict["winding_precision"])
                self.assertEqual(verdict["winding_precision"]["corrected_C"][1], saved["Tw_hi_raw"])
        historical = {"status": "CONVERGED", "Tw_lo": 30.912, "Tw_hi": 30.912}
        with patch("mdca.thermal.thermal_equilibrium", side_effect=AssertionError("历史回执不重解")):
            self.assertEqual(judge_box(historical, box)["status"], "BOX_PASS")

    def test_gamma_stress_at_exact_limit_keeps_pass(self):
        case = Cas("gamma-equality", 0.12, 0.4, 10.2, 2.1, 20, alpha=0, Tw_max=26.244)
        correction = 0.05
        solved = solve_point(case)
        self.assertGreater(solved["Tw"] + 2 * correction, case.Tw_max)
        self.assertEqual(Fraction("26.144") + 2 * Fraction("0.05"), Fraction(str(case.Tw_max)))
        self.assertEqual(stress_test(case, "POINT_PASS", correction)["results"]["C-gamma×2"], "ok")

    def test_stress_all_four_axes_at_exact_limit_and_below(self):
        for factor in (Fraction(11, 10), Fraction(6, 5)):
            percent = str(int(100 * (factor - 1))) + "%"
            for axis in ("Rws", "Rsa", "P0", "Pfe"):
                for rotor in (False, True):
                    with self.subTest(percent=percent, axis=axis, rotor=rotor):
                        loads = dict.fromkeys(("Rws", "Rsa", "P0", "Pfe"), Fraction(".17"))
                        loads[axis] *= factor
                        eddy = Fraction(".125") if rotor else Fraction(0)
                        stator = 20 + loads["Rsa"] * (loads["P0"] + loads["Pfe"] + eddy)
                        limit = stator + loads["Rws"] * loads["P0"]
                        case_args = ("exact-stress", .17, .17, .17, .17, 20)
                        case = (Cas3(*case_args, alpha=0, Tw_max=float(limit), Peddy=float(eddy), Rrs=2)
                                if rotor else Cas(*case_args, alpha=0, Tw_max=float(limit)))
                        label = f"A-{axis}+{percent}"
                        at_limit = stress_test(case, "POINT_PASS")
                        self.assertEqual(at_limit["results"][label], "ok")
                        little_lower = replace(case, Tw_max=float(limit - Fraction(".0000001")))
                        self.assertEqual(stress_test(little_lower, "POINT_PASS")["results"][label], "over_limit")

    def test_stress_reverse_rounding_detects_both_node_limits(self):
        model = Cas3("stress-fraction-underestimate", .0625, .10416666666666667, 1, 1, 20,
                     alpha=0, Tw_max=20.3125, Peddy=0, Rrs=2)
        rhs = Fraction(str(model.Rsa)) * Fraction(6, 5) * 2 + Fraction(str(model.Rws)) + 20
        self.assertEqual(rhs - Fraction(str(model.Tw_max)), Fraction("0.000000000000000008"))
        for case in (model, Cas("stress-fraction-underestimate", .0625, .10416666666666667, 1, 1, 20,
                                alpha=0, Tw_max=20.3125),
                     replace(model, Tw_max=21, Tr_max=20.25)):
            with self.subTest(case=type(case).__name__, limit=case.Tw_max):
                st = stress_test(case, "POINT_PASS")
                self.assertEqual(st["results"]["A-Rsa+20%"], "over_limit")
                self.assertTrue(st["decision_flipped"])

    def test_formal_pressure_uses_exact_boundaries_after_round_trip(self):
        for rsa, rws, tw, limit, expected, status, ratio in (
            (.17, .125, 20.465, 20.533, "ok", "PASS", "51/250"),
            (.10416666666666667, .0625, 20.270833333333332, 20.3125,
             "over_limit", "INCOMPLETE", "31250000000000001/250000000000000000"),
        ):
            with self.subTest(rsa=rsa):
                params = {key: {"value": value, "unit": unit, "verified": True}
                          for key, value, unit in (("Rws", rws, "K/W"), ("Rsa", rsa, "K/W"),
                                                   ("Pcu", 1, "W"), ("Pfe", 1, "W"),
                                                   ("Ta", 20, "C"), ("Tref", 20, "C"),
                                                   ("alpha", 0, "1/K"))}
                document = {"schema": "1.0", "case_id": "synthetic-exact-pressure", "params": params,
                            "limits": {"Tw_max": limit, "temperature_type": "mean"},
                            "reported": {"Tw": {"value": tw, "unit": "C", "palette": {"temp_basis": "mean"}}},
                            "calibration": {"source_type": "simulation_hifi", "delta_cal_K": 0}}
                report = audit(parse_case_doc(document, "synthetic"), ("thermal",), purpose="thermal")
                restored = json.loads(json.dumps(report, allow_nan=False))
                self.assertEqual(restored["verdict_point"]["status"], "POINT_PASS")
                self.assertEqual(restored["engineering_audit"]["status"], status)
                st = restored["stress_tests"]
                label = "A-Rsa+20%"
                self.assertEqual(st["results"][label], expected)
                self.assertEqual(st["perturbations"][label], {
                    "parameter": "Rsa", "input_exact": str(Fraction(str(rsa))), "factor_exact": "6/5",
                    "perturbed_exact": ratio, "iteration_input": rsa * 1.2, "iteration_status": "CONVERGED",
                })

    def test_exact_unit_gain_blocks_even_with_iterative_temperature(self):
        case = Cas("stress-at-unit-gain", .064, .78, 1, 0, 19, Tref=20, alpha=1, Tw_max=100)
        self.assertEqual(Fraction(".064") + Fraction(".78") * Fraction(6, 5), 1)
        old_perturbed = solve_point(replace(case, Rsa=case.Rsa * 1.2))
        self.assertEqual(old_perturbed["status"], "CONVERGED")
        st = stress_test(case, "POINT_PASS")
        label = "A-Rsa+20%"
        self.assertEqual(st["perturbations"][label]["iteration_status"], "CONVERGED")
        self.assertEqual(st["results"][label], "COUPLING_FAILED")
        self.assertEqual(st["failures"][label], "thermal_feedback_divergence")

    def test_pressure_coupling_failure_is_not_a_temperature_comparison(self):
        case = Cas("stress-divergence", 1, 1, 60, 1, 20, alpha=.008, Tw_max=10000)
        base = solve_point(case)
        self.assertEqual(judge_point(base, case)["status"], "POINT_PASS")
        for overall in ("POINT_PASS", "MODEL_FAIL"):
            with self.subTest(overall=overall):
                st = stress_test(case, overall)
                label = "A-Rsa+20%"
                self.assertEqual(st["results"][label], "COUPLING_FAILED")
                self.assertEqual(st["flipped_by"][label], "COUPLING_FAILED")
                self.assertEqual(st["failures"][label], "thermal_feedback_divergence")
                self.assertEqual(st["decision_flipped"], overall == "POINT_PASS")

    def test_damaged_equilibrium_cannot_yield_a_pass_or_margin(self):
        point = Cas(**_power_model(Tref=80, Rsa=1, P0=20, Tw_max=100))
        rotor = Cas3(**_power_model(), Peddy=5, Rrs=3, Tr_max=135)
        box = BoxCas("invalid-box-equilibrium", (1, 1), (2, 2), (25, 25), (5, 5), (20, 50),
                     (.004, .004), Tw_max=184.28570118948963)
        for model, solve, judge, solved_key, old_status in (
            (point, solve_point, judge_point, "Tw", "POINT_PASS"),
            (rotor, solve_three, judge_three, "Tw", "POINT_PASS"),
            (box, solve_box, judge_box, "Tw_hi_raw", "BOX_PASS"),
        ):
            valid = solve(model)
            old = {key: value for key, value in valid.items() if key != "equilibrium_check"}
            historical = judge(old, model)
            self.assertEqual(historical["status"], old_status)
            self.assertIsNotNone(historical["winding_precision"]["margin_K"])
            for damaged in (None, dict(valid["equilibrium_check"], version=False)):
                with self.subTest(model=model.name, damaged=damaged is None):
                    corrupted = dict(valid, equilibrium_check=damaged)
                    verdict = judge(corrupted, model)
                    self.assertEqual(verdict["status"], "MODEL_REVIEW")
                    self.assertIn("equilibrium_evidence_invalid", verdict["reasons"])
                    precision = verdict["winding_precision"]
                    self.assertIsNone(precision["margin_K"])
                    raw_temperature = precision["uncorrected_C"]
                    self.assertEqual(raw_temperature[-1] if isinstance(raw_temperature, list)
                                     else raw_temperature, valid[solved_key])
        failed_rotor = replace(rotor, Tr_max=120)
        damaged = dict(solve_three(failed_rotor), equilibrium_check=False)
        verdict = judge_three(damaged, failed_rotor)
        self.assertEqual(verdict["status"], "MODEL_FAIL")
        self.assertIn("rotor_over_magnet_limit", verdict["reasons"])
        self.assertIn("equilibrium_evidence_invalid", verdict["reasons"])
        self.assertIsNone(verdict["winding_precision"]["margin_K"])

    def test_nonconvergence_and_unsupported_negative_alpha_do_not_gain_new_evidence(self):
        for case in (Cas(**_power_model(max_iter=1)), Cas(**_power_model(alpha=-0.004))):
            with self.subTest(alpha=case.alpha):
                solved = solve_point(case)
                self.assertNotIn("equilibrium_check", solved)
                if case.max_iter == 1:
                    self.assertEqual(judge_point(solved, case)["status"], "COUPLING_FAILED")
                else:
                    self.assertNotIn("equilibrium", judge_point(solved, case)["winding_precision"])


if __name__ == "__main__":
    unittest.main()

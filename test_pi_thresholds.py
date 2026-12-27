"""含 π 判据在有效十进制相邻值上的严格比较。"""
from decimal import Context, Decimal, Inexact, ROUND_FLOOR, Rounded, localcontext
import math
import unittest
from unittest.mock import patch

from mdca import audit, em_review, parse_case_doc
from mdca.inverter import audit_electromagnetic_chain, audit_topology_reduction
from mdca.precision import PI_APPROX, SQRT_THREE_APPROX
from test_audit_p0 import thermal_case
from test_em_compare import _COMMON, _compare
from test_em_review import _checks, _review


MECHANICAL = "C3a_mech_power"
BACK_EMF = "C1c_back_emf"
PHASE = "em_phase_vs_line_emf_sqrt3_mismatch"


def _independent_pi():
    """独立用反正切级数在显式十进制上下文计算 π。"""
    def arctan_inverse(integer):
        x = Decimal(1) / integer
        term = x
        total = x
        for index in range(1, 155):
            term *= -(x * x)
            total += term / (2 * index + 1)
        return total

    return 16 * arctan_inverse(5) - 4 * arctan_inverse(239)


def _electrical(fields, check):
    report, findings = audit_electromagnetic_chain(fields)
    return report["details"][check], [finding.code for finding in findings]


def _topology(value, **geometry):
    spec = {"Req_w": 0.5, "Req_sr": 2, "Rfc": 2, "Rew_a": 0.5,
            "Np": 4, "Ks": 0.7853981633974483, "alpha_ew": value}
    spec.update(geometry)
    return audit_topology_reduction(spec)


def _csv(power, torque=0.15):
    return (_COMMON.replace("轴转矩;1;", f"轴转矩;{torque};")
            .replace("输出功率;6.283185307179586;", f"输出功率;{power};", 1)
            .replace("总损耗(额定);6.283185307179586;", f"总损耗(额定);{power};", 1))


class PiThresholdTests(unittest.TestCase):
    def test_fixed_approximations_agree_with_an_independent_high_precision_calculation(self):
        with localcontext(Context(prec=171)):
            pi = _independent_pi()
            root_three = Decimal(3).sqrt()
            for approximation, independent in ((PI_APPROX, pi), (SQRT_THREE_APPROX, root_three)):
                projected = Decimal(approximation.numerator) / Decimal(approximation.denominator)
                self.assertGreaterEqual(independent - projected, 0)
                self.assertLess(independent - projected, Decimal("1e-150"))

    def test_c3a_strict_boundary_on_both_sides_and_adjacent_values(self):
        lower = 0.9283406291357839
        upper = 0.956614963018092
        outcomes = ((lower, True), (math.nextafter(lower, math.inf), False),
                    (upper, False), (math.nextafter(upper, math.inf), True))
        with localcontext(Context(prec=170)):
            reference = _independent_pi() * Decimal("0.3")
            for reported, expected in outcomes:
                with self.subTest(reported=reported):
                    detail, findings = _electrical({"T_out": 0.15, "n_rpm": 60, "P_out": reported}, MECHANICAL)
                    comparison = detail["comparison"]
                    independent = abs(Decimal(str(reported)) - reference) / reference
                    self.assertIs(independent > Decimal("0.015"), expected)
                    self.assertIs(comparison["exceeds_threshold"], expected)
                    self.assertEqual(findings, ["C3_mech_power_mismatch"] if expected else [])
                    self.assertLess(abs(Decimal(comparison["high_precision_approximation"]["relative_error"])
                                        - independent), Decimal("1e-49"))

    def test_zero_and_negative_references_keep_the_existing_denominator_floor(self):
        at_limit = 1.5e-14
        for reference_speed, torque, boundary, expected in (
            (0.0, 1.0, at_limit, False),
            (0.0, 1.0, math.nextafter(at_limit, math.inf), True),
            (0.0, 1.0, math.nextafter(at_limit, -math.inf), False),
            (60.0, -1.0, 0.0, True),
        ):
            with self.subTest(rpm=reference_speed, power=boundary):
                detail, _ = _electrical({"T_out": torque, "n_rpm": reference_speed, "P_out": boundary}, MECHANICAL)
                self.assertIs(detail["comparison"]["exceeds_threshold"], expected)

    def test_c1c_line_on_both_sides_and_uses_milliweber_before_float_conversion(self):
        cases = ((10, 0.20677312752270083, True),
                 (10, math.nextafter(0.20677312752270083, math.inf), False),
                 (0.47, 0.010741319834995038, False),
                 (0.47, math.nextafter(0.010741319834995038, math.inf), True))
        with localcontext(Context(prec=170)):
            scale = 4 * _independent_pi() * Decimal(3).sqrt() / 1000
            for flux, reported, expected in cases:
                with self.subTest(flux=flux, reported=reported):
                    fields = {"lambda_pm": {"value": flux, "unit": "mWb"},
                              "n_rpm": 60, "p": 2, "E_line_pk": reported}
                    detail, findings = _electrical(fields, BACK_EMF)
                    reference = scale * Decimal(str(flux))
                    independent = abs(Decimal(str(reported)) - reference) / reference
                    self.assertIs(independent > Decimal("0.05"), expected)
                    self.assertIs(detail["comparison"]["exceeds_threshold"], expected)
                    self.assertEqual(findings, ["C1_emf_mismatch"] if expected else [])
                    self.assertLess(abs(Decimal(detail["comparison"]["high_precision_approximation"]["reference"])
                                        - reference), Decimal("1e-49"))
        doc = thermal_case()
        doc["params"].update(lambda_pm={"value": 10, "unit": "mWb"},
                             E_line_pk={"value": 0.20677312752270083, "unit": "V"})
        doc["meta"] = {"n_rpm": 60, "p": 2}
        result = audit(parse_case_doc(doc, "memory"), plugins=(), purpose="thermal")
        check = next(row for row in result["engineering_audit"]["checks"] if row["check"] == BACK_EMF)
        self.assertEqual(check["finding_codes"], ["C1_emf_mismatch"])

    def test_c1c_phase_hypothesis_verifies_near_both_sides_of_the_phase_band(self):
        cases = ((2, 10, 0.13194689145077132, False),
                 (2, 10, math.nextafter(0.13194689145077132, -math.inf), True),
                 (2, 112, 1.337061833367816, False),
                 (2, 112, math.nextafter(1.337061833367816, math.inf), True),
                 (4, 0.47, 0.012403007796372503, True))
        for poles, flux, reported, within in cases:
            with self.subTest(flux=flux, reported=reported):
                detail, findings = _electrical({"lambda_pm": flux, "n_rpm": 60,
                                                "p": poles, "E_line_pk": reported}, BACK_EMF)
                phase = detail["comparison"]["phase_hypothesis"]
                self.assertEqual(findings, ["C1_emf_mismatch"])
                self.assertEqual(phase["operator"], "<=")
                self.assertIs(phase["within_threshold"], within)
                self.assertEqual(detail.get("fingerprint"), PHASE if within else None)

    def test_i4_geometry_fixes_both_sides_but_keeps_old_geometry_gates(self):
        for alpha, expected in ((0.45, True), (math.nextafter(0.45, math.inf), False),
                                (0.55, False), (math.nextafter(0.55, math.inf), True)):
            with self.subTest(alpha=alpha):
                report, findings = _topology(alpha)
                comparison = report["comparison"]["alpha_ew"]
                self.assertEqual(report["alpha_ew_eq4"], 0.5)
                self.assertIs(comparison["exceeds_threshold"], expected)
                self.assertEqual([item.code for item in findings],
                                 ["I4_endwinding_alpha_mismatch"] if expected else [])
        for geometry in ({"Ks": 0}, {"Ks": -1}, {"Ks": 1e-300, "Np": 1e-300},
                         {"Ks": 1e300, "Np": 1e300}):
            with self.subTest(geometry=geometry):
                report, findings = _topology(0.45, **geometry)
                self.assertNotIn("alpha_ew", report["comparison"])
                self.assertIn("geometry", report["skipped_branches"])
                expected = ["V6_positive"] if geometry["Ks"] <= 0 else []
                self.assertEqual([item.code for item in findings], expected)

    def test_csv_both_sides_consume_the_original_c3a_flag_at_same_projected_metric(self):
        before, after = _csv(0.9283406291357839), _csv(0.956614963018092)
        original = em_review.audit_electromagnetic_chain

        def coincident_metric(params):
            result, findings = original(params)
            if MECHANICAL in result["checks_run"]:
                comparison = result["details"][MECHANICAL]["comparison"]
                comparison["relative_error"] = comparison["threshold"]
            return result, findings

        with patch.object(em_review, "audit_electromagnetic_chain", side_effect=coincident_metric):
            compared = _compare(before=before, after=after)
        self.assertEqual(compared["comparability"]["qualification"], "NOT_COMPARABLE")
        self.assertEqual(compared["comparability"]["reasons"],
                         [{"code": "check_has_findings", "side": "before", "field": None, "check_id": "C3a"}])
        first, second = (_checks(compared[side])["C3a"] for side in ("before", "after"))
        self.assertEqual(first["comparison"]["metric"], second["comparison"]["metric"])
        self.assertEqual(first["findings"], [{"code": "C3_mech_power_mismatch", "severity": "BLOCK"}])
        self.assertEqual(second["findings"], [])
        self.assertTrue(all(metric["delta"] is None for metric in compared["metrics"]))

    def test_csv_rejects_missing_or_inconsistent_c3a_flags_and_findings(self):
        original = em_review.audit_electromagnetic_chain
        for mutation in ("missing", "non_boolean", "wrong_side", "wrong_finding_count"):
            with self.subTest(mutation=mutation):
                def injected(params):
                    report, findings = original(params)
                    if MECHANICAL in report["checks_run"]:
                        comparison = report["details"][MECHANICAL]["comparison"]
                        if mutation == "missing":
                            comparison.pop("exceeds_threshold")
                        elif mutation == "non_boolean":
                            comparison["exceeds_threshold"] = 1
                        elif mutation == "wrong_side":
                            comparison["exceeds_threshold"] = False
                        else:
                            comparison["relative_error"] = comparison["threshold"]
                            findings = []
                    return report, findings

                with patch.object(em_review, "audit_electromagnetic_chain", side_effect=injected):
                    with patch("mdca.em_compare._metric") as project_metric:
                        with self.assertRaisesRegex(em_review.EMReviewError, "invalid_em_engine_result"):
                            _compare(before=_csv(0.9283406291357839), after=_csv(0.956614963018092))
                    project_metric.assert_not_called()

    def test_caller_decimal_precision_rounding_and_traps_do_not_change_results(self):
        def values():
            line, _ = _electrical({"lambda_pm": 10, "n_rpm": 60, "p": 2,
                                   "E_line_pk": 0.13194689145077132}, BACK_EMF)
            topology, _ = _topology(0.45)
            return line, topology["comparison"]["alpha_ew"], _checks(_review(_csv(0.9283406291357839)))

        baseline = values()
        for context in (Context(prec=5, rounding=ROUND_FLOOR, traps=[Inexact, Rounded]),
                        Context(prec=80, Emin=-2, Emax=2, clamp=1)):
            with self.subTest(context=context):
                with localcontext(context):
                    self.assertEqual(values(), baseline)

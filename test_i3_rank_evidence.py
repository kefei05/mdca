"""多工况辨识热阻的秩相关只表述可观察的关联。"""
from fractions import Fraction
import json
import unittest

from mdca import audit, parse_case_doc
from mdca.audit_result import read_audit_cases
from mdca.inverter import audit_multipoint_consistency
from mdca.locate import explain, locate
from test_audit_p0 import thermal_case


I3 = "I3_multipoint_consistency"
FINDING = "I3_speed_dependent_resistance"


def _points(xs, resistances):
    return [{"x": x, "R": resistance} for x, resistance in zip(xs, resistances)]


def _run(xs, resistances):
    result, findings = audit_multipoint_consistency(_points(xs, resistances))
    json.dumps(result, allow_nan=False)
    return result["resistance_series"], findings


class I3RankEvidenceTest(unittest.TestCase):
    def assert_rank_finding(self, findings, series, direction, rho, low, high):
        finding, = findings
        self.assertEqual((finding.code, finding.severity, finding.params), (FINDING, "REVIEW", ("R",)))
        self.assertEqual(finding.detail, series)
        self.assertEqual(series["rank_direction"], "positive" if direction == "正" else "negative")
        self.assertEqual(series["spearman_vs_x"], rho)
        self.assertEqual(series["R_range_KpW"], [low, high])
        self.assertFalse(series["set_intersection_non_empty"])
        self.assertIn(f"{direction}秩相关", finding.message)
        self.assertIn(f"ρ={rho:+.3f}", finding.message)
        self.assertIn(f"{low} 至 {high} K/W", finding.message)
        self.assertIn("交集为空", finding.message)
        self.assertIn("核实工况变量 x", finding.message)
        for unsupported in ("严格单调", "降至", "升至", "转速", "流量", "强迫对流"):
            self.assertNotIn(unsupported, finding.message)

    def test_rank_direction_and_range_are_invariant_to_reversing_input_order(self):
        for xs, rs, direction, rho in (
                ((0, 1, 2), (1, 2, 3), "正", 1),
                ((0, 1, 2), (3, 2, 1), "负", -1)):
            with self.subTest(direction=direction):
                series, findings = _run(xs, rs)
                self.assert_rank_finding(findings, series, direction, rho, 1.0, 3.0)
                reversed_series, reversed_findings = _run(xs[::-1], rs[::-1])
                self.assert_rank_finding(reversed_findings, reversed_series, direction, rho, 1.0, 3.0)
                self.assertEqual(findings[0].message, reversed_findings[0].message)
                self.assertEqual(reversed_series["x"], list(reversed(xs)))
                self.assertEqual(reversed_series["R_KpW"], list(reversed(rs)))
                self.assertEqual(series["ratio_max_to_min"], 3)
                self.assertEqual(series["unfloored_ratio_max_to_min"], 3)

    def test_non_monotone_and_tied_sequences_only_explain_rank_association(self):
        for xs, rs, rho in (
                ((0, 1, 2, 3, 4, 5), (1, 2, 3, 4, 6, 5), 0.943),
                ((0, 1, 2, 3), (1, 1, 2, 3), 0.949),
                ((0, 0, 1, 2), (1, 2, 3, 4), 0.949)):
            with self.subTest(xs=xs, rs=rs):
                series, findings = _run(xs, rs)
                self.assert_rank_finding(findings, series, "正", rho, float(min(rs)), float(max(rs)))

    def test_constant_or_intersecting_sequences_do_not_add_review(self):
        for xs, rs, rho, expected_intersection in (
                ((1, 1, 1), (1, 2, 3), 0.0, False),
                ((0, 1, 2), (2, 2, 2), 0.0, True),
                ((0, 1, 2), (1, 1.01, 1.02), 1.0, True)):
            with self.subTest(xs=xs, rs=rs):
                series, findings = _run(xs, rs)
                self.assertEqual(findings, [])
                self.assertEqual(series["spearman_vs_x"], rho)
                self.assertEqual(series["set_intersection_non_empty"], expected_intersection)

    def test_tiny_range_and_unfloored_ratio_are_retained_alongside_the_legacy_ratio(self):
        rs = (1e-15, 2e-15, 2.75e-15)
        series, findings = _run((0, 1, 2), rs)
        self.assert_rank_finding(findings, series, "正", 1, 1e-15, 2.75e-15)
        self.assertEqual(series["ratio_max_to_min"], 0.003)
        self.assertEqual(series["unfloored_ratio_max_to_min"], 2.75)
        self.assertEqual(series["exact"]["unfloored_ratio_max_to_min"], str(Fraction(11, 4)))
        self.assertIn("实际最大值与最小值之比为 2.75×", findings[0].message)

    def test_equal_positive_and_negative_rank_cutoff_use_exact_evidence(self):
        for direction, rs, rho in (("正", (1, 2, 3, 5, 4), .9), ("负", (5, 4, 3, 1, 2), -.9)):
            with self.subTest(direction=direction):
                series, findings = _run(range(5), rs)
                self.assert_rank_finding(findings, series, direction, rho, 1.0, 5.0)
                comparison = series["spearman_comparison"]
                self.assertEqual(comparison["rho_squared_exact"], "81/100")
                self.assertEqual(comparison["absolute_threshold_exact"], "9/10")
                self.assertEqual(comparison["absolute_threshold"], .9)
                self.assertEqual(comparison["operator"], ">=")
                self.assertIs(comparison["meets_threshold"], True)

    def test_strictly_above_and_below_and_nonempty_intersection_keep_original_gate(self):
        for rs, expected_squared, matches, intersects in (
                ((1, 2, 4, 3, 6, 5), "961/1225", False, False),
                ((1, 2, 3, 4, 6, 5), "1089/1225", True, False),
                ((1, 1.005, 1.01, 1.02, 1.015), "81/100", True, True)):
            with self.subTest(rs=rs):
                evidence, findings = _run(range(len(rs)), rs)
                self.assertIs(bool(findings), matches and not intersects)
                proof = evidence["spearman_comparison"]
                self.assertEqual(proof["rho_squared_exact"], expected_squared)
                self.assertIs(proof["meets_threshold"], matches)
                self.assertIs(evidence["set_intersection_non_empty"], intersects)

    def test_same_displayed_rank_on_opposite_sides_of_cutoff(self):
        for swaps, displacement, meets in (
                (((0, 14), (1, 3), (4, 6)), 408, False),
                (((0, 14), (1, 3), (4, 5), (6, 7)), 404, True)):
            with self.subTest(swaps=swaps):
                rs = list(range(1, 30))
                for a, b in swaps:
                    rs[a], rs[b] = rs[b], rs[a]
                series, findings = _run(range(29), rs)
                self.assertEqual(series["spearman_vs_x"], .9)
                self.assertFalse(series["set_intersection_non_empty"])
                self.assertIs(bool(findings), meets)
                proof = series["spearman_comparison"]
                self.assertEqual(proof["rho_squared_exact"], str((1 - Fraction(displacement, 4060)) ** 2))
                self.assertIs(proof["meets_threshold"], meets)

    def test_average_ties_and_degenerate_ranks_have_distinct_exact_evidence(self):
        for xs, rs, squared, meets, unavailable in (
                ((0, 0, 1, 2), (1, 2, 3, 4), "9/10", True, None),
                ((0, 1, 2, 3), (1, 1, 2, 3), "9/10", True, None),
                ((0, 1, 2, 3), (2, 4, 1, 3), "0", False, None),
                ((0, 0, 0), (1, 2, 3), None, False, "zero_rank_variance"),
                ((0, 1, 2), (1, 1, 1), None, False, "zero_rank_variance"),
                ((1, 2), (1, 3), None, False, "insufficient_points")):
            with self.subTest(xs=xs, rs=rs):
                evidence, findings = _run(xs, rs)
                proof = evidence["spearman_comparison"]
                self.assertEqual(proof["rho_squared_exact"], squared)
                self.assertIs(proof["meets_threshold"], meets)
                self.assertEqual(bool(findings), meets)
                self.assertEqual(proof.get("unavailable_reason"), unavailable)
                if not meets:
                    self.assertEqual(evidence["spearman_vs_x"], 0)

    def test_temperature_degenerate_ranks_preserve_display_without_exact_zero(self):
        for ambient, resistances, squared, unavailable in (
                ((20, 21), (10, 30), None, "insufficient_points"),
                ((20, 20, 20), (1, 5, 9), None, "zero_rank_variance"),
                ((20, 21, 22), (1, 1, 1), None, "zero_rank_variance"),
                ((20, 21, 22, 23), (20, 40, 10, 30), "0", None)):
            with self.subTest(ambient=ambient, resistances=resistances):
                points = [{"Ta": ta, "Ts": ta + r, "Tw": ta + r + 1, "Pcu": 1, "Ptot": 1}
                          for ta, r in zip(ambient, resistances)]
                report, findings = audit_multipoint_consistency(points)
                json.dumps(report, allow_nan=False)
                summary = report["Rsa_summary"]
                proof = summary["spearman_comparison"]
                self.assertEqual(summary["spearman_vs_Ta"], 0)
                self.assertEqual(proof["rho_squared_exact"], squared)
                self.assertEqual(proof.get("unavailable_reason"), unavailable)
                self.assertIs(proof["meets_threshold"], False)
                drifting = [item for item in findings if item.code == "I3_rsa_non_constant"]
                self.assertEqual(bool(drifting), len(set(resistances)) > 1)
                for finding in drifting:
                    self.assertNotIn("秩相关", finding.message)

    def test_temperature_description_uses_the_same_inclusive_exact_comparison(self):
        for at_cutoff in (True, False):
            order = [4, 2, 3, 1, 5, 6, 7, 8, 9]
            if not at_cutoff:
                order[-2:] = reversed(order[-2:])
            for direction in (1, -1):
                with self.subTest(at_cutoff=at_cutoff, direction=direction):
                    values = order if direction == 1 else [10 - item for item in order]
                    points = [{"Ta": 20 + i, "Ts": 20 + i + r, "Tw": 21 + i + r, "Pcu": 1, "Ptot": 1}
                              for i, r in enumerate(values)]
                    report, findings = audit_multipoint_consistency(points)
                    json.dumps(report, allow_nan=False)
                    summary = report["Rsa_summary"]
                    self.assertFalse(summary["set_intersection_non_empty"])
                    finding, = [f for f in findings if f.code == "I3_rsa_non_constant"]
                    self.assertNotEqual(values, sorted(values, reverse=direction < 0))
                    self.assertNotIn("强单调", finding.message)
                    rank_direction = "正" if direction > 0 else "负"
                    self.assertEqual(f"对 Ta 呈较强{rank_direction}秩相关" in finding.message, at_cutoff)
                    proof = summary["spearman_comparison"]
                    self.assertEqual(proof["absolute_threshold_exact"], "17/20")
                    self.assertEqual(proof["operator"], ">=")
                    self.assertEqual(proof["rho_squared_exact"], "289/400" if at_cutoff else "25/36")
                    self.assertIs(proof["meets_threshold"], at_cutoff)

    def test_scope_status_and_read_only_queries_preserve_the_same_rank_evidence(self):
        original = thermal_case()
        original["operating_points"] = _points((0, 1, 2), (1, 2, 3))
        report = audit(parse_case_doc(original, "synthetic-i3-rank.json"), plugins=(), purpose="thermal")
        self.assertEqual(report["engineering_audit"]["status"], "INCOMPLETE")
        entry, = read_audit_cases(json.loads(json.dumps(report, allow_nan=False)))
        result = explain(entry, I3)
        finding, = locate(entry, FINDING)["findings"]
        self.assertEqual(result["check"]["finding_codes"], [FINDING])
        self.assertEqual(result["check"]["evidence"]["resistance_series"], finding["detail"])
        self.assertEqual(result["findings"][0]["message"], finding["message"])
        self.assertIn("正秩相关", finding["message"])


if __name__ == "__main__":
    unittest.main()

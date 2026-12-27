"""已冻结热路公式的严格边界与报告原始证据回归。"""
from copy import deepcopy
from fractions import Fraction
import json
from math import inf, nextafter
import unittest

from mdca import audit, parse_case_doc
from mdca.inverter import (
    audit_multipoint_consistency,
    audit_thermal_kcl_and_inversion,
    audit_topology_reduction,
)
from mdca.thermal import BoxCas, Cas, Cas3, solve_analytic, solve_box, solve_point, solve_three
from mdca.verification import VerificationError, _evidence, project_actual


I1 = "I1_thermal_kcl"


def _direct(params, **reported):
    output, findings = audit_thermal_kcl_and_inversion(params, reported, skip_i2=True)
    return output["I1_kcl"], {finding.code for finding in findings}


def _case(params, **reported):
    units = {"Rws": "K/W", "Rsa": "K/W", "Rrs": "K/W", "Ta": "C", "Tref": "C", "alpha": "1/K"}
    rows = {key: {"value": value, "unit": units.get(key, "W"), "verified": True}
            for key, value in params.items()}
    rows["Pcu"]["palette"] = {"temp_basis": "20C"}
    return dict(schema="1.0", case_id="thermal-boundary", source_type="human", params=rows, reported=reported)


class ThermalNumericBoundariesTest(unittest.TestCase):
    def test_strict_winding_and_rotor_boundaries_with_uncertainty(self):
        winding = dict(Rws=1, Rsa=2, Pcu=2, Pfe=2, alpha=.004, Ta=3.9)
        rotor = dict(winding, Pcu=1.2, Ta=4.7, Peddy=0, Rrs=3)
        for node, params, model in (("Tw", winding, 13.75), ("Tr", rotor, 11.025)):
            for boundary, outward in ((model - .75, -inf), (model + .75, inf)):
                for value, exceeded in ((nextafter(boundary, -outward), False),
                                        (boundary, False), (nextafter(boundary, outward), True)):
                    with self.subTest(node=node, value=value):
                        detail, findings = _direct(params, **{node: value, node + "_unc": .25})
                        comp = detail["comparison"]
                        exact = comp[node + "_exact"]
                        self.assertEqual(exact["model_C"], str(Fraction(str(model))))
                        self.assertEqual(exact["limit_K"], "3/4")
                        self.assertIs(comp[node + "_exceeded"], exceeded)
                        self.assertEqual("I1_kcl_violation" in findings, exceeded)

    def test_verification_and_node_use_exact_residual_when_binary_projections_tie(self):
        # 稳态是 20 - 1e-18/.92，温差略大于 .75 K，两个投影都显示 .75。
        params = dict(Rws=1, Rsa=1, Pcu=10, Pfe=0, alpha=.004, Ta=-1e-18)
        doc = _case(params, Tw=20.75, Tw_unc=.25)
        result = audit(parse_case_doc(doc, "synthetic"), plugins=(), purpose="thermal")
        evidence = _evidence(result)
        record = evidence["checks"][I1]
        comp = record["evidence"]["comparison"]
        self.assertEqual((comp["Tw_residual_K"], comp["Tw_limit_K"]), (.75, .75))
        self.assertTrue(comp["Tw_exceeded"])
        self.assertEqual(record["nodes"]["Tw"]["evidence"]["Tw_exact"], comp["Tw_exact"])
        checked = project_actual(evidence, doc)
        self.assertEqual(checked["status"], "BLOCK")
        self.assertIn("I1_kcl_violation", checked["codes"])

        tampered = deepcopy(evidence)
        tampered["checks"][I1]["nodes"]["Tw"]["evidence"]["Tw_exact"]["limit_K"] = "1"
        with self.assertRaises(VerificationError):
            project_actual(tampered, doc)

    def test_verification_rejects_conflicting_projections_and_retains_legacy_evidence(self):
        params = dict(Ta=20, Rws=.5, Rsa=2, Pcu=10, Pfe=1, Peddy=1.5, alpha=.004, Rrs=1)
        doc = _case(params, Tw=50, Tr=51.65)
        result = audit(parse_case_doc(doc, "synthetic"), plugins=(), purpose="thermal")
        original = _evidence(result)
        valid = project_actual(original, doc)

        for change in ("Tw_residual_K", "Tr_model_C", "threshold", "temperatures", "gain",
                       "missing_Tw", "missing_Tr", "window_only", "window_mark", "Tr_exceeded"):
            with self.subTest(change=change):
                mutated = deepcopy(original)
                record = mutated["checks"][I1]
                comparison = record["evidence"]["comparison"]
                tw = record["nodes"]["Tw"]["evidence"]
                tr = record["nodes"]["Tr"]["evidence"]
                if change == "Tw_residual_K":
                    comparison["Tw_residual_K"] = tw["Tw_residual_K"] = 0
                elif change == "Tr_model_C":
                    comparison["Tr_model_C"] = tr["Tr_model_C"] = 0
                elif change == "threshold":
                    comparison["Tw_exact"]["limit_K"] = tw["Tw_exact"]["limit_K"] = "1"
                elif change == "temperatures":
                    for field in ("model_C", "reported_C"):
                        shifted = str(Fraction(comparison["Tw_exact"][field]) + 1)
                        comparison["Tw_exact"][field] = tw["Tw_exact"][field] = shifted
                elif change == "gain":
                    comparison["gain_exact"] = "1"
                elif change == "missing_Tw":
                    comparison.pop("Tw_exact")
                    tw.pop("Tw_exact")
                elif change == "missing_Tr":
                    comparison.pop("Tr_exact")
                    tr.pop("Tr_exact")
                elif change == "window_only":
                    comparison.pop("gain_exact")
                    comparison.pop("Tw_exact")
                    tw.pop("Tw_exact")
                    comparison.pop("Tr_exact")
                    tr.pop("Tr_exact")
                    comparison.pop("Tr_candidate_window")
                    tr.pop("Tr_candidate_window")
                elif change == "window_mark":
                    first = comparison["Tw_windows"][0]
                    first["matched"] = not first["matched"]
                else:
                    tr["Tr_exceeded"] = False
                with self.assertRaises(VerificationError):
                    project_actual(mutated, doc)

        legacy = deepcopy(original)
        record = legacy["checks"][I1]
        comparison = record["evidence"]["comparison"]
        comparison.pop("gain_exact")
        for node in ("Tw", "Tr"):
            comparison.pop(f"{node}_exact")
            record["nodes"][node]["evidence"].pop(f"{node}_exact")
        comparison.pop("Tr_candidate_window")
        record["nodes"]["Tr"]["evidence"].pop("Tr_candidate_window")
        for window in comparison["Tw_windows"]:
            window.pop("low_exact_C")
            window.pop("high_exact_C")
        self.assertEqual(project_actual(legacy, doc), valid)

    def test_verification_accepts_feedback_evidence_without_unexecuted_node_residual(self):
        params = dict(Ta=20, Rws=.1, Rsa=.7, Pcu=312.5, Pfe=2, alpha=.004)
        doc = _case(params, Tw=30)
        result = audit(parse_case_doc(doc, "synthetic"), plugins=(), purpose="thermal")
        evidence = _evidence(result)
        comp = evidence["checks"][I1]["evidence"]["comparison"]
        self.assertEqual(comp["gain_exact"], "1")
        self.assertNotIn("Tw_exact", comp)
        self.assertIn("I1_feedback_unstable", project_actual(evidence, doc)["codes"])

    def test_closed_fingerprint_windows_when_binary_projections_tie(self):
        base = dict(Ta=20, Rws=.5, Rsa=2, Pcu=10, Pfe=1, Peddy=1.5, alpha=.004)
        for peddy, expected in ((1.5, True), (nextafter(1.5, -inf), False)):
            with self.subTest(peddy=peddy):
                doc = _case(dict(base, Peddy=peddy), Tw=50.35)
                result = audit(parse_case_doc(doc, "synthetic"), plugins=(), purpose="thermal")
                evidence = _evidence(result)
                comparison = evidence["checks"][I1]["evidence"]["comparison"]
                window = next(row for row in comparison["Tw_windows"]
                              if row["fingerprint"] == "unconverged_cold")
                self.assertEqual(window["high_C"], 50.35)
                self.assertEqual(Fraction(window["high_exact_C"]) >= Fraction("50.35"), expected)
                self.assertIs(window["matched"], expected)
                options = project_actual(evidence, doc)["candidates"]
                self.assertEqual("unconverged_cold" in options, expected)
        for tr, expected in ((51.65, True), (nextafter(51.65, inf), False)):
            detail, _ = _direct(dict(base, Rrs=1), Tw=50, Tr=tr)
            self.assertIs(detail["comparison"]["Tr_candidate_window"]["matched"], expected)
            self.assertEqual("Tr_fingerprint" in detail, expected)

    def test_feedback_equivalence_at_and_around_critical_gain(self):
        common = dict(name="gain", Rsa=.7, P0=312.5, Pfe=2, Ta=20, alpha=.004)
        for rws, divergent in ((nextafter(.1, -inf), False), (.1, True), (nextafter(.1, inf), True)):
            with self.subTest(rws=rws):
                point = Cas(**common, Rws=rws, max_iter=3)
                rotor = Cas3(**common, Rws=rws, max_iter=3, Peddy=1)
                params = dict(Rws=rws, Rsa=.7, Pcu=312.5, Pfe=2, Ta=20, alpha=.004)
                detail, findings = _direct(params, Tw=30)
                self.assertEqual("I1_feedback_unstable" in findings, divergent)
                expected = "thermal_feedback_divergence" if divergent else "iteration_limit"
                for solved in (solve_point(point), solve_three(rotor)):
                    self.assertEqual(solved["reason"], expected)
                    self.assertEqual(solved["gain_exact"], detail["comparison"]["gain_exact"])
                    self.assertIsNotNone(solved["g"])
                self.assertEqual(solve_analytic(point) is None, divergent)
        # 低角点保持稳定，上角点恰为 1 时走既有跨失稳分支。
        box = BoxCas("gain", (.05, .1), (.7, .7), (312.5, 312.5), (2, 2), (20, 20), (.004, .004))
        self.assertEqual(solve_box(box)["reason"], "g_interval_crosses_instability")
        box.Rws = (.1, .1)
        result = solve_box(box)
        self.assertEqual((result["reason"], result["g_lo_exact"]), ("thermal_feedback_divergence", "1"))

    def test_box_monotonicity_uses_separate_loss_terms(self):
        box = BoxCas("numerator", (1, 1), (1, 1), (0, 0), (.1, .1),
                     (-.3, -.3), (.004, .004), Tref=0, Peddy=.2)
        self.assertEqual(solve_box(box)["N_lo_exact"], "0")
        box.Ta = (nextafter(-.3, -inf), -.3)
        result = solve_box(box)
        self.assertEqual(result["reason"], "monotonicity_precondition_failed")
        self.assertLess(Fraction(result["N_lo_exact"]), 0)

    def test_i3_closed_set_and_nonnegative_domain(self):
        for ts, intersects in ((nextafter(48.52, -inf), True), (48.52, True), (nextafter(48.52, inf), False)):
            first = dict(Ta=20, Ts=30.74, Tw=40.74, Pcu=25, Ptot=50)
            second = dict(Ta=20, Ts=ts, Tw=68.52, Pcu=50, Ptot=100)
            record, findings = audit_multipoint_consistency([first, second])
            summary = record["Rsa_summary"]
            low, high = map(Fraction, summary["intersection_bounds_exact"])
            self.assertEqual(high, Fraction("12.74") / 49)
            self.assertEqual(low, (Fraction(str(ts)) - 22) / 102)
            self.assertIs(summary["set_intersection_non_empty"], intersects)
            self.assertEqual("I3_rsa_non_constant" in {f.code for f in findings}, not intersects)
            json.dumps(record, allow_nan=False)

        for tw, passed in ((nextafter(-4.98, -inf), False), (-4.98, True), (nextafter(-4.98, inf), True)):
            point = dict(Ta=-5, Ts=-2.98, Tw=tw, Pcu=1, Ptot=2)
            record, _ = audit_multipoint_consistency([point, point])
            self.assertEqual("Rws_summary" in record, passed)
            if passed:
                self.assertIsNone(record["points"][0]["Rws_KpW"])
                self.assertEqual(record["points"][0]["Tw_minus_Ts_K"], float(Fraction(str(tw)) - Fraction("-2.98")))
                if tw == -4.98:
                    self.assertEqual(record["points"][0]["Rws_interval_exact_KpW"], ["0", "0"])
            else:
                self.assertEqual(record["skipped_branches"]["nodes"]["reason"], "empty_physical_interval")

        record, _ = audit_multipoint_consistency([dict(R=19, x=1), dict(R=21, x=2)])
        self.assertEqual(record["resistance_series"]["intersection_bounds_exact"], ["399/20", "399/20"])
        self.assertTrue(record["resistance_series"]["set_intersection_non_empty"])

    def test_i4_parallel_threshold_remains_strict_on_both_sides(self):
        for edge, outside in ((.995, -inf), (1.005, inf)):
            for claimed, exceeds in ((nextafter(edge, -outside), False), (edge, False),
                                     (nextafter(edge, outside), True)):
                with self.subTest(claimed=claimed):
                    out, findings = audit_topology_reduction(dict(Req_w=.5, Req_sr=2, Rfc=2, claimed_Rsa=claimed))
                    comp = out["comparison"]["Rsa_KpW"]
                    self.assertEqual(out["comparison"]["Rsa_parallel_exact_KpW"], "1")
                    self.assertEqual(comp["difference_exact"], str(abs(Fraction(str(claimed)) - 1)))
                    self.assertIs(comp["exceeds_threshold"], exceeds)
                    self.assertEqual("I4_topology_reduction_mismatch" in {f.code for f in findings}, exceeds)

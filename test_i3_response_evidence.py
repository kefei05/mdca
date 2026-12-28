"""逐对核对 I3 原始工况顺序、温度方向和既有损耗依据。"""

from copy import deepcopy
import math
import unittest

from mdca import audit, parse_case_doc
from mdca.inverter import audit_multipoint_consistency

from test_audit_p0 import thermal_case


_CHECK = "I3_multipoint_consistency"
_RESPONSE = "I3_non_monotonic_response"


def _point(ta, ts, tw, pcu, ptot):
    return {"Ta": ta, "Ts": ts, "Tw": tw, "Pcu": pcu, "Ptot": ptot}


class I3ResponseEvidenceTests(unittest.TestCase):
    def test_original_direction_and_constant_resistances_at_different_losses(self):
        forward = [_point(20, 40, 45, 20, 40), _point(30, 34, 35, 4, 8)]
        for points, above in ((forward, True), (forward[::-1], False)):
            with self.subTest(forward=above):
                out, findings = audit_multipoint_consistency(points)
                self.assertEqual([row["Ta_C"] for row in out["points"]], [row["Ta"] for row in points])
                self.assertEqual([(row["Rws_KpW"], row["Rsa_KpW"]) for row in out["points"]],
                                 [(0.25, 0.5), (0.25, 0.5)])
                self.assertTrue(out["Rws_summary"]["set_intersection_non_empty"])
                self.assertTrue(out["Rsa_summary"]["set_intersection_non_empty"])
                self.assertIs(out["non_monotonic_temperature_response"], above)
                self.assertEqual(out["temperature_response"], {
                    "order": "submitted_adjacent",
                    "pairs": [{"point_indices": [0, 1], "Ta_increased": above,
                               "decreased_temperatures": ["Tw", "Ts"] if above else [],
                               "Pcu_changed": True, "effective_total_loss_changed": True,
                               "matches_check": above}],
                })
                if above:
                    finding, = findings
                    self.assertEqual((finding.code, finding.severity, finding.params),
                                     (_RESPONSE, "REVIEW", ("Ta", "Tw", "Ts")))
                    self.assertEqual(finding.detail, {
                        "Ta_series": [20, 30], "Tw_series": [45, 35], "matched_point_pairs": [[0, 1]],
                    })
                    self.assertIn("Ta 为唯一热沉温度", finding.message)
                    self.assertIn("热源、热阻与其余边界条件固定时有 ∂T/∂Ta = 1", finding.message)
                    self.assertIn("热源发生变化时", finding.message)
                    self.assertIn("独立核对其他冷却边界", finding.message)
                    self.assertNotIn("无法在此区间外推", finding.message)
                else:
                    self.assertEqual(findings, [])

    def test_same_losses_do_not_imply_same_cooling_and_equal_ambient_is_not_rising(self):
        first = _point(20, 40, 45, 20, 40)
        for ambient, matches in ((30, True), (20, False)):
            with self.subTest(ambient=ambient):
                out, findings = audit_multipoint_consistency([first, _point(ambient, 39, 46, 20, 40)])
                pair, = out["temperature_response"]["pairs"]
                self.assertIs(pair["Ta_increased"], matches)
                self.assertEqual(pair["decreased_temperatures"], ["Ts"])
                self.assertIs(pair["Pcu_changed"], False)
                self.assertIs(pair["effective_total_loss_changed"], False)
                self.assertIs(pair["matches_check"], matches)
                self.assertEqual(_RESPONSE in [finding.code for finding in findings], matches)
                for finding in findings:
                    if finding.code == "I3_rsa_non_constant":
                        self.assertIn("points", finding.detail)
                        self.assertNotIn("temperature_response", finding.detail)

    def test_exact_effective_total_across_explicit_and_component_losses(self):
        points = [_point(20, 40, 45, 1, 1.3),
                  {**_point(25, 45, 50, 1, None), "Pfe": 0.1, "Peddy": 0.2},
                  {**_point(30, 50, 55, 1, None), "Pfe": 0.1, "Peddy": math.nextafter(0.2, math.inf)}]
        out, _ = audit_multipoint_consistency(points)
        pairs = out["temperature_response"]["pairs"]
        self.assertEqual([row["point_indices"] for row in pairs], [[0, 1], [1, 2]])
        self.assertEqual([row["effective_total_loss_changed"] for row in pairs], [False, True])
        self.assertTrue(all(row["Pcu_changed"] is False and row["matches_check"] is False for row in pairs))
        totals = [row["loss_basis"]["Rsa"] for row in out["points"]]
        self.assertEqual([row["source"] for row in totals], ["Ptot", "components", "components"])
        self.assertEqual([row["denominator_exact_W"] for row in totals],
                         ["13/10", "13/10", "32500000000000001/25000000000000000"])

    def test_adjacent_temperature_and_copper_values_are_not_rounded_before_comparison(self):
        first = _point(20, 40, 45, 20, 40)
        second = _point(math.nextafter(20, math.inf), math.nextafter(40, -math.inf),
                        45, math.nextafter(20, math.inf), 40)
        out, findings = audit_multipoint_consistency([first, second])
        pair, = out["temperature_response"]["pairs"]
        self.assertTrue(pair["Ta_increased"])
        self.assertEqual(pair["decreased_temperatures"], ["Ts"])
        self.assertTrue(pair["Pcu_changed"])
        self.assertFalse(pair["effective_total_loss_changed"])
        self.assertTrue(pair["matches_check"])
        self.assertEqual([finding.code for finding in findings], [_RESPONSE])

    def test_direct_numeric_text_uses_the_same_temperature_comparison(self):
        cases = (("99", "100", False), ("100", "99", True),
                 (99, "100", False), ("100", 99.0, True))
        for before, after, decreases in cases:
            with self.subTest(before=before, after=after):
                raw = [_point(20, before, 105, 4, 8), _point(21, after, 105, 4, 8)]
                numeric = [_point(20, float(before), 105, 4, 8), _point(21, float(after), 105, 4, 8)]
                out, findings = audit_multipoint_consistency(raw)
                expected_out, expected_findings = audit_multipoint_consistency(numeric)
                self.assertEqual(out, expected_out)
                self.assertEqual(findings, expected_findings)
                self.assertEqual([row["Ts_C"] for row in out["points"]], [float(before), float(after)])
                pair, = out["temperature_response"]["pairs"]
                self.assertEqual(pair["decreased_temperatures"], ["Ts"] if decreases else [])
                self.assertIs(pair["matches_check"], decreases)
                self.assertEqual(_RESPONSE in [finding.code for finding in findings], decreases)

    def test_missing_middle_point_stops_node_evidence_and_keeps_residual_branch(self):
        points = [_point(20, 40, 45, 20, 40), {"Ta": 25, "Tw": 40, "Pcu": 10, "Ptot": 20},
                  _point(30, 34, 35, 4, 8)]
        for point in points:
            point.update(Tw_calc=40, Tw_exp=41)
        out, findings = audit_multipoint_consistency(points, tw_limit_C=100)
        self.assertEqual(out["checks_run"], ["residuals"])
        self.assertEqual(out["point_count"], 3)
        self.assertEqual([row["index"] for row in out["model_vs_reference"]["rows"]], [0, 1, 2])
        self.assertEqual([(row["index"], row["field"]) for row in out["skipped_branches"]["nodes"]["inputs"]],
                         [(1, "Ts")])
        self.assertNotIn("temperature_response", out)
        self.assertNotIn("non_monotonic_temperature_response", out)
        self.assertEqual(findings, [])

    def test_report_evidence_and_legacy_status_in_a_and_b(self):
        raw = thermal_case()
        raw["calibration"] = {"source_type": "simulation_hifi", "delta_cal_K": 0}
        raw["operating_points"] = [_point(20, 40, 45, 20, 40), _point(30, 34, 35, 4, 8)]
        saved = deepcopy(raw)
        expected, _ = audit_multipoint_consistency(raw["operating_points"])
        for plugins, legacy in (((), "AUDIT_REVIEW"), (("thermal",), "POINT_PASS")):
            with self.subTest(plugins=plugins):
                report = audit(parse_case_doc(raw, "synthetic-i3-response"), plugins=plugins, purpose="thermal")
                engineering = report["engineering_audit"]
                self.assertEqual(report["audit"]["overall_status"], legacy)
                self.assertEqual(engineering["status"], "INCOMPLETE")
                self.assertEqual(engineering["original_input"], saved)
                check, = (row for row in engineering["checks"] if row["check"] == _CHECK)
                self.assertEqual(check["finding_codes"], [_RESPONSE])
                self.assertEqual(check["evidence"]["temperature_response"], expected["temperature_response"])
                finding, = (row for row in report["consistency"]["issues"] if row["code"] == _RESPONSE)
                self.assertEqual(finding["detail"]["matched_point_pairs"], [[0, 1]])
                self.assertEqual(raw, saved)


if __name__ == "__main__":
    unittest.main()

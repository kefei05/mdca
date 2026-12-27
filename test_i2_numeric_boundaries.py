"""I2 隐含热阻和既有冷却倍数的独立数值边界回归。"""
from fractions import Fraction
import json
from math import inf, nextafter
import unittest

from mdca import audit, parse_case_doc
from mdca.audit_result import read_audit_cases
from mdca.inverter import audit_thermal_kcl_and_inversion
from mdca.locate import explain


I2 = "I2_implied_resistance"
MISMATCH = "I2_cooling_regime_mismatch"


def _direct(params, *, cooling_type="natural", **reported):
    result, findings = audit_thermal_kcl_and_inversion(
        params, reported, {"cooling_type": cooling_type}, skip_i1=True)
    return result["I2_implied"], {item.code for item in findings}


def _case(params, **reported):
    units = {"Rsa": "K/W", "Ta": "C", "Tref": "C", "A_case": "m2"}
    rows = {key: {"value": value, "unit": units.get(key, "W"), "verified": True}
            for key, value in params.items()}
    rows["Pcu"]["palette"] = {"temp_basis": "20C"}
    return dict(schema="1.0", case_id="i2-boundary", source_type="human", params=rows,
                meta={"cooling_type": "natural"}, reported=reported)


class I2NumericBoundariesTest(unittest.TestCase):
    def test_j25_projection_and_explain_retain_the_small_positive_excess(self):
        base = dict(Ta=7, Pcu=3, Pfe=2, Rsa=2)
        for area, outside in ((.03819709702062643, True),
                              (nextafter(.03819709702062643, inf), False)):
            with self.subTest(area=area):
                doc = _case(dict(base, A_case=area), Tw=20)
                report = audit(parse_case_doc(doc, "synthetic"), plugins=(), purpose="thermal")
                entry = next(read_audit_cases(report))
                detail = explain(entry, I2)
                evidence = detail["check"]["evidence"]
                cooling = detail["comparison"]["cooling"]
                self.assertEqual(cooling["Rsa_source"], "declared_Rsa")
                multiplier = 1 / (2 * Fraction(str(area)) * Fraction("5.95"))
                self.assertEqual(cooling["exact"]["multiplier"], str(multiplier))
                self.assertEqual(cooling["exact"]["R0_natural_KpW"], str(Fraction(".167") / Fraction(str(area))))
                self.assertEqual(evidence["multiplier_vs_natural_convection"], 2.2)
                self.assertEqual(MISMATCH in detail["check"]["finding_codes"], outside)
                self.assertIs(cooling["range"]["within"], not outside)
                self.assertEqual(cooling["range"]["upper_exact"], "11/5")
                self.assertEqual(cooling["range"]["operator"], "<=")
                if outside:
                    finding, = [item for item in report["validation"]["issues"] if item["code"] == MISMATCH]
                    self.assertIn("2.2×", finding["message"])
                    self.assertIn("倍率按一位小数展示，原始倍率高于参考上界 2.2×", finding["message"])
                    self.assertIn("comparison.cooling.exact.multiplier", finding["message"])
                    self.assertIn("comparison.cooling.range", finding["message"])
                json.dumps(detail, allow_nan=False)

    def test_cooling_uses_inferred_resistance_even_when_the_display_is_zero(self):
        common = dict(Ta=7, Pcu=3, Pfe=2, Rsa=2, A_case=1.5e6)
        for ts in (7.000001, 16.99999, 17.00001):
            detail, findings = _direct(common, Tw=20, Ts=ts)
            cooling = detail["comparison"]["cooling"]
            inferred = (Fraction(str(ts)) - 7) / 5
            multiplier = 1 / (inferred * Fraction("1500000") * Fraction("5.95"))
            self.assertEqual(cooling["Rsa_source"], "Ts_inversion")
            self.assertEqual(cooling["exact"]["Rsa_KpW"], str(inferred))
            self.assertEqual(cooling["exact"]["multiplier"], str(multiplier))
            self.assertEqual(MISMATCH in findings, not (Fraction(".5") <= multiplier <= Fraction("2.2")))
            self.assertEqual(detail["Rsa_implied_KpW"], round(float(inferred), 5))
        detail, findings = _direct(common, Tw=20, Ts=7)
        self.assertNotIn("cooling", detail["comparison"])
        self.assertIn("I2_negative_implied_R", findings)

    def test_closed_natural_cooling_band_at_exactly_representable_boundaries(self):
        # Ts-Ta=1 K。损耗 119 或 1309 W 时可选面积让两个倍率恰为 1/2 和 11/5。
        for loss, area, boundary, outward in ((119, 40, Fraction(1, 2), inf),
                                               (1309, 100, Fraction(11, 5), -inf)):
            for value, outside in ((nextafter(area, -outward), False),
                                   (area, False), (nextafter(area, outward), True)):
                with self.subTest(area=value, boundary=boundary):
                    params = dict(Ta=7, Pcu=1, Pfe=loss - 1, A_case=value)
                    result, findings = audit_thermal_kcl_and_inversion(
                        params, {"Tw": 20, "Ts": 8}, {"cooling_type": "natural"}, skip_i1=True)
                    comparison = result["I2_implied"]["comparison"]["cooling"]
                    multiplier = Fraction(comparison["exact"]["multiplier"])
                    if value == area:
                        self.assertEqual(multiplier, boundary)
                    messages = [finding.message for finding in findings if finding.code == MISMATCH]
                    self.assertEqual(bool(messages), outside)
                    self.assertIs(comparison["range"]["within"], not outside)
                    if outside:
                        boundary_display = f"{float(boundary):.1f}×"
                        self.assertEqual(f"{comparison['multiplier']:.1f}×", boundary_display)
                        if outward == inf:
                            self.assertLess(multiplier, boundary)
                            self.assertIn(f"原始倍率低于参考下界 {boundary_display}", messages[0])
                        else:
                            self.assertGreater(multiplier, boundary)
                            self.assertIn(f"原始倍率高于参考上界 {boundary_display}", messages[0])
                        self.assertIn("倍率按一位小数展示", messages[0])
                        self.assertIn("comparison.cooling.exact.multiplier", messages[0])
                        self.assertIn("comparison.cooling.range", messages[0])

    def test_cooling_message_away_from_display_boundary_is_unchanged(self):
        _, findings = audit_thermal_kcl_and_inversion(
            dict(Ta=7, Pcu=3, Pfe=2, Rsa=2, A_case=.01), {"Tw": 20},
            {"cooling_type": "natural"}, skip_i1=True)
        finding, = [item for item in findings if item.code == MISMATCH]
        self.assertEqual(finding.message,
                         "隐含机壳换热系数 h_eff=50.0 W/(m²·K)（为 Boglietti 自然对流基准 "
                         "5.95 的 8.4×），超出所声明冷却方式 'natural' 的参考量级 [0.5, 2.2]×")

    def test_given_rsa_crosses_the_zero_heat_resistance_boundary(self):
        for tw, nonpositive in ((nextafter(.3, -inf), True), (.3, True), (nextafter(.3, inf), False)):
            with self.subTest(tw=tw):
                params = dict(Ta=0, Pcu=1, Pfe=2, Tref=tw, Rsa=.1)
                detail, findings = _direct(params, Tw=tw)
                comp = detail["comparison"]
                expected = Fraction(str(tw)) - Fraction(".3")
                self.assertEqual(comp["exact"]["Rws_given_Rsa"], str(expected))
                self.assertEqual(comp["exact"]["Ts_from_Rsa"], "3/10")
                self.assertEqual(comp["operator"], "<=")
                self.assertIs(comp["nonpositive"]["Rws_given_Rsa"], nonpositive)
                self.assertEqual("I2_negative_implied_Rws" in findings, nonpositive)
                self.assertEqual(detail["Rws_implied_given_Rsa_KpW"], 0.0)

    def test_hot_copper_and_node_resistances_respect_strict_positivity(self):
        for tw, nonpositive in ((nextafter(10, -inf), True), (10, True), (nextafter(10, inf), False)):
            detail, findings = _direct(dict(Ta=0, Tref=20, Pcu=2.5, Pfe=1, alpha=.1), Tw=tw)
            self.assertIs(detail["comparison"]["nonpositive"]["Pcu_W"], nonpositive)
            self.assertEqual("I2_non_positive_temp_rise" in findings, nonpositive)
        params = dict(Ta=7, Pcu=3, Pfe=2, Peddy=1)
        detail, findings = _direct(params, Tw=20, Ts=20, Tr=20)
        comparison = detail["comparison"]
        self.assertTrue(comparison["nonpositive"]["Rws"])
        self.assertTrue(comparison["nonpositive"]["Rrs"])
        self.assertEqual(comparison["exact"]["Rws"], "0")
        self.assertEqual(comparison["exact"]["Rrs"], "0")
        self.assertTrue({"I2_negative_implied_R", "I2_negative_implied_Rrs"} <= findings)

    def test_missing_cooling_type_remains_reference_evidence(self):
        detail, findings = _direct(dict(Ta=7, Pcu=3, Pfe=2, Rsa=2, A_case=.1), Tw=20, cooling_type=None)
        cooling = detail["comparison"]["cooling"]
        self.assertEqual(cooling["exact"]["R0_coefficient"], "167/1000")
        self.assertEqual(cooling["exact"]["H0_W_m2K"], "119/20")
        self.assertIsNone(cooling["range"])
        self.assertIn("I2_boglietti_cooling_ref", findings)
        self.assertNotIn(MISMATCH, findings)

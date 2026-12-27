"""手算核对电磁、热平衡、工程判定和回读证据之间的边界。"""
from copy import deepcopy
from fractions import Fraction
import json
import math
import unittest

from mdca import audit, grading, parse_case_doc
from mdca.engineering_display import thermal_interval_lines
from mdca.query_bundle import build_query_bundle
from test_cross_formula import motor


C2A = "C2a_copper_loss_ohm"
C3A = "C3a_mech_power"
C3B = "C3b_efficiency_closure"
I1 = "I1_thermal_kcl"
I2 = "I2_implied_resistance"
I3 = "I3_multipoint_consistency"
COPPER_MISMATCH = "C2_copper_loss_mismatch"
EFFICIENCY_MISMATCH = "C3_efficiency_mismatch"
INTERVAL_GAP = "thermal_interval_uncovered"
LIMIT_BASIS = "winding_temperature_type_mismatch"


def _param(value, unit, **palette):
    return {"value": value, "unit": unit, "verified": True, "palette": palette}


def _calibrated_motor(case_id):
    doc = motor()
    doc["case_id"] = case_id
    doc["calibration"] = {"source_type": "simulation_hifi", "delta_cal_K": 0}
    return doc


class CrossFormulaExtension(unittest.TestCase):
    def _audit_and_read_back(self, doc, plugins):
        original = deepcopy(doc)
        case = parse_case_doc(doc, "synthetic-cross-formula")
        self.assertFalse(case.contract_errors)
        report = audit(case, plugins=plugins, purpose="thermal")
        self.assertEqual(doc, original)
        archive = json.dumps(report, allow_nan=False)
        restored = json.loads(archive)
        item, = build_query_bundle(restored)["cases"]
        self.assertEqual(json.dumps(restored, allow_nan=False), archive)
        engineering = restored["engineering_audit"]
        self.assertEqual(engineering["original_input"], original)
        self.assertEqual(item["locate"]["inputs"], original)
        self.assertEqual(item["locate"]["status"], engineering["status"])
        self.assertEqual(item["locate"]["legacy_status"], restored["audit"]["overall_status"])
        self.assertEqual(item["locate"]["coverage"], engineering["coverage"])
        return restored, item

    def _check(self, report, item, check_id, expected="EXECUTED"):
        record, = (check for check in report["engineering_audit"]["checks"] if check["check"] == check_id)
        self.assertEqual(record["status"], expected)
        self.assertEqual(item["explain"][check_id]["check"], record)
        return record

    def _required_thermal_checks(self, report):
        coverage = report["engineering_audit"]["coverage"]
        self.assertEqual((coverage["required_executed"], coverage["required_total"]), (2, 2))
        self.assertCountEqual(coverage["required_fully_executed"], [I1, I2])
        self.assertEqual(coverage["required_unreviewed"], [])

    def test_peak_copper_reference_does_not_replace_reported_heat_loss(self):
        # 对 1 A 正弦峰值，I_rms² = 1/2 A²，0.25 Ω 下三相参考铜耗为 3/8 W。
        current_squared = Fraction(1, 2)
        reference_loss = 3 * current_squared * Fraction(1, 4)
        for copper_loss, engineering_status in ((reference_loss, "PASS"), (2 * reference_loss, "BLOCK")):
            for plugins in ((), ("thermal",)):
                with self.subTest(copper_loss=str(copper_loss), plugins=plugins):
                    doc = _calibrated_motor("synthetic-cross-peak")
                    del doc["params"]["I_rms"]
                    doc["params"].update(I_peak=_param(1, "A"), Ta=_param(20, "C"),
                                         Pcu=_param(float(copper_loss), "W", temp_basis="20C"))
                    # Rws+Rsa=3，2 W 铁损经 Rsa=2。按申报损耗消元得到绕组温升。
                    rise = (4 + 3 * copper_loss) / (1 - 3 * copper_loss / 250)
                    winding = 20 + rise
                    hot_loss = copper_loss * (1 + rise / 250)
                    doc["reported"]["Tw"] = float(winding)

                    report, item = self._audit_and_read_back(doc, plugins)
                    self._required_thermal_checks(report)
                    engineering = report["engineering_audit"]
                    self.assertEqual(engineering["status"], engineering_status)
                    blocked = engineering_status == "BLOCK"
                    self.assertEqual(report["audit"]["overall_status"],
                                     "POINT_PASS" if plugins else "AUDIT_BLOCKED" if blocked else "AUDIT_PASS")
                    copper = self._check(report, item, C2A)
                    evidence = copper["evidence"]
                    self.assertEqual(evidence["comparison"]["reference"], float(reference_loss))
                    self.assertEqual(evidence["comparison"]["reported"], float(copper_loss))
                    source = evidence["current_input"]
                    self.assertEqual((source["field"], source["path"], source["value_A"]),
                                     ("I_peak", "params.I_peak", 1))
                    self.assertEqual(source["rms_squared_exact_A2"], str(current_squared))
                    self.assertEqual((source["basis"], source["conversion"], source["waveform_assumption"]),
                                     ("peak", "sinusoidal_peak_to_rms", "sinusoidal"))
                    self.assertEqual(copper["finding_codes"], [COPPER_MISMATCH] if blocked else [])
                    first = self._check(report, item, I1)["evidence"]["comparison"]
                    second = self._check(report, item, I2)["evidence"]["comparison"]
                    self.assertAlmostEqual(first["Tw_model_C"], float(winding), places=11)
                    self.assertAlmostEqual(first["Tw_residual_K"], 0, places=11)
                    self.assertAlmostEqual(second["Pcu_W"], float(hot_loss), places=11)
                    self.assertEqual(item["locate"]["inputs"]["params"]["I_peak"]["value"], 1)
                    self.assertNotIn("I_rms", item["locate"]["inputs"]["params"])

                    locations = [finding for finding in item["locate"]["findings"]
                                 if finding["code"] == COPPER_MISMATCH]
                    if blocked:
                        located, = locations
                        explained, = item["explain"][C2A]["findings"]
                        self.assertIn(COPPER_MISMATCH, engineering["status_reasons"])
                        self.assertEqual(located["severity"], "BLOCK")
                        self.assertEqual(located["params"], ["Pcu", "I_peak", "R_phase"])
                        self.assertEqual(located["detail"]["current_input"]["path"], "params.I_peak")
                        self.assertEqual(explained["params"], located["params"])
                    else:
                        self.assertEqual(locations, [])

    def test_system_total_loss_does_not_replace_per_point_denominators(self):
        # 轴端 300 W，效率用系统总损耗。I3 第一工况按 2 W 铜耗、5 W 申报总耗反推。
        # 第二工况按 4 W 铜耗和 4+4=8 W 局部损耗反推。两点的分母与热阻分别核算。
        power = 300
        reported_efficiency = Fraction(100 * power, power + 30)
        expected_points = ((2, 5, Fraction(2, 2), Fraction(5, 5)),
                           (4, 8, Fraction(6, 4), Fraction(10, 8)))
        for declared_loss, engineering_status in ((30, "PASS"), (35, "BLOCK")):
            for plugins in ((), ("thermal",)):
                with self.subTest(declared_loss=declared_loss, plugins=plugins):
                    doc = _calibrated_motor("synthetic-cross-loss")
                    doc["params"].update(P_out=_param(power, "W"), P_loss=_param(declared_loss, "W"),
                                         eta=_param(float(reported_efficiency), "%"),
                                         T_out=_param(power / math.tau, "N.m"))
                    doc["operating_points"] = [
                        {"Ta": 20, "Ts": 25, "Tw": 27, "Pcu": 2, "Ptot": 5},
                        {"Ta": 21, "Ts": 31, "Tw": 37, "Pcu": 4, "Pfe": 4, "Ptot": None},
                    ]
                    report, item = self._audit_and_read_back(doc, plugins)
                    self._required_thermal_checks(report)
                    engineering = report["engineering_audit"]
                    self.assertEqual(engineering["status"], engineering_status)
                    blocked = engineering_status == "BLOCK"
                    self.assertEqual(report["audit"]["overall_status"],
                                     "POINT_PASS" if plugins else "AUDIT_BLOCKED" if blocked else "AUDIT_PASS")
                    shaft = self._check(report, item, C3A)
                    self.assertAlmostEqual(shaft["evidence"]["comparison"]["reference"], power, places=10)
                    self.assertEqual(shaft["finding_codes"], [])
                    efficiency = self._check(report, item, C3B)
                    expected_efficiency = Fraction(100 * power, power + declared_loss)
                    self.assertAlmostEqual(efficiency["evidence"]["comparison"]["reference"],
                                           float(expected_efficiency), places=11)
                    self.assertEqual(efficiency["finding_codes"], [EFFICIENCY_MISMATCH] if blocked else [])
                    points = self._check(report, item, I3)["evidence"]["points"]
                    self.assertEqual([point["index"] for point in points], [0, 1])
                    for index, (saved, expected) in enumerate(zip(points, expected_points)):
                        with self.subTest(point=index):
                            local_copper, local_total, rws, rsa = expected
                            self.assertEqual((saved["Rws_KpW"], saved["Rsa_KpW"]), (rws, rsa))
                            rw, ra = saved["loss_basis"]["Rws"], saved["loss_basis"]["Rsa"]
                            self.assertEqual((rw["denominator_exact_W"], ra["denominator_exact_W"]),
                                             (str(local_copper), str(local_total)))
                            self.assertEqual(rw["inputs"], [
                                {"path": f"operating_points[{index}].Pcu", "source": "declared",
                                 "value_W": local_copper},
                            ])
                    explicit, fallback = (point["loss_basis"]["Rsa"] for point in points)
                    self.assertEqual(explicit["source"], "Ptot")
                    self.assertEqual(explicit["inputs"], [
                        {"path": "operating_points[0].Ptot", "source": "declared", "value_W": 5},
                    ])
                    self.assertEqual(fallback["source"], "components")
                    self.assertEqual(fallback["Ptot_fallback"], {"path": "operating_points[1].Ptot", "reason": "null"})
                    self.assertEqual([(row["path"], row["source"], row["value_W"]) for row in fallback["inputs"]],
                                     [("operating_points[1].Pcu", "declared", 4),
                                      ("operating_points[1].Pfe", "declared", 4),
                                      ("operating_points[1].Peddy", "default_missing", 0)])
                    self.assertEqual(item["explain"][C3B]["inputs"]["params"]["P_loss"]["value"], declared_loss)
                    locations = [finding for finding in item["locate"]["findings"]
                                 if finding["code"] == EFFICIENCY_MISMATCH]
                    if blocked:
                        located, = locations
                        self.assertIn(EFFICIENCY_MISMATCH, engineering["status_reasons"])
                        self.assertEqual(located["severity"], "BLOCK")
                        self.assertIn("P_loss", efficiency["depends_on"])
                        self.assertEqual(located["detail"]["P_loss_W"], declared_loss)
                        self.assertEqual(located["comparison"], efficiency["evidence"]["comparison"])
                    else:
                        self.assertEqual(locations, [])

    def test_rotor_point_coverage_and_winding_limit_basis_survive_reload(self):
        # 3 W 参考铜损带来 9/250 的绕组反馈，2 W 铁损和 1 W 涡流经 Rsa。
        winding = [20 + Fraction(ta - 20 + 15, 1) / (1 - Fraction(9, 250)) for ta in (20, 32)]
        rotor = [ta + 2 * (3 * (1 + (tw - 20) / 250) + 3) + 3 for ta, tw in zip((20, 32), winding)]
        self.assertLess(rotor[0], 42)
        self.assertGreater(rotor[1], 42)
        template = _calibrated_motor("synthetic-cross-temperature")
        template["params"].update(Peddy=_param(1, "W"), Rrs=_param(3, "K/W"))
        template["limits"].update(Tw_max=85, Tr_max=42, temperature_type="mean")

        # 同一个工况改单点输入可验证真实高端转子风险，并提供标称通过对照。
        for ta, tw, tr, expected_status in zip((20, 32), winding, rotor, ("PASS", "BLOCK")):
            with self.subTest(ambient=ta):
                doc = deepcopy(template)
                doc["params"]["Ta"] = _param(ta, "C")
                doc["reported"]["Tw"] = _param(float(tw), "C", temp_basis="mean")
                report, _ = self._audit_and_read_back(doc, ("thermal",))
                result = report["engineering_audit"]
                self.assertEqual(result["status"], expected_status)
                self.assertEqual(result["thermal_interval_coverage"]["status"], "POINT_ONLY")
                self.assertEqual(report["temperature"]["rotor_point_C"], round(float(tr), 3))
                self.assertEqual("rotor_over_magnet_limit" in report["verdict_point"]["reasons"], ta == 32)

        for basis, rotor_limit, expected_status, expected_legacy, expected_reasons, expected_pending in (
                ("mean", 42, "INCOMPLETE", "POINT_PASS", [INTERVAL_GAP], [INTERVAL_GAP]),
                ("hotspot", 42, "INCOMPLETE", "POINT_PASS", [INTERVAL_GAP, LIMIT_BASIS], [INTERVAL_GAP, LIMIT_BASIS]),
                ("hotspot", 35, "BLOCK", "MODEL_FAIL", ["MODEL_FAIL", LIMIT_BASIS], [INTERVAL_GAP, LIMIT_BASIS])):
            with self.subTest(limit_basis=basis, rotor_limit=rotor_limit):
                doc = deepcopy(template)
                doc["params"]["Ta"] = dict(_param(20, "C"), interval=[20, 32])
                doc["reported"]["Tw"] = _param(float(winding[0]), "C", temp_basis="mean")
                doc["limits"].update(Tw_max=85, Tr_max=rotor_limit, temperature_type=basis)
                report, item = self._audit_and_read_back(doc, ("thermal",))
                self._required_thermal_checks(report)
                self._check(report, item, I1)
                self._check(report, item, I2)
                result = report["engineering_audit"]
                self.assertEqual(result["status"], expected_status)
                self.assertEqual(report["audit"]["overall_status"], expected_legacy)
                self.assertCountEqual(result["evidence"]["unresolved"], expected_pending)
                self.assertCountEqual(item["locate"]["status_reasons"], expected_reasons)

                scope = result["thermal_interval_coverage"]
                self.assertEqual((scope["status"], scope["reason"]), ("INCOMPLETE", INTERVAL_GAP))
                self.assertEqual((scope["expanded_axes"], scope["uncovered_axes"]), (["Ta"], ["Ta"]))
                axis = scope["axes"]["Ta"]
                self.assertEqual((axis["declared_interval"], axis["effective_interval"]), ([20, 32], [20, 32]))
                self.assertEqual((axis["status"], axis["reason"]), ("PARTIAL", "rotor_point_only"))
                self.assertEqual(axis["temperatures"], ["Tw", "Tr"])
                self.assertEqual((axis["covered_temperatures"], axis["uncovered_temperatures"]), (["Tw"], ["Tr"]))
                self.assertEqual(scope["winding"]["status"], "INTERVAL")
                self.assertEqual(scope["rotor"], {"status": "POINT_ONLY", "point_C": round(float(rotor[0]), 3)})
                temperatures = report["temperature"]
                self.assertEqual(temperatures["rotor_point_C"], round(float(rotor[0]), 3))
                precision = temperatures["winding_precision"]["interval"]
                raw_bounds = precision["corrected_C"]
                equilibrium = precision["equilibrium"]
                exact_bounds = [str(tw) for tw in winding]
                self.assertEqual(equilibrium["uncorrected_exact_C"], exact_bounds)
                self.assertEqual(equilibrium["corrected_exact_C"], exact_bounds)
                self.assertEqual(equilibrium["limit_exact_C"], "85")
                self.assertEqual(scope["winding"]["compared_interval_C"], raw_bounds)
                self.assertEqual(scope["winding"]["comparison_basis"], "thermal_equilibrium_v1")
                self.assertEqual(scope["winding"]["corrected_point_exact_C"], str(winding[0]))
                self.assertEqual(scope["winding"]["corrected_interval_exact_C"], exact_bounds)
                self.assertEqual(temperatures["winding_corrected_interval_C"], [round(float(tw), 3) for tw in winding])
                self.assertEqual(report["verdict_box"]["status"], "BOX_PASS")
                for index, end in enumerate(("lo", "hi")):
                    error = report["box_coupling"][f"error_bound_{end}_K"]
                    expected = float(winding[index])
                    self.assertGreaterEqual(error, 0)
                    self.assertLessEqual(abs(raw_bounds[index] - expected), error + math.ulp(expected))

                interval_text = " ".join(thermal_interval_lines(result))
                features = grading.grade(report)["features"]
                if basis == "hotspot":
                    self.assertIn("定点复算区间", interval_text)
                    self.assertIn("限值比较停用", interval_text)
                    self.assertNotIn("定点判定区间", interval_text)
                    comparison = result["thermal_limit_comparison"]
                    self.assertEqual((comparison["status"], comparison["reason"]), ("UNAVAILABLE", LIMIT_BASIS))
                    self.assertEqual(comparison["winding"],
                                     [{"path": "reported.Tw.palette.temp_basis", "temperature_type": "mean"}])
                    self.assertEqual(comparison["limit"],
                                     {"path": "limits.temperature_type", "temperature_type": "hotspot"})
                    self.assertEqual(features["margin_source"], LIMIT_BASIS)
                    for field in ("margin_K", "margin_unrounded_K", "distance_to_limit_K", "distance_to_limit_unrounded_K"):
                        self.assertIsNone(features[field])
                    self.assertIsNone(precision["margin_K"])
                    self.assertIsNone(equilibrium["margin_exact_K"])
                else:
                    self.assertIn("定点判定区间", interval_text)
                    self.assertNotIn("限值比较停用", interval_text)
                    self.assertNotIn("thermal_limit_comparison", result)
                    exact_margin = 85 - winding[1]
                    self.assertEqual(equilibrium["margin_exact_K"], str(exact_margin))
                    self.assertEqual(features["margin_unrounded_K"], float(exact_margin))
                if rotor_limit == 35:
                    self.assertIn("rotor_over_magnet_limit", report["verdict_point"]["reasons"])


if __name__ == "__main__":
    unittest.main()

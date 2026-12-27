"""I1 实际温度节点与 I2 换热所用热阻来源的回归。"""
from copy import deepcopy
from fractions import Fraction
import unittest

from mdca import audit, parse_case_doc
from mdca.audit_result import read_audit_cases
from mdca.grading import load_config
from mdca.locate import explain, locate
from mdca.review import review_one


I1 = "I1_thermal_kcl"
I1_KCL = "I1_kcl_violation"
I1_GAIN = "I1_feedback_unstable"
I2 = "I2_implied_resistance"
I2_COOLING = "I2_cooling_regime_mismatch"
I2_REFERENCE = "I2_boglietti_cooling_ref"
ROUTES = ((), ("thermal",))


def _param(value, unit):
    return {"value": value, "unit": unit, "verified": True}


def _case(**temperatures):
    params = {"Ta": _param(20, "C"), "Pcu": _param(10, "W"), "Pfe": _param(2, "W"),
              "Peddy": _param(0, "W"), "Rws": _param(1, "K/W"), "Rsa": _param(2, "K/W"),
              "alpha": _param(0, "1/K")}
    return {"schema": "1.0", "case_id": "synthetic-thermal-sources", "source_type": "human",
            "params": params, "_ai_reported": temperatures,
            "limits": {"Tw_max": 100, "Tr_max": 100},
            "calibration": {"source_type": "simulation_hifi", "delta_cal_K": 0}}


def _cooling_case(**temperatures):
    raw = _case(**temperatures)
    raw["params"]["A_case"] = _param(0.5, "m2")
    raw["meta"] = {"cooling_type": "natural"}
    return raw


def _selected(rows, field, value):
    item, = [row for row in rows if row.get(field) == value]
    return item


def _finding(report, code):
    return _selected(report["consistency"]["issues"], "code", code)


def _check(report, check):
    return _selected(report["engineering_audit"]["checks"], "check", check)


class ThermalFindingSourcesTest(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config()

    def _audit(self, raw, plugins):
        case = parse_case_doc(raw, "synthetic-thermal-sources.json")
        return audit(case, plugins=plugins, purpose="thermal")

    def _review(self, raw, plugins):
        case = parse_case_doc(raw, "synthetic-thermal-sources.json")
        return review_one(case.case_id, case, self.cfg, plugins, purpose="thermal")

    def test_rotor_only_uses_declared_node_and_no_unused_zero_loss_branch(self):
        raw = _case(Tr=45)
        raw["params"]["Rrs"] = _param(3, "K/W")  # 零涡流虽有此申报也不参与产生转子温降。
        reference = 20 + 2 * (10 + 2)
        for plugins in ROUTES:
            with self.subTest(plugins=plugins):
                report = self._audit(raw, plugins)
                finding = _finding(report, I1_KCL)
                fields = ("Tr", "Rws", "Rsa", "Pcu", "Peddy")
                self.assertEqual(finding["params"], fields)
                detail = finding["detail"]["comparison"]
                self.assertEqual(detail["Tr_model_C"], reference)
                self.assertEqual(detail["Tr_residual_K"], 45 - reference)
                self.assertIsNone(detail["Tw_reported_C"])
                nodes = _check(report, I1)["nodes"]
                self.assertEqual(nodes["Tr"]["source_paths"], ["_ai_reported.Tr"])
                self.assertEqual(nodes["Tr"]["status"], "EXECUTED")
                self.assertEqual(nodes["Tw"]["source_paths"], [])
                self.assertEqual(report["engineering_audit"]["status"], "BLOCK")
                self.assertEqual(report["audit"]["overall_status"], "POINT_PASS" if plugins else "AUDIT_BLOCKED")
                entry, = read_audit_cases(report)
                self.assertEqual(locate(entry, I1_KCL)["findings"][0]["params"], fields)
                self.assertEqual(explain(entry, I1)["findings"][0]["params"], fields)
                review = self._review(raw, plugins)
                self.assertEqual(review["finding_fields"][f"BLOCK:{I1_KCL}"], [sorted(fields)])
                self.assertEqual(_selected(review["tasks"], "code", I1_KCL)["fields"], "、".join(fields))

    def test_residual_uses_only_exceeded_nodes_with_the_positive_loss_branch(self):
        # Peddy=1、Rrs=3 时 Ts=46、Tw=56、Tr=49。
        for tw, tr, fields in (
            (56, 50, ("Tr", "Rws", "Rsa", "Pcu", "Peddy", "Rrs")),
            (57, 50, ("Tw", "Tr", "Rws", "Rsa", "Pcu", "Peddy", "Rrs")),
            (57, 49, ("Tw", "Rws", "Rsa", "Pcu")),
        ):
            raw = _case(Tr=tr)
            raw["params"].update(Tw=_param(tw, "C"), Peddy=_param(1, "W"), Rrs=_param(3, "K/W"))
            for plugins in ROUTES:
                with self.subTest(tw=tw, tr=tr, plugins=plugins):
                    report = self._audit(raw, plugins)
                    finding = _finding(report, I1_KCL)
                    self.assertEqual(finding["params"], fields)
                    nodes = _check(report, I1)["nodes"]
                    self.assertEqual(nodes["Tw"]["source_paths"], ["params.Tw"])
                    self.assertEqual(nodes["Tr"]["source_paths"], ["_ai_reported.Tr"])
                    comp = finding["detail"]["comparison"]
                    self.assertEqual(comp["Tw_model_C"], 56)
                    self.assertEqual(comp["Tr_model_C"], 49)
                    self.assertIs(comp["Tw_exceeded"], tw > 56)
                    self.assertIs(comp["Tr_exceeded"], tr > 49)

    def test_missing_rotor_dependencies_keep_rotor_out_of_the_comparison(self):
        for peddy in (None, 1):
            raw = _case(Tw=54 if peddy is None else 56, Tr=100)
            if peddy is None:
                del raw["params"]["Peddy"]
                raw["params"]["Rrs"] = _param(3, "K/W")
            else:
                raw["params"]["Peddy"]["value"] = peddy
            for plugins in ROUTES:
                with self.subTest(peddy=peddy, plugins=plugins):
                    report = self._audit(raw, plugins)
                    i1 = _check(report, I1)
                    self.assertEqual(i1["nodes"]["Tw"]["status"], "EXECUTED")
                    self.assertEqual(i1["nodes"]["Tr"]["status"], "SKIPPED")
                    self.assertEqual(i1["nodes"]["Tr"]["missing_fields"], ["Peddy" if peddy is None else "Rrs"])
                    self.assertNotIn(I1_KCL, i1["finding_codes"])

    def test_feedback_instability_uses_available_reported_nodes_without_a_residual(self):
        for temps, nodes in (({"Tr": 45}, ("Tr",)), ({"Tw": 55}, ("Tw",)),
                             ({"Tw": 55, "Tr": 45}, ("Tw", "Tr"))):
            raw = _case(**temps)
            raw["params"]["alpha"]["value"] = 0.04
            for plugins in ROUTES:
                with self.subTest(nodes=nodes, plugins=plugins):
                    report = self._audit(raw, plugins)
                    finding = _finding(report, I1_GAIN)
                    self.assertEqual(finding["params"], ("Rws", "Rsa", "Pcu", *nodes))
                    self.assertEqual(finding["detail"]["comparison"]["gain_exact"], "6/5")
                    self.assertNotIn("Tr_residual_K", finding["detail"]["comparison"])
                    self.assertNotIn("Tw_residual_K", finding["detail"]["comparison"])
                    for node in nodes:
                        record = _check(report, I1)["nodes"][node]
                        self.assertEqual(record["source_paths"], [f"_ai_reported.{node}"])
                        self.assertEqual(record["reason"], "no_steady_state")

    def test_valid_ts_cooling_keeps_the_same_comparison_after_rejecting_rsa(self):
        raw = _cooling_case(Tw=40, Ts=30)
        rejected = deepcopy(raw)
        rejected["params"]["Rsa"]["unit"] = "K"
        resistance = Fraction(30 - 20, 10 + 2)
        multiplier = 1 / (resistance * Fraction(1, 2) * Fraction("5.95"))
        for plugins in ROUTES:
            with self.subTest(plugins=plugins):
                control, report = (self._audit(item, plugins) for item in (raw, rejected))
                i2 = _check(report, I2)
                comp = i2["evidence"]["comparison"]
                self.assertEqual(comp["exact"]["Rsa"], str(resistance))
                self.assertNotIn("Rsa_declared", comp)
                self.assertEqual(comp["cooling"]["Rsa_source"], "Ts_inversion")
                self.assertEqual(comp["cooling"]["exact"]["multiplier"], str(multiplier))
                self.assertEqual(comp["cooling"], _check(control, I2)["evidence"]["comparison"]["cooling"])
                self.assertEqual(i2["status"], "EXECUTED")
                self.assertNotIn("Rsa", i2["depends_on"])
                self.assertNotIn("Rsa", i2["rejected_fields"])
                self.assertEqual(i2["nodes"]["Ts"]["source_paths"], ["_ai_reported.Ts"])
                i1 = _check(report, I1)
                self.assertEqual(i1["status"], "SKIPPED")
                self.assertEqual(i1["rejected_fields"], {"Rsa": ["invalid_unit"]})
                unit = _selected(report["validation"]["issues"], "code", "V1_unit")
                self.assertEqual(unit["params"], ("Rsa",))
                self.assertEqual(report["engineering_audit"]["status"], "BLOCK")
                self.assertEqual(report["audit"]["overall_status"], "AUDIT_BLOCKED")
                self.assertEqual(_finding(control, I2_COOLING)["params"], ("Ts",))
                self.assertEqual(_finding(report, I2_COOLING)["params"], ("Ts",))
                entry, = read_audit_cases(report)
                self.assertEqual(explain(entry, I2)["comparison"]["cooling"], comp["cooling"])
                self.assertEqual(locate(entry, I2_COOLING)["findings"][0]["params"], ("Ts",))
                review = self._review(rejected, plugins)
                self.assertEqual(review["finding_fields"][f"REVIEW:{I2_COOLING}"], [["Ts"]])
                self.assertEqual(_selected(review["tasks"], "code", I2_COOLING)["fields"], "Ts")

    def test_cooling_preserves_the_declared_branch_and_gates(self):
        fallback = _cooling_case(Tw=55)
        bad_rsa = deepcopy(fallback)
        bad_rsa["params"]["Rsa"]["unit"] = "K"
        bad_ts = _cooling_case(Tw=55, Ts=_param(30, "W"))
        bad_area = _cooling_case(Tw=55, Ts=30)
        bad_area["params"]["A_case"]["unit"] = "m"
        bad_inversion = _cooling_case(Tw=55, Ts=20)
        for plugins in ROUTES:
            with self.subTest(plugins=plugins):
                report = self._audit(fallback, plugins)
                i2 = _check(report, I2)
                comparison = i2["evidence"]["comparison"]["cooling"]
                self.assertEqual(comparison["Rsa_source"], "declared_Rsa")
                self.assertEqual(comparison["exact"]["Rsa_KpW"], "2")
                self.assertIn("Rsa", i2["depends_on"])
                self.assertEqual(_finding(report, I2_COOLING)["params"], ("Rsa",))
                for label, raw in (("rsa", bad_rsa), ("ts", bad_ts), ("area", bad_area),
                                   ("nonpositive", bad_inversion)):
                    with self.subTest(label=label):
                        report = self._audit(raw, plugins)
                        i2 = _check(report, I2)
                        self.assertNotIn("cooling", i2["evidence"]["comparison"])
                        self.assertNotIn(I2_COOLING, i2["finding_codes"])
                        self.assertEqual(report["engineering_audit"]["status"], "BLOCK")
                        if label == "nonpositive":
                            self.assertIn("I2_negative_implied_R", i2["finding_codes"])

    def test_informational_cooling_record_uses_the_same_source(self):
        for temps, field in (({"Tw": 55}, "Rsa"), ({"Tw": 55, "Ts": 30}, "Ts")):
            raw = _cooling_case(**temps)
            del raw["meta"]["cooling_type"]
            with self.subTest(field=field):
                report = self._audit(raw, ())
                self.assertEqual(_finding(report, I2_REFERENCE)["params"], (field,))
                self.assertIsNone(_check(report, I2)["evidence"]["comparison"]["cooling"]["range"])


if __name__ == "__main__":
    unittest.main()

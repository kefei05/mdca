"""核对实际进入热区间插件的端点物理门控。"""
from copy import deepcopy
import unittest
from unittest.mock import Mock

from mdca.audit_core import audit, parse_case_doc
from mdca.plugins import run as run_plugin


def _document():
    params = {name: {"value": value, "unit": unit, "verified": True, "source": "synthetic-declared"}
              for name, (value, unit) in {
                  "Ta": (20, "C"), "Pcu": (10, "W"), "Pfe": (2, "W"),
                  "Rws": (1, "K/W"), "Rsa": (1, "K/W"), "alpha": (0, "1/K"), "Tref": (20, "C"),
              }.items()}
    return {"schema": "1.0", "case_id": "thermal-box-domain", "params": params, "reported": {"Tw": 42},
            "limits": {"Tw_max": 100, "temperature_type": "mean"},
            "calibration": {"source_type": "simulation_hifi", "delta_cal_K": 0}}


def _scaling(relative):
    geometry = {"Z": 12, "P_slot": 21, "L": 11, "D_gap": 56, "g": 0.4, "A_case": 0.025, "L_ins": 0.18}
    return {"reference_geometry": dict(geometry), "geometry": geometry, "relative_uncertainty": relative,
            "reference_R": {"Rws": 1, "Rsa": 1, "Rrs": 1}}


def _audit(document, plugins=("thermal",)):
    invoke = Mock(wraps=run_plugin)
    report = audit(parse_case_doc(document, "synthetic-thermal-box"), plugins, purpose="thermal", _invoke=invoke)
    return report, [call.args[0] for call in invoke.call_args_list]


def _findings(report, code="V6_positive"):
    return [issue for issue in report["validation"]["issues"] if issue["code"] == code]


class ThermalBoxDomainTests(unittest.TestCase):
    def assert_rejected_box(self, report, invoked, rejected):
        self.assertNotIn("thermal", invoked)
        self.assertEqual(report["audit"]["overall_status"], "AUDIT_BLOCKED")
        self.assertEqual(report["coupling"], {"status": "NOT_RUN", "reason": "blocked_by_validation"})
        self.assertIsNone(report["temperature"])
        self.assertNotIn("verdict_box", report)
        self.assertNotIn("box_coupling", report)
        engineering = report["engineering_audit"]
        self.assertEqual(engineering["status"], "BLOCK")
        self.assertIn("V6_positive", engineering["anomalies"])
        coverage = engineering["thermal_interval_coverage"]
        self.assertEqual(coverage["status"], "NOT_EVALUATED")
        self.assertEqual(coverage["expanded_axes"], [])
        for key in rejected:
            self.assertEqual(coverage["axes"][key]["status"], "REJECTED")
            self.assertEqual(coverage["axes"][key]["reason"], "input_rejected")

    def test_negative_resistance_endpoint_blocks_box_without_obscuring_point_formula(self):
        document = _document()
        document["params"]["Rws"]["interval"] = [-0.2, 1.2]
        original = deepcopy(document)
        report, invoked = _audit(document)
        self.assert_rejected_box(report, invoked, ("Rws",))
        issue, = _findings(report)
        self.assertEqual((issue["severity"], issue["params"]), ("BLOCK", ("Rws",)))
        detail = issue["detail"]
        self.assertEqual((detail["path"], detail["index"], detail["value"]), ("params.Rws.interval[0]", 0, -0.2))
        self.assertEqual((detail["unit"], detail["source"], detail["interval_source"]),
                         ("K/W", "synthetic-declared", "declared"))
        engineering = report["engineering_audit"]
        self.assertEqual(engineering["original_input"], original)
        self.assertEqual(document, original)
        self.assertEqual(report["params"]["Rws"]["interval"], [-0.2, 1.2])
        rows = {check["check"]: check for check in engineering["checks"]}
        for key in ("I1_thermal_kcl", "I2_implied_resistance"):
            self.assertEqual(rows[key]["status"], "EXECUTED")
            self.assertEqual(rows[key]["rejected_fields"], {})
            self.assertFalse(rows[key]["anomaly"])
        self.assertEqual(rows["I1_thermal_kcl"]["evidence"]["comparison"]["Tw_model_C"], 42)

    def test_existing_sign_rules_apply_only_to_the_consumed_resistance_and_loss_axes(self):
        for key, endpoints in (
            ("Rws", [-2, 0]), ("Rsa", [0, 1.2]), ("Pcu", [-1, 12]), ("Pfe", [-1, 3]),
        ):
            with self.subTest(key=key, endpoints=endpoints):
                document = _document()
                document["params"][key]["interval"] = endpoints
                report, invoked = _audit(document)
                self.assert_rejected_box(report, invoked, (key,))
                expected = [(index, val) for index, val in enumerate(endpoints)
                            if val < 0 or key in ("Rws", "Rsa") and val == 0]
                self.assertEqual([(issue["detail"]["index"], issue["detail"]["value"])
                                  for issue in _findings(report)], expected)
        document = _document()
        document["params"]["Pcu"]["interval"] = [0, 12]
        document["params"]["Pfe"]["interval"] = [0, 3]
        report, invoked = _audit(document)
        self.assertEqual(invoked, ["thermal"])
        self.assertEqual(report["verdict_box"]["status"], "BOX_PASS")
        self.assertEqual(_findings(report), [])

    def test_scaling_checks_only_the_interval_delivered_to_thermal(self):
        document = _document()
        document["params"]["Rws"]["interval"] = [0.5, 1.5]
        document["scaling"] = _scaling(1.2)
        report, invoked = _audit(document, ("thermal", "scaling"))
        self.assertEqual(invoked, ["scaling"])
        self.assert_rejected_box(report, invoked, ("Rws", "Rsa"))
        findings = _findings(report)
        self.assertEqual([issue["params"] for issue in findings], [("Rws",), ("Rsa",)])
        for issue in findings:
            key, = issue["params"]
            detail = issue["detail"]
            self.assertEqual(detail["interval_source"], "scaling")
            self.assertEqual(detail["index"], 0)
            self.assertEqual(detail["value"], report["params"][key]["interval"][0])
            self.assertEqual(detail["source"], report["params"][key]["source"])
        self.assertEqual(report["engineering_audit"]["original_input"]["params"]["Rws"]["interval"], [0.5, 1.5])

        document["params"]["Rws"]["interval"] = [-0.2, 1.2]
        document["scaling"] = _scaling(0.2)
        report, invoked = _audit(document, ("thermal", "scaling"))
        self.assertEqual(invoked, ["scaling", "thermal"])
        self.assertEqual(report["verdict_box"]["status"], "BOX_PASS")
        self.assertEqual(_findings(report), [])
        self.assertEqual(report["engineering_audit"]["original_input"]["params"]["Rws"]["interval"], [-0.2, 1.2])

    def test_invalid_units_or_intervals_and_rejected_points_keep_existing_errors(self):
        for change, old_code, expected_paths in (
            ({"unit": "W", "interval": [-1, 2]}, "V1_unit", []),
            ({"interval": ["-1", 2]}, "P0_contract", []),
            ({"interval": [-1, -2]}, "V5_interval", []),
            ({"value": -1, "interval": [-2, 2]}, "V6_positive", ["params.Rws"]),
            ({"verified": False, "interval": [-1, 2]}, "V2_unverified", []),
        ):
            with self.subTest(change=change):
                document = _document()
                document["params"]["Rws"].update(change)
                report, invoked = _audit(document)
                self.assertEqual(invoked, [])
                self.assertTrue(_findings(report, old_code))
                self.assertEqual([issue["detail"]["path"] for issue in _findings(report)], expected_paths)

    def test_plugin_missing_input_keeps_its_existing_error_without_comparing_box(self):
        document = _document()
        document["params"]["Rws"]["interval"] = [-0.2, 1.2]
        del document["params"]["Rsa"]
        report, invoked = _audit(document)
        self.assertEqual(invoked, ["thermal"])
        self.assertTrue(_findings(report, "V1_plugin_missing"))
        self.assertEqual(_findings(report), [])
        self.assertNotIn("verdict_box", report)

    def test_disabled_or_unexpanded_inputs_and_point_outside_interval_keep_existing_behavior(self):
        document = _document()
        document["params"]["Rws"]["interval"] = [-0.2, 1.2]
        report, invoked = _audit(document, ())
        self.assertEqual(invoked, [])
        self.assertEqual(_findings(report), [])
        self.assertEqual(report["engineering_audit"]["thermal_interval_coverage"]["status"], "NOT_ENABLED")
        document["params"]["Rws"]["interval"] = [1.1, 1.2]
        document["params"]["Peddy"] = {"value": 0, "unit": "W", "interval": [-1, 0], "verified": True}
        document["params"]["Rrs"] = {"value": 1, "unit": "K/W", "interval": [-1, 1.1], "verified": True}
        report, invoked = _audit(document)
        self.assertEqual(invoked, ["thermal"])
        self.assertEqual(_findings(report), [])
        warning, = _findings(report, "V5_interval")
        self.assertEqual((warning["params"], warning["severity"]), (("Rws",), "WARN"))
        self.assertEqual(report["verdict_box"]["status"], "BOX_PASS")


if __name__ == "__main__":
    unittest.main()

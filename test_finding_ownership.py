"""核对正式审计的产码锚点、判据归属和全局证据。"""

import ast
from pathlib import Path
import unittest
from unittest.mock import patch

from mdca import audit, inverter, parse_case_doc
from mdca.audit_result import REVIEW_MIGRATION, read_audit_cases
from mdca.locate import explain, locate

from test_cross_formula import motor


_COPPER = "C2a_copper_loss_ohm"
_EFFICIENCY = "C3b_efficiency_closure"
_SLOT_FILL = "C2c_slot_fill_factor"


def _audit(document, injected=None, *, plugins=()):
    case = parse_case_doc(document, "synthetic")
    if injected is None:
        return audit(case, plugins=plugins, purpose="thermal")
    real = inverter.audit_electromagnetic_chain

    def audit_with_finding(*args, **kwargs):
        result, findings = real(*args, **kwargs)
        return result, [*findings, injected]

    with patch.object(inverter, "audit_electromagnetic_chain", side_effect=audit_with_finding):
        return audit(case, plugins=plugins, purpose="thermal")


def _checks(result):
    return {row["check"]: row for row in result["engineering_audit"]["checks"]}


class FindingOwnershipTest(unittest.TestCase):
    def test_every_formal_producer_is_registered_and_global_gate_has_no_owner(self):
        source = Path(inverter.__file__).read_text(encoding="utf-8-sig")
        anchors = {(node.args[0].value, node.args[1].value) for node in ast.walk(ast.parse(source))
                   if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "AuditFinding"}
        self.assertEqual({code for code, _ in anchors}, set(inverter.FINDING_OWNERS) | {"V6_positive"})
        official = set(inverter.CHECK_REQUIREMENTS) | {"I3_multipoint_consistency", "I4_topology_reduction"}
        self.assertEqual(set(inverter.FINDING_OWNERS.values()), official)
        self.assertIsNone(inverter._finding_check("V6_positive"))
        self.assertEqual(inverter.REVIEW_ANOMALY_CODES,
                         {code for code, kind in REVIEW_MIGRATION.items() if kind == "anomaly"})
        self.assertEqual({level for code, level in anchors if code == "C2_slot_fill_unmatched"}, {"BLOCK", "REVIEW"})

    def test_future_prefix_stays_global_under_both_audit_roads(self):
        code = "C2_coppery_future"
        raw = motor()
        raw["calibration"] = {"source_type": "simulation_hifi", "delta_cal_K": 0}
        states = {"BLOCK": "BLOCK", "REVIEW": "INCOMPLETE", "WARN": "PASS"}
        for plugins in ((), ("thermal",)):
            for level, expected in states.items():
                with self.subTest(plugins=plugins, level=level):
                    finding = inverter.AuditFinding(code, level, "合成发现", ("Pcu",), {"note": "原证据"})
                    report = _audit(raw, finding, plugins=plugins)
                    self.assertEqual(report["engineering_audit"]["status"], expected)
                    self.assertTrue(_checks(report)[_COPPER]["executed"])
                    self.assertFalse(_checks(report)[_COPPER]["anomaly"])
                    self.assertFalse(any(code in row["finding_codes"] for row in _checks(report).values()))
                    self.assertIn(finding.as_dict(), report["consistency"]["issues"])
                    if level != "WARN":
                        self.assertIn(code, report["engineering_audit"]["status_reasons"])
                    entry = next(read_audit_cases(report))
                    self.assertEqual([row["code"] for row in locate(entry)["findings"]], [] if level == "WARN" else [code])
                    located, = locate(entry, code)["findings"]
                    self.assertEqual(located["message"], finding.message)
                    self.assertEqual(located["detail"], finding.detail)
                    self.assertIsNone(located["comparison"])

    def test_future_thermal_prefix_does_not_borrow_known_comparison_or_skip_explanation(self):
        code = "I1_future"
        raw = motor()
        raw["reported"].clear()
        finding = inverter.AuditFinding(code, "REVIEW", "未登记的全局发现", ("Pcu",),
                                        {"comparison": {"gain_threshold": 9, "Tw_window_K": 5}})
        report = _audit(raw, finding)
        self.assertEqual(report["engineering_audit"]["status"], "INCOMPLETE")
        entry = next(read_audit_cases(report))
        located, = locate(entry, code)["findings"]
        self.assertEqual(located["comparison"], finding.detail["comparison"])
        self.assertIsNone(located["comparison_configuration"])
        explanation = explain(entry, "I1_thermal_kcl")
        self.assertFalse(explanation["check"]["executed"])
        self.assertNotIn(code, [row["code"] for row in explanation["findings"]])

    def test_efficiency_anomaly_uses_recorded_severity_in_row_and_summary(self):
        code = "C3_efficiency_denom_bug"
        for level in ("INFO", "WARN", "REVIEW", "BLOCK"):
            with self.subTest(level=level):
                finding = inverter.AuditFinding(code, level, "合成分母证据")
                report = _audit(motor(), finding)
                result = report["engineering_audit"]
                row = _checks(report)[_EFFICIENCY]
                anomaly = level in ("REVIEW", "BLOCK")
                self.assertTrue(row["executed"])
                self.assertIn(code, row["finding_codes"])
                self.assertEqual(row["anomaly"], anomaly)
                self.assertEqual(code in result["anomalies"], anomaly)
                self.assertEqual(result["status"], "BLOCK" if anomaly else "PASS")

    def test_real_slot_fill_producers_keep_both_severities(self):
        raw = motor()
        raw["params"].update(
            K_f={"value": 0.5, "unit": "1", "verified": True},
            A_cu_net={"value": 40, "unit": "mm2", "verified": True},
            A_slot={"value": 100, "unit": "mm2", "verified": True},
        )
        for palette, severity, state in (({}, "REVIEW", "INCOMPLETE"),
                                        ({"slot_fill_basis": "net_cu_over_slot"}, "BLOCK", "BLOCK")):
            with self.subTest(severity=severity):
                raw["params"]["K_f"]["palette"] = palette
                report = _audit(raw)
                row = _checks(report)[_SLOT_FILL]
                self.assertEqual(row["finding_codes"], ["C2_slot_fill_unmatched"])
                self.assertEqual(row["anomaly"], severity == "BLOCK")
                self.assertEqual(report["engineering_audit"]["status"], state)
                found, = [issue for issue in report["consistency"]["issues"] if issue["code"] in row["finding_codes"]]
                self.assertEqual(found["severity"], severity)


if __name__ == "__main__":
    unittest.main()

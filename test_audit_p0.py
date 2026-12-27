"""P0 工程结论、前置门控与兼容入口回归。"""
import ast
import contextlib
from fractions import Fraction
import io
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from mdca import cli, review
from mdca.audit_core import audit, load_case, parse_case_doc
from mdca.audit_result import REVIEW_MIGRATION, THERMAL_REQUIRED, engineering_exit_code, read_audit_cases


def parameter(value, unit):
    return {"value": value, "unit": unit, "palette": {"method": "analytic"}, "source": "fixture"}


def thermal_case(tw=53.333333333333336):
    return {
        "schema": "1.0", "case_id": "thermal-test",
        "params": {key: parameter(*entry) for key, entry in {
            "Pcu": (10, "W"), "Pfe": (1, "W"), "Peddy": (1.5, "W"),
            "Ta": (20, "C"), "Tref": (20, "C"), "alpha": (0.004, "1/K"),
            "Rws": (0.5, "K/W"), "Rsa": (2, "K/W"),
        }.items()},
        "limits": {"Tw_max": 155, "temperature_type": "mean"},
        "reported": {} if tw is None else {"Tw": tw},
    }


class EngineeringAuditTest(unittest.TestCase):
    def run_case(self, doc, purpose="thermal", plugins=()):
        return audit(parse_case_doc(doc, "fixture.json"), plugins, purpose=purpose)

    def record(self, result, check):
        return next(row for row in result["engineering_audit"]["checks"] if row["check"] == check)

    def test_01_pass_requires_both_thermal_checks(self):
        strict_zero = thermal_case(50)
        strict_zero["params"]["Peddy"]["value"] = 0
        for label, case in (("decimal_residual", thermal_case()), ("exact_zero", strict_zero)):
            with self.subTest(case=label):
                report = self.run_case(case)
                result = report["engineering_audit"]
                self.assertEqual(result["status"], "PASS")
                self.assertEqual(result["required_checks"], list(THERMAL_REQUIRED))
                self.assertEqual(result["coverage"]["required_executed"], 2)
                self.assertTrue(result["evidence"]["complete"])

                # 固定网络的温升为 [25 + 2(1 + Peddy)] / 0.9，末尾才投影到浮点。
                peddy = Fraction(str(case["params"]["Peddy"]["value"]))
                model = 20 + (25 + 2 * (1 + peddy)) / Fraction(9, 10)
                residual = Fraction(str(case["reported"]["Tw"])) - model
                comparison = self.record(report, THERMAL_REQUIRED[0])["evidence"]["comparison"]
                self.assertEqual(comparison["Tw_model_C"], float(model))
                self.assertEqual(comparison["Tw_residual_K"], float(residual))

    def test_02_thermal_disagreement_blocks(self):
        result = self.run_case(thermal_case(51))
        self.assertEqual(result["engineering_audit"]["status"], "BLOCK")
        self.assertEqual(result["engineering_audit"]["anomalies"], ["I1_kcl_violation"])
        self.assertTrue(self.record(result, THERMAL_REQUIRED[0])["anomaly"])

    def test_03_missing_winding_temperature(self):
        result = self.run_case(thermal_case(None))
        self.assertEqual(result["engineering_audit"]["status"], "INCOMPLETE")
        for check in THERMAL_REQUIRED:
            row = self.record(result, check)
            self.assertEqual(row["missing_fields"], ["Tw"])
            self.assertIsNone(row["evidence"])

    def test_04_partial_thermal_coverage(self):
        doc = thermal_case()
        del doc["params"]["Rws"]
        result = self.run_case(doc)["engineering_audit"]
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertEqual(result["coverage"]["required_unreviewed"], [THERMAL_REQUIRED[0]])
        self.assertEqual(result["coverage"]["required_executed"], 1)

    def test_05_zero_coverage_and_unspecified_purpose(self):
        for doc, purpose, executed in ((thermal_case(None), "thermal", 0), (thermal_case(), None, 0)):
            with self.subTest(purpose=purpose):
                report = self.run_case(doc, purpose)
                result = report["engineering_audit"]
                self.assertEqual(report["audit"]["overall_status"], "AUDIT_PASS")
                self.assertEqual(result["status"], "INCOMPLETE")
                self.assertEqual(result["coverage"]["required_executed"], executed)

    def test_06_anomaly_with_unreviewed_requirement(self):
        doc = thermal_case(19)
        del doc["params"]["Rws"]
        result = self.run_case(doc)["engineering_audit"]
        self.assertEqual(result["status"], "BLOCK")
        self.assertEqual(result["anomalies"], ["I2_non_positive_temp_rise"])
        self.assertEqual(result["coverage"]["required_unreviewed"], [THERMAL_REQUIRED[0]])

    def test_07_bad_copper_loss_unit_has_no_thermal_recalculation(self):
        doc = thermal_case()
        doc["params"]["Pcu"]["unit"] = "kW"
        report = self.run_case(doc)
        result = report["engineering_audit"]
        self.assertEqual(result["status"], "BLOCK")
        self.assertEqual(report["consistency"]["thermal_single"], {})
        self.assertEqual(result["original_input"]["params"]["Pcu"], parameter(10, "kW"))
        for check in THERMAL_REQUIRED:
            self.assertEqual(self.record(report, check)["invalid_units"], ["Pcu"])

    def test_08_bad_copper_loss_independent_mechanical_chain(self):
        doc = thermal_case()
        doc["params"]["Pcu"]["unit"] = "kW"
        doc["params"].update(n_rpm=parameter(600, "rpm"), T_out=parameter(2, "N·m"),
                             P_out=parameter(40 * math.pi, "W"))
        report = self.run_case(doc)
        mech = self.record(report, "C3a_mech_power")
        self.assertTrue(mech["executed"])
        self.assertFalse(mech["anomaly"])
        self.assertAlmostEqual(mech["evidence"]["comparison"]["reference"], 40 * math.pi)

    def test_09_optional_rejected_input_does_not_default(self):
        for key, unit in (("Peddy", "kW"), ("Tref", "K"), ("alpha", "1/C")):
            with self.subTest(key=key):
                doc = thermal_case()
                doc["params"][key]["unit"] = unit
                report = self.run_case(doc)
                self.assertEqual(report["consistency"]["thermal_single"], {})
                self.assertEqual(report["engineering_audit"]["status"], "BLOCK")

    def test_10_multiple_candidates_one_block(self):
        report = self.run_case(thermal_case(50))
        result = report["engineering_audit"]
        row = self.record(report, THERMAL_REQUIRED[0])
        self.assertEqual(result["anomalies"], ["I1_kcl_violation"])
        self.assertEqual(len(row["evidence"]["Tw_fingerprint_candidates"]), 2)
        self.assertEqual(report["validation"]["block_count"], 1)

    def test_11_exact_threshold_does_not_block(self):
        doc = thermal_case(50.5)
        doc["params"]["alpha"]["value"] = 0
        report = self.run_case(doc)
        comparison = self.record(report, THERMAL_REQUIRED[0])["evidence"]["comparison"]
        self.assertEqual(comparison["Tw_residual_K"], comparison["Tw_limit_K"])
        self.assertEqual(report["engineering_audit"]["status"], "PASS")

    def test_12_unrounded_values_explain_candidate_boundary(self):
        for tw, count in ((50.35, 2), (50.35001, 0)):
            with self.subTest(tw=tw):
                report = self.run_case(thermal_case(tw))
                evidence = self.record(report, THERMAL_REQUIRED[0])["evidence"]
                self.assertEqual(evidence["comparison"]["Tw_reported_C"], tw)
                self.assertEqual(len(evidence["Tw_fingerprint_candidates"]), count)
                self.assertEqual(report["engineering_audit"]["status"], "BLOCK")

    def test_13_legacy_single_and_batch_read(self):
        old = {"schema": "1.0", "audit": {"overall_status": "AUDIT_PASS"}}
        batch = {"schema": "1.0", "reports": [old, self.run_case(thermal_case())]}
        self.assertIsNone(next(read_audit_cases(old))["engineering_audit"])
        before, after = read_audit_cases(batch)
        self.assertEqual(before["legacy_status"], "AUDIT_PASS")
        self.assertEqual(after["engineering_audit"]["status"], "PASS")

    def test_14_deterministic_and_entry_points_agree(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "case.json"
            path.write_text(json.dumps(thermal_case()), encoding="utf-8")
            case = load_case(path)
            expected = audit(case, (), purpose="thermal")["engineering_audit"]
            self.assertEqual(audit(case, (), purpose="thermal")["engineering_audit"], expected)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                for module, args in (
                    (cli, ["audit", str(path), "--scope", "thermal", "--out-dir", root]),
                    (review, [str(path), "--scope", "thermal", "--out-dir", root]),
                ):
                    self.assertEqual(module.main(args), 0)
            audit_doc = json.loads((Path(root) / "audit.json").read_text(encoding="utf-8"))
            review_doc = json.loads((Path(root) / "review.json").read_text(encoding="utf-8"))
            self.assertEqual(audit_doc["engineering_audit"], expected)
            self.assertEqual(review_doc["rows"][0]["engineering_audit"], expected)

    def test_15_mixed_input_and_execution_failure(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "cases.jsonl"
            good = thermal_case()
            bad = dict(good, case_id="recoverable")
            tail = dict(good, case_id="tail")
            path.write_text("\n".join((json.dumps(good), "{bad", json.dumps(bad), json.dumps(tail))),
                            encoding="utf-8")

            def invoke(case, plugins=None, *, purpose=None):
                if case.case_id == "recoverable":
                    raise ArithmeticError("fixture failure")
                return audit(case, plugins, purpose=purpose)

            with patch.object(cli, "audit", invoke), contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["audit", str(path), "--scope", "thermal", "--out-dir", root]), 0)
            payload = json.loads((Path(root) / "audit.json").read_text(encoding="utf-8"))
            self.assertEqual([row["input_sequence"] for row in payload["reports"]], [1, 4])
            self.assertEqual([row["case_id"] for row in payload["reports"]], ["thermal-test", "tail"])
            self.assertEqual([issue["stage"] for issue in payload["failures"]], ["input", "execution"])
            summary = payload["batch_summary"]
            self.assertEqual((summary["input_records"], summary["audited"], summary["execution_errors"]),
                             (4, 2, 1))
            self.assertEqual(len((Path(root) / "ledger.jsonl").read_text(encoding="utf-8").splitlines()), 2)

    def test_16_distinct_missing_unit_and_basis_reasons(self):
        doc = thermal_case()
        doc["params"]["Tw"] = parameter(53.33, "K")
        row = self.record(self.run_case(doc), THERMAL_REQUIRED[0])
        self.assertEqual(row["reason"], "dependency_rejected")
        self.assertEqual(row["rejected_fields"], {"Tw": ["invalid_unit"]})
        self.assertEqual(row["missing_fields"], [])
        self.assertEqual(self.record(self.run_case(thermal_case(None)), THERMAL_REQUIRED[0])["reason"],
                         "missing_fields")
        doc = thermal_case()
        doc["params"]["Pcu"]["palette"]["temp_basis"] = "20C"
        doc["domain"] = {"Pcu": {"interval": [1, 50], "temp_basis": "25C"}}
        row = self.record(self.run_case(doc), THERMAL_REQUIRED[0])
        self.assertEqual(row["rejected_fields"], {"Pcu": ["basis_conflict"]})

    def test_17_absent_optional_models_are_not_applicable(self):
        result = self.run_case(thermal_case())["engineering_audit"]
        self.assertEqual(result["coverage"]["not_applicable"],
                         ["I3_multipoint_consistency", "I4_topology_reduction"])
        for row in result["checks"]:
            if row["check"] in result["coverage"]["not_applicable"]:
                self.assertFalse(row["applicable"])
                self.assertFalse(row["required"])
                self.assertEqual(row["missing_fields"], [])
                self.assertTrue(row["applicability_reason"])

    def test_18_review_code_inventory_and_migration(self):
        codes = set()
        for name in ("audit_core", "inverter", "plugin_scaling"):
            path = Path(__file__).resolve().parent / "mdca" / f"{name}.py"
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and len(node.args) >= 2:
                    code, severity = node.args[:2]
                    if isinstance(severity, ast.Constant) and severity.value == "REVIEW":
                        codes.add(code.value)
                if isinstance(node, ast.Dict):
                    raw = {key.value: value.value for key, value in zip(node.keys, node.values)
                           if isinstance(key, ast.Constant) and isinstance(value, ast.Constant)}
                    if raw.get("severity") == "REVIEW":
                        codes.add(raw["code"])
        self.assertEqual(codes, set(REVIEW_MIGRATION))
        doc = thermal_case()
        doc["params"].update(P_out=parameter(100, "W"), P_loss=parameter(10, "W"),
                             eta=parameter(90, "%"))
        result = self.run_case(doc)
        self.assertEqual(result["audit"]["overall_status"], "AUDIT_REVIEW")
        self.assertEqual(result["engineering_audit"]["status"], "BLOCK")
        doc["params"].update(E_line_pk=parameter(9, "V"), U_bus=parameter(10, "V"))
        del doc["params"]["eta"]
        result = self.run_case(doc)["engineering_audit"]
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertEqual(result["review_migration"],
                         [{"code": "C1_bus_voltage_tight", "classification": "manual_review"}])

    def test_19_alternate_sources_are_gated(self):
        doc = thermal_case()
        doc["meta"] = {"n_rpm": {"value": 600, "unit": "Hz"}}
        doc["reported"]["Tw"] = {"value": 53.33, "unit": "K"}
        doc["params"].update(Tw=parameter(53.33, "C"), T_out=parameter(1, "N.m"),
                             P_out=parameter(20 * math.pi, "W"))
        report = self.run_case(doc)
        self.assertEqual(self.record(report, THERMAL_REQUIRED[0])["invalid_units"], ["Tw"])
        self.assertEqual(self.record(report, "C3a_mech_power")["invalid_units"], ["n_rpm"])
        self.assertEqual(report["consistency"]["thermal_single"], {})

    def test_20_scaling_cannot_replace_illegal_declared_field(self):
        doc = thermal_case()
        doc["params"]["Rws"]["unit"] = "C"
        result = {"ok": True, "answer": {"derived": {"Rws": parameter(0.5, "K/W")}}}
        with patch.object(cli, "run_plugin", return_value=result):
            report = cli.audit(parse_case_doc(doc, "fixture.json"), ("scaling",), purpose="thermal")
        self.assertEqual(report["params"]["Rws"]["unit"], "C")
        self.assertEqual(self.record(report, THERMAL_REQUIRED[0])["invalid_units"], ["Rws"])
        self.assertTrue(self.record(report, THERMAL_REQUIRED[1])["executed"])

    def test_21_alternate_current_cannot_mask_bad_rms_unit(self):
        doc = thermal_case()
        doc["params"].update(I_rms=parameter(2, "mA"), I_peak=parameter(2 * math.sqrt(2), "A"),
                             R_phase=parameter(10 / 12, "Ω"))
        report = self.run_case(doc)
        self.assertFalse(self.record(report, "C2a_copper_loss_ohm")["executed"])
        self.assertEqual(self.record(report, "C2a_copper_loss_ohm")["invalid_units"], ["I_rms"])
        del doc["params"]["I_rms"]
        self.assertTrue(self.record(self.run_case(doc), "C2a_copper_loss_ohm")["executed"])

    def test_22_nested_units_stop_affected_branch(self):
        doc = thermal_case()
        doc["operating_points"] = [
            {"Tw": 53, "Ts": 36, "Ta": 20, "Pcu": {"value": 10, "unit": "kW"}, "R": 2, "x": 1},
            {"Tw": 54, "Ts": 37, "Ta": 21, "Pcu": 10, "R": 2, "x": 2},
        ]
        doc["topology_spec"] = {"Req_w": 0.5, "Req_sr": 2, "Rfc": {"value": 2, "unit": "C"}}
        report = self.run_case(doc)
        self.assertEqual(report["engineering_audit"]["status"], "BLOCK")
        self.assertEqual(report["consistency"]["multipoint"]["checks_run"], ["resistance_series"])
        self.assertIsNone(report["consistency"]["topology"])
        self.assertEqual(self.record(report, "I4_topology_reduction")["invalid_units"], ["Rfc"])

    def test_23_missing_core_field_is_missing_evidence(self):
        doc = thermal_case()
        del doc["params"]["Pcu"]
        result = self.run_case(doc)["engineering_audit"]
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertEqual(result["input_status"], "MISSING")
        self.assertEqual(result["coverage"]["required_executed"], 0)

    def test_24_exit_strategy_independent_of_legacy(self):
        passed = self.run_case(thermal_case())["engineering_audit"]
        blocked = self.run_case(thermal_case(51))["engineering_audit"]
        incomplete = self.run_case(thermal_case(None))["engineering_audit"]
        self.assertEqual(engineering_exit_code([passed]), 0)
        self.assertEqual(engineering_exit_code([incomplete]), 3)
        self.assertEqual(engineering_exit_code([incomplete, blocked]), 1)
        self.assertEqual(engineering_exit_code([blocked], input_errors=1), 2)
        self.assertEqual(engineering_exit_code([blocked], input_errors=1, execution_errors=1), 4)


    def test_25_copper_temperature_basis_blocks_thermal_reference(self):
        doc = thermal_case()
        doc["params"]["Pcu"]["palette"]["temp_basis"] = "25C"
        result = self.run_case(doc)
        self.assertEqual(result["engineering_audit"]["status"], "BLOCK")
        self.assertEqual(self.record(result, THERMAL_REQUIRED[0])["rejected_fields"],
                         {"Pcu": ["basis_conflict"]})
        self.assertEqual(result["consistency"]["thermal_single"], {})

    def test_26_legacy_unit_aliases_remain_usable(self):
        doc = thermal_case()
        doc["params"]["Ta"]["unit"] = "℃"
        doc["params"].update(lambda_pm=parameter(10, "mWb"), p=parameter(2, "1"),
                             Kt=parameter(30, "mN⋅m/A"))
        doc["params"]["Kt"]["palette"]["current_basis"] = "peak"
        report = self.run_case(doc)
        self.assertEqual(report["engineering_audit"]["status"], "PASS")
        self.assertAlmostEqual(self.record(report, "C1b_kt_flux")["evidence"]["comparison"]["reported"],
                               0.03)
        self.assertEqual(report["params"]["Kt"]["unit"], "mN⋅m/A")


    def test_27_invalid_reported_value_does_not_break_coverage(self):
        doc = thermal_case()
        doc["reported"]["Tw"] = {"value": "unknown", "unit": "C"}
        doc["params"]["Tw"] = parameter(53.33, "C")
        result = self.run_case(doc)
        record = self.record(result, THERMAL_REQUIRED[0])
        self.assertEqual(record["rejected_fields"], {"Tw": ["invalid_value"]})
        self.assertEqual(record["status"], "SKIPPED")
        self.assertEqual(record["missing_fields"], [])
        self.assertEqual(result["engineering_audit"]["status"], "BLOCK")

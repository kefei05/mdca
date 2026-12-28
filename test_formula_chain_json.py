"""核对公式链结构化验证的数值、口径和失败信号。"""

from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import math
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import formula_chain_review as review


ROOT = Path(__file__).resolve().parent


class FormulaChainJsonTest(unittest.TestCase):
    @staticmethod
    def case(document, name):
        return next(row for row in document["cases"] if row["case"] == name)

    def run_json(self):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = review.main_json()
        self.assertEqual(err.getvalue(), "")
        return status, json.loads(out.getvalue())

    def test_old_scenarios_have_independent_numeric_and_engineering_evidence(self):
        rc, document = self.run_json()
        self.assertEqual(rc, 0)
        self.assertEqual(document["schema_version"], 1)
        self.assertEqual(document["summary"], {"groups": 6, "completed_groups": 6,
                                              "scenarios": 13, "differences": 0, "errors": 0})
        self.assertEqual(len(document["cases"]), 13)
        self.assertEqual(Counter(case["engineering"]["actual"]["status"] for case in document["cases"]),
                         {"INCOMPLETE": 12, "BLOCK": 1})
        self.assertTrue(all(case["verification"] == "matches_expectation" for case in document["cases"]))

        skipped = self.case(document, "只给线圈匝数")["checks"][0]
        self.assertEqual(skipped["executed"]["actual"], False)
        self.assertEqual(skipped["missing"]["actual"], ["N_series"])
        self.assertEqual(skipped["reason"]["actual"], "missing_fields")
        self.assertIsNone(skipped["numbers"]["comparison.reference"]["actual"])

        flux = self.case(document, "给相串联匝数")["checks"][0]["numbers"]
        self.assertEqual(flux["comparison.reference"]["expected"], "0.01052424")
        self.assertAlmostEqual(flux["comparison.reference"]["actual"], 0.01052424)
        self.assertIsNone(flux["comparison.reference"]["actual_unit"])
        self.assertEqual(flux["lambda_calc_mWb"]["actual_unit"], "mWb")

        peak = self.case(document, "误声明 peak")
        self.assertEqual(peak["legacy"]["actual"]["status"], "AUDIT_BLOCKED")
        self.assertEqual(peak["checks"][0]["numbers"]["comparison.relative_error"]["actual"],
                         0.4142135623730951)
        self.assertIn("C1_kt_basis_mismatch", [issue["code"] for issue in peak["issues"]["actual"]])

        wire = self.case(document, "固定线规")
        self.assertEqual(wire["legacy"]["actual"]["status"], "AUDIT_REVIEW")
        self.assertIs(wire["checks"][0]["executed"]["actual"], False)
        self.assertEqual(wire["checks"][0]["numbers"]["comparison.reference_linear"]["actual"], 0.024)

        self.assertEqual(self.case(document, "省略总损耗")["checks"][0]["missing"]["actual"], ["P_loss"])
        eta = self.case(document, "声明总损耗")["checks"][0]["numbers"]
        self.assertAlmostEqual(eta["comparison.reference"]["actual"], 100 * 300 / 330)
        self.assertEqual(eta["comparison.threshold"]["actual"], 0.08)

        bus = self.case(document, "允许弱磁")
        self.assertEqual([row["check"] for row in bus["checks"]],
                         ["C1d_bus_voltage_margin", "C1c_back_emf"])
        self.assertIs(bus["checks"][0]["fields"]["loaded_feasibility_checked"]["actual"], False)
        self.assertIsNone(bus["hand_only"]["loaded_line_peak_V"]["actual"])
        self.assertAlmostEqual(float(bus["hand_only"]["loaded_line_peak_V"]["expected"]), 23.2956, places=4)

        fill = self.case(document, "两个分母")["checks"][0]
        self.assertEqual(fill["fields"]["matched_definitions"]["actual"],
                         ["net_cu_over_envelope", "net_cu_over_slot"])
        self.assertIsNone(fill["fields"]["matched_definition"]["actual"])
        self.assertAlmostEqual(fill["numbers"]["comparison.references.net_cu_over_envelope"]["actual"], 40 / 99)

    def test_corrupted_numeric_receipt_fails_with_unchanged_statuses(self):
        run = review.run_scenario

        def corrupted(case_id, params):
            result = run(case_id, params)
            substitutions = (
                ("N_series", "C1a_flux_linkage", "comparison", "reference", 0.012),
                ("P_loss", "C3b_efficiency_closure", "comparison", "threshold", 0.09),
                ("A_env", "C2c_slot_fill_factor", "computed_definitions", "net_cu_over_envelope", 0.4099),
            )
            for param, check, section, field, value in substitutions:
                if param not in params:
                    continue
                detail = result["consistency"]["electromagnetic"][check]
                detail[section][field] = value
                entry = next(row for row in result["engineering_audit"]["checks"] if row["check"] == check)
                entry["evidence"][section][field] = value
                for issue in result["validation"]["issues"]:
                    if issue["code"] in entry["finding_codes"]:
                        issue["detail"][section][field] = value
            return result

        with patch.object(review, "run_scenario", corrupted):
            rc, document = self.run_json()
        self.assertEqual(rc, 1)
        self.assertEqual(document["summary"]["differences"], 3)
        flux = self.case(document, "给相串联匝数")
        self.assertEqual(flux["legacy"]["actual"]["status"], "AUDIT_PASS")
        self.assertEqual(flux["engineering"]["actual"]["status"], "INCOMPLETE")
        self.assertEqual(flux["verification"], "mismatch")
        number = flux["checks"][0]["numbers"]["comparison.reference"]
        self.assertEqual(number["actual"], 0.012)
        self.assertFalse(number["matches"])
        self.assertEqual(flux["differences"], ["C1a_flux_linkage.comparison.reference"])
        eta = self.case(document, "声明总损耗")
        self.assertEqual(eta["differences"], ["C3b_efficiency_closure.comparison.threshold"])
        fill = self.case(document, "两个分母")
        self.assertEqual(fill["differences"], ["C2c_slot_fill_factor.computed_definitions.net_cu_over_envelope"])

    def test_forged_execution_and_problem_are_reported(self):
        run = review.run_scenario

        def corrupted(case_id, params):
            result = run(case_id, params)
            if "N_coil" in params and "lambda_pm" in params:
                row = next(row for row in result["engineering_audit"]["checks"]
                           if row["check"] == "C1a_flux_linkage")
                row["executed"] = True
            if "A_env" in params:
                issue = next(issue for issue in result["validation"]["issues"]
                             if issue["severity"] == "INFO")
                issue["code"] = "C2_injected"
            return result

        with patch.object(review, "run_scenario", corrupted):
            rc, document = self.run_json()
        self.assertEqual(rc, 1)
        self.assertEqual(document["summary"]["differences"], 2)
        self.assertEqual(self.case(document, "只给线圈匝数")["verification"], "mismatch")
        self.assertEqual(self.case(document, "两个分母")["verification"], "mismatch")

    def test_execution_partitions_and_status_are_bound_to_the_scenario(self):
        run = review.run_scenario

        def corrupted(case_id, params):
            result = run(case_id, params)
            engineering = result["engineering_audit"]
            if case_id == "formula-review-1":
                engineering["coverage"]["unreviewed"].remove("C1a_flux_linkage")
            elif case_id == "formula-review-2":
                result["consistency"]["ran"] = False
            elif case_id == "formula-review-3":
                result["consistency"]["coverage"]["skipped_count"] = 1
            elif case_id == "formula-review-4":
                engineering["coverage"]["required_total"] = False
            elif case_id == "formula-review-5":
                result["consistency"]["coverage"]["audited_count"] = True
            elif case_id == "formula-review-6":
                engineering["execution"]["status"] = "EXECUTION_ERROR"
            elif case_id == "formula-review-12":
                for checks in (result["consistency"]["execution"], engineering["checks"]):
                    next(row for row in checks if row["check"] == "C2c_slot_fill_factor")["executed"] = 1
            return result

        with patch.object(review, "run_scenario", corrupted):
            rc, document = self.run_json()
        self.assertEqual(rc, 1)
        self.assertEqual(document["summary"]["differences"], 7)
        self.assertEqual(document["summary"]["errors"], 0)

    def test_input_binding_survives_wrappers_mutating_inputs_or_products(self):
        run = review.run_scenario

        def corrupted(case_id, params):
            result = run(case_id, params)
            declared = result["engineering_audit"]["original_input"]
            if case_id == "formula-review-5":
                result["params"]["Kt"]["palette"]["current_basis"] = "peak"
            elif case_id == "formula-review-8":
                result["case_id"] = "substituted"
                declared["case_id"] = "substituted"
            elif case_id == "formula-review-9":
                declared["params"]["P_out"]["value"] = 301
            elif case_id == "formula-review-10":
                params["P_loss"]["unit"] = "kW"
                declared["params"]["P_loss"]["unit"] = "kW"
                result["params"]["P_loss"]["unit"] = "kW"
            return result

        with patch.object(review, "run_scenario", corrupted):
            rc, document = self.run_json()
        self.assertEqual(rc, 1)
        self.assertEqual(document["summary"]["differences"], 4)
        self.assertEqual(document["summary"]["errors"], 0)
        efficiency = self.case(document, "声明总损耗")
        self.assertEqual(efficiency["parameters"]["P_loss"]["unit"], "W")
        self.assertEqual(efficiency["input_records"]["original"]["params"]["P_loss"]["unit"], "kW")
        self.assertEqual(efficiency["input_records"]["effective"]["params"]["P_loss"]["unit"], "kW")
        self.assertEqual(efficiency["checks"][0]["numbers"]["P_loss_W"]["actual_unit"], "W")

    def test_high_precision_reference_and_float_projection_are_independent_checks(self):
        run = review.run_scenario
        line_peak = 24.159807531599782
        for high, low in (("2400", line_peak), ("2400", 2400.0), ("NaN", line_peak),
                          ("24.159807531599782", line_peak), (None, math.nextafter(line_peak, math.inf))):
            with self.subTest(high=high, low=low):
                def corrupted(case_id, params):
                    result = run(case_id, params)
                    if "E_line_pk" in params:
                        check = "C1c_back_emf"
                        data = result["consistency"]["electromagnetic"][check]["comparison"]
                        if high is not None:
                            data["high_precision_approximation"]["reference"] = high
                        data["reference"] = low
                        for rows in (result["consistency"]["execution"], result["engineering_audit"]["checks"]):
                            evidence = next(row for row in rows if row["check"] == check)["evidence"]["comparison"]
                            if high is not None:
                                evidence["high_precision_approximation"]["reference"] = high
                            evidence["reference"] = low
                    return result

                with patch.object(review, "run_scenario", corrupted):
                    rc, document = self.run_json()
                self.assertEqual(rc, 1)
                self.assertEqual(document["summary"]["differences"], 1)
                self.assertEqual(document["summary"]["errors"], 0)
                bus = self.case(document, "允许弱磁")
                row = bus["checks"][1]["numbers"]["comparison.high_precision_approximation.reference"]
                self.assertFalse(row["matches"])
                self.assertIsNone(row["actual_unit"])
                if high is None:
                    self.assertIsInstance(row["actual"], str)
                    self.assertIs(row["projection_matches"], False)

    def test_input_validation_and_target_rejections_use_independent_expectations(self):
        run = review.run_scenario

        def corrupted(case_id, params):
            result = run(case_id, params)
            checks = result["engineering_audit"]["checks"]
            if case_id == "formula-review-2":
                for rows in (checks, result["consistency"]["execution"]):
                    next(row for row in rows if row["check"] == "C1a_flux_linkage")["invalid_units"] = ["lambda_pm"]
            elif case_id == "formula-review-4":
                for rows in (checks, result["consistency"]["execution"]):
                    next(row for row in rows if row["check"] == "C1b_kt_flux")["rejected_fields"] = {"Kt": ["unit"]}
            elif case_id == "formula-review-6":
                result["validation"]["blocked"] = False
            elif case_id == "formula-review-10":
                result["validation"]["blocked"] = 0
            elif case_id == "formula-review-12":
                result["engineering_audit"]["input_status"] = "INVALID"
            return result

        with patch.object(review, "run_scenario", corrupted):
            rc, document = self.run_json()
        self.assertEqual(rc, 1)
        self.assertEqual(document["summary"]["differences"], 5)
        self.assertEqual(document["summary"]["errors"], 0)
        flux = self.case(document, "给相串联匝数")["checks"][0]
        self.assertFalse(flux["invalid_units"]["matches"])
        peak = self.case(document, "误声明 peak")["input_validation"]
        self.assertIs(peak["expected"]["blocked"], True)
        self.assertIs(peak["actual"]["blocked"], False)

    def test_consistency_issues_agree_with_independent_findings_and_validation(self):
        run = review.run_scenario

        def corrupted(case_id, params):
            result = run(case_id, params)
            issues = deepcopy(result["consistency"]["issues"])
            if case_id == "formula-review-3":
                del result["consistency"]["issues"]
                return result
            if case_id == "formula-review-1":
                issues.append({"code": "fabricated", "severity": "INFO", "params": [], "detail": {}})
            elif case_id == "formula-review-6":
                issues.append(deepcopy(issues[0]))
            elif case_id == "formula-review-7":
                issues[0]["detail"] = {"comparison": {"reference_linear": 999}}
            elif case_id == "formula-review-11":
                issues.clear()
            elif case_id == "formula-review-12":
                issues[0]["params"] = ["A_slot"]
            result["consistency"]["issues"] = issues
            return result

        with patch.object(review, "run_scenario", corrupted):
            rc, document = self.run_json()
        self.assertEqual(rc, 1)
        self.assertEqual(document["summary"]["differences"], 6)
        self.assertEqual(document["summary"]["errors"], 0)
        absent = self.case(document, "两种匝数都缺")["consistency_issues"]
        self.assertEqual(absent["expected"], [])
        self.assertIsNone(absent["actual"])
        wire = self.case(document, "固定线规")
        self.assertEqual(wire["issues"]["expected"], wire["issues"]["actual"])
        self.assertEqual(wire["differences"], ["consistency.issues.C2_turn_scaling_mismatch.detail"])
        bus = self.case(document, "允许弱磁")
        self.assertEqual(bus["consistency_issues"]["actual"], [])
        self.assertEqual(bus["consistency_issues"]["expected"][0]["code"], "C1_bus_voltage_tight")

    def test_execution_error_does_not_erase_later_cases_or_mix_text(self):
        run = review.run_scenario

        def corrupted(case_id, params):
            if "N_series" in params:
                print("INJECTED-RAW-TEXT")
                raise RuntimeError("D:/INJECTED-RAW-PATH")
            return run(case_id, params)

        with patch.object(review, "run_scenario", corrupted):
            rc, document = self.run_json()
        self.assertEqual(rc, 1)
        self.assertEqual(document["summary"], {"groups": 6, "completed_groups": 5,
                                              "scenarios": 13, "differences": 0, "errors": 1})
        failed = self.case(document, "给相串联匝数")
        self.assertEqual(failed["error"], "scenario_execution_error")
        self.assertIsNone(failed["engineering"])
        self.assertIsNone(failed["checks"])
        self.assertEqual(document["cases"][-1]["verification"], "matches_expectation")
        self.assertNotIn("INJECTED", json.dumps(document))

    def test_cli_json_is_utf8_and_repeatable_and_default_keeps_summary(self):
        args = [sys.executable, "-B", "formula_chain_review.py"]
        first = subprocess.run(args + ["--json"], cwd=ROOT, capture_output=True, timeout=35)
        second = subprocess.run(args + ["--json"], cwd=ROOT, capture_output=True, timeout=35)
        self.assertEqual((first.returncode, first.stderr), (0, b""))
        self.assertEqual((second.returncode, second.stderr), (0, b""))
        self.assertEqual(first.stdout, second.stdout)
        text = first.stdout.decode("utf-8")
        self.assertIn("相串联", text)
        self.assertNotIn(str(ROOT), text)
        self.assertEqual(len(json.loads(text)["cases"]), 13)
        default = subprocess.run(args, cwd=ROOT, capture_output=True, timeout=35)
        self.assertEqual((default.returncode, default.stderr), (0, b""))
        self.assertEqual(default.stdout.decode("utf-8").splitlines()[-1],
                         "汇总：6/6 组完成；13 个情景，0 个存在差异，0 个执行错误")


if __name__ == "__main__":
    unittest.main()

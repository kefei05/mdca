"""扩展公式链的命令入口、独立凭据和算例清单。"""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import formula_chain_cases as cases
import formula_chain_review as review


ROOT = Path(__file__).resolve().parent


class FormulaChainExtendedTests(unittest.TestCase):
    def run_json(self, main=None):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = (main or (lambda: review.main_extended(json_output=True)))()
        self.assertEqual(err.getvalue(), "")
        return rc, json.loads(out.getvalue())

    @staticmethod
    def lookup(document, case_id):
        return next(case for case in document["cases"] if case["id"] == case_id)

    def test_extended_modes_share_the_frozen_inventory_and_hand_evidence(self):
        args = [sys.executable, "-B", "formula_chain_review.py"]
        outputs = [subprocess.run(args + options, cwd=ROOT, capture_output=True, timeout=55)
                   for options in (["--extended", "--json"], ["--json", "--extended"], ["--extended"])]
        for process in outputs:
            self.assertEqual((process.returncode, process.stderr), (0, b""))
        self.assertEqual(outputs[0].stdout, outputs[1].stdout)
        report = json.loads(outputs[0].stdout.decode("utf-8"))
        summary = report["summary"]
        self.assertEqual((summary["groups"], summary["completed_groups"], summary["scenarios"]), (9, 9, 25))
        self.assertEqual((summary["differences"], summary["errors"]), (0, 0))
        self.assertEqual([row["id"] for row in report["cases"][13:]], [f"SYN-X523-{i:02d}" for i in range(1, 13)])
        self.assertEqual([summary["partitions"][part]["scenarios"] for part in ("legacy", "extended")], [13, 12])
        rc, old = self.run_json(review.main_json)
        self.assertEqual(rc, 0)
        self.assertEqual(old["cases"], report["cases"][:13])
        check = self.lookup(report, "SYN-X523-02")
        self.assertEqual(check["engineering"]["actual"]["status"], "BLOCK")
        self.assertEqual(check["legacy"]["actual"]["status"], "POINT_PASS")
        self.assertEqual(check["verification"], "matches_expectation")
        network = self.lookup(report, "SYN-X523-09")
        exact = next(row for row in network["observations"] if row["path"][-1] == "denominator_exact_W"
                     and row["expected"] == "8")
        self.assertEqual((exact["actual"], exact["present"], exact["matches"], exact["unit"], exact["unit_basis"]),
                         ("8", True, True, "W", "expected"))
        text = outputs[2].stdout.decode("utf-8")
        self.assertIn("9/9 组完成；25 个情景", text)
        self.assertIn("BLOCK", text)
        self.assertIn("保留", text)
        self.assertIn("denominator_exact_W", text)

    def test_inventory_rejects_removed_repeated_and_reordered_group_or_case(self):
        source = cases.extended_groups
        for operation in ("missing group", "missing case", "duplicate case", "out of order"):
            with self.subTest(operation=operation):
                data = source()
                items = data[0]["cases"]
                if operation == "missing group":
                    data.pop()
                elif operation == "missing case":
                    items.pop()
                elif operation == "duplicate case":
                    items[1] = items[0]
                else:
                    items.reverse()
                with patch.object(cases, "extended_groups", return_value=data):
                    rc, report = self.run_json()
                self.assertEqual(rc, 1)
                self.assertIn("extended_inventory_mismatch", report["suite_errors"])

        original = list(review.groups())
        title, check, examples = original[0]
        duplicate_case = [(title, check, [examples[0], examples[0], examples[2]]), *original[1:]]
        for data in (original[1:], original[:5] + original[:1], original[::-1], duplicate_case):
            with patch.object(review, "groups", return_value=data):
                rc, report = self.run_json(review.main_json)
                self.assertEqual(rc, 1)
                self.assertIn("legacy_inventory_mismatch", report["suite_errors"])
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    self.assertEqual(review.main(), 1)

    def test_missing_extended_library_keeps_original_group_results(self):
        with patch.dict(sys.modules, {"formula_chain_cases": None}):
            rc, report = self.run_json()
        self.assertEqual(rc, 1)
        self.assertEqual(len(report["cases"]), 13)
        self.assertEqual(report["suite_errors"], ["extended_inventory_mismatch"])

    def test_numeric_input_finding_and_required_coverage_corruption_are_independent(self):
        run = review.run_extended_case

        def corrupted(case):
            report = run(case)
            name = case["id"]
            engineering = report["engineering_audit"]
            if name == "SYN-X523-01":
                engineering["coverage"]["required_fully_executed"].append("I1_thermal_kcl")
            if name == "SYN-X523-02":
                report["consistency"]["issues"].pop()
            if name == "SYN-X523-05":
                case["document"]["params"]["P_loss"]["unit"] = "kW"
                report["params"]["P_loss"]["unit"] = "kW"
                engineering["original_input"]["params"]["P_loss"]["unit"] = "kW"
            if name == "SYN-X523-08":
                report["case_id"] = "substituted"
                engineering["original_input"]["case_id"] = "substituted"
            if name == "SYN-X523-09":
                for rows in (engineering["checks"], report["consistency"]["execution"]):
                    i3 = next(item for item in rows if item["check"] == "I3_multipoint_consistency")
                    i3["evidence"]["points"][1]["loss_basis"]["Rsa"]["denominator_exact_W"] = "5"
            return report

        with patch.object(review, "run_extended_case", corrupted):
            rc, report = self.run_json()
        self.assertEqual(rc, 1)
        self.assertEqual(report["summary"]["differences"], 5)
        for bad in ("01", "02", "05", "08", "09"):
            self.assertEqual(self.lookup(report, "SYN-X523-" + bad)["verification"], "mismatch")
        self.assertEqual(self.lookup(report, "SYN-X523-05")["parameters"]["P_loss"]["unit"], "W")

    def test_efficiency_denominator_finding_requires_the_exact_loss_parameter(self):
        case_id = "SYN-X523-06"
        code = "C3_efficiency_denom_bug"
        run = review.run_extended_case

        for params, expected_differences in (
                (["eta", "P_out", "P_loss"], []),
                (["eta", "P_out"], ["consistency.issues"]),
                (["eta", "P_out", "Pcu"], ["consistency.issues"])):
            with self.subTest(params=params):
                def replace_params(case):
                    report = run(case)
                    if case["id"] == case_id and expected_differences:
                        issue = next(row for row in report["consistency"]["issues"] if row["code"] == code)
                        issue["params"] = params
                    return report

                with patch.object(review, "run_extended_case", replace_params):
                    rc, report = self.run_json()
                self.assertEqual(self.lookup(report, case_id)["differences"], expected_differences)
                self.assertEqual((rc, report["summary"]["differences"], report["summary"]["errors"]),
                                 (int(bool(expected_differences)), len(expected_differences), 0))

    def test_original_receipts_and_execution_anomalies_cannot_diverge(self):
        run = review.run_extended_case

        def corrupted(case):
            report = run(case)
            saved = report["consistency"]
            number = case["id"][-2:]
            if number == "01":
                saved["thermal_single"]["I1_kcl"]["comparison"]["Tw_model_C"] = 999
            elif number == "08":
                saved["electromagnetic"].clear()
            elif number == "09":
                saved["multipoint"]["points"][1]["loss_basis"]["Rsa"]["denominator_exact_W"] = "5"
            elif number == "12":
                saved["topology"]["comparison"] = {"forged": True}
            elif number in ("02", "03", "04"):
                check = "I4_topology_reduction" if number == "04" else "C2a_copper_loss_ohm"
                for rows in (saved["execution"], report["engineering_audit"]["checks"]):
                    row = next(row for row in rows if row["check"] == check)
                    row["anomaly"] = number != "02"
            return report

        with patch.object(review, "run_extended_case", corrupted):
            rc, document = self.run_json()
        self.assertEqual(rc, 1)
        self.assertEqual(document["summary"]["differences"], 7)
        self.assertEqual(document["summary"]["errors"], 0)
        for index in (1, 2, 3, 4, 8, 9, 12):
            self.assertEqual(self.lookup(document, f"SYN-X523-{index:02d}")["verification"], "mismatch")

    def test_matching_receipt_copies_still_require_independent_comparison_values(self):
        run = review.run_extended_case

        def corrupted(case):
            report = run(case)
            number = case["id"][-2:]
            if number not in ("01", "05", "06"):
                return report
            raw = report["consistency"]
            if number == "01":
                check, receipt = "I1_thermal_kcl", raw["thermal_single"]["I1_kcl"]
                field, value = "Tw_model_C", 999
            elif number == "05":
                check = "C3a_mech_power"
                receipt = raw["electromagnetic"][check]
                field, value = "high_precision_approximation", {
                    **receipt["comparison"]["high_precision_approximation"], "reference": "987.10"}
            else:
                check = "C1c_back_emf"
                receipt = raw["electromagnetic"][check]
                field, value = "threshold", 123
            receipt["comparison"][field] = value
            for rows in (raw["execution"], report["engineering_audit"]["checks"]):
                evidence = next(row["evidence"] for row in rows if row["check"] == check)
                evidence["comparison"][field] = value
            return report

        with patch.object(review, "run_extended_case", corrupted):
            rc, document = self.run_json()
        self.assertEqual(rc, 1)
        self.assertEqual(document["summary"]["differences"], 3)
        self.assertEqual(document["summary"]["errors"], 0)

    def test_observation_and_expected_number_inventory_cannot_silently_lose_a_field(self):
        source = cases.extended_groups
        observe = cases.observe_case
        run = review.run_extended_case
        field = ["engineering_audit", "checks", "C3a_mech_power", "evidence", "comparison", "reference"]

        def corrupted(case):
            report = run(case)
            if case["id"] == "SYN-X523-05":
                check = "C3a_mech_power"
                report["consistency"]["electromagnetic"][check]["comparison"]["reference"] = 999
                for rows in (report["consistency"]["execution"], report["engineering_audit"]["checks"]):
                    next(row for row in rows if row["check"] == check)["evidence"]["comparison"]["reference"] = 999
            return report

        def dropped(case, report):
            observed = observe(case, report)
            return [row for row in observed if case["id"] != "SYN-X523-05" or row["path"] != field]

        with patch.object(review, "run_extended_case", corrupted), patch.object(cases, "observe_case", dropped):
            rc, document = self.run_json()
        self.assertEqual(rc, 1)
        self.assertEqual(self.lookup(document, "SYN-X523-05")["verification"], "mismatch")

        with patch.object(review, "run_extended_case", corrupted), patch.object(
                cases, "observe_case", side_effect=lambda case, report: iter(observe(case, report))):
            rc, document = self.run_json()
        self.assertEqual(rc, 1)
        self.assertEqual(document["summary"]["differences"], 1)
        self.assertEqual(document["summary"]["errors"], 0)
        target = self.lookup(document, "SYN-X523-05")
        row = next(row for row in target["observations"] if row["path"] == field)
        self.assertEqual(row["actual"], 999)
        self.assertFalse(row["matches"])

        suite = source()
        expectation = suite[1]["cases"][0]["expected"]
        expectation["values"] = [row for row in expectation["values"]
                                 if not (row["check"] == field[2] and row["path"] == field[4:])]
        with patch.object(cases, "extended_groups", return_value=suite):
            rc, report = self.run_json()
        self.assertEqual(rc, 1)
        self.assertIn("extended_inventory_mismatch", report["suite_errors"])

    def test_declared_number_specs_are_checked_even_when_the_observer_follows_a_bad_contract(self):
        contract = cases.observation_contract
        field = ("engineering_audit", "checks", "C3a_mech_power", "evidence", "comparison", "reference")
        for distortion in ("missing", "unit", "value", "tolerance", "check"):
            with self.subTest(distortion=distortion):
                def incorrect(case):
                    for path, expected, unit, tolerance in contract(case):
                        if case["id"] == "SYN-X523-05" and path == field:
                            if distortion == "missing":
                                continue
                            if distortion == "unit":
                                unit = "kW"
                            elif distortion == "value":
                                expected += 5e-13
                            elif distortion == "tolerance":
                                tolerance = 1e-7
                            else:
                                path = (*path[:2], "C2a_copper_loss_ohm", *path[3:])
                                expected = 3.0
                        yield path, expected, unit, tolerance

                with patch.object(cases, "observation_contract", incorrect):
                    rc, report = self.run_json()
                self.assertEqual(rc, 1)
                self.assertEqual(report["summary"]["differences"], 1)
                self.assertEqual(report["summary"]["errors"], 0)
                target = self.lookup(report, "SYN-X523-05")
                self.assertIn("observation.value_contract", target["differences"])

    def test_one_shot_groups_run_all_cases_and_provider_exceptions_are_structured(self):
        groups = cases.extended_groups()
        for group in groups:
            group["cases"] = iter(group["cases"])
        with patch.object(cases, "extended_groups", return_value=iter(groups)):
            rc, report = self.run_json()
        self.assertEqual(rc, 0)
        self.assertEqual(report["summary"]["partitions"]["extended"]["scenarios"], 12)
        self.assertEqual(report["cases"][-1]["id"], "SYN-X523-12")

        with patch.object(cases, "extended_groups", side_effect=RuntimeError("D:/INJECTED-SUITE")):
            rc, report = self.run_json()
        self.assertEqual(rc, 1)
        self.assertIn("extended_inventory_mismatch", report["suite_errors"])
        self.assertEqual(len(report["cases"]), 13)
        self.assertNotIn("INJECTED", json.dumps(report))

    def test_legacy_text_keeps_later_cases_and_does_not_expose_exception_paths(self):
        run = review.run_scenario

        def corrupted(case_id, parameters):
            if case_id == "formula-review-2":
                raise RuntimeError("D:/INJECTED-ERROR")
            return run(case_id, parameters)

        text = StringIO()
        with patch.object(review, "run_scenario", corrupted), redirect_stdout(text):
            self.assertEqual(review.main(), 1)
        self.assertIn("没有分母", text.getvalue())
        self.assertNotIn("INJECTED", text.getvalue())

    def test_runtime_error_is_local_and_outputs_do_not_include_raw_paths(self):
        run = review.run_extended_case

        def corrupted(case):
            if case["id"] == "SYN-X523-05":
                print("D:/INJECTED-OUTPUT")
                raise RuntimeError("D:/INJECTED-ERROR")
            return run(case)

        with patch.object(review, "run_extended_case", corrupted):
            rc, document = self.run_json()
        self.assertEqual(rc, 1)
        self.assertEqual(document["summary"]["errors"], 1)
        self.assertEqual(self.lookup(document, "SYN-X523-05")["error"], "scenario_execution_error")
        self.assertEqual(document["cases"][-1]["verification"], "matches_expectation")
        self.assertNotIn("INJECTED", json.dumps(document))


if __name__ == "__main__":
    unittest.main()

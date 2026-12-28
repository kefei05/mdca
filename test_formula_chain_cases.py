"""通过正式审计与严格归档回读验证扩展公式链的独立预期。"""

from copy import deepcopy
from decimal import ROUND_DOWN, localcontext
import json
import math
import unittest

from mdca import audit, parse_case_doc

from formula_chain_cases import compare_case, extended_groups, observe_case


def _cases():
    return {case["id"]: case for group in extended_groups() for case in group["cases"]}


def _round_trip(case):
    candidate = parse_case_doc(case["document"], "synthetic-extended-formula")
    if candidate.contract_errors:
        raise AssertionError(candidate.contract_errors)
    report = audit(candidate, plugins=case["plugins"], purpose=case["purpose"])
    return json.loads(json.dumps(report, allow_nan=False))


def _check(report, check):
    row, = (row for row in report["engineering_audit"]["checks"] if row["check"] == check)
    return row


class FormulaChainCasesTests(unittest.TestCase):
    def test_three_groups_and_twelve_stable_ids_with_executed_and_skipped_controls(self):
        groups = extended_groups()
        self.assertEqual([group["id"] for group in groups],
                         ["reference-copper-thermal", "shaft-system-loss", "multipoint-topology"])
        self.assertEqual([len(group["cases"]) for group in groups], [4, 4, 4])
        cases = _cases()
        self.assertEqual(list(cases), [f"SYN-X523-{index:02d}" for index in range(1, 13)])
        checks = {name for case in cases.values() for name in case["expected"]["checks"]}
        self.assertEqual(checks, {"C1c_back_emf", "C2a_copper_loss_ohm", "C3a_mech_power", "C3b_efficiency_closure",
                                  "I1_thermal_kcl", "I2_implied_resistance", "I3_multipoint_consistency",
                                  "I4_topology_reduction"})
        for name in checks:
            with self.subTest(check=name):
                states = {case["expected"]["checks"][name]["status"] for case in cases.values()
                          if name in case["expected"]["checks"]}
                self.assertTrue({"EXECUTED", "SKIPPED"} <= states)
        json.dumps(groups, allow_nan=False)
        cases["SYN-X523-01"]["document"]["params"]["Pcu"]["value"] = 100
        self.assertEqual(_cases()["SYN-X523-01"]["document"]["params"]["Pcu"]["value"], 3)

        # 同组反例与对照也不共享可变期望。
        cases["SYN-X523-05"]["expected"]["values"][0]["path"].clear()
        self.assertEqual(cases["SYN-X523-06"]["expected"]["values"][0]["path"], ["comparison", "reference"])

    def test_all_extended_cases_match_independent_expectations_after_archive_round_trip(self):
        for case in _cases().values():
            with self.subTest(case=case["id"]):
                original = deepcopy(case)
                report = _round_trip(case)
                frozen = json.dumps(report, allow_nan=False)
                observed = observe_case(case, report)
                self.assertEqual(case, original)
                self.assertEqual(report["engineering_audit"]["original_input"], original["document"])
                self.assertEqual(compare_case(case, report), [])
                self.assertTrue(observed)
                self.assertTrue(all(row["present"] and row["matches"] for row in observed))
                self.assertEqual(json.dumps(report, allow_nan=False), frozen)

    def test_shaft_cases_share_the_independent_synthetic_magnetic_flux_reference(self):
        group = next(group for group in extended_groups() if group["id"] == "shaft-system-loss")
        expected_emf = math.sqrt(3) * (2 * math.pi * 60 / 60) * 2 * (125 / 1000)
        for case in group["cases"]:
            with self.subTest(case=case["id"]):
                params = case["document"]["params"]
                self.assertEqual(params["lambda_pm"]["value"], 125)
                self.assertEqual(params["lambda_pm"]["unit"], "mWb")
                self.assertAlmostEqual(params["E_line_pk"]["value"], expected_emf, places=12)
                self.assertTrue(any("电磁转矩能力、机械损耗和整机可实现性均未核对" in line
                                    for line in case["calculation"]))

    def test_high_precision_references_use_independent_decimals_in_a_small_caller_context(self):
        plan = _cases()["SYN-X523-05"]
        with localcontext() as context:
            context.prec = 3
            context.rounding = ROUND_DOWN
            case = _cases()["SYN-X523-05"]
        self.assertEqual(case["expected"]["values"], plan["expected"]["values"])
        good = _round_trip(case)
        for check in ("C1c_back_emf", "C3a_mech_power"):
            for field, wrong in (("reference", "987.10"), ("relative_error", "3E-20"),
                                 ("reference", "1e999999")):
                with self.subTest(check=check, field=field, wrong=wrong):
                    bad = deepcopy(good)
                    comparison = _check(bad, check)["evidence"]["comparison"]["high_precision_approximation"]
                    comparison[field] = wrong
                    finding, = (row for row in observe_case(case, bad) if not row["matches"])
                    self.assertEqual(finding["path"][-2:], ["high_precision_approximation", field])
                    self.assertEqual(finding["actual"], wrong)

    def test_observations_expose_wrong_value_missing_reason_and_status_independently(self):
        case = _cases()["SYN-X523-01"]
        report = _round_trip(case)
        engine = report["engineering_audit"]
        engine["status"] = "PASS"
        check = _check(report, "I1_thermal_kcl")
        check["evidence"]["comparison"]["Tw_exact"]["model_C"] = "46"
        check["nodes"]["Ts"].pop("reason")
        failures = {tuple(row["path"]): row for row in observe_case(case, report) if not row["matches"]}
        self.assertEqual((failures[("engineering_audit", "status")]["expected"],
                          failures[("engineering_audit", "status")]["actual"]), ("INCOMPLETE", "PASS"))
        check_path = ("engineering_audit", "checks", "I1_thermal_kcl")
        formula = failures[(*check_path, "evidence", "comparison", "Tw_exact", "model_C")]
        self.assertEqual((formula["expected"], formula["actual"], formula["unit"]), ("45", "46", "°C"))
        missing = failures[(*check_path, "nodes", "Ts", "reason")]
        self.assertEqual(missing["expected"], "stator_comparison_tolerance_not_approved")
        self.assertIsNone(missing["actual"])
        self.assertFalse(missing["present"])
        self.assertEqual(len(compare_case(case, report)), 3)
        json.dumps(list(failures.values()), allow_nan=False)

    def test_thermal_projection_cannot_disagree_with_its_unchanged_fraction(self):
        case = _cases()["SYN-X523-01"]
        report = _round_trip(case)
        comparison = _check(report, "I1_thermal_kcl")["evidence"]["comparison"]
        self.assertEqual(comparison["Tw_exact"]["model_C"], "45")
        comparison["Tw_model_C"] = math.nextafter(comparison["Tw_model_C"], math.inf)
        failure, = (row for row in observe_case(case, report) if not row["matches"])
        self.assertEqual(failure["path"][-1], "Tw_model_C")

    def test_point_denominator_cannot_be_copied_between_independent_operating_points(self):
        case = _cases()["SYN-X523-09"]
        report = _round_trip(case)
        first, second = _check(report, "I3_multipoint_consistency")["evidence"]["points"]
        second["loss_basis"]["Rsa"] = deepcopy(first["loss_basis"]["Rsa"])
        failures = {tuple(row["path"]): row for row in observe_case(case, report) if not row["matches"]}
        path = ("engineering_audit", "checks", "I3_multipoint_consistency", "evidence",
                "points", 1, "loss_basis", "Rsa", "denominator_exact_W")
        self.assertEqual((failures[path]["expected"], failures[path]["actual"], failures[path]["unit"]), ("8", "5", "W"))
        self.assertTrue(any("components" in difference for difference in compare_case(case, report)))

    def test_float_projection_tolerance_does_not_mask_a_different_mechanical_power(self):
        case = _cases()["SYN-X523-05"]
        report = _round_trip(case)
        comparison = _check(report, "C3a_mech_power")["evidence"]["comparison"]
        comparison["reference"] += 5e-13
        self.assertEqual(compare_case(case, report), [])
        comparison["reference"] += 1e-5
        failure, = (row for row in observe_case(case, report) if not row["matches"])
        self.assertEqual(failure["path"][-3:], ["evidence", "comparison", "reference"])
        self.assertEqual(failure["unit"], "W")
        self.assertEqual(failure["abs_tol"], 1e-12)


if __name__ == "__main__":
    unittest.main()

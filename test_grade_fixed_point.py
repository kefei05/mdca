"""核对精确热平衡裕量的分级绑定及旧档回放。"""
from copy import deepcopy
from fractions import Fraction
import json
import unittest

from mdca import audit, parse_case_doc
from mdca.grading import grade


def _report(rws, *, box=False, hotspot=False, limit=30.3, delta=0, scaling=False):
    inputs = {"Ta": (20, "C"), "Pcu": (1, "W"), "Pfe": (0, "W"), "Rws": (0.05 if box else rws, "K/W"),
              "Rsa": (0.2, "K/W"), "Tref": (20, "C"), "alpha": (0, "1/K")}
    params = {name: {"value": value, "unit": unit, "verified": True} for name, (value, unit) in inputs.items()}
    if box:
        params["Rws"]["interval"] = [0.05, rws]
    doc = {"schema": "1.0", "case_id": "grade-exact-thermal", "source_type": "human", "params": params,
           "reported": {"Tw": {"value": 20.25 if box else 20.3, "unit": "C",
                               "palette": {"temp_basis": "hotspot" if hotspot else "mean"}}},
           "limits": {"Tw_max": limit, "temperature_type": "mean"},
           "calibration": {"source_type": "simulation_hifi", "delta_cal_K": delta}}
    plugins = ("thermal",)
    if scaling:
        geometry = {"Z": 12, "P_slot": 21, "L": 11, "D_gap": 56, "g": 0.4, "A_case": 0.025, "L_ins": 0.18}
        doc["scaling"] = {"reference_geometry": dict(geometry), "geometry": geometry, "relative_uncertainty": 0.25,
                          "reference_R": {"Rws": 0.1, "Rsa": 0.2, "Rrs": 1}}
        plugins = ("thermal", "scaling")
    return audit(parse_case_doc(doc, "synthetic-fixed-point"), plugins=plugins, purpose="thermal")


def _archived(report):
    return json.loads(json.dumps(report, allow_nan=False))


def _precision_records(report, branch):
    return (report["temperature"]["winding_precision"][branch],
            report["verdict_box" if branch == "interval" else "verdict_point"]["winding_precision"])


class GradeFixedPointTests(unittest.TestCase):
    def test_exact_threshold_compares_before_float_projection_for_point_and_box(self):
        for box in (False, True):
            branch = "interval" if box else "point"
            for resistance, rule in ((0.09999999999999998, "X1_eligible"), (0.1, "X1_eligible"),
                                     (0.10000000000000002, "R1_small_margin")):
                with self.subTest(box=box, resistance=resistance):
                    report = _archived(_report(resistance, box=box))
                    precision, mirror = _precision_records(report, branch)
                    self.assertEqual(precision, mirror)
                    original = deepcopy(report)
                    exact = Fraction("30.3") - Fraction("20.2") - Fraction(str(resistance))
                    self.assertEqual(precision["equilibrium"]["margin_exact_K"], str(exact))
                    result = grade(report)
                    self.assertEqual(result["features"]["margin_unrounded_K"], 10)
                    self.assertEqual(result["features"]["margin_K"], 10)
                    self.assertEqual(result["features"]["margin_source"],
                                     "box_equilibrium" if box else "point_equilibrium")
                    self.assertEqual(result["rule"], rule)
                    self.assertEqual(report, original)

    def test_valid_box_uses_the_calibrated_upper_end_instead_of_the_point(self):
        report = _archived(_report(0.1, box=True, delta=0.00001))
        point, _ = _precision_records(report, "point")
        box, _ = _precision_records(report, "interval")
        self.assertEqual(point["equilibrium"]["corrected_exact_C"], str(Fraction("20.25001")))
        self.assertEqual(box["equilibrium"]["corrected_exact_C"], [str(Fraction("20.25001")), str(Fraction("20.30001"))])
        result = grade(report)
        self.assertEqual(result["rule"], "R1_small_margin")
        self.assertEqual(result["features"]["margin_unrounded_K"], float(Fraction("9.99999")))

    def test_scaled_evidence_uses_the_effective_box_instead_of_the_original_point(self):
        report = _archived(_report(0.15, scaling=True, limit=45))
        self.assertNotEqual(report["params"]["Rws"]["value"],
                            report["engineering_audit"]["original_input"]["params"]["Rws"]["value"])
        self.assertEqual(grade(report)["features"]["margin_source"], "box_equilibrium")
        self.assertEqual(grade(report)["features"]["margin_unrounded_K"], 24.625)
        report["scaling"]["intervals"]["Rws"][1] = 0.25
        self.assertNotEqual(grade(report)["tier"], "external")

    def test_marked_but_unreliable_precision_cannot_upgrade_a_pass(self):
        valid = _archived(_report(0.10000000000000002))
        external_peer = _archived(_report(0.09999999999999998))
        for fault in ("one_mirror", "boolean_version", "noncanonical", "spliced_pair", "bad_projection",
                      "bad_iteration", "not_converged", "limit_changed", "wrong_unit", "missing_peer",
                      "swapped_model_input"):
            with self.subTest(fault=fault):
                report = deepcopy(valid)
                record, mirror = _precision_records(report, "point")
                if fault == "one_mirror":
                    record["equilibrium"]["corrected_exact_C"] = "20"
                elif fault in ("boolean_version", "noncanonical", "bad_projection"):
                    for row in (record, mirror):
                        if fault == "boolean_version":
                            row["equilibrium"]["version"] = True
                        elif fault == "noncanonical":
                            row["equilibrium"]["limit_exact_C"] = "606/20"
                        else:
                            row["margin_K"] = 999
                elif fault in ("spliced_pair", "swapped_model_input"):
                    exterior, _ = _precision_records(external_peer, "point")
                    record.update(equilibrium=deepcopy(exterior["equilibrium"]), margin_K=exterior["margin_K"])
                    mirror.update(deepcopy(record))
                    if fault == "swapped_model_input":
                        report["params"] = deepcopy(external_peer["params"])
                elif fault == "bad_iteration":
                    record["corrected_C"] = mirror["corrected_C"] = "20"
                elif fault == "not_converged":
                    report["coupling"]["status"] = "NOT_RUN"
                elif fault == "limit_changed":
                    report["limits"]["Tw_max"] = 40
                elif fault == "wrong_unit":
                    report["params"]["Rsa"]["unit"] = "W"
                else:
                    del mirror["equilibrium"]
                audited = deepcopy(report)
                result = grade(report)
                self.assertEqual(result["tier"], "manual")
                self.assertEqual(result["features"]["overall_status"], "POINT_PASS")
                self.assertEqual(result["features"]["margin_source"], "invalid_thermal_equilibrium")
                self.assertIsNone(result["features"]["margin_unrounded_K"])
                self.assertEqual(report, audited)

    def test_incompatible_winding_basis_never_exposes_either_exact_margin(self):
        report = _archived(_report(0.1, box=True, hotspot=True))
        result = report["engineering_audit"]
        self.assertEqual(result["thermal_limit_comparison"]["status"], "UNAVAILABLE")
        original_status = result["status"]
        for branch in ("point", "interval"):
            for row in _precision_records(report, branch):
                self.assertIsNone(row["margin_K"])
                self.assertIsNone(row["equilibrium"]["margin_exact_K"])
                self.assertTrue(row["equilibrium"]["corrected_exact_C"])
                row["equilibrium"]["margin_exact_K"] = "1000"
        graded = grade(report)
        self.assertEqual(result["status"], original_status)
        self.assertNotEqual(graded["tier"], "external")
        self.assertEqual(graded["features"]["margin_source"], "winding_temperature_type_mismatch")
        for field in ("margin_K", "margin_unrounded_K", "distance_to_limit_K", "distance_to_limit_unrounded_K"):
            self.assertIsNone(graded["features"][field])

    def test_new_evidence_cannot_restore_margin_when_disable_markers_are_removed(self):
        report = _archived(_report(0.1, box=True, hotspot=True))
        engineering = report["engineering_audit"]
        del engineering["thermal_limit_comparison"]
        engineering["status_reasons"] = []
        engineering["evidence"]["unresolved"] = []
        for branch in ("point", "interval"):
            for row in _precision_records(report, branch):
                evidence = row["equilibrium"]
                corrected = evidence["corrected_exact_C"]
                margin = Fraction(evidence["limit_exact_C"]) - Fraction(corrected if branch == "point" else corrected[-1])
                evidence["margin_exact_K"] = str(margin)
                row["margin_K"] = float(margin)
        graded = grade(report)
        self.assertEqual(graded["features"]["margin_source"], "winding_temperature_type_mismatch")
        self.assertIsNone(graded["features"]["margin_unrounded_K"])
        self.assertNotEqual(graded["tier"], "external")

    def test_durable_declaration_prevents_point_or_box_from_downgrading_to_legacy_precision(self):
        for box in (False, True):
            with self.subTest(box=box):
                report = _archived(_report(0.10000000000000002, box=box))
                branches = ["point", "interval"] if box else ["point"]
                engineering = report["engineering_audit"]
                self.assertEqual(engineering["thermal_equilibrium"], {"version": 1, "branches": branches})
                for branch in branches:
                    for row in _precision_records(report, branch):
                        row.pop("equilibrium")
                if box:
                    report["box_coupling"].pop("equilibrium_check")
                result = grade(report)
                self.assertNotEqual(result["tier"], "external")
                self.assertEqual(result["features"]["margin_source"], "invalid_thermal_equilibrium")
                self.assertIsNone(result["features"]["margin_K"])

    def test_declared_branches_must_match_even_when_both_evidence_mirrors_agree(self):
        report = _archived(_report(0.1, box=True))
        declaration = report["engineering_audit"]["thermal_equilibrium"]
        declaration["branches"] = ["point"]
        result = grade(report)
        self.assertNotEqual(result["tier"], "external")
        self.assertEqual(result["features"]["margin_source"], "invalid_thermal_equilibrium")

    def test_version_and_coverage_must_match_the_actual_solver_branches(self):
        keys = ("comparison_basis", "corrected_point_exact_C", "corrected_interval_exact_C")
        for box in (False, True):
            valid = _archived(_report(0.1, box=box, limit=45))
            self.assertEqual(grade(valid)["tier"], "external")
            for fault in ("marker", "whole_scope", "no_archive", "basis", "point", "interval",
                          "point_text", "interval_text", "coverage_only", "mirror_only"):
                with self.subTest(box=box, fault=fault):
                    report = deepcopy(valid)
                    engineering = report["engineering_audit"]
                    winding = engineering["thermal_interval_coverage"]["winding"]
                    if fault == "marker":
                        del engineering["thermal_equilibrium"]
                    elif fault == "whole_scope":
                        del engineering["thermal_interval_coverage"]
                    elif fault == "no_archive":
                        del report["engineering_audit"]
                    elif fault in ("basis", "point", "interval"):
                        del winding[keys[("basis", "point", "interval").index(fault)]]
                    elif fault == "point_text":
                        winding["corrected_point_exact_C"] = "20"
                    elif fault == "interval_text":
                        winding["corrected_interval_exact_C"] = ["20", "21"]
                    elif fault == "coverage_only":
                        del engineering["thermal_equilibrium"]
                        for branch in ("point", "interval") if box else ("point",):
                            for record in _precision_records(report, branch):
                                del record["equilibrium"]
                        if box:
                            del report["box_coupling"]["equilibrium_check"]
                    else:
                        del engineering["thermal_equilibrium"]
                        for key in keys:
                            del winding[key]
                    saved = deepcopy(report)
                    for _ in range(2):
                        graded = grade(report)
                        self.assertEqual(graded["tier"], "manual")
                        self.assertEqual(graded["features"]["margin_source"], "invalid_thermal_equilibrium")
                        self.assertIsNone(graded["features"]["margin_K"])
                    self.assertEqual(report, saved)

    def test_explicitly_rejected_precision_cannot_use_the_iteration_projection(self):
        for branch, verdict in (("point", "verdict_point"), ("interval", "verdict_box")):
            with self.subTest(branch=branch):
                report = _archived(_report(0.10000000000000002, box=branch == "interval"))
                report["engineering_audit"].pop("thermal_equilibrium")
                for name in (("point", "interval") if branch == "interval" else ("point",)):
                    for row in _precision_records(report, name):
                        row.pop("equilibrium")
                        row["margin_K"] = None
                if "box_coupling" in report:
                    report["box_coupling"].pop("equilibrium_check")
                report[verdict]["reasons"] = ["equilibrium_evidence_invalid"]
                result = grade(report)
                self.assertEqual(result["features"]["margin_source"], "invalid_thermal_equilibrium")
                self.assertIsNone(result["features"]["margin_K"])
                self.assertNotEqual(result["tier"], "external")

    def test_legacy_archived_projection_remains_a_legacy_replay(self):
        report = {"audit": {"overall_status": "POINT_PASS"}, "limits": {"Tw_max": 30.3},
                  "temperature": {"winding_corrected_C": 20.3}, "calibration": {"present": True}}
        result = grade(report)
        self.assertEqual(result["rule"], "X1_eligible")
        self.assertEqual(result["features"]["margin_source"], "legacy_rounded_point")
        self.assertIsNone(result["features"]["margin_unrounded_K"])

        report = _archived(_report(0.1, box=True, limit=45))
        engineering = report["engineering_audit"]
        del engineering["thermal_equilibrium"]
        winding = engineering["thermal_interval_coverage"]["winding"]
        for key in ("comparison_basis", "corrected_point_exact_C", "corrected_interval_exact_C"):
            del winding[key]
        for branch in ("point", "interval"):
            for record in _precision_records(report, branch):
                del record["equilibrium"]
        del report["box_coupling"]["equilibrium_check"]
        result = grade(report)
        self.assertEqual(result["tier"], "external")
        self.assertEqual(result["features"]["margin_source"], "box_corner_solvers")
        self.assertEqual(result["features"]["margin_unrounded_K"], 45 - winding["compared_interval_C"][1])


if __name__ == "__main__":
    unittest.main()

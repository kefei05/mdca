"""核对 C2b 实际参考电阻的原始温标和来源。"""
from copy import deepcopy
import unittest

from mdca import audit, parse_case_doc
from mdca.inverter import audit_electromagnetic_chain
from test_audit_p0 import thermal_case


CHECK = "C2b_turn_scaling_R"
MISMATCH = "C2_turn_scaling_mismatch"
LINEAR = "C2_turn_scaling_linear_bug"


def _resistance(value, temp=None, unit="Ohm", **palette):
    if temp is not None:
        palette["temp_basis"] = temp
    return {"value": value, "unit": unit, "palette": palette}


def _case(ref_temp="100C"):
    doc = thermal_case()
    doc["params"].update({
        "R_phase": _resistance(0.018, "20C", winding_constraint="fixed_total_copper"),
        "N_coil": {"value": 6, "unit": "turns"},
    })
    doc["meta"] = {"N_ref": 8, "R_ref": _resistance(0.032, ref_temp)}
    doc["calibration"] = {"source_type": "simulation_hifi", "delta_cal_K": 0}
    return doc


def _audit(doc, plugins=()):
    return audit(parse_case_doc(doc, "synthetic-c2b-reference"), plugins=plugins, purpose="thermal")


def _record(report):
    return next(row for row in report["engineering_audit"]["checks"] if row["check"] == CHECK)


def _detail(report):
    return report["consistency"]["electromagnetic"][CHECK]


class C2bReferenceBasisTest(unittest.TestCase):
    def test_different_meta_reference_temperature_uses_existing_review_in_a_and_b(self):
        doc = _case()
        for plugins in ((), "thermal"):
            with self.subTest(plugins=plugins):
                report = _audit(doc, plugins)
                row = _record(report)
                self.assertEqual(row["status"], "SKIPPED")
                self.assertEqual(row["reason"], "precondition_unmet")
                self.assertEqual(row["finding_codes"], [MISMATCH])
                self.assertIsNone(row["evidence"])
                issue, = [item for item in report["consistency"]["issues"] if item["code"] == MISMATCH]
                self.assertEqual(issue["severity"], "REVIEW")
                self.assertEqual(issue["params"], ("R_phase", "R_ref"))
                self.assertIn("R_phase（20C）和 R_ref（100C）", issue["message"])
                self.assertEqual(report["engineering_audit"]["status"], "INCOMPLETE")
                self.assertIn(MISMATCH, report["engineering_audit"]["status_reasons"])
                detail = _detail(report)
                self.assertEqual(detail["declared_model"], "fixed_total_copper")
                self.assertIsNone(detail["selected_model"])
                self.assertEqual((detail["R_fixed_wire_Ohm"], detail["R_fixed_total_copper_Ohm"]), (0.024, 0.018))
                self.assertEqual(detail["reference_basis"], {
                    "R_phase_path": "params.R_phase", "R_ref_path": "meta.R_ref",
                    "temperature_bases_match": False, "R_phase_temp_basis": "20C", "R_ref_temp_basis": "100C",
                })
                self.assertEqual(report["engineering_audit"]["original_input"]["meta"], doc["meta"])

    def test_direct_kernel_and_formal_audit_share_meta_reference_temperature_comparison(self):
        for label, matched in (("20C", True), ("20°C", True), ("20℃", True), ("20.001℃", False)):
            with self.subTest(label=label):
                doc = _case(label)
                result, findings = audit_electromagnetic_chain(doc["params"], meta=doc["meta"])
                formal = _audit(doc)
                self.assertEqual(result["details"][CHECK], _detail(formal))
                self.assertEqual(CHECK in result["checks_run"], matched)
                self.assertEqual([item.code for item in findings], [] if matched else [MISMATCH])
                self.assertEqual(result["details"][CHECK]["reference_basis"]["temperature_bases_match"], matched)

    def test_public_kernel_has_no_override_for_the_reference_temperature(self):
        doc = _case("100C")
        with self.assertRaisesRegex(TypeError, "meta_r_ref_temp_basis"):
            audit_electromagnetic_chain(doc["params"], meta=doc["meta"], meta_r_ref_temp_basis="20C")
        direct, direct_findings = audit_electromagnetic_chain(doc["params"], meta=doc["meta"])
        self.assertNotIn(CHECK, direct["checks_run"])
        self.assertEqual([item.code for item in direct_findings], [MISMATCH])
        self.assertEqual(direct["details"][CHECK]["reference_basis"]["R_ref_temp_basis"], "100C")

    def test_non_string_and_blank_temperatures_do_not_suppress_the_linear_finding_for_meta(self):
        for field in ("R_phase", "R_ref"):
            for label in (True, False, ["100C"], [], {"value": "100C"}, {}, 100, "", " ", None):
                with self.subTest(field=field, label=label):
                    doc = _case()
                    doc["params"]["R_phase"]["value"] = 0.024
                    if field == "R_phase":
                        doc["params"]["R_phase"]["palette"]["temp_basis"] = label
                    else:
                        doc["meta"]["R_ref"]["palette"]["temp_basis"] = label
                    report = _audit(doc)
                    self.assertEqual(report["engineering_audit"]["status"], "BLOCK")
                    self.assertEqual(_record(report)["finding_codes"], [LINEAR])
                    self.assertEqual(_record(report)["status"], "EXECUTED")
                    detail = _detail(report)
                    self.assertEqual(detail["reference_basis"], {
                        "R_phase_path": "params.R_phase", "R_ref_path": "meta.R_ref",
                        "temperature_bases_match": None,
                    })
                    direct, direct_findings = audit_electromagnetic_chain(doc["params"], meta=doc["meta"])
                    self.assertEqual(direct["details"][CHECK], detail)
                    self.assertEqual([item.code for item in direct_findings], [LINEAR])

    def test_params_reference_temperature_path_retains_its_existing_direct_behavior(self):
        doc = _case("20C")
        doc["params"]["R_phase"]["value"] = 0.024
        doc["params"]["R_ref"] = _resistance(0.032, ["100C"])
        direct, findings = audit_electromagnetic_chain(doc["params"], meta=doc["meta"])
        self.assertNotIn(CHECK, direct["checks_run"])
        self.assertEqual([item.code for item in findings], [MISMATCH])
        self.assertEqual(direct["details"][CHECK]["reference_basis"]["R_ref_path"], "params.R_ref")

    def test_edited_case_metadata_is_snapshotted_and_does_not_replace_normalized_value(self):
        doc = _case("20°C")
        doc["meta"]["R_ref"]["value"] = "0.032"
        case = parse_case_doc(doc, "synthetic-c2b-reference")
        first = audit(case, plugins=(), purpose="thermal")
        self.assertEqual(_record(first)["status"], "EXECUTED")
        case.meta["R_ref"]["palette"]["temp_basis"] = "100C"
        second = audit(case, plugins=(), purpose="thermal")
        self.assertEqual(_record(second)["finding_codes"], [MISMATCH])
        self.assertEqual(_detail(second)["reference_basis"]["R_ref_temp_basis"], "100C")
        self.assertEqual(_detail(second)["R_fixed_total_copper_Ohm"], 0.018)
        self.assertEqual(case.original_input["meta"]["R_ref"]["palette"]["temp_basis"], "20°C")
        self.assertEqual(second["engineering_audit"]["original_input"]["meta"]["R_ref"]["value"], "0.032")

    def test_params_precedence_does_not_borrow_the_other_sources_temperature(self):
        doc = _case()
        for label, matches in ((None, None), ("20C", True)):
            with self.subTest(label=label):
                doc["params"]["R_ref"] = _resistance(0.032, label)
                if label is not None:
                    doc["meta"]["R_ref"] = _resistance(0.032, "20℃")
                report = _audit(doc)
                self.assertEqual(_record(report)["status"], "EXECUTED")
                self.assertEqual(_detail(report)["reference_basis"], {
                    "R_phase_path": "params.R_phase", "R_ref_path": "params.R_ref",
                    "temperature_bases_match": matches,
                })
                self.assertEqual([item["path"] for item in report["engineering_audit"]["declarations"]["R_ref"]],
                                 ["params.R_ref", "meta.R_ref"])

    def test_conflicts_and_source_unit_rejections_remain_upstream(self):
        for label in ("duplicate_value", "duplicate_basis", "params_basis", "unit"):
            with self.subTest(label=label):
                doc = _case()
                if label == "duplicate_value":
                    doc["params"]["R_ref"] = _resistance(0.04)
                if label == "duplicate_basis":
                    doc["params"]["R_ref"] = _resistance(0.032, "20C")
                if label == "params_basis":
                    doc["params"]["R_ref"] = doc["meta"].pop("R_ref")
                if label == "unit":
                    doc["meta"]["R_ref"] = _resistance(32, "100C", unit="mOhm")
                report = _audit(doc)
                self.assertEqual(_record(report)["reason"], "dependency_rejected")
                self.assertIsNone(_record(report)["evidence"])
                self.assertNotIn(CHECK, report["consistency"]["electromagnetic"])
                self.assertEqual(report["engineering_audit"]["status"], "BLOCK")
                issues = report["validation"]["issues"]
                self.assertFalse(any(item["code"] == MISMATCH for item in issues))
                if label.startswith("duplicate"):
                    conflict, = [item for item in issues if item["code"] == "V3_palette_mix"]
                    self.assertEqual(conflict["detail"]["reason"], "conflicting_declarations")
                    self.assertEqual(conflict["detail"]["conflicts"],
                                     ["value" if label == "duplicate_value" else "temp_basis"])
                elif label == "unit":
                    failed, = [item for item in issues if item["code"] == "V1_unit"]
                    self.assertEqual(failed["detail"]["path"], "meta.R_ref")
                else:
                    conflict, = [item for item in issues if item["code"] == "V3_palette_mix"]
                    self.assertEqual(conflict["params"], ("R_phase", "R_ref"))

    def test_unmarked_phase_and_missing_constraint_keep_existing_preconditions(self):
        unmarked_phase = _case()
        del unmarked_phase["params"]["R_phase"]["palette"]["temp_basis"]
        report = _audit(unmarked_phase)
        self.assertEqual(_record(report)["status"], "EXECUTED")
        self.assertIsNone(_detail(report)["reference_basis"]["temperature_bases_match"])

        no_constraint = _case()
        del no_constraint["params"]["R_phase"]["palette"]["winding_constraint"]
        report = _audit(no_constraint)
        self.assertEqual(_record(report)["finding_codes"], [MISMATCH])
        issue, = [item for item in report["consistency"]["issues"] if item["code"] == MISMATCH]
        self.assertTrue(issue["message"].startswith("请声明 R_phase.palette.winding_constraint"))
        self.assertIsNone(_detail(report)["selected_model"])

    def test_scalar_unmarked_and_original_linear_fingerprint(self):
        doc = _case()
        for reference in (0.032, "0.032", _resistance(0.032)):
            with self.subTest(reference=reference):
                doc["meta"]["R_ref"] = reference
                report = _audit(doc)
                self.assertEqual(_record(report)["status"], "EXECUTED")
                self.assertEqual(_detail(report)["reference_basis"]["R_ref_path"], "meta.R_ref")
                self.assertIsNone(_detail(report)["reference_basis"]["temperature_bases_match"])
        doc["params"]["R_phase"].update(value=0.024)
        doc["meta"]["R_ref"] = _resistance(0.032, "20℃")
        same = _audit(doc)
        self.assertEqual(_record(same)["finding_codes"], [LINEAR])
        self.assertEqual(_detail(same)["fingerprint"], "winding_resistance_linear_turn_scaling")
        other = deepcopy(doc)
        other["meta"]["R_ref"]["palette"]["temp_basis"] = "100C"
        mismatch = _audit(other)
        self.assertEqual(_record(mismatch)["finding_codes"], [MISMATCH])
        self.assertNotIn("fingerprint", _detail(mismatch))

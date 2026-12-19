"""Astra 第二轮复审问题的可执行反例。"""
import contextlib
import io
import json
import math
from pathlib import Path
import tempfile
import unittest

from mdca import cli, review
from mdca.audit_core import audit, parse_case_doc
from mdca.inverter import audit_multipoint_consistency
from mdca.review_compare import compare_reports
from test_audit_p0 import parameter, thermal_case


def run(doc, *, purpose="thermal"):
    return audit(parse_case_doc(doc, "fixture.json"), (), purpose=purpose)


def check(result, name):
    return next(row for row in result["engineering_audit"]["checks"] if row["check"].startswith(name))


class AstraRegressionTest(unittest.TestCase):
    def test_p0_01_si_prefix_is_case_sensitive(self):
        for key, valid, invalid, criterion in (
            ("lambda_pm", "mWb", "MWb", "C1b"),
            ("Kt", "mN.m/A", "MN.m/A", "C1b"),
            ("R_phase", "Ω", "mΩ", "C2a"),
            ("Ta", "℃", "K", "I1"),
            ("A_slot", "mm²", "MM2", "C2c"),
        ):
            doc = thermal_case()
            doc["params"].update(lambda_pm=parameter(100, "mWb"), p=parameter(2, "1"),
                                 Kt=parameter(300, "mN.m/A"), R_phase=parameter(10/12, "Ohm"),
                                 I_rms=parameter(2, "A"), A_slot=parameter(100, "mm2"),
                                 A_cu_net=parameter(40, "mm2"), K_f=parameter(0.4, "1"))
            doc["params"]["Kt"]["palette"]["current_basis"] = "peak"
            with self.subTest(key=key):
                doc["params"][key]["unit"] = valid
                self.assertTrue(check(run(doc), criterion)["executed"])
                doc["params"][key]["unit"] = invalid
                row = check(run(doc), criterion)
                self.assertFalse(row["executed"])
                self.assertEqual(row["invalid_units"], [key])

    def test_p0_02_conflicting_temperature_and_uncertainty_aliases(self):
        for section, updates, field in (
            ("params", {"Tw": parameter(90, "C")}, "Tw"),
            ("_ai_reported", {"Tw": 80}, "Tw"),
            ("reported", {"Tw": 50, "Tw_unc": 3, "Tw_uncertainty": 0}, "Tw_unc"),
            ("_ai_reported", {"Tw": {"value": 53.33, "unit": "K"}}, "Tw"),
        ):
            with self.subTest(section=section, field=field):
                doc = thermal_case()
                doc.setdefault(section, {}).update(updates)
                result = run(doc)
                self.assertEqual(result["engineering_audit"]["status"], "BLOCK")
                self.assertFalse(check(result, "I1")["executed"])
                self.assertIn(field, check(result, "I1")["rejected_fields"])

    def test_p0_02_conflicting_meta_and_params(self):
        doc = thermal_case()
        doc["params"].update(n_rpm=parameter(0, "rpm"), T_out=parameter(2, "N.m"),
                             P_out=parameter(40*math.pi, "W"))
        doc["meta"] = {"n_rpm": 600}
        result = run(doc)
        self.assertEqual(result["engineering_audit"]["status"], "BLOCK")
        self.assertEqual(check(result, "C3a")["rejected_fields"], {"n_rpm": ["conflicting_declarations"]})
        self.assertFalse(check(result, "C3a")["executed"])

    def test_p0_03_declared_rotor_missing_resistance(self):
        doc = thermal_case()
        doc["reported"]["Tr"] = 1000
        result = run(doc)
        self.assertEqual(result["engineering_audit"]["status"], "INCOMPLETE")
        nodes = check(result, "I1")["nodes"]
        self.assertEqual(nodes["Tw"]["status"], "EXECUTED")
        self.assertEqual(nodes["Ts"]["status"], "NOT_APPLICABLE")
        self.assertEqual(nodes["Tr"]["missing_fields"], ["Rrs"])
        self.assertIsNone(nodes["Tr"]["evidence"])

    def test_p0_04_passive_thermal_bounds(self):
        for key, values in (("Peddy", (-1.5, 0, 1.5)), ("Rrs", (-1, 0, 1))):
            for value in values:
                doc = thermal_case()
                doc["params"][key] = parameter(value, "K/W" if key == "Rrs" else "W")
                peddy = doc["params"]["Peddy"]["value"]
                tw = 20 + (2 * (1 + peddy) + 25) / 0.9
                doc["reported"]["Tw"] = tw
                with self.subTest(key=key, value=value):
                    result = run(doc)
                    bad = value < 0 or (key == "Rrs" and value == 0)
                    self.assertEqual(result["engineering_audit"]["status"], "BLOCK" if bad else "PASS")
                    self.assertEqual("V6_positive" in result["engineering_audit"]["anomalies"], bad)

    def test_p1_01_explicit_zero_total_loss_is_not_replaced(self):
        point = {"Tw": 40, "Ts": 32, "Ta": 20, "Pcu": 10, "Pfe": 2}
        points = [{**point, "Ptot": 0}, dict(point)]
        evidence, _ = audit_multipoint_consistency(points)
        self.assertNotIn("per_point", evidence)
        doc = thermal_case()
        doc["operating_points"] = points
        self.assertFalse(check(run(doc), "I3")["executed"])

    def test_p1_02_scope_change_is_visible_and_not_comparable(self):
        doc = thermal_case()
        cfg = review.load_config()
        rows = [review.review_one("fixture.json", parse_case_doc(doc, "fixture.json"), cfg, (),
                                  purpose=purpose) for purpose in (None, "thermal")]
        compared = compare_reports({"rows": [rows[0]]}, {"rows": [rows[1]], "versions": {}})
        self.assertEqual(compared["unchanged_count"], 0)
        change = compared["changes"][0]["engineering"]
        self.assertEqual(change["comparison"], "scope_changed")
        self.assertEqual(change["fields"]["status"], ["INCOMPLETE", "PASS"])

    def test_p1_03_incomplete_display_has_no_legacy_pass_claim(self):
        doc = thermal_case(None)
        row = review.review_one("fixture.json", parse_case_doc(doc, "fixture.json"), review.load_config(),
                                (), purpose="thermal")
        summary = "\n".join(review.review_lines(row))
        self.assertIn("工程状态 INCOMPLETE", summary)
        self.assertIn("旧版", summary)
        self.assertNotIn("已审项通过", summary)
        self.assertEqual(row["status"], "AUDIT_PASS")

    def test_p1_04_overflow_isolated_and_json_strict(self):
        docs = [thermal_case() for _ in range(3)]
        for doc, case_id in zip(docs, ("first", "overflow", "tail")):
            doc["case_id"] = case_id
        docs[1]["params"].update(n_rpm=parameter(1e308, "rpm"), T_out=parameter(1e308, "N.m"),
                                 P_out=parameter(10, "W"))
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "cases.jsonl"
            path.write_text("\n".join(map(json.dumps, docs)), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                cli.main(["audit", str(path), "--out-dir", root, "--scope", "thermal"])
            def reject(constant):
                self.fail(f"非标准 JSON 常量 {constant}")
            report = json.loads((Path(root) / "audit.json").read_text(encoding="utf-8"), parse_constant=reject)
            self.assertEqual([item["case_id"] for item in report["reports"]], ["first", "tail"])
            self.assertEqual(report["batch_summary"]["execution_errors"], 1)
            self.assertEqual(report["failures"][0]["sequence"], 2)

    def test_p2_01_empty_and_absent_optional_models(self):
        for section, prefix, variants in (
            ("operating_points", "I3", (None, [], [{}, {}],
                                       [{"Tw_calc": 40, "Tw_exp": 40}, {"Tw_calc": 41, "Tw_exp": 41}])),
            ("topology_spec", "I4", (None, {}, {"Req_w": 1}, {"Req_w": 1, "Req_sr": 2, "Rfc": 3})),
        ):
            for raw, expected in zip(variants, ("NOT_APPLICABLE", "SKIPPED", "SKIPPED", "EXECUTED")):
                with self.subTest(section=section, raw=raw):
                    doc = thermal_case()
                    if raw is not None:
                        doc[section] = raw
                    row = check(run(doc), prefix)
                    self.assertEqual(row["status"], expected)
                    if expected == "SKIPPED":
                        self.assertIsNotNone(row["reason"])

    def test_p0_01_approved_aliases_produce_equal_calculations(self):
        for ambient, resistance, area in (("C", "Ohm", "mm2"), ("°C", "Ω", "mm²"),
                                          ("℃", "ohm", "mm²")):
            doc = thermal_case()
            doc["params"]["Ta"]["unit"] = ambient
            doc["params"].update(I_rms=parameter(2, "A"), R_phase=parameter(10/12, resistance),
                                 K_f=parameter(0.4, "1"), A_slot=parameter(100, area),
                                 A_cu_net=parameter(40, "mm2"))
            result = run(doc)
            self.assertEqual(result["engineering_audit"]["status"], "PASS")
            self.assertEqual(check(result, "C2a")["evidence"]["comparison"]["reference"], 10)
            self.assertEqual(check(result, "C2c")["evidence"]["comparison"]["references"],
                             {"net_cu_over_slot": 0.4})
            self.assertEqual(result["params"]["Ta"]["unit"], ambient)

    def test_p0_02_equal_aliases_merge_and_keep_all_origins(self):
        doc = thermal_case()
        tw = doc["reported"]["Tw"]
        doc["params"]["Tw"] = parameter(tw, "℃")
        doc["reported"].update(Tw_unc=0)
        doc["_ai_reported"] = {"Tw": {"value": tw, "unit": "°C"}, "Tw_uncertainty": 0}
        result = run(doc)
        self.assertEqual(result["engineering_audit"]["status"], "PASS")
        sources = result["engineering_audit"]["declarations"]
        self.assertEqual([entry["path"] for entry in sources["Tw"]],
                         ["params.Tw", "reported.Tw", "_ai_reported.Tw"])
        self.assertEqual([entry["path"] for entry in sources["Tw_unc"]],
                         ["reported.Tw_unc", "_ai_reported.Tw_uncertainty"])
        doc["_ai_reported"]["Tw"]["value"] = tw + 1e-12
        conflict = run(doc)
        self.assertEqual(conflict["engineering_audit"]["status"], "BLOCK")
        self.assertNotEqual(conflict["provenance"]["case_hash"], result["provenance"]["case_hash"])

    def test_p0_02_equal_values_with_explicit_basis_conflict_are_rejected(self):
        doc = thermal_case()
        value = doc["reported"]["Tw"]
        doc["reported"]["Tw"] = {"value": value, "unit": "C", "palette": {"temp_basis": "mean"}}
        doc["_ai_reported"] = {"Tw": {"value": value, "unit": "C", "palette": {"temp_basis": "hotspot"}}}
        result = run(doc)
        flags = [issue for issue in result["validation"]["issues"] if issue["code"] == "V3_palette_mix"]
        self.assertEqual(flags[0]["detail"]["conflicts"], ["temp_basis"])
        self.assertEqual(len(flags[0]["detail"]["declarations"]), 2)
        self.assertEqual(result["engineering_audit"]["status"], "BLOCK")

    def test_p0_03_stator_inversion_is_not_a_temperature_tolerance(self):
        doc = thermal_case()
        doc["reported"]["Ts"] = 36
        result = run(doc)
        i1 = check(result, "I1")
        self.assertEqual(i1["status"], "PARTIAL")
        self.assertEqual(i1["nodes"]["Ts"]["reason"], "stator_comparison_tolerance_not_approved")
        self.assertIsNone(i1["nodes"]["Ts"]["evidence"])
        self.assertEqual(check(result, "I2")["nodes"]["Ts"]["status"], "EXECUTED")
        self.assertEqual(result["engineering_audit"]["coverage"]["required_nodes_unreviewed"], ["Ts"])
        self.assertFalse(result["engineering_audit"]["evidence"]["complete"])

    def test_p0_03_block_preserves_unreviewed_node(self):
        doc = thermal_case(51)
        doc["reported"]["Tr"] = 1000
        result = run(doc)
        self.assertEqual(result["engineering_audit"]["status"], "BLOCK")
        self.assertEqual(result["engineering_audit"]["coverage"]["required_nodes_unreviewed"], ["Tr"])
        self.assertTrue(check(result, "I1")["nodes"]["Tw"]["evidence"]["Tw_exceeded"])

    def test_p0_03_valid_rotor_can_run_when_winding_is_missing(self):
        doc = thermal_case(None)
        doc["params"]["Rrs"] = parameter(1, "K/W")
        doc["reported"]["Tr"] = 1e3
        result = run(doc)
        self.assertEqual(result["engineering_audit"]["status"], "BLOCK")
        self.assertTrue(check(result, "I1")["nodes"]["Tr"]["evidence"]["Tr_exceeded"])
        self.assertIsNone(check(result, "I1")["nodes"]["Tw"]["evidence"])
        self.assertFalse(check(result, "I2")["executed"])

    def test_p0_04_zero_eddy_loss_and_missing_eddy_loss_differ(self):
        doc = thermal_case(50)
        doc["params"]["Peddy"]["value"] = 0
        doc["reported"]["Tr"] = 44.4
        result = run(doc)
        rotor = check(result, "I1")["nodes"]["Tr"]
        self.assertEqual(rotor["status"], "EXECUTED")
        self.assertAlmostEqual(rotor["evidence"]["Tr_model_C"], 44.4)
        self.assertEqual(result["engineering_audit"]["status"], "PASS")
        del doc["params"]["Peddy"]
        result = run(doc)
        self.assertEqual(result["engineering_audit"]["status"], "INCOMPLETE")
        self.assertEqual(check(result, "I1")["nodes"]["Tr"]["missing_fields"], ["Peddy"])

    def test_p0_04_negative_rotor_resistance_preserves_winding_evidence(self):
        doc = thermal_case()
        doc["params"]["Rrs"] = parameter(-1, "K/W")
        doc["reported"]["Tr"] = 46
        result = run(doc)
        nodes = check(result, "I1")["nodes"]
        self.assertEqual(nodes["Tw"]["status"], "EXECUTED")
        self.assertIsNone(nodes["Tr"]["evidence"])
        self.assertIn("Rrs", nodes["Tr"]["rejected_fields"])
        self.assertEqual(result["engineering_audit"]["status"], "BLOCK")

    def test_p1_01_explicit_zero_speed_and_point_axis_survive(self):
        doc = thermal_case()
        doc["params"].update(T_out=parameter(2, "N.m"), P_out=parameter(0, "W"),
                             n_rpm=parameter(0, "rpm"))
        self.assertEqual(check(run(doc), "C3a")["evidence"]["comparison"]["reference"], 0)
        evidence, _ = audit_multipoint_consistency([
            {"Tw_calc": 42, "Tw_exp": 42, "P_kW": 0, "Ta": 25},
            {"Tw_calc": 43, "Tw_exp": 43, "Ta": 0},
        ])
        self.assertEqual([row["x"] for row in evidence["model_vs_reference"]["rows"]], [0, 0])

    def test_p1_02_compare_nodes_and_legacy_unknown(self):
        cfg = review.load_config()
        doc = thermal_case()
        before = review.review_one("fixture.json", parse_case_doc(doc, "fixture.json"), cfg, (),
                                   purpose="thermal")
        doc["reported"]["Ts"] = 36
        current = review.review_one("fixture.json", parse_case_doc(doc, "fixture.json"), cfg, (),
                                    purpose="thermal")
        summary = compare_reports({"rows": [before]}, {"rows": [current], "versions": {}})
        change = summary["changes"][0]["engineering"]
        self.assertEqual(change["comparison"], "same_scope")
        self.assertFalse(change["after"]["evidence"]["complete"])
        self.assertEqual(change["after"]["checks"]["I1_thermal_kcl"]["nodes"]["Ts"]["status"], "SKIPPED")
        old_version = {key: value for key, value in before.items() if key != "engineering_audit"}
        summary = compare_reports({"rows": [old_version]}, {"rows": [current], "versions": {}})
        self.assertEqual(summary["engineering_unknown"], [before["case_id"]])
        self.assertIsNone(summary["changes"][0]["engineering"]["before"])

    def test_p1_03_markdown_tasks_and_summary_use_engineering_status(self):
        doc = thermal_case()
        doc["reported"]["Tr"] = 1e3
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            path = root / "case.json"
            path.write_text(json.dumps(doc), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                review.main([str(path), "--scope", "thermal", "--out-dir", str(root),
                             "--md", str(root / "report.md"), "--tasks", str(root / "tasks.csv")])
            report = json.loads((root / "review.json").read_text(encoding="utf-8"))
            self.assertEqual(report["stats"]["engineering_status"], [{"key": "INCOMPLETE", "count": 1}])
            markdown = (root / "report.md").read_text(encoding="utf-8")
            self.assertIn("必审节点未核对 Tr", markdown)
            self.assertNotIn("已审项通过", markdown)
            import csv
            with (root / "tasks.csv").open(encoding="utf-8-sig", newline="") as stream:
                task = next(row for row in csv.DictReader(stream) if row["kind"] == "NODE_SCOPE")
            self.assertEqual((task["engineering_status"], task["fields"]), ("INCOMPLETE", "Tr、Rrs"))

    def test_p1_04_feedback_overflow_and_plugin_iteration_are_execution_errors(self):
        doc = thermal_case()
        doc["params"]["Rws"]["value"] = 1e308
        doc["params"]["Pcu"]["value"] = 1e308
        with self.assertRaises(OverflowError):
            run(doc)
        doc = thermal_case(None)
        doc["params"]["Pfe"]["value"] = 1e308
        with self.assertRaises(OverflowError):
            audit(parse_case_doc(doc, "fixture.json"), ("thermal",), purpose="thermal")

    def test_p2_01_optional_zero_and_partial_reasons_do_not_change_required_scope(self):
        doc = thermal_case()
        doc["operating_points"] = [{"Tw": 40, "Ts": 32, "Ta": 20, "Pcu": 10, "Ptot": 0}] * 2
        doc["topology_spec"] = {"Req_w": 1}
        result = run(doc)
        self.assertEqual(result["engineering_audit"]["status"], "PASS")
        self.assertEqual(check(result, "I3")["reason"], "zero_loss_denominator")
        self.assertEqual(check(result, "I4")["missing_fields"], ["Req_sr", "Rfc"])
        self.assertFalse(check(result, "I3")["required"])
        self.assertFalse(check(result, "I4")["required"])

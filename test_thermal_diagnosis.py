"""稳态热平衡拦截与候选诊断的独立回归。"""
import csv
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from formula_chain_review import param
from mdca import audit, parse_case_doc, review
from mdca.inverter import audit_thermal_kcl_and_inversion


PARAMS = {"Ta": 20, "Tref": 20, "Pcu": 10, "Pfe": 1, "Peddy": 1.5,
          "Rws": 0.5, "Rsa": 2, "alpha": 0.004}
PAIR = ["kcl_missing_peddy", "unconverged_cold"]


class ThermalDiagnosisTest(unittest.TestCase):
    def blocked(self, tw, peddy=1.5, unc=0):
        out, findings = audit_thermal_kcl_and_inversion(
            dict(PARAMS, Peddy=peddy), {"Tw": tw, "Tw_unc": unc})
        self.assertEqual([(f.code, f.severity) for f in findings], [("I1_kcl_violation", "BLOCK")])
        detail = out["I1_kcl"]
        self.assertEqual(findings[0].detail, detail)
        self.assertNotIn("定位根因", findings[0].message)
        if len(detail["Tw_fingerprint_candidates"]) != 1:
            for key in ("Tw_fingerprint", "Tw_fingerprint_value_C", "Tw_fingerprint_diff_K"):
                self.assertNotIn(key, detail)
        return detail, findings[0].message

    def test_two_equations_same_temperature(self):
        # 20 + 30 = 20 + 27 / (1 - 0.1) = 50；完整热平衡是 20 + 30 / (1 - 0.1)。
        d, msg = self.blocked(50.000)
        self.assertEqual((d["Tw_kcl_true_C"], d["Tw_residual_K"]), (53.333, -3.333))
        self.assertEqual([(m["fingerprint"], m["value_C"], m["diff_K"])
                          for m in d["Tw_fingerprint_candidates"]], [(k, 50.0, 0.0) for k in PAIR])
        for term in (*PAIR, "无法区分", "冷态", "Peddy"):
            self.assertIn(term, msg)

    def test_nearest_is_not_unique(self):
        # 涡流损耗增至 1.6 W，冷态直代为 50.2℃；漏计涡流仍为 50℃。
        d, _ = self.blocked(50.19, peddy=1.6)
        self.assertEqual([(m["fingerprint"], m["diff_K"]) for m in d["Tw_fingerprint_candidates"]],
                         [("kcl_missing_peddy", 0.19), ("unconverged_cold", 0.01)])

    def test_one_candidate_keeps_scalar_fields(self):
        d, msg = self.blocked(50.1, peddy=2)
        self.assertEqual(len(d["Tw_fingerprint_candidates"]), 1)
        self.assertEqual((d["Tw_fingerprint"], d["Tw_fingerprint_value_C"], d["Tw_fingerprint_diff_K"]),
                         ("kcl_missing_peddy", 50.0, 0.1))
        self.assertIn("可能原因", msg)

    def test_window_is_inclusive_and_independent_of_sensor_uncertainty(self):
        d, _ = self.blocked(50.35)
        self.assertEqual(len(d["Tw_fingerprint_candidates"]), 2)
        d, msg = self.blocked(50.35001, unc=1)
        self.assertEqual(d["Tw_fingerprint_candidates"], [])
        self.assertIn("未匹配", msg)
        out, findings = audit_thermal_kcl_and_inversion(PARAMS, {"Tw": 50, "Tw_unc": 3})
        self.assertNotIn("Tw_fingerprint_candidates", out["I1_kcl"])
        self.assertFalse(any(f.code == "I1_kcl_violation" for f in findings))

    def test_audit_and_review_keep_one_block_and_both_leads(self):
        units = {"Ta": "C", "Tref": "C", "Rws": "K/W", "Rsa": "K/W", "alpha": "1/K"}
        params = {k: param(v, units.get(k, "W"), method="analytic") for k, v in PARAMS.items()}
        params["Pcu"]["palette"]["temp_basis"] = "20C"
        doc = {"schema": "1.0", "case_id": "collision", "source_type": "human",
               "params": params, "reported": {"Tw": 50.0}, "limits": {"Tw_max": 155, "temperature_type": "mean"}}
        result = audit(parse_case_doc(doc, "synthetic"), plugins=())
        self.assertEqual(result["audit"]["overall_status"], "AUDIT_BLOCKED")
        self.assertEqual(result["audit"]["reasons"], ["input_blocked: I1_kcl_violation"])
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src, report, sheet = base / "case.json", base / "review.md", base / "tasks.csv"
            src.write_text(json.dumps(doc), encoding="utf-8")
            console = io.StringIO()
            with redirect_stdout(console), redirect_stderr(io.StringIO()):
                self.assertEqual(review.main([str(src), "--out-dir", tmp, "--md", str(report),
                                              "--tasks", str(sheet)]), 0)
            summary = json.loads((base / "review.json").read_text(encoding="utf-8"))["rows"][0]
            self.assertEqual(summary["block_codes"], ["I1_kcl_violation"])
            self.assertEqual(len(summary["fingerprints"]), 1)
            with sheet.open(encoding="utf-8-sig", newline="") as f:
                tasks = [row for row in csv.DictReader(f) if row["code"] == "I1_kcl_violation"]
            self.assertEqual(len(tasks), 1)
            for text in (console.getvalue(), report.read_text(encoding="utf-8"),
                         tasks[0]["observation"], summary["fingerprints"][0]):
                for fp in PAIR:
                    self.assertIn(fp, text)
                self.assertNotIn("定位根因", text)

    def test_ambiguous_or_unmatched_does_not_pin_stator(self):
        from mdca.anatomy import parts_of
        for tw in (50, 50.35001):
            detail, _ = self.blocked(tw)
            self.assertEqual(parts_of({"code": "I1_kcl_violation", "detail": detail}), ["data"])

    def test_rotor_respects_own_tolerance_and_closed_window(self):
        for tr, unc, expected in [(51.65, 0, True), (51.65001, 0, False), (51.5, 5, False)]:
            out, findings = audit_thermal_kcl_and_inversion(
                dict(PARAMS, Rrs=1), {"Tw": 50, "Tr": tr, "Tr_unc": unc})
            self.assertIn("I1_kcl_violation", [f.code for f in findings])
            self.assertEqual("Tr_fingerprint" in out["I1_kcl"], expected)

    def test_viewer_demo_matches_engine_and_anatomy(self):
        from mdca.anatomy import CODE_TO_PART, FINGERPRINT_TO_PART
        page = Path(__file__).parent / "docs" / "MDCA-graphite-review.html"
        html = page.read_text(encoding="utf-8")
        raw = html.split('<script id="data" type="application/json">', 1)[1].split("</script>", 1)[0]
        demo = json.loads(raw)
        self.assertEqual(demo["codes"], CODE_TO_PART)
        self.assertEqual(demo["fps"], {k: list(v) for k, v in FINGERPRINT_TO_PART.items()})
        case = demo["cases"][0]
        self.assertEqual(case["case_id"], "collision")
        self.assertEqual(case["validation"]["block_count"], 1)
        issue = next(x for x in case["validation"]["issues"] if x["code"] == "I1_kcl_violation")
        self.assertEqual(issue["detail"], self.blocked(50)[0])
        self.assertNotIn("定位根因", raw)

    def test_invalid_units_block_dependents_only(self):
        units = {"Ta": "C", "Tref": "C", "Rws": "K/W", "Rsa": "K/W", "alpha": "1/K"}
        for key in ("Pcu", "Peddy", "alpha", "Tref"):
            with self.subTest(key=key):
                params = {k: param(v, units.get(k, "W"), method="analytic") for k, v in PARAMS.items()}
                params[key]["unit"] = "kW"
                params.update(P_out=param(100, "W"), T_out=param(1, "N.m"), n_rpm=param(955, "rpm"))
                doc = {"schema": "1.0", "case_id": "units", "source_type": "human",
                       "params": params, "reported": {"Tw": 50, "Tw_unc": 3},
                       "limits": {"Tw_max": 155, "temperature_type": "mean"}}
                result = audit(parse_case_doc(doc, "units"), plugins=())
                self.assertEqual(result["reported"], doc["reported"])
                self.assertEqual(result["params"][key]["unit"], "kW")
                self.assertEqual(result["audit"]["overall_status"], "AUDIT_BLOCKED")
                self.assertIn("V1_unit", [i["code"] for i in result["validation"]["issues"]])
                cons = result["consistency"]
                self.assertEqual(cons["thermal_single"], {})
                self.assertIn("C3a_mech_power", cons["coverage"]["audited"])
                thermal = [x for x in cons["coverage"]["skipped"] if x["check"].startswith("I")]
                self.assertEqual([x["invalid_units"] for x in thermal], [[key], [key]])

    def test_full_precision_and_inclusive_boundary(self):
        for tw, expected in [(50.35, 2), (50.35001, 0)]:
            d, _ = self.blocked(tw)
            q = d["comparison"]
            self.assertEqual(q["Tw_reported_C"], tw)
            self.assertAlmostEqual(q["Tw_residual_K"], tw - 48 / 0.9)
            self.assertEqual(sum(w["matched"] for w in q["Tw_windows"]), expected)
        for tw, exceeded in [(49.5, False), (50.5, False), (50.5000001, True)]:
            out, findings = audit_thermal_kcl_and_inversion(dict(PARAMS, alpha=0), {"Tw": tw})
            self.assertEqual(out["I1_kcl"]["comparison"]["Tw_exceeded"], exceeded)
            self.assertEqual(any(f.code == "I1_kcl_violation" for f in findings), exceeded)

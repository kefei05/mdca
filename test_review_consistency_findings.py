"""预审与定位从两处归档保留正式异常，并保持旧分级。"""
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from mdca import audit, parse_case_doc
from mdca.audit_result import read_audit_cases, report_issues
from mdca.grading import grade, load_config
from mdca.locate import explain, locate
from mdca.review import aggregate, classify, review_one
from mdca.review_compare import compare_reports


C3_CHECK = "C3b_efficiency_closure"
C3_REVIEW = "C3_efficiency_denom_bug"
C3_BLOCK = "C3_efficiency_mismatch"
I1_CHECK = "I1_thermal_kcl"
I1_BLOCK = "I1_kcl_violation"
C3_FINGERPRINT = C3_REVIEW + "[efficiency_output_power_as_denominator]"


def _params(entries):
    return {key: {"value": value, "unit": unit, "verified": True} for key, value, unit in entries}


def _case():
    return {"schema": "1.0", "case_id": "synthetic-findings", "source_type": "human",
            "params": _params((("Pcu", 3, "W"), ("Pfe", 2, "W"), ("Ta", 7, "C"), ("Tref", 20, "C"),
                               ("alpha", 0.004, "1/K"), ("Rws", 1, "K/W"), ("Rsa", 2, "K/W"))),
            "limits": {"Tw_max": 150, "temperature_type": "mean"},
            "calibration": {"source_type": "simulation_hifi", "delta_cal_K": 0},
            "reported": {"Tw": 20}}


def _efficiency(eta):
    raw = _case()
    raw["params"].update(_params((("R_phase", 0.25, "Ohm"), ("I_rms", 2, "A"), ("I_peak", 1, "A"),
                                  ("P_out", 300, "W"), ("P_loss", 30, "W"), ("eta", eta, "%"))))
    return parse_case_doc(raw, "synthetic-c3.json")


def _batch(row):
    return {"rows": [row], "versions": row["versions"], "trace": [row["trace"]]}


class ReviewConsistencyFindingsTest(unittest.TestCase):
    def setUp(self):
        self.config = load_config()

    def _review(self, case, plugins=()):
        return review_one("synthetic", case, self.config, plugins, purpose="thermal")

    def _audit(self, case, plugins=()):
        return audit(case, plugins, purpose="thermal")

    def assert_legacy_projection(self, row, report):
        status = report["audit"]["overall_status"]
        legacy = report["validation"]["issues"]
        cls = classify([issue["code"] for issue in legacy if issue["severity"] == "BLOCK"],
                       [issue["code"] for issue in legacy if issue["severity"] == "REVIEW"], status)
        self.assertEqual(row["status"], status)
        self.assertEqual(row["class"], cls)
        self.assertEqual(row["class_label"],
                         {"needs_review": "待人工确认", "clean": "全干净", "physically_impossible": "物理不可能"}[cls])
        self.assertEqual(row["legacy_display"], {
            "status": status, "class": cls,
            "class_label": {"clean": "无旧版阻断记录", "physically_impossible": "模型内矛盾"}.get(cls, row["class_label"]),
        })
        grading = grade(report, self.config)
        for key in ("tier", "tier_label", "rule"):
            self.assertEqual(row[key], grading[key])

    def test_efficiency_findings_and_comparison_match_across_thermal_switch(self):
        for eta, severity, code, before_status in ((90, "REVIEW", C3_REVIEW, "AUDIT_REVIEW"),
                                                    (80, "BLOCK", C3_BLOCK, "AUDIT_BLOCKED"),
                                                    (100 * 300 / 330, None, None, "AUDIT_PASS")):
            case = _efficiency(eta)
            rows = []
            for plugins, legacy in (((), before_status), (("thermal",), "POINT_PASS")):
                with self.subTest(eta=eta, plugins=plugins):
                    report = self._audit(case, plugins)
                    row = self._review(case, plugins)
                    rows.append(row)
                    self.assertEqual(row["status"], legacy)
                    self.assertEqual(row["engineering_audit"]["status"], "BLOCK" if code else "PASS")
                    self.assert_legacy_projection(row, report)
                    self.assertEqual(row["review_codes"], [code] if severity == "REVIEW" else [])
                    self.assertEqual(row["block_codes"], [code] if severity == "BLOCK" else [])
                    self.assertEqual(row["finding_fields"], {f"{severity}:{code}": [["P_loss", "P_out", "eta"]]} if code else {})
                    tasks = [task for task in row["tasks"] if task["kind"] in ("BLOCK", "REVIEW")]
                    self.assertEqual([(t["kind"], t["code"], t["fields"]) for t in tasks],
                                     [(severity, code, "eta、P_out、P_loss")] if code else [])
                    self.assertEqual(row["fingerprints"], [C3_FINGERPRINT] if code == C3_REVIEW else [])
                    self.assertEqual(row["why"], C3_FINGERPRINT if code == C3_REVIEW else code or "—")
                    stats = aggregate([row], [])
                    self.assertEqual(stats["top_codes"], [{"code": code, "count": 1}] if code else [])
                    self.assertEqual(stats["top_fingerprints"], [{"fingerprint": C3_FINGERPRINT, "count": 1}]
                                     if code == C3_REVIEW else [])
                    entry, = read_audit_cases(json.loads(json.dumps(report)))
                    self.assertEqual([item["code"] for item in locate(entry)["findings"]], [code] if code else [])
                    self.assertEqual([item["code"] for item in explain(entry, C3_CHECK)["findings"]], [code] if code else [])
            change, = compare_reports(_batch(rows[0]), _batch(rows[1]))["changes"]
            self.assertEqual(change["findings_removed"], [])
            self.assertEqual(change["findings_added"], [])

    def test_single_i1_finding_keeps_two_node_fingerprints_in_each_route(self):
        raw = _case()
        raw["params"].update(_params((("Ta", 20, "C"), ("alpha", 0, "1/K"), ("Peddy", 1, "W"), ("Rrs", 3, "K/W"))))
        raw["reported"].update(Tw=33, Tr=36)
        case = parse_case_doc(raw, "synthetic-i1.json")
        rows = []
        for plugins, legacy in (((), "AUDIT_BLOCKED"), (("thermal",), "POINT_PASS")):
            with self.subTest(plugins=plugins):
                report = self._audit(case, plugins)
                row = self._review(case, plugins)
                rows.append(row)
                self.assert_legacy_projection(row, report)
                self.assertEqual(row["status"], legacy)
                self.assertEqual(row["engineering_audit"]["status"], "BLOCK")
                self.assertEqual(row["block_codes"], [I1_BLOCK])
                self.assertEqual(row["fingerprints"], [
                    "I1_kcl_violation[Tw=kcl_missing_peddy, Tr=topo_rotor_on_winding]"])
                task, = [t for t in row["tasks"] if t.get("code") == I1_BLOCK]
                self.assertIn("绕组申报 33.0 °C", task["observation"])
                self.assertIn("转子申报 36.0 °C", task["observation"])
                self.assertEqual(aggregate([row], [])["top_codes"], [{"code": I1_BLOCK, "count": 1}])
                entry, = read_audit_cases(report)
                finding, = locate(entry)["findings"]
                self.assertTrue(finding["detail"]["comparison"]["Tw_exceeded"])
                self.assertTrue(finding["detail"]["comparison"]["Tr_exceeded"])
                self.assertEqual([item["code"] for item in explain(entry, I1_CHECK)["findings"]], [I1_BLOCK])
        change, = compare_reports(_batch(rows[0]), _batch(rows[1]))["changes"]
        self.assertEqual(change["findings_removed"], [])
        self.assertEqual(change["findings_added"], [])

    def test_pairing_preserves_true_repetitions_and_different_same_code_records(self):
        case = _efficiency(90)
        base_report = self._audit(case, ("thermal",))
        original, = base_report["consistency"]["issues"]
        modern_fields = ("eta", "P_out", "P_loss")
        self.assertEqual(original["params"], modern_fields)
        for main_fields in (modern_fields, ("eta", "P_out")):
            with self.subTest(fields=main_fields):
                # 旧档的两个镜像都仅保存原有两字段。
                report = deepcopy(base_report)
                original, = report["consistency"]["issues"]
                original["params"] = main_fields
                other_field = deepcopy(original)
                other_field["params"] = ("P_loss",)
                flag = deepcopy(original)
                flag["detail"]["flag"] = True
                numeric = deepcopy(flag)
                numeric["detail"]["flag"] = 1
                # 一份镜像来自原生审计元组，另一份已经序列化为 JSON 数组。
                report["validation"]["issues"] = [original, deepcopy(original), other_field, flag]
                report["consistency"]["issues"] = json.loads(json.dumps(
                    [original, other_field, deepcopy(other_field), original, original, numeric]))
                expected_fields = [main_fields, main_fields, ("P_loss",), main_fields,
                                   ("P_loss",), main_fields, main_fields]
                before = json.dumps(report)
                issues = report_issues(report)
                self.assertEqual([tuple(issue["params"]) for issue in issues], expected_fields)
                self.assertEqual([type(issue["detail"]["flag"]) for issue in issues if "flag" in issue["detail"]], [bool, int])

                with patch("mdca.review.audit", return_value=report):
                    row = self._review(case, ("thermal",))
                self.assertEqual(row["review_codes"], [C3_REVIEW])
                self.assertEqual(row["finding_fields"],
                                 {f"REVIEW:{C3_REVIEW}": [["P_loss"], sorted(main_fields)]})
                self.assertEqual([task["fields"] for task in row["tasks"] if task.get("code") == C3_REVIEW],
                                 ["、".join(fields) for fields in expected_fields])
                self.assertEqual(row["fingerprints"], [C3_FINGERPRINT] * len(expected_fields))
                self.assertEqual(aggregate([row], [])["top_fingerprints"],
                                 [{"fingerprint": C3_FINGERPRINT, "count": len(expected_fields)}])
                entry, = read_audit_cases(report)
                for result in (locate(entry, C3_REVIEW), explain(entry, C3_CHECK)):
                    self.assertEqual([tuple(item["params"]) for item in result["findings"]], expected_fields)
                self.assertEqual(json.dumps(report), before)

    def test_validation_only_archive_keeps_same_source_duplicates(self):
        issue = {"code": C3_REVIEW, "severity": "REVIEW", "message": "legacy", "params": ["eta"]}
        archived = {"schema": "1.0", "case_id": "legacy",
                    "audit": {"overall_status": "AUDIT_REVIEW"},
                    "validation": {"issues": [issue, deepcopy(issue)]}}
        entry, = read_audit_cases(archived)
        self.assertEqual(len(locate(entry)["findings"]), 2)
        self.assertEqual(report_issues(archived), archived["validation"]["issues"])


if __name__ == "__main__":
    unittest.main()

"""C3b 的异常、补件和定位使用同一份损耗申报字段。"""
from csv import DictReader
from fractions import Fraction
from io import StringIO
import json
import unittest

from mdca.audit_core import audit, parse_case_doc
from mdca.audit_result import read_audit_cases
from mdca.grading import load_config
from mdca.locate import explain, locate
from mdca.review import review_one
from mdca.review_tasks import render_tasks


_CHECK = "C3b_efficiency_closure"
_FIELDS = ("eta", "P_out", "P_loss")
_CASES = ((90, "REVIEW", "C3_efficiency_denom_bug"), (80, "BLOCK", "C3_efficiency_mismatch"))


def _case(eta):
    params = {name: {"value": value, "unit": unit, "verified": True} for name, value, unit in (
        ("Pcu", 3, "W"), ("Pfe", 2, "W"), ("Ta", 7, "C"), ("Rws", 1, "K/W"), ("Rsa", 2, "K/W"),
        ("alpha", 0, "1/K"), ("P_out", 300, "W"), ("P_loss", 30, "W"), ("eta", eta, "%"),
    )}
    return {"schema": "1.0", "case_id": "SYN-EFFICIENCY", "params": params,
            "limits": {"Tw_max": 100}, "reported": {"Tw": 20}}


class EfficiencyFindingSourcesTest(unittest.TestCase):
    def test_condensed_review_and_exported_tasks_list_the_used_loss(self):
        cfg = load_config()
        for eta, severity, code in _CASES:
            with self.subTest(code=code):
                case = parse_case_doc(_case(eta), "synthetic-efficiency.json")
                review = review_one("synthetic-efficiency.json", case, cfg, (), purpose="thermal")
                found = review["finding_fields"][f"{severity}:{code}"]
                self.assertEqual(found, [sorted(_FIELDS)])

                task, = [row for row in review["tasks"] if row.get("code") == code]
                self.assertEqual(task["kind"], severity)
                self.assertEqual(task["fields"], "、".join(_FIELDS))
                csv_text = render_tasks([review], [], "R-" + "1" * 32)
                exported, = [row for row in DictReader(StringIO(csv_text.removeprefix("\ufeff")))
                             if row["code"] == code]
                self.assertEqual(exported["fields"], task["fields"])

    def test_audit_locator_and_check_explanation_agree_on_the_original_loss(self):
        reference = Fraction(100 * 300, 300 + 30)
        for eta, severity, code in _CASES:
            with self.subTest(code=code):
                original = _case(eta)
                report = audit(parse_case_doc(original, "synthetic-efficiency.json"), (), purpose="thermal")
                self.assertEqual(report["engineering_audit"]["original_input"], original)
                check = next(row for row in report["engineering_audit"]["checks"] if row["check"] == _CHECK)
                evidence = check["evidence"]
                comparison = evidence["comparison"]
                self.assertEqual(check["status"], "EXECUTED")
                self.assertEqual(evidence["P_loss_W"], 30)
                self.assertEqual(comparison["reference"], float(reference))
                self.assertEqual(comparison["alternate"], 90)
                self.assertEqual(comparison["difference"], float(abs(eta - reference)))
                self.assertEqual(comparison["threshold"], .08)

                finding, = [row for row in report["consistency"]["issues"] if row["code"] == code]
                self.assertEqual(finding["severity"], severity)
                self.assertEqual(finding["params"], _FIELDS)

                saved = json.loads(json.dumps(report, ensure_ascii=False, allow_nan=False))
                entry, = read_audit_cases(saved)
                located, = locate(entry, code)["findings"]
                explanation = explain(entry, _CHECK)
                explained, = explanation["findings"]
                for item in (located, explained):
                    self.assertEqual(item["params"], list(_FIELDS))
                    self.assertEqual(item["message"], finding["message"])
                    self.assertEqual(item["detail"]["P_loss_W"], 30)
                self.assertEqual(explanation["inputs"]["params"]["P_loss"], original["params"]["P_loss"])

    def test_closed_efficiency_keeps_the_existing_no_finding_result(self):
        exact = float(Fraction(100 * 300, 300 + 30))
        report = audit(parse_case_doc(_case(exact), "synthetic-efficiency.json"), (), purpose="thermal")
        check = next(row for row in report["engineering_audit"]["checks"] if row["check"] == _CHECK)
        self.assertEqual(check["status"], "EXECUTED")
        self.assertEqual(check["finding_codes"], [])
        self.assertFalse(check["evidence"]["comparison"]["exceeds_threshold"])

"""独立验收口径、边界和离线展示的回归。"""
import ast
from collections import Counter
import inspect
import json
import re
import unittest

from mdca.verification import build_report
import verification_cases as oracle
from verification_view import render_html


class ThermalReferences(unittest.TestCase):
    def setUp(self):
        self.rows = oracle.cases()
        self.data = {row["id"]: row for row in self.rows}

    def test_fixed_inventory_and_independence(self):
        imports = [node for node in ast.walk(ast.parse(inspect.getsource(oracle)))
                   if isinstance(node, (ast.Import, ast.ImportFrom))]
        for node in imports:
            names = [node.module] if isinstance(node, ast.ImportFrom) else [i.name for i in node.names]
            self.assertTrue(set(names) <= {"fractions"})
        self.assertEqual(len(self.rows), len(self.data))
        self.assertEqual(set(self.data), {
            *(f"T{n:02}" for n in range(1, 13)), *(f"{p}{s}{n}" for p in "RW" for s in "LH" for n in range(3)),
            "G99", "G100", "G101", "Gnear", "U1", "U2", "D1", "D2", "D3", "Z0", "Z1", "Z2",
        })
        fixed = self.rows[:12]
        self.assertEqual(Counter(c["expected"]["status"] for c in fixed),
                         {"PASS": 3, "BLOCK": 8, "INCOMPLETE": 1})
        self.data["T01"]["input"]["params"]["Ta"]["value"] = 1000
        self.assertEqual(self.data["T02"]["input"]["params"]["Ta"]["value"], 20)
        self.assertEqual(oracle.cases()[0]["input"]["params"]["Ta"]["value"], 20)

    def test_reference_by_energy_conservation(self):
        # 单独代回热流守恒，验证先解铜损的方法。未审与失稳时没有比较残差。
        for row in self.rows:
            label = row["expected"]
            doc = row["input"]
            with self.subTest(case=row["id"]):
                self.assertEqual(row["id"], doc["case_id"])
                tw = label["model_C"]
                if label["i1"] != "EXECUTED":
                    for key in ("model_C", "residual_K", "threshold_K"):
                        self.assertIsNone(label[key])
                    continue
                p = {"alpha": 0.00393, "Tref": 20, "Peddy": 0}
                p.update({k: x["value"] for k, x in doc["params"].items()})
                q = p["Pcu"] * (1 + p["alpha"] * (tw - p["Tref"]))
                ts = tw - q * p["Rws"]
                self.assertAlmostEqual((ts - p["Ta"]) / p["Rsa"], q + p["Pfe"] + p["Peddy"], places=9)
                self.assertAlmostEqual(doc["reported"]["Tw"] - tw, label["residual_K"], places=9)
                self.assertEqual("I1_kcl_violation" in label["codes"],
                                 abs(label["residual_K"]) > label["threshold_K"])

    def test_explicit_faults_and_ties(self):
        def expect(key):
            return self.data[key]["expected"]

        self.assertEqual(expect("T04")["model_C"], 160 / 3)
        self.assertEqual(expect("T04")["residual_K"], -10 / 3)
        self.assertEqual(expect("T04")["candidates"], ["kcl_missing_peddy", "unconverged_cold"])
        self.assertEqual(expect("Gnear")["gain"], 1 - 2 ** -20)
        self.assertEqual(expect("Gnear")["model_C"], 268762900)
        self.assertEqual(expect("T11")["gain"], 1)
        self.assertEqual(expect("T11")["rws_KpW"], -193 / 124)
        self.assertEqual([expect(key)["rws_KpW"] for key in ("Z0", "Z1", "Z2")], [-1e-8, 0, 1e-8])
        for row in self.rows:
            item = row["expected"]
            if item["rws_KpW"] is not None:
                self.assertEqual(item["rws_KpW"] <= 0, "I2_negative_implied_Rws" in item["codes"])
        self.assertEqual(expect("G100")["codes"], ["I1_feedback_unstable"])
        self.assertEqual(expect("T12")["codes"], ["V1_unit"])
        for side in ("L", "H"):
            self.assertEqual([expect("R" + side + str(n))["status"] for n in range(3)],
                             ["PASS", "PASS", "BLOCK"])
            self.assertEqual([len(expect("W" + side + str(n))["candidates"]) for n in range(3)], [2, 2, 0])
        self.assertEqual([expect(key)["status"] for key in ("Z0", "Z1", "Z2")], ["BLOCK", "BLOCK", "PASS"])
        for key in ("D1", "D2", "D3"):
            self.assertEqual(sum(x.endswith("=default") for x in expect(key)["basis"]), 2)

    def test_raw_records_and_markup_in_html(self):
        report = build_report(self.rows, selection="T04")
        case = report["cases"][0]
        case["note"] = "</script><script>alert(1)</script>"
        case["evidence"]["signed_zero"] = -0.0
        page = render_html(report)
        self.assertNotIn(case["note"], page)
        data = json.loads(re.search(r'<script type="application/json" id="report">(.*?)</script>', page)[1])
        visible = data["cases"][0]
        self.assertEqual(visible["note"], case["note"])
        for key in ("input", "evidence"):
            self.assertEqual(visible[key], json.dumps(case[key], ensure_ascii=False, indent=2))
        self.assertIsInstance(case["evidence"], dict)

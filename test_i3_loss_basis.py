"""I3 多工况热阻分母的实际取值与原始位置。"""
import json
import unittest

from mdca import audit, parse_case_doc
from mdca.audit_result import read_audit_cases
from mdca.locate import explain, locate
from test_audit_p0 import thermal_case


CHECK = "I3_multipoint_consistency"
D13 = (
    {"Tw": 40, "Ts": 30, "Ta": 20, "Pcu": 10, "Pfe": 2, "Ptot": 5},
    {"Tw": 60, "Ts": 40, "Ta": 20, "Pcu": 20, "Pfe": 4, "Ptot": 10},
)


def _audit(points):
    doc = thermal_case()
    doc["operating_points"] = list(points)
    return audit(parse_case_doc(doc, "synthetic-i3-loss"), plugins=(), purpose="thermal")


def _check(report):
    return next(item for item in report["engineering_audit"]["checks"] if item["check"] == CHECK)


def _term(index, field, value, source="declared"):
    return {"path": f"operating_points[{index}].{field}", "value_W": value, "source": source}


class I3LossBasisTest(unittest.TestCase):
    def test_d13_explicit_total_preserves_the_smaller_reported_total(self):
        check = _check(_audit(D13))
        self.assertEqual(check["status"], "EXECUTED")
        points = check["evidence"]["points"]
        self.assertEqual([(point["Rws_KpW"], point["Rsa_KpW"]) for point in points],
                         [(1.0, 2.0), (1.0, 2.0)])
        for index, point in enumerate(points):
            pcu, ptot = D13[index]["Pcu"], D13[index]["Ptot"]
            self.assertEqual(point["loss_basis"], {
                "Rws": {"source": "Pcu", "denominator_exact_W": str(pcu),
                        "inputs": [_term(index, "Pcu", pcu)]},
                "Rsa": {"source": "Ptot", "denominator_exact_W": str(ptot),
                        "inputs": [_term(index, "Ptot", ptot)]},
            })

    def test_d13_mixed_totals_preserve_all_rows_and_reach_locate_and_explain(self):
        second = dict(D13[1], Ptot=None, Peddy=0, P_loss={"value": 93, "unit": "J"})
        report = _audit((D13[0], second))
        check = _check(report)
        saved = check["evidence"]["points"]
        self.assertEqual([point["index"] for point in saved], [0, 1])
        self.assertEqual([point["Rsa_KpW"] for point in saved], [2.0, 0.83333])
        self.assertEqual(saved[1]["loss_basis"]["Rsa"], {
            "source": "components", "denominator_exact_W": "24",
            "inputs": [_term(1, "Pcu", 20), _term(1, "Pfe", 4), _term(1, "Peddy", 0)],
            "Ptot_fallback": {"path": "operating_points[1].Ptot", "reason": "null"},
        })
        entry = next(iter(read_audit_cases(json.loads(json.dumps(report, allow_nan=False)))))
        explanation = explain(entry, CHECK)
        self.assertEqual(explanation["check"]["evidence"]["points"], saved)
        self.assertEqual(explanation["inputs"]["operating_points"][1]["P_loss"],
                         {"value": 93, "unit": "J"})
        finding, = locate(entry, "I3_rsa_non_constant")["findings"]
        self.assertEqual(finding["detail"]["points"], saved)

    def test_equal_exact_divisors_preserve_distinct_sources(self):
        common = {"Ta": 20, "Ts": 26, "Tw": 27, "Pcu": 0.1}
        report = _audit((dict(common, Ptot={"value": 0.6, "unit": "W"}, Pfe=22),
                         dict(common, Pfe={"value": 0.2, "unit": "W"}, Peddy=0.3, P_loss=200)))
        first, second = _check(report)["evidence"]["points"]
        self.assertEqual(first["Rsa_interval_exact_KpW"], second["Rsa_interval_exact_KpW"])
        self.assertEqual(first["Rsa_KpW"], second["Rsa_KpW"])
        explicit, split = (point["loss_basis"]["Rsa"] for point in (first, second))
        self.assertEqual(explicit["denominator_exact_W"], "3/5")
        self.assertEqual(split["denominator_exact_W"], "3/5")
        self.assertEqual(first["loss_basis"]["Rws"]["denominator_exact_W"], "1/10")
        self.assertEqual(explicit["inputs"], [_term(0, "Ptot", 0.6)])
        self.assertEqual(split["inputs"], [_term(1, "Pcu", 0.1), _term(1, "Pfe", 0.2),
                                            _term(1, "Peddy", 0.3)])
        self.assertEqual(split["Ptot_fallback"], {"path": "operating_points[1].Ptot", "reason": "missing"})

    def test_missing_null_and_reported_zero_remain_distinct(self):
        common = {"Ta": 20, "Ts": 30, "Tw": 40, "Pcu": 10}
        check = _check(_audit((common, dict(common, Pfe=None, Peddy=None),
                               dict(common, Pfe={"value": 0, "unit": "W"}, Peddy=0))))
        points = check["evidence"]["points"]
        self.assertEqual([point["Rsa_KpW"] for point in points], [1.0, 1.0, 1.0])
        for index, source in enumerate(("default_missing", "default_null", "declared")):
            basis = points[index]["loss_basis"]["Rsa"]
            self.assertEqual(basis["denominator_exact_W"], "10")
            self.assertEqual(basis["inputs"], [_term(index, "Pcu", 10), _term(index, "Pfe", 0, source),
                                               _term(index, "Peddy", 0, source)])

    def test_zero_denominator_and_unit_rejection_stop_the_whole_node_batch_only(self):
        axes = ({"P_kW": 0, "Tw_calc": 40, "Tw_exp": 40, "x": 10, "R": 1},
                {"P_kW": 1, "Tw_calc": 60, "Tw_exp": 60, "x": 20, "R": 1})
        for field, value, reason in (("Ptot", 0, "zero_loss_denominator"),
                                      ("Pcu", 0, "zero_loss_denominator"),
                                      ("Ptot", {"value": 10, "unit": "kW"}, "invalid_unit")):
            with self.subTest(field=field, value=value):
                first, second = (dict(point, **axis) for point, axis in zip(D13, axes))
                second[field] = value
                check = _check(_audit((first, second)))
                evidence = check["evidence"]
                self.assertEqual(check["status"], "PARTIAL")
                self.assertEqual(evidence["checks_run"], ["residuals", "resistance_series"])
                self.assertEqual(evidence["point_count"], 2)
                self.assertEqual(evidence["resistance_series"]["x"], [10.0, 20.0])
                self.assertEqual([row["index"] for row in evidence["model_vs_reference"]["rows"]], [0, 1])
                self.assertTrue({"points", "Rws_summary", "Rsa_summary"}.isdisjoint(evidence))
                rejected, = check["skipped_branches"]["nodes"]["inputs"]
                self.assertEqual((rejected["path"], rejected["reason"], rejected["value"]),
                                 (f"operating_points[1].{field}", reason, value))

    def test_no_independent_branch_means_skipped_check_has_no_evidence(self):
        check = _check(_audit((D13[0], dict(D13[1], Ptot=0))))
        self.assertEqual((check["status"], check["reason"]), ("SKIPPED", "zero_loss_denominator"))
        self.assertIsNone(check["evidence"])

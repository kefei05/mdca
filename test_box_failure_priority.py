"""压力复核不遮住正式箱回执已经记录的耦合失败。"""
from copy import deepcopy
from fractions import Fraction
import json
import unittest

from mdca.audit_core import audit, parse_case_doc
from mdca.audit_result import build_result, read_audit_cases
from mdca.grading import grade
from mdca.locate import explain, locate
from mdca.replay_compare import audit_view


def _document(limit, *, alpha=0.01, upper=0.02499999):
    values = {"Rws": (1, "K/W"), "Rsa": (1, "K/W"), "Ta": (20, "C"), "Tref": (20, "C"),
              "Pcu": (20, "W"), "Pfe": (1, "W"), "alpha": (alpha, "1/K")}
    params = {key: {"value": value, "unit": unit, "verified": True}
              for key, (value, unit) in values.items()}
    if upper is not None:
        params["alpha"]["interval"] = [alpha, upper]
    gain = 40 * Fraction(str(alpha))
    return {
        "schema": "1.0", "case_id": "synthetic-box-priority", "params": params,
        "reported": {"Tw": float(20 + 41 / (1 - gain))},
        "limits": {"Tw_max": limit, "temperature_type": "mean"},
        "calibration": {"source_type": "simulation_hifi", "delta_cal_K": 0},
    }


def _audit(limit, *, alpha=0.01, upper=0.02499999, plugins=("thermal",)):
    raw = _document(limit, alpha=alpha, upper=upper)
    return audit(parse_case_doc(raw, "synthetic"), plugins, purpose="thermal")


class BoxFailurePriorityTest(unittest.TestCase):
    def test_stress_review_preserves_formal_box_failure(self):
        for limit, legacy, flipped in ((95, "MODEL_REVIEW", True), (130, "COUPLING_FAILED", False)):
            with self.subTest(limit=limit):
                report = _audit(limit)
                self.assertEqual(report["verdict_point"]["status"], "POINT_PASS")
                self.assertEqual(report["verdict_box"], report["box_coupling"])
                self.assertEqual(report["verdict_box"]["status"], "COUPLING_FAILED")
                self.assertEqual(report["verdict_box"]["reason"], "corner_solve_failed")
                self.assertEqual(report["box_coupling"]["g_hi"], 1.0)
                self.assertLess(Fraction(report["box_coupling"]["g_hi_exact"]), 1)
                self.assertEqual(report["stress_tests"]["decision_flipped"], flipped)
                self.assertEqual(report["audit"]["overall_status"], legacy)
                self.assertEqual(report["audit"]["reasons"], ["corner_solve_failed", "decision_flipped_under_stress"]
                                 if flipped else ["corner_solve_failed"])
                engineering = report["engineering_audit"]
                self.assertEqual(engineering["status"], "BLOCK")
                self.assertEqual(engineering["anomalies"], ["COUPLING_FAILED"])
                self.assertEqual(engineering["status_reasons"], ["COUPLING_FAILED"])
                self.assertEqual(engineering["legacy_status"], legacy)
                self.assertIn("thermal_interval_uncovered", engineering["evidence"]["unresolved"])
                if flipped:
                    self.assertIn("MODEL_REVIEW", engineering["evidence"]["unresolved"])
                    self.assertEqual(grade(report)["tier"], "manual")

    def test_adjacent_pressure_limit_changes_only_legacy_priority(self):
        winding = Fraction(20) + Fraction(49) / (1 - Fraction(12, 25))
        self.assertEqual(winding, Fraction(1485, 13))
        for limit, flipped in ((114.23076923076923, True), (114.23076923076924, False)):
            with self.subTest(limit=limit):
                self.assertEqual(winding > Fraction(str(limit)), flipped)
                report = _audit(limit)
                self.assertEqual(report["stress_tests"]["flipped_by"],
                                 {"A-P0+20%": "temperature_exceeds_limit"} if flipped else {})
                self.assertEqual(report["audit"]["overall_status"], "MODEL_REVIEW" if flipped else "COUPLING_FAILED")
                self.assertEqual(report["engineering_audit"]["status"], "BLOCK")
                self.assertEqual(report["engineering_audit"]["anomalies"], ["COUPLING_FAILED"])

    def test_review_or_pass_box_and_pressure_only_failure_do_not_gain_block(self):
        for upper, expected in ((0.025, "MODEL_REVIEW"), (0.011, "BOX_PASS")):
            with self.subTest(upper=upper):
                report = _audit(95, upper=upper)
                self.assertEqual(report["verdict_box"]["status"], expected)
                self.assertTrue(report["stress_tests"]["decision_flipped"])
                self.assertEqual(report["engineering_audit"]["status"], "INCOMPLETE")
                self.assertEqual(report["engineering_audit"]["anomalies"], [])
        point = _audit(1000, alpha=0.023, upper=None)
        self.assertNotIn("box_coupling", point)
        self.assertIn("COUPLING_FAILED", point["stress_tests"]["results"].values())
        self.assertEqual(point["engineering_audit"]["status"], "INCOMPLETE")
        self.assertEqual(point["engineering_audit"]["anomalies"], [])
        failing_point = _audit(85)
        self.assertEqual(failing_point["verdict_point"]["status"], "MODEL_FAIL")
        self.assertEqual(failing_point["audit"]["overall_status"], "MODEL_FAIL")
        self.assertEqual(failing_point["engineering_audit"]["anomalies"], ["MODEL_FAIL"])

    def test_incomplete_or_conflicting_box_evidence_does_not_create_anomaly(self):
        saved = json.dumps(_audit(95), allow_nan=False)
        changes = {
            "missing_verdict": lambda r: r.pop("verdict_box"),
            "missing_receipt": lambda r: r.pop("box_coupling"),
            "different_reason": lambda r: r["verdict_box"].update(reason="different_reason"),
            "different_receipt": lambda r: r["verdict_box"].update(g_hi_exact="1"),
            "missing_box_reason": lambda r: r["audit"].update(reasons=["decision_flipped_under_stress"]),
            "missing_stress_reason": lambda r: r["audit"].update(reasons=["corner_solve_failed"]),
            "point_not_run": lambda r: r["coupling"].update(status="NOT_RUN"),
            "no_plugin": lambda r: r["plugins"].update(active=[]),
            "coverage_conflict": lambda r: r["engineering_audit"]["thermal_interval_coverage"]["winding"].update(
                box_status="CONVERGED"),
        }
        for name, change in changes.items():
            with self.subTest(name=name):
                result = json.loads(saved)
                change(result)
                engineering = result["engineering_audit"]
                restored = build_result(result, "thermal", engineering["original_input"], None,
                                        engineering["thermal_interval_coverage"])
                self.assertEqual(restored["status"], "INCOMPLETE")
                self.assertEqual(restored["anomalies"], [])

    def test_query_and_replay_project_current_result_without_rewriting_history(self):
        report = json.loads(json.dumps(_audit(95), allow_nan=False))
        entry, = read_audit_cases(report)
        for query in (locate(entry), explain(entry, "I1_thermal_kcl")):
            self.assertEqual(query["status"], "BLOCK")
            self.assertEqual(query["legacy_status"], "MODEL_REVIEW")
            self.assertEqual(query["status_reasons"], ["COUPLING_FAILED"])
        view = audit_view(report)
        self.assertEqual(view["status"], "BLOCK")
        self.assertEqual(view["report"]["audit"], report["audit"])
        self.assertEqual(view["report"]["verdict_box"], report["verdict_box"])
        old = deepcopy(report)
        old.pop("engineering_audit")
        archived, = read_audit_cases(old)
        self.assertIsNone(locate(archived)["status"])
        self.assertEqual(archived["legacy_status"], "MODEL_REVIEW")
        self.assertEqual(audit_view(old)["status"], "UNKNOWN")
        disabled = _audit(95, plugins=())
        self.assertNotIn("box_coupling", disabled)
        self.assertEqual(disabled["engineering_audit"]["anomalies"], [])


if __name__ == "__main__":
    unittest.main()

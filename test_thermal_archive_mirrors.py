"""核对归档同口径温度副本，保留分级值和独立 I1 凭据。"""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mdca.audit_loop import audit_loop
from mdca.audit_result import read_audit_cases
from mdca.grading import grade, print_grades
from mdca.locate import explain, locate
from mdca.replay import AuditConfig, audit as formal_audit
from mdca.thermal_receipt import read_thermal_receipt, thermal_receipt_conflict, thermal_receipt_warning
from test_audit_loop import _case
from test_design_compare import _CONTEXT
from test_thermal_receipt import _audit, _rotor_document
from test_thermal_receipt_consumers import _iteration_document, _SCORING

_WARNING = "invalid_thermal_equilibrium"
_CHECK = "I1_thermal_kcl"
_ROOT = Path(__file__).resolve().parent


def _scope(report):
    return report["engineering_audit"]["thermal_interval_coverage"]


def _iteration_box():
    document = _iteration_document("SYN-pure-box")
    document["params"]["alpha"]["interval"] = [-0.004, -0.001]
    document["calibration"]["delta_cal_K"] = 0.1
    return document


class ThermalArchiveMirrorTests(unittest.TestCase):
    def test_coverage_point_and_interval_conflicts_only_add_archive_warning(self):
        point = _rotor_document()
        mixed = _iteration_document("SYN-mixed")
        mixed["params"]["alpha"]["interval"] = [0, 0.004]
        cases = (
            ("exact rotor", point, "rotor", "point_C", 999),
            ("mixed rotor", mixed, "rotor", "point_C", 999),
            ("iterated winding", _iteration_document("SYN-pure"), "winding", "corrected_point_C", 999),
            ("iterated interval", _iteration_box(), "winding", "corrected_interval_C", [2, 999]),
            ("blocked rotor", _iteration_document("SYN-block", blocked=True), "rotor", "point_C", 999),
            ("basis suspended", _iteration_document("SYN-suspended", basis_disabled=True), "rotor", "point_C", 999),
            ("boolean display", point, "rotor", "point_C", True),
        )
        for name, document, node, field, replacement in cases:
            with self.subTest(name=name):
                original = _audit(document)
                self.assertIsNone(thermal_receipt_warning(original))
                changed = deepcopy(original)
                _scope(changed)[node][field] = replacement
                frozen = json.dumps(changed, allow_nan=False)
                expected, = read_audit_cases(original)
                entry, = read_audit_cases(changed)
                saved = read_thermal_receipt(original)
                self.assertEqual(thermal_receipt_warning(changed), _WARNING)
                self.assertEqual(read_thermal_receipt(changed), saved._replace(warning=_WARNING))
                self.assertEqual(thermal_receipt_conflict(changed), thermal_receipt_conflict(original))
                self.assertEqual(grade(changed), grade(original))
                self.assertEqual(locate(entry)["archive_warning"], _WARNING)
                self.assertEqual(locate(entry)["status"], locate(expected)["status"])
                explained = explain(entry, _CHECK)
                self.assertEqual(explained["archive_warning"], _WARNING)
                self.assertEqual(explained["comparison"], explain(expected, _CHECK)["comparison"])
                self.assertEqual(json.dumps(changed, allow_nan=False), frozen)

    def test_unrounded_iteration_bounds_use_their_own_basis_and_optional_copies(self):
        original = _audit(_iteration_box())
        scope = _scope(original)["winding"]
        self.assertNotEqual(scope["raw_interval_C"], scope["compared_interval_C"])
        self.assertNotEqual(scope["compared_interval_C"], scope["corrected_interval_C"])
        self.assertIsNone(thermal_receipt_warning(original))
        for key, other in (("raw_interval_C", "compared_interval_C"),
                           ("compared_interval_C", "corrected_interval_C")):
            with self.subTest(field=key):
                bad = deepcopy(original)
                _scope(bad)["winding"][key] = scope[other]
                self.assertEqual(thermal_receipt_warning(bad), _WARNING)
                self.assertEqual(grade(bad), grade(original))
                historical = deepcopy(original)
                _scope(historical)["winding"].pop(key)
                self.assertIsNone(thermal_receipt_warning(historical))

        # 旧箱回执只存舍入温度时，不能与保留的未舍入比较副本严格互比。
        legacy = deepcopy(original)
        shown = legacy["temperature"]["winding_corrected_interval_C"]
        for record in (legacy["temperature"]["winding_precision"]["interval"],
                       legacy["verdict_box"]["winding_precision"]):
            record.update(source="legacy_rounded_box", corrected_C=shown)
        self.assertIsNone(thermal_receipt_warning(legacy))

    def test_old_rotor_display_conflict_without_model_and_missing_copies(self):
        original = {"schema": "1.0", "case_id": "SYN-legacy-rotor", "audit": {"overall_status": "POINT_PASS"},
                    "temperature": {"winding_corrected_C": 42, "rotor_point_C": 43.519},
                    "verdict_point": {"Tw_corrected": 42, "Tr": 43.519}, "limits": {"Tw_max": 100}}
        self.assertIsNone(thermal_receipt_warning(original))
        damaged = deepcopy(original)
        damaged["temperature"]["rotor_point_C"] = 99
        self.assertEqual(thermal_receipt_warning(damaged), _WARNING)
        self.assertEqual(grade(damaged), grade(original))

        for section, field in (("temperature", "rotor_point_C"), ("verdict_point", "Tr")):
            historical = deepcopy(damaged)
            historical[section].pop(field)
            self.assertIsNone(thermal_receipt_warning(historical))
        only_scope = deepcopy(original)
        only_scope["temperature"].pop("rotor_point_C")
        only_scope["verdict_point"].pop("Tr")
        only_scope["engineering_audit"] = {"thermal_interval_coverage": {"rotor": {"point_C": 999}}}
        self.assertIsNone(thermal_receipt_warning(only_scope))

    def test_grade_text_suspends_external_review_without_changing_determined_tier(self):
        report = _audit(_iteration_document("SYN-grade"))
        baseline = grade(report)
        self.assertEqual(baseline["tier"], "external")
        _scope(report)["rotor"]["point_C"] = 999
        with TemporaryDirectory(dir=_ROOT) as directory:
            path = Path(directory) / "audit.json"
            raw = json.dumps({"reports": [report]}, allow_nan=False).encode("utf-8")
            path.write_bytes(raw)
            text = StringIO()
            with redirect_stdout(text):
                self.assertEqual(print_grades(path), 0)
            self.assertEqual(path.read_bytes(), raw)
        self.assertIn("原记录工程状态 PASS", text.getvalue())
        self.assertIn("暂缓送审", text.getvalue())
        self.assertNotIn("可评估送审", text.getvalue())
        self.assertNotIn("999", text.getvalue())
        self.assertEqual(grade(report), baseline)

    def test_verified_archive_pauses_score_but_keeps_independent_i1_metrics(self):
        documents = [_iteration_document("SYN-" + label) for label in ("ref", "good", "bad")]

        def audited(case, *args, **kwargs):
            report = formal_audit(case, *args, **kwargs)
            if case.case_id == "SYN-bad":
                _scope(report)["rotor"]["point_C"] = 999
            return report

        with TemporaryDirectory(dir=_ROOT) as directory:
            root = Path(directory) / "audit"

            def request(**data):
                return audit_loop(root, json.dumps(data, allow_nan=False).encode("utf-8"))

            with patch("mdca.audit_loop.AuditConfig", side_effect=lambda purpose: AuditConfig(("thermal",), purpose)), \
                 patch("mdca.replay.audit", side_effect=audited):
                ref = request(action="run", confirmed=True, design_id="synthetic", version="v1", point_id="op",
                              cases=[_case(doc) for doc in documents])["run"]["ref"]
            picks = [{"ref": ref, "sequence": seq} for seq in (1, 2, 3)]
            with patch("mdca.replay.audit", side_effect=AssertionError("复审期间重新审计")), \
                 patch("mdca.thermal.solve_three", side_effect=AssertionError("复审期间重新求解")):
                result = request(action="compare_designs", items=picks, context=_CONTEXT,
                                 scoring=_SCORING)["comparison"]
        first, clean, disputed = result["cases"]
        self.assertEqual([case["engineering_status"] for case in (first, clean, disputed)], ["PASS"] * 3)
        self.assertEqual([case["score"]["status"] for case in (first, clean, disputed)],
                         ["scored", "scored", "paused"])
        self.assertEqual(clean["metrics"], disputed["metrics"])
        self.assertEqual(clean["deltas"], disputed["deltas"])
        self.assertEqual(disputed["metrics"]["margin_K"]["basis"]["source"], "limit_minus_I1_model")
        self.assertIn({"code": _WARNING, "path": "/report"}, disputed["score"]["reasons"])
        self.assertIsNone(disputed["score"]["total"])


if __name__ == "__main__":
    unittest.main()

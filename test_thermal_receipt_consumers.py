"""读档发现热凭据冲突时，只暂停送审展示和设计评分。"""

from contextlib import ExitStack, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mdca.audit_loop import audit_loop
from mdca.engineering_display import thermal_interval_lines
from mdca.grading import grade, print_grades
from mdca.replay import AuditConfig, audit as formal_audit
from mdca.thermal_receipt import thermal_receipt_warning
from test_audit_loop import _case
from test_design_compare import _CONTEXT
from test_thermal_receipt import _audit, _box_document, _document, _rotor_document


_INVALID = "invalid_thermal_equilibrium"
_RISK = {"code": _INVALID, "path": "/report"}
_SCORING = {"version": "SYN-p521", "rules": [
    {"metric": "margin_K", "direction": "higher", "low": 30, "high": 100, "weight": 1},
]}
_ROOT = Path(__file__).resolve().parent


def _iteration_document(case_id, *, blocked=False, basis_disabled=False):
    doc = _rotor_document()
    doc["case_id"] = case_id
    doc["params"]["alpha"]["value"] = -0.002
    doc["reported"].update(Tw=45 if blocked else 44.04, Tr=43.52)
    if basis_disabled:
        doc["reported"]["Tw"] = {"value": 44.04, "unit": "C", "palette": {"temp_basis": "hotspot"}}
    return doc


def _mixed_document(*, exact_box=True):
    doc = _document()
    alpha = -0.002 if exact_box else 0.004
    doc["case_id"] = "SYN-mixed" if exact_box else "SYN-mixed-point"
    doc["params"]["alpha"].update(value=alpha, interval=[0 if exact_box else -0.002, 0.004])
    doc["reported"]["Tw"] = 20 + 22 / (1 - 20 * alpha)
    return doc


def _normal_reports():
    old = {"case_id": "SYN-old", "audit": {"overall_status": "POINT_PASS"},
           "temperature": {"winding_corrected_C": "42"}, "limits": {"Tw_max": "100"},
           "calibration": {"present": True}}
    return [old, _audit(_box_document()), _audit(_mixed_document()),
            _audit(_iteration_document("SYN-basis", basis_disabled=True))]


class ThermalReceiptConsumersTests(unittest.TestCase):
    def setUp(self):
        local = TemporaryDirectory(dir=_ROOT)
        self.addCleanup(local.cleanup)
        self.root = Path(local.name)

    def request(self, **data):
        return audit_loop(self.root / "runs", json.dumps(data, allow_nan=False).encode("utf-8"))

    def archive(self, *documents, corrupt_case=None):
        def reviewed(case, *args, **kwargs):
            report = formal_audit(case, *args, **kwargs)
            if case.case_id == corrupt_case:
                report["temperature"]["rotor_point_C"] = 99
            return report

        # 生成已支持且完整绑定的热归档，矛盾随报告首次封存。
        with patch("mdca.audit_loop.AuditConfig", side_effect=lambda purpose: AuditConfig(("thermal",), purpose)),                 patch("mdca.replay.audit", side_effect=reviewed):
            response = self.request(action="run", confirmed=True, design_id="synthetic", version="v1", point_id="op",
                                    cases=[_case(doc) for doc in documents])
        return response["run"]["ref"]

    def compare(self, ref, count):
        picks = [{"ref": ref, "sequence": sequence} for sequence in range(1, count + 1)]
        with patch("mdca.replay.audit", side_effect=AssertionError("设计对比重新审计")),                 patch("mdca.thermal.solve_three", side_effect=AssertionError("设计对比重新求解")):
            return self.request(action="compare_designs", items=picks, context=_CONTEXT,
                                scoring=_SCORING)["comparison"]

    def read_grades(self, reports):
        archive = self.root / "audit.json"
        data = json.dumps({"reports": reports}, allow_nan=False).encode("utf-8")
        archive.write_bytes(data)
        text = StringIO()
        with ExitStack() as stack:
            stack.enter_context(redirect_stdout(text))
            for name in ("mdca.audit_core.audit", "mdca.thermal.solve_point",
                         "mdca.thermal.solve_box", "mdca.thermal.solve_three"):
                stack.enter_context(patch(name, side_effect=AssertionError("分级读档调用了 " + name)))
            self.assertEqual(print_grades(archive), 0)
        self.assertEqual(archive.read_bytes(), data)
        return text.getvalue()

    def test_grade_text_holds_pass_on_independent_pure_iteration_conflict(self):
        result = _audit(_iteration_document("SYN-tampered"))
        self.assertEqual(result["engineering_audit"]["status"], "PASS")
        self.assertEqual(grade(result)["tier"], "external")
        baseline = grade(result)
        result["temperature"]["rotor_point_C"] = 99
        self.assertEqual(thermal_receipt_warning(result), _INVALID)
        text = self.read_grades([result])
        title = next(line for line in text.splitlines() if line.startswith("SYN-tampered "))
        self.assertEqual(title.split(" · ")[:3],
                         ["SYN-tampered", "原记录工程状态 PASS", "暂缓送审，核对存档热证据"])
        self.assertNotIn("读档工程状态", title)
        self.assertIn("暂缓送审", text)
        self.assertIn(_INVALID, text)
        self.assertNotIn("可评估送审", text)
        self.assertNotIn("分级裕量", text)
        self.assertNotIn("点值", text)
        self.assertNotIn("°C", text)
        self.assertEqual(grade(result), baseline)

    def test_grade_text_keeps_checked_state_in_second_column_when_archive_disagrees(self):
        document = _box_document()
        document["case_id"] = "SYN-legacy-null"
        result = _audit(document)
        self.assertEqual(result["engineering_audit"]["status"], "PASS")
        result["engineering_audit"]["legacy_status"] = None
        self.assertEqual(thermal_receipt_warning(result), _INVALID)
        frozen = deepcopy(result)
        before = grade(result)

        text = self.read_grades([result])
        title = next(line for line in text.splitlines() if line.startswith("SYN-legacy-null "))
        self.assertEqual(title.split(" · ")[:3],
                         ["SYN-legacy-null", "读档工程状态 UNKNOWN", "原记录工程状态 PASS"])
        self.assertIn("暂缓送审", title)
        self.assertNotIn("可评估送审", title)
        self.assertIn("工程状态汇总：PASS 0  BLOCK 0  INCOMPLETE 0  UNKNOWN 1", text)
        self.assertIn(_INVALID, text)
        self.assertNotIn("分级裕量", text)
        self.assertNotIn("定点判定", text)
        self.assertEqual(result, frozen)
        self.assertEqual(grade(result), before)

    def test_grade_text_keeps_block_and_hides_damaged_box_or_point_evidence(self):
        failed = _audit(_iteration_document("SYN-block", blocked=True))
        failed["temperature"]["rotor_point_C"] = 99
        box = _audit(_box_document())
        box["verdict_box"]["Tw_corrected"] = [42, 120]
        basis = _audit(_iteration_document("SYN-basis-damaged", basis_disabled=True))
        basis["temperature"]["rotor_point_C"] = 99
        for result, stored in ((failed, "BLOCK"), (box, "PASS"), (basis, "INCOMPLETE")):
            with self.subTest(stored=stored):
                self.assertEqual(result["engineering_audit"]["status"], stored)
                self.assertEqual(thermal_receipt_warning(result), _INVALID)
                text = self.read_grades([result])
                self.assertIn("原记录工程状态 " + stored, text)
                self.assertIn("暂缓送审", text)
                self.assertIn(_INVALID, text)
                self.assertNotIn("分级裕量", text)
                self.assertNotIn("定点判定", text)
                self.assertNotIn("°C", text)
                if stored == "INCOMPLETE":
                    self.assertIn("均温/热点口径不同", text)

    def test_grade_text_keeps_uncovered_axes_and_reasons_without_temperature_values(self):
        doc = _rotor_document()
        doc["params"]["alpha"]["interval"] = [0, 0.004]
        report = _audit(doc)
        normal = "\n".join(thermal_interval_lines(report["engineering_audit"]))
        self.assertIn("定点判定", normal)
        self.assertIn("转子仅点值", normal)
        report["temperature"]["rotor_point_C"] = 99
        self.assertEqual(thermal_receipt_warning(report), _INVALID)
        text = self.read_grades([report])
        self.assertIn("热区间覆盖不足", text)
        self.assertIn("绕组已展开 alpha", text)
        self.assertIn("热区间未覆盖 alpha（转子 · 转子仅比较点值）", text)
        self.assertNotIn("定点判定", text)
        self.assertNotIn("转子仅点值", text)
        self.assertNotIn("°C", text)
        for line in thermal_interval_lines(report["engineering_audit"], hide_temperatures=True):
            self.assertIn(line, text)

    def test_grade_text_preserves_healthy_legacy_mixed_and_basis_suspended_output(self):
        reports = _normal_reports()
        for report in reports:
            self.assertIsNone(thermal_receipt_warning(report))
        text = self.read_grades(reports)
        self.assertEqual(sha256(text.encode("utf-8")).hexdigest(), "6f26f5570d653f56be0a3a32b8fcc8308ece90bff158ab4c7b32baa45e897813")

    def test_verified_archive_pauses_only_risk_case_and_keeps_independent_i1_metrics(self):
        documents = [_iteration_document("SYN-" + label) for label in ("ref", "good", "bad")]
        ref = self.archive(*documents, corrupt_case="SYN-bad")
        report = self.request(action="report", ref=ref, sequence=3)["report"]
        self.assertEqual(thermal_receipt_warning(report), _INVALID)
        before = {p.relative_to(self.root): sha256(p.read_bytes()).hexdigest() for p in self.root.rglob("*") if p.is_file()}
        first, good, bad = self.compare(ref, 3)["cases"]
        self.assertEqual([row["engineering_status"] for row in (first, good, bad)], ["PASS"] * 3)
        self.assertEqual([row["score"]["status"] for row in (first, good, bad)], ["scored", "scored", "paused"])
        self.assertEqual(bad["comparability"], good["comparability"])
        self.assertEqual(bad["metrics"], good["metrics"])
        self.assertEqual(bad["deltas"], good["deltas"])
        self.assertEqual(bad["metrics"]["margin_K"]["basis"]["source"], "limit_minus_I1_model")
        self.assertGreater(bad["metrics"]["margin_K"]["value"], 55)
        self.assertIn(_RISK, bad["risks"])
        self.assertIn(_RISK, bad["score"]["reasons"])
        self.assertIsNone(bad["score"]["total"])
        self.assertEqual(bad["score"]["contributions"], [])
        self.assertEqual({p.relative_to(self.root): sha256(p.read_bytes()).hexdigest()
                          for p in self.root.rglob("*") if p.is_file()}, before)

    def test_legitimate_basis_and_mixed_archives_have_no_receipt_risk(self):
        ref = self.archive(_iteration_document("SYN-basis", basis_disabled=True),
                           _mixed_document(), _mixed_document(exact_box=False))
        basis, box_mixed, point_mixed = self.compare(ref, 3)["cases"]
        self.assertIsNone(basis["metrics"]["margin_K"]["value"])
        self.assertEqual(basis["metrics"]["margin_K"]["reason"], "winding_temperature_type_mismatch")
        self.assertNotIn(_RISK, basis["risks"])
        for mixed in (box_mixed, point_mixed):
            self.assertNotIn(_RISK, mixed["risks"])
        point = self.request(action="report", ref=ref, sequence=3)["report"]
        self.assertEqual(grade(point)["features"]["margin_source"], _INVALID)
        self.assertIsNone(thermal_receipt_warning(point))


if __name__ == "__main__":
    unittest.main()

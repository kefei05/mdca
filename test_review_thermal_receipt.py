"""预审只呈现已有热凭据警告，保留独立工程证据。"""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from mdca import review
from mdca.audit_core import parse_case_doc
from mdca.review_compare import compare_reports, comparison_lines, read_reference
from mdca.thermal_receipt import thermal_receipt_warning
from test_thermal_receipt import _audit, _box_document, _rotor_document


_INVALID = "invalid_thermal_equilibrium"
_I1 = "I1_kcl_violation"


def _iteration_document(*, blocked=False, different_basis=False):
    doc = _rotor_document()
    doc["case_id"] = "SYN-REVIEW-RECEIPT"
    doc["params"]["alpha"]["value"] = -0.002
    doc["reported"].update(Tw=45 if blocked else 44.04, Tr=43.52)
    if different_basis:
        doc["reported"]["Tw"] = {"value": 44.04, "unit": "C", "palette": {"temp_basis": "hotspot"}}
    return doc


def _row(doc, report):
    case = parse_case_doc(doc, "synthetic.json")
    with ExitStack() as stack:
        simulated_audit = stack.enter_context(patch("mdca.review.audit", return_value=report))
        for name in ("solve_point", "solve_box", "solve_three"):
            stack.enter_context(patch("mdca.thermal." + name, side_effect=AssertionError(name)))
        row = review.review_one("synthetic.json", case, review.load_config(), "thermal", purpose="thermal")
        simulated_audit.assert_called_once_with(case, plugins="thermal", purpose="thermal")
    return row


def _archive(row):
    payload = {"schema": "1.0", "generated_by": "review.py", "rows": [review._review_json_row(row, None)],
               "versions": row["versions"], "trace": [row["trace"]], "failures": []}
    archive = Mock()
    archive.read_text.return_value = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    return read_reference(archive)


def _change_rotor(report):
    report["temperature"]["rotor_point_C"] = 99


class ReviewThermalReceiptTests(unittest.TestCase):
    def damaged_row(self, doc, corrupt):
        report = _audit(doc)
        corrupt(report)
        self.assertEqual(thermal_receipt_warning(report), _INVALID)
        saved = deepcopy(report)
        row = _row(doc, report)
        self.assertEqual(report, saved)
        return row

    def assert_hold(self, line_source, state):
        lines = "\n".join(review.review_lines(line_source))
        self.assertIn("原记录工程状态 " + state, lines)
        self.assertIn("暂缓送审", lines)
        self.assertIn(_INVALID, lines)
        self.assertIn("热插件温度和裕量暂不可用", lines)
        self.assertNotIn("可评估送审", lines)
        self.assertNotIn("定点判定", lines)
        self.assertNotIn("绕组点值", lines)
        self.assertNotIn("转子点值", lines)
        return lines

    def test_pure_iteration_pass_is_held_in_text_and_compact_json(self):
        doc = _iteration_document()
        good = _row(doc, _audit(doc))
        self.assertEqual(good["engineering_audit"]["status"], "PASS")
        self.assertEqual(good["tier"], "external")
        self.assertIn("转子点值 43.519 °C", "\n".join(review.review_lines(good)))
        damaged = self.damaged_row(doc, _change_rotor)
        self.assertEqual(damaged.get("archive_warning"), _INVALID)
        for field in ("status", "tier", "legacy_display", "engineering_audit"):
            self.assertEqual(damaged.get(field), good.get(field), field)
        self.assert_hold(damaged, "PASS")
        self.assertEqual(damaged["thermal_notes"], [])
        compact = _archive(damaged)["rows"][0]
        self.assertNotIn("thermal_notes", compact)
        self.assertEqual(compact.get("archive_warning"), _INVALID)
        self.assert_hold(compact, "PASS")
        self.assertNotIn("archive_warning", _archive(good)["rows"][0])

    def test_block_and_independent_i1_guidance_are_preserved(self):
        doc = _iteration_document(blocked=True)
        good = _row(doc, _audit(doc))
        damaged = self.damaged_row(doc, _change_rotor)
        lines = self.assert_hold(damaged, "BLOCK")
        self.assertIn("核对拦截原因", lines)
        self.assertIn("模型复算", lines)
        self.assertIn(_I1, damaged["block_codes"])
        for field in ("block_codes", "finding_fields", "fingerprints", "tasks", "guidance"):
            self.assertEqual(damaged[field], good[field], field)

    def test_box_corruption_and_uncovered_rotor_axis_keep_their_own_scope(self):
        box = _box_document()
        damaged_box = self.damaged_row(box, lambda report: report["verdict_box"].update(Tw_corrected=[42, 120]))
        self.assert_hold(damaged_box, "PASS")
        doc = _rotor_document()
        doc["params"]["alpha"]["interval"] = [0, 0.004]
        damaged = self.damaged_row(doc, _change_rotor)
        lines = self.assert_hold(damaged, "INCOMPLETE")
        self.assertIn("热区间覆盖不足", lines)
        self.assertIn("热区间未覆盖 alpha（转子 · 转子仅比较点值）", lines)
        self.assertNotIn("°C", lines)

    def test_basis_stop_and_old_missing_receipt_do_not_claim_conflict_by_themselves(self):
        doc = _iteration_document(different_basis=True)
        good = _row(doc, _audit(doc))
        self.assertNotIn("archive_warning", good)
        self.assertIn("均温/热点口径不同", "\n".join(review.review_lines(good)))
        damaged = self.damaged_row(doc, _change_rotor)
        self.assertIn("均温/热点口径不同", self.assert_hold(damaged, "INCOMPLETE"))

        old_doc = _iteration_document()
        old_report = _audit(old_doc)
        for key in ("model", "temperature", "verdict_point", "verdict_box"):
            old_report.pop(key, None)
        self.assertIsNone(thermal_receipt_warning(old_report))
        older = _row(old_doc, old_report)
        self.assertNotIn("archive_warning", older)
        self.assertNotIn(_INVALID, "\n".join(review.review_lines(older)))
        absent = _row(old_doc, _audit(old_doc, plugins=()))
        self.assertNotIn("archive_warning", absent)

        mixed = _box_document()
        mixed["params"]["alpha"]["interval"] = [-0.002, 0.004]
        mixed_row = _row(mixed, _audit(mixed))
        self.assertNotIn("archive_warning", mixed_row)
        self.assertNotIn(_INVALID, "\n".join(review.review_lines(mixed_row)))

    def test_compare_round_tripped_warning_without_claiming_receipt_revalidated(self):
        doc = _iteration_document()
        good = _archive(_row(doc, _audit(doc)))
        bad = _archive(self.damaged_row(doc, _change_rotor))
        invalid = {"case_id": doc["case_id"], "before": _INVALID, "after": _INVALID}
        for before, after, expected in ((good, bad, {**invalid, "before": None}),
                                         (bad, good, {**invalid, "after": None}), (bad, bad, invalid)):
            with self.subTest(expected=expected):
                snapshot = deepcopy([before, after])
                summary = compare_reports(before, after)
                self.assertEqual(summary.get("archive_warnings"), [expected])
                self.assertEqual(summary["changes"], [])
                self.assertEqual(summary["unchanged_count"], 1)
                lines = "\n".join(comparison_lines(summary))
                self.assertIn("暂缓送审", lines)
                self.assertIn("精简预审行", lines)
                self.assertIn(_INVALID, lines)
                self.assertNotIn("已解决", lines)
                self.assertEqual([before, after], snapshot)
        self.assertNotIn("archive_warnings", compare_reports(good, good))

    def test_declared_archive_warning_must_be_supported_in_every_row_consumer(self):
        doc = _iteration_document()
        good = _archive(_row(doc, _audit(doc)))
        for invalid in (False, 0, None, {"raw": "SYN-INVALID"}, ["SYN-INVALID"], "",
                        _INVALID.upper(), "SYN-INVALID"):
            with self.subTest(invalid=invalid):
                malformed = deepcopy(good)
                row = malformed["rows"][0]
                row["archive_warning"] = invalid
                saved = deepcopy(malformed)
                reference = Mock()
                reference.read_text.return_value = json.dumps(malformed, ensure_ascii=False, allow_nan=False)
                entry_points = (
                    ("read_reference", lambda: read_reference(reference)),
                    ("before", lambda: compare_reports(malformed, good)),
                    ("after", lambda: compare_reports(good, malformed)),
                    ("review_lines", lambda: list(review.review_lines(row))),
                    ("compact", lambda: review._review_json_row(dict(row, guidance=[]), None)),
                )
                for label, read in entry_points:
                    with self.subTest(entry=label):
                        with self.assertRaisesRegex(ValueError, r"^预审行 archive_warning 无效$") as raised:
                            read()
                        self.assertNotIn("SYN-INVALID", str(raised.exception))
                self.assertEqual(malformed, saved)

    def test_unpaired_invalid_warning_cannot_be_ignored_and_cli_hides_its_value(self):
        doc = _iteration_document()
        good = _archive(_row(doc, _audit(doc)))
        bad = deepcopy(good)
        row = bad["rows"][0]
        row["archive_warning"] = "SYN-INVALID\n仅供回归"
        for item in (row, bad["trace"][0]):
            item["case_id"] = "SYN-UNPAIRED"
        with self.assertRaisesRegex(ValueError, r"^预审行 archive_warning 无效$"):
            compare_reports(good, bad)

        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            path = root / "review.json"
            text = json.dumps(bad, ensure_ascii=False, allow_nan=False)
            path.write_text(text, encoding="utf-8")
            captured = StringIO()
            with ExitStack() as stack:
                stack.enter_context(redirect_stdout(captured))
                stack.enter_context(redirect_stderr(captured))
                stack.enter_context(patch("mdca.review.audit", side_effect=AssertionError("非法参照被使用")))
                status = review.main([str(root / "case.json"), "--compare", str(path),
                                      "--out-dir", str(root / "output")])
            self.assertEqual(status, 2)
            self.assertIn("预审行 archive_warning 无效", captured.getvalue())
            self.assertNotIn("SYN-INVALID", captured.getvalue())
            self.assertNotIn("仅供回归", captured.getvalue())
            self.assertEqual(path.read_text(encoding="utf-8"), text)
            self.assertFalse((root / "output").exists())

    def test_compare_warning_does_not_hide_independent_i1_finding_delta(self):
        before_doc = _iteration_document(blocked=True)
        after_doc = _iteration_document()
        before = _archive(_row(before_doc, _audit(before_doc)))
        after = _archive(self.damaged_row(after_doc, _change_rotor))
        summary = compare_reports(before, after)
        self.assertEqual(summary["changes"][0]["findings_removed"], ["BLOCK:" + _I1])
        self.assertEqual(summary.get("archive_warnings"),
                         [{"case_id": after_doc["case_id"], "before": None, "after": _INVALID}])
        lines = "\n".join(comparison_lines(summary))
        self.assertIn(_I1, lines)
        self.assertIn("暂缓送审", lines)

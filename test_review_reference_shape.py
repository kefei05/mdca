"""预审参照形状在打开本轮候选前核对。"""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from mdca import review
from mdca.review_compare import read_reference


_PRIVATE = "SYN-PRIVATE-REFERENCE"
_SHAPE_ERROR = "参照报告的比较数据格式无效"


def _compact(engineering=None):
    row = {"case_id": "SYN-CANDIDATE", "status": "AUDIT_PASS", "tier": "external", "class": "old",
           "checks_run": [], "block_codes": [], "review_codes": [], "plugins": [], "fingerprints": []}
    if engineering is not None:
        row["engineering_audit"] = engineering
    return {"schema": "1.0", "generated_by": "review.py", "rows": [row]}


def _read(document):
    path = Mock()
    path.read_text.return_value = json.dumps(document, ensure_ascii=False, allow_nan=False)
    return read_reference(path)


def _case(include_winding=True):
    params = {key: {"value": value, "unit": unit, "verified": True} for key, value, unit in (
        ("Pcu", 10, "W"), ("Pfe", 2, "W"), ("Ta", 20, "C"), ("Rws", 1, "K/W"), ("Rsa", 2, "K/W"),
        ("Peddy", 0, "W"), ("alpha", 0, "1/K"), ("Tref", 20, "C"),
    )}
    return {"schema": "1.0", "case_id": "SYN-CANDIDATE", "params": params, "limits": {"Tw_max": 155},
            "reported": {"Tw": 54} if include_winding else {}}


class ReviewReferenceShapeTests(unittest.TestCase):
    def write(self, path, document):
        path.write_text(json.dumps(document, ensure_ascii=False, allow_nan=False), encoding="utf-8")

    def cli(self, current, output, before=None):
        argv = [str(current), "--scope", "thermal", "--out-dir", str(output)]
        if before is not None:
            argv.extend(("--compare", str(before), "--md", str(output / "review.md"),
                         "--tasks", str(output / "tasks.csv")))
        with redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr:
            rc = review.main(argv)
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_bad_required_coverage_is_rejected_before_reading_real_current_candidate(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            current = root / "SYN-PRIVATE-CURRENT.json"
            self.write(current, _case())
            self.assertEqual(self.cli(current, root / "before")[0], 0)
            original = json.loads((root / "before" / "review.json").read_bytes())
            ref = root / (_PRIVATE + ".json")
            malformed = (None, _PRIVATE, {_PRIVATE: 7}, ["I1_thermal_kcl", {_PRIVATE: 0}])
            for index, bad_value in enumerate(malformed):
                after = root / f"after-{index}"
                with self.subTest(bad_type=type(bad_value)):
                    saved = deepcopy(original)
                    saved["rows"][0]["engineering_audit"]["required_checks"] = bad_value
                    self.write(ref, saved)
                    untouched = ref.read_bytes()
                    with patch.object(review, "collect_candidates", wraps=review.collect_candidates) as collect:
                        with patch.object(review, "audit", wraps=review.audit) as audit:
                            with patch.object(review, "publish_reports", wraps=review.publish_reports) as publish:
                                rc, stdout, stderr = self.cli(current, after, ref)
                    self.assertEqual((rc, stdout), (2, ""))
                    self.assertIn(_SHAPE_ERROR, stderr)
                    for private in (_PRIVATE, current.name, str(root), "Traceback"):
                        self.assertNotIn(private, stderr)
                    for method in (collect, audit, publish):
                        method.assert_not_called()
                    self.assertFalse(after.exists())
                    self.assertEqual(ref.read_bytes(), untouched)

    def test_explicit_damaged_matching_and_coverage_containers_are_rejected(self):
        for engineering in (
            [],
            {"status": {_PRIVATE: 1}},
            {"status": "PASS", "coverage": None},
            {"status": "PASS", "coverage": {"required_total": True}},
            {"status": "PASS", "coverage": {"required_unreviewed": _PRIVATE}},
            {"status": "PASS", "checks": {_PRIVATE: []}},
            {"status": "PASS", "checks": [False]},
            {"status": "PASS", "checks": [{"check": False}]},
            {"status": "PASS", "checks": [{"check": "I1_thermal_kcl", "executed": "true"}]},
            {"status": "PASS", "checks": [{"check": "I1_thermal_kcl", "nodes": []}]},
            {"status": "PASS", "checks": [{"check": "I1_thermal_kcl", "nodes": {_PRIVATE: False}}]},
            {"status": "PASS", "checks": [{"check": "I1_thermal_kcl", "nodes": {"Tw": {"missing_fields": False}}}]},
            {"status": "PASS", "checks": [{"check": "I1_thermal_kcl", "rejected_fields": {_PRIVATE: "bad"}}]},
            {"status": "PASS", "anomalies": _PRIVATE},
            {"status": "PASS", "review_migration": {_PRIVATE: {}}},
            {"status": "PASS", "evidence": {"unresolved": _PRIVATE}},
        ):
            with self.subTest(engineering=engineering):
                with self.assertRaisesRegex(ValueError, _SHAPE_ERROR) as exc:
                    _read(_compact(engineering))
                self.assertNotIn(_PRIVATE, str(exc.exception))

        for key, value in (("failures", None), ("failures", [False]), ("versions", ["v1"])):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, _SHAPE_ERROR):
                _read({**_compact(), key: value})

    def test_plain_legacy_unknown_and_explicit_empty_coverage_remain_available(self):
        legacy = _compact()
        legacy_null = deepcopy(legacy)
        legacy_null["rows"][0]["engineering_audit"] = None
        for report in (legacy, legacy_null, _compact({}), _compact({"status": "UNKNOWN"}),
                       _compact({"status": "INCOMPLETE", "purpose": None, "required_configuration": None,
                                 "required_checks": [], "coverage": {"required_total": 0, "required_executed": 0,
                                                                     "required_unreviewed": []},
                                 "checks": [], "anomalies": [], "review_migration": []}),
                       _compact({"status": "UNKNOWN", "checks": [{"check": "I1_thermal_kcl",
                                "executed": False, "anomaly": None, "evidence": None, "reason": None,
                                "nodes": {"Tw": {"evidence": None, "reason": None}}}]})):
            with self.subTest(report=report):
                report = {**report, "versions": {}, "failures": [{"reason": "历史失败，未知案例编号"}]}
                self.assertEqual(_read(report), report)

    def test_valid_coverage_loss_is_still_visible_after_comparison(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            current = root / "candidate.json"
            self.write(current, _case())
            self.assertEqual(self.cli(current, root / "before")[0], 0)
            self.write(current, _case(include_winding=False))
            rc, text, _ = self.cli(current, root / "after", root / "before" / "review.json")
            self.assertEqual(rc, 0)
            result = json.loads((root / "after" / "review.json").read_bytes())
            change, = result["comparison"]["changes"]
            self.assertIn("I1_thermal_kcl", change["checks_lost"])
            self.assertEqual(change["engineering"]["after"]["status"], "INCOMPLETE")
            self.assertIn("本轮未审", text)

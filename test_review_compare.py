"""补件前后对比的命令行验收。"""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from mdca import review


ROOT = Path(__file__).resolve().parent


class ReviewCompareTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.source = self.path / "input.csv"
        self.header, self.unknown, self.wire, self.copper = (
            ROOT / "docs/预审模板.csv").read_text(encoding="utf-8-sig").splitlines()
        self.before = self.path / "before/review.json"
        self.after = self.path / "after/review.json"
        self.run_review("before", [self.unknown, self.wire, self.copper])

    def run_review(self, name, lines, expected=0):
        self.source.write_text("\n".join([self.header, *lines]), encoding="utf-8")
        target = self.path / name
        argv = [str(self.source), "--out-dir", str(target), "--md", str(target / "review.md")]
        if name == "after":
            argv.extend(["--compare", str(self.before)])
        console = io.StringIO()
        with redirect_stderr(io.StringIO()), redirect_stdout(console):
            self.assertEqual(review.main(argv), expected, console.getvalue())
        return console.getvalue()

    def test_corrected_with_evidence_and_removed_data(self):
        corrected = self.wire.replace("DEMO-wire", "DEMO-unknown")
        missing = self.copper.rsplit(",", 1)[0] + ","
        new = self.wire.replace("DEMO-wire", "DEMO-new")
        console = self.run_review("after", [missing, new, corrected])
        summary = json.loads(self.after.read_text(encoding="utf-8"))["comparison"]
        self.assertEqual(summary["added"], ["DEMO-new"])
        self.assertEqual(summary["absent"], ["DEMO-wire"])
        changes = {row["case_id"]: row for row in summary["changes"]}
        self.assertEqual(changes["DEMO-unknown"]["checks_added"], ["C2b_turn_scaling_R"])
        self.assertEqual(changes["DEMO-unknown"]["findings_removed"], ["REVIEW:C2_turn_scaling_mismatch"])
        self.assertEqual(changes["DEMO-copper"]["checks_lost"], ["C2b_turn_scaling_R"])
        self.assertEqual(changes["DEMO-copper"]["findings_added"], ["REVIEW:C2_turn_scaling_mismatch"])
        for text in (console, self.after.with_suffix(".md").read_text(encoding="utf-8")):
            for fragment in ("补件对比", "AUDIT_REVIEW → AUDIT_PASS", "本轮未审", "DEMO-copper",
                             "DEMO-new", "DEMO-wire", "C2_turn_scaling_linear_bug"):
                self.assertIn(fragment, text)

    def test_same_values_and_reordered_rows(self):
        self.run_review("after", [self.wire, self.unknown, self.copper])
        summary = json.loads(self.after.read_text(encoding="utf-8"))["comparison"]
        original = json.loads(self.before.read_text(encoding="utf-8"))["report_id"]
        self.assertEqual(summary["reference_report_id"], original)
        self.assertIn(original, self.after.with_suffix(".md").read_text(encoding="utf-8"))
        self.assertEqual(summary["changes"], [])
        self.assertEqual(summary["unchanged_count"], 3)

    def test_input_change_without_a_different_verdict(self):
        console = self.run_review("after", [self.wire.replace(",13.6,", ",13.7,")])
        report = json.loads(self.after.read_text(encoding="utf-8"))
        summary = report["comparison"]
        self.assertEqual(summary["changes"], [])
        self.assertEqual(summary["input_changed"], ["DEMO-wire"])
        self.assertEqual(summary["evidence_changed"], [])
        self.assertIn("审计输入变化 · DEMO-wire", console)
        self.assertEqual(report["trace"][0]["source"], "input.csv:2")
        self.assertNotIn("case_hash", report["rows"][0])

    def test_evidence_changed_without_declared_hash(self):
        evidence = self.path / "measured.txt"
        self.header += ",source_path"
        row = self.wire + ",measured.txt"
        evidence.write_bytes(b"first")
        self.run_review("before", [row])
        evidence.write_bytes(b"second")
        console = self.run_review("after", [row])
        report = json.loads(self.after.read_text(encoding="utf-8"))
        summary = report["comparison"]
        self.assertEqual(summary["changes"], [])
        self.assertEqual(summary["input_changed"], ["DEMO-wire"])
        self.assertEqual(summary["evidence_changed"], ["DEMO-wire"])
        item = report["trace"][0]["sources"][0]
        self.assertEqual(item["name"], "measured.txt")
        self.assertIsNone(item["expected"])
        self.assertEqual(len(item["actual"]), 64)
        for text in (console, self.after.with_suffix(".md").read_text(encoding="utf-8")):
            self.assertIn("未声明哈希", text)
            self.assertIn("证据变化 · DEMO-wire", text)

    def test_legacy_reference_or_incompatible_digest(self):
        prior = json.loads(self.before.read_text(encoding="utf-8"))
        prior["versions"]["grading"] = "other"
        prior["trace"][1]["case_hash_version"] += 1
        self.before.write_text(json.dumps(prior), encoding="utf-8")
        console = self.run_review("after", [self.wire])
        self.assertIn("配置有变化", console)
        self.assertIn("输入无法核对 · DEMO-wire", console)
        del prior["versions"], prior["trace"]
        self.before.write_text(json.dumps(prior), encoding="utf-8")
        console = self.run_review("after", [self.wire])
        self.assertIn("参照报告缺少版本", console)
        summary = json.loads(self.after.read_text(encoding="utf-8"))["comparison"]
        self.assertEqual(summary["input_unknown"], ["DEMO-wire"])
        self.assertEqual(summary["input_changed"], [])

    def test_invalid_trace_rejected_before_publish(self):
        prior = json.loads(self.before.read_text(encoding="utf-8"))
        for bad in ([], list(reversed(prior["trace"])), [{"case_hash": "bad"}] * 3):
            self.before.write_text(json.dumps(dict(prior, trace=bad)), encoding="utf-8")
            self.run_review("after", [self.wire], expected=2)
            self.assertFalse(self.after.exists())

    def test_duplicate_ids_are_ambiguous(self):
        self.run_review("after", [self.wire, self.wire])
        summary = json.loads(self.after.read_text(encoding="utf-8"))["comparison"]
        self.assertEqual(summary["ambiguous"], ["DEMO-wire"])
        self.assertEqual(summary["unchanged_count"], 0)

    def test_invalid_reference_protects_reports(self):
        self.after.parent.mkdir()
        self.after.write_bytes(b"previous")
        for payload in (b"[]", b"bad", b'{"rows":[]}', b'{"schema":"1.0","generated_by":"review.py","rows":[{}]}'):
            with self.subTest(payload=payload):
                self.before.write_bytes(payload)
                self.run_review("after", [self.wire], expected=2)
                self.assertEqual(self.after.read_bytes(), b"previous")

    def test_reference_cannot_be_overwritten(self):
        original = self.before.read_bytes()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            status = review.main([str(self.source), "--out-dir", str(self.before.parent),
                                  f"--compare={self.before}"])
        self.assertEqual(status, 2)
        self.assertEqual(self.before.read_bytes(), original)

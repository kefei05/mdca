"""核对独立分级和预审的工程优先级及历史兼容。"""
from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from mdca import audit, grading, review
from mdca.cli import parse_case_doc


ROOT = Path(__file__).resolve().parent
LABELS = ("G12", "G21", "G22", "G23")
STATES = ("PASS", "INCOMPLETE", "INCOMPLETE", "BLOCK")
PREFIX = "可评估送审"


def fixture(case_id):
    """构造同一三节点热路及不同的申报温度。"""
    def param(value, unit):
        return dict(value=value, unit=unit, verified=True)

    winding = 20 + 15 / (1 - 0.004 * 3 * 3)
    copper_hot = 3 * (1 + 0.004 * (winding - 20))
    reported = {"Tw": winding}
    if case_id == "G21":
        reported = {}
    if case_id == "G22":
        reported["Ts"] = 20 + 2 * (copper_hot + 3)
    if case_id == "G23":
        reported["Tw"] += 2
    return dict(schema="1.0", case_id=case_id, source_type="human",
                params={name: param(value, unit) for name, (value, unit) in
                        dict(Pcu=(3, "W"), Pfe=(2, "W"), Peddy=(1, "W"), Ta=(20, "C"), Tref=(20, "C"),
                             Rws=(1, "K/W"), Rsa=(2, "K/W"), Rrs=(3, "K/W"), alpha=(0.004, "1/K")).items()},
                limits=dict(Tw_max=46, temperature_type="mean"), reported=reported,
                calibration=dict(source_type="simulation_hifi", delta_cal_K=0))


def cli(*args):
    """调用正常 CLI，显式用 UTF-8 读取输出。"""
    return subprocess.run([sys.executable, "-B", "-m", *args], cwd=ROOT, capture_output=True,
                          encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"})


def report_line(text, case_id):
    return next(line.strip() for line in text.splitlines() if line.strip().startswith(case_id + " ·"))


class EngineeringDisplayTest(unittest.TestCase):
    def test_real_audit_grading_and_review_mixed_batch(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cases = root / "cases.jsonl"
            cases.write_text("\n".join(json.dumps(fixture(case_id)) for case_id in LABELS), encoding="utf-8")
            options = ("--plugins", "thermal", "--scope", "thermal")
            audited = cli("mdca", "audit", str(cases), *options, "--out-dir", str(root / "audit"))
            self.assertEqual(audited.returncode, 0, audited.stderr)
            self.assertIn("必审完整 2/2 · 部分 0 · 未执行 0", audited.stdout)
            self.assertIn("必审完整 0/2 · 部分 0 · 未执行 2", audited.stdout)
            self.assertIn("必审完整 1/2 · 部分 1 · 未执行 0", audited.stdout)
            self.assertIn("必审部分执行 I1_thermal_kcl", audited.stdout)
            audit_path = root / "audit" / "audit.json"
            raw = audit_path.read_bytes()
            reports = json.loads(raw)["reports"]
            self.assertEqual([row["engineering_audit"]["status"] for row in reports], list(STATES))
            self.assertEqual([grading.grade(row)["tier"] for row in reports], ["external"] * 4)

            graded = cli("mdca.grading", str(audit_path))
            self.assertEqual(graded.returncode, 0, graded.stderr)
            self.assertEqual(audit_path.read_bytes(), raw)
            for name, state in zip(LABELS, STATES):
                line = report_line(graded.stdout, name)
                self.assertIn(f"工程状态 {state}", line)
                self.assertIn("旧版分级 送外部", line)
                self.assertEqual(PREFIX in line, state == "PASS")
            self.assertIn("required_checks_not_executed", graded.stdout)
            self.assertIn("stator_comparison_tolerance_not_approved", graded.stdout)
            self.assertIn("I1_kcl_violation", graded.stdout)
            self.assertIn("必审完整 1/2 · 部分 1 · 未执行 0", graded.stdout)

            md = root / "review.md"
            reviewed = cli("mdca", "review", str(cases), *options, "--out-dir", str(root / "review"),
                           "--md", str(md))
            self.assertEqual(reviewed.returncode, 0, reviewed.stderr)
            stored = json.loads((root / "review" / "review.json").read_text(encoding="utf-8"))
            self.assertEqual([row["engineering_audit"]["status"] for row in stored["rows"]], list(STATES))
            self.assertEqual([(row["status"], row["tier_label"]) for row in stored["rows"]],
                             [("POINT_PASS", "送外部")] * 4)
            self.assertEqual(stored["stats"]["tiers"], [{"key": "送外部", "count": 4}])
            for text in (reviewed.stdout, md.read_text(encoding="utf-8").replace("### ", "")):
                for name, state in zip(LABELS, STATES):
                    line = report_line(text, name)
                    self.assertIn(f"工程状态 {state}", line)
                    self.assertEqual(PREFIX in line, state == "PASS")
                self.assertIn("required_checks_not_executed", text)
                self.assertIn("stator_comparison_tolerance_not_approved", text)
                self.assertIn("I1_kcl_violation", text)
                self.assertIn("必审完整 1/2 · 部分 1 · 未执行 0", report_line(text, "G22"))
                self.assertIn("旧版分级 送外部", text)
                self.assertIn("送外部（旧档）", text)
                self.assertIn("兼容记录", text)

    def test_grading_archives_invalid_and_conflicting_state(self):
        item = parse_case_doc(fixture("G12"), "synthetic.json")
        valid = audit(item, plugins=("thermal",), purpose="thermal")
        archived = {key: value for key, value in valid.items() if key != "engineering_audit"}
        entries = [dict(archived, case_id="historical"),
                   dict(archived, case_id="old-audit-pass", audit={"overall_status": "AUDIT_PASS"}),
                   dict(archived, case_id="missing-field", engineering_audit={}),
                   dict(archived, case_id="invalid-value", engineering_audit={"status": ["PASS"]})]
        conflict = deepcopy(valid)
        conflict["case_id"] = "conflict"
        conflict["engineering_audit"]["input_status"] = "INVALID"
        entries.append(conflict)
        entries.append(dict(archived, case_id="missing-coverage", engineering_audit={"status": "PASS"}))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "old.json"
            for payload in (entries, {"reports": entries}, entries[0]):
                with self.subTest(form=type(payload).__name__):
                    path.write_text(json.dumps(payload), encoding="utf-8")
                    done = cli("mdca.grading", str(path))
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertIn("工程状态 UNKNOWN", report_line(done.stdout, "historical"))
                    self.assertNotIn(PREFIX, done.stdout)
                    if payload is not entries[0]:
                        for name in ("old-audit-pass", "missing-field", "invalid-value", "conflict", "missing-coverage"):
                            self.assertIn("工程状态 UNKNOWN", report_line(done.stdout, name))
                        self.assertIn("engineering_audit.status", done.stdout)
                        self.assertIn("input_status", done.stdout)

    def test_grading_requires_pass_to_agree_with_recorded_evidence(self):
        valid = audit(parse_case_doc(fixture("G12"), "synthetic.json"), plugins=("thermal",), purpose="thermal")
        blocked = audit(parse_case_doc(fixture("G23"), "synthetic.json"), plugins=("thermal",), purpose="thermal")
        invalid = (
            ("checks", lambda report, result: result.update(checks=[])),
            ("checks", lambda report, result: result.pop("checks")),
            ("coverage.required_fully_executed",
             lambda report, result: result["coverage"].update(required_fully_executed=["X", "Y"])),
            ("required_checks", lambda report, result: result["required_checks"].append("U")),
            ("original_input.case_id", lambda report, result: result["original_input"].update(case_id="other")),
            ("status_reasons", lambda report, result: result.update(status_reasons=["required_nodes_not_executed"])),
            ("evidence", lambda report, result: result["evidence"].update(unresolved={})),
            ("evidence", lambda report, result: result["evidence"].update(unresolved="")),
            ("coverage.executed", lambda report, result: result["coverage"].update(executed=[])),
            ("coverage.executed", lambda report, result: result["coverage"]["unreviewed"].append("I1_thermal_kcl")),
            ("coverage.executed", lambda report, result: result["coverage"]["not_applicable"].append("I1_thermal_kcl")),
            ("consistency.issues I1_kcl_violation",
             lambda report, result: report["consistency"].update(issues=blocked["consistency"]["issues"])),
            ("coverage.required_nodes",
             lambda report, result: result["coverage"].update(required_nodes=["Tr"], required_nodes_executed=["Tr"])),
        )
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "audit.json"
            for source, mutate in invalid:
                with self.subTest(source=source):
                    report = deepcopy(valid)
                    mutate(report, report["engineering_audit"])
                    original = json.dumps(report)
                    path.write_text(original, encoding="utf-8")
                    done = cli("mdca.grading", str(path))
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertIn("工程状态 UNKNOWN", report_line(done.stdout, "G12"))
                    self.assertIn("暂缓送审", done.stdout)
                    self.assertIn(source, done.stdout)
                    self.assertNotIn(PREFIX, done.stdout)
                    self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_api_case_without_original_input_keeps_identity_for_grading(self):
        case = parse_case_doc(fixture("G12"), "synthetic.json")
        direct = audit(replace(case, original_input=None), plugins=("thermal",), purpose="thermal")
        self.assertEqual(direct["engineering_audit"]["original_input"]["case_id"], "G12")
        self.assertEqual(direct["engineering_audit"]["status"], "PASS")
        missing_id = fixture("G12")
        del missing_id["case_id"]
        original = audit(parse_case_doc(missing_id, "source-inferred.json"), plugins=("thermal",), purpose="thermal")
        self.assertEqual(original["case_id"], "source-inferred")
        self.assertNotIn("case_id", original["engineering_audit"]["original_input"])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "audit.json"
            path.write_text(json.dumps(direct), encoding="utf-8")
            graded = cli("mdca.grading", str(path))
            self.assertEqual(graded.returncode, 0, graded.stderr)
            self.assertIn(PREFIX, report_line(graded.stdout, "G12"))

    def test_compact_review_pass_preserves_its_own_checks(self):
        item = parse_case_doc(fixture("G12"), "synthetic.json")
        row = review.review_one("synthetic.json", item, review.load_config(), ("thermal",), purpose="thermal")
        compact = review._review_json_row(row, "R-synthetic")
        self.assertNotIn("consistency", compact)
        self.assertIn(PREFIX, next(review.review_lines(compact)))
        partial = deepcopy(compact)
        required = next(check for check in partial["engineering_audit"]["checks"] if check["required"])
        required["status"] = "PARTIAL"
        self.assertIn("工程状态 UNKNOWN", next(review.review_lines(partial)))
        partial["engineering_audit"]["status"] = "INCOMPLETE"
        line = next(review.review_lines(partial))
        self.assertIn("工程状态 INCOMPLETE", line)
        self.assertNotIn(PREFIX, line)

    def test_review_old_or_invalid_state_remains_readable(self):
        item = parse_case_doc(fixture("G12"), "synthetic.json")
        row = review.review_one("synthetic.json", item, review.load_config(), ("thermal",), purpose="thermal")
        row["status"] = "AUDIT_PASS"
        for label, engineering in (
            ("missing", None),
            ("empty", {}),
            ("invalid", {"status": ["PASS"]}),
            ("incomplete-evidence", dict(row["engineering_audit"], evidence={"complete": False})),
        ):
            with self.subTest(label=label):
                row["engineering_audit"] = engineering
                lines = list(review.review_lines(row))
                self.assertIn("工程状态 UNKNOWN", lines[0])
                self.assertNotIn(PREFIX, "\n".join(lines))
                self.assertIn("旧版兼容 G12 · AUDIT_PASS", "\n".join(lines))

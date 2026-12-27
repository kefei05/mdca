"""自动验收的独立对照、失败隔离和历史对比回归。"""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from fractions import Fraction
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mdca import audit, parse_case_doc
from mdca.verification import I1, build_report
from verification_cases import cases
from verify_mdca import main


class VerificationTest(unittest.TestCase):
    def setUp(self):
        suite = {row["id"]: row for row in cases()}
        self.normal = suite["T01"]
        self.anomaly = suite["T04"]
        self.defaulted = suite["D1"]
        self.suite = suite
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "report.json"

    def write_baseline(self, report):
        self.path.write_text(json.dumps(report), encoding="utf-8")
        return self.path

    def test_wrong_expectation_is_not_replaced_by_engine_output(self):
        fixture = deepcopy(self.anomaly)
        fixture["expected"]["model_C"] += 0.1
        before = deepcopy(fixture)
        report = build_report([fixture, self.normal])
        row = report["cases"][0]
        self.assertEqual(fixture, before)
        self.assertEqual(row["outcome"], "fail")
        self.assertEqual(row["differences"], [{"path": "/actual/model_C", "case_id": "T04",
                                              "kind": "field_changed", "before": fixture["expected"]["model_C"],
                                              "after": row["actual"]["model_C"]}])
        self.assertIn("--case T04", row["reproduce"])
        self.assertEqual(report["summary"]["passed"], 1)
        self.assertFalse(report["summary"]["ok"])

    def test_parse_and_audit_errors_are_separate_and_do_not_stop_suite(self):
        def parser(raw, source):
            if source.endswith("T01"):
                raise ValueError(r"无法解析 C:\Private Data\internal.json")
            return parse_case_doc(raw, source)

        def engine(parsed, **kwargs):
            if parsed.case_id == self.anomaly["input"]["case_id"]:
                raise RuntimeError("失败 '/private/source/internal.json'")
            return audit(parsed, **kwargs)

        report = build_report([self.normal, self.anomaly, self.defaulted], parse_case=parser, run_audit=engine)
        self.assertEqual([row["outcome"] for row in report["cases"]], ["error", "error", "pass"])
        errors = [row["error"] for row in report["cases"][:2]]
        self.assertEqual([item["stage"] for item in errors], ["parse", "audit"])
        self.assertNotIn("internal.json", json.dumps(errors))

    def test_incomplete_input_basis_cannot_pass_as_explicit(self):
        def engine(parsed, **kwargs):
            result = audit(parsed, **kwargs)
            result["engineering_audit"]["input_basis"] = []
            return result

        report = build_report([self.normal], run_audit=engine)
        self.assertEqual(report["cases"][0]["error"]["stage"], "evidence")
        self.assertIsNone(report["cases"][0]["actual"])

    def test_bool_is_not_a_number_in_either_expected_or_actual(self):
        invalid = deepcopy(self.normal)
        invalid["expected"]["gain"] = False
        self.assertEqual(build_report([invalid])["cases"][0]["error"]["stage"], "fixture")

        def engine(parsed, **kwargs):
            result = audit(parsed, **kwargs)
            i1 = next(row for row in result["engineering_audit"]["checks"] if row["check"] == I1)
            i1["evidence"]["comparison"]["gain"] = True
            return result

        row = build_report([self.normal], run_audit=engine)["cases"][0]
        change = next(item for item in row["differences"] if item["path"] == "/actual/gain")
        self.assertIs(change["after"], True)
        self.assertEqual(row["outcome"], "fail")

    def test_baseline_accepts_other_code_version_and_ignores_provenance_noise(self):
        fixtures = [self.normal, self.anomaly, self.defaulted]
        previous = build_report(fixtures)
        previous["version"]["audit_digest"] = "0" * 16
        self.write_baseline(previous)
        original = self.path.read_bytes()

        def engine(parsed, **kwargs):
            result = audit(parsed, **kwargs)
            result["engineering_audit"]["source"] = "C:/example/transient.json"
            result["provenance"]["audited_at"] = "another time"
            return result

        report = build_report(fixtures[::-1], baseline=self.path, run_audit=engine)
        self.assertTrue(report["summary"]["ok"])
        self.assertEqual(report["baseline"]["compared"], 3)
        self.assertEqual(report["baseline"]["differences"], [])
        self.assertEqual(self.path.read_bytes(), original)

    def test_baseline_compares_values_at_full_precision_and_classifies_lost_coverage(self):
        fixtures = [self.anomaly, self.defaulted]
        self.write_baseline(build_report(fixtures))

        def engine(parsed, **kwargs):
            result = audit(parsed, **kwargs)
            evidence = result["engineering_audit"]
            i1 = next(row for row in evidence["checks"] if row["check"] == I1)
            if parsed.case_id == self.anomaly["input"]["case_id"]:
                return audit(parse_case_doc(self.suite["T12"]["input"], "verification:T12"), **kwargs)
            else:
                # 模拟真实数值变化，原始有理数、数值投影和节点副本保持一致。
                delta = Fraction("5e-10")
                comparison = i1["evidence"]["comparison"]
                exact = dict(comparison["Tw_exact"])
                model = Fraction(exact["model_C"]) - delta
                residual = Fraction(exact["residual_K"]) + delta
                exact.update(model_C=str(model), residual_K=str(residual))
                for receipt in (comparison, i1["nodes"]["Tw"]["evidence"]):
                    receipt.update(Tw_model_C=float(model), Tw_residual_K=float(residual), Tw_exact=dict(exact))
                basis = next(row for row in evidence["input_basis"] if row["source"] == "default")
                basis["test_evidence"] = "changed_basis"
            return result

        report = build_report(fixtures, baseline=self.path, run_audit=engine)
        self.assertFalse(report["summary"]["ok"])
        self.assertEqual(report["cases"][1]["outcome"], "pass")
        diffs = report["baseline"]["differences"]
        self.assertTrue(any(change["kind"] == "anomaly_to_unreviewed" for change in diffs))
        self.assertTrue(any(change["path"] == "/actual/residual_K" and change["case_id"] == "D1" for change in diffs))
        self.assertTrue(any(change["path"].startswith("/evidence/input_basis/") for change in diffs))

    def test_corrupt_engineering_evidence_fails_without_baseline(self):
        for case_id, mutation, fragment in (
            ("Z2", "no_inversion", "缺少原始比较量"),
            ("Z0", "wrong_rws", "/actual/rws_KpW"),
            ("T04", "no_windows", "候选窗口"),
            ("T11", "false_tw_coverage", "节点状态"),
            ("T10", "false_i1_execution", "执行状态"),
            ("T12", "no_coverage", "覆盖汇总"),
            ("D1", "wrong_default", "有效取值"),
            ("T04", "wrong_explicit", "有效取值"),
        ):
            def engine(parsed, **kwargs):
                result = audit(parsed, **kwargs)
                evidence = result["engineering_audit"]
                checks = {row["check"]: row for row in evidence["checks"]}
                if mutation == "no_inversion":
                    checks["I2_implied_resistance"]["evidence"] = None
                elif mutation == "wrong_rws":
                    checks["I2_implied_resistance"]["evidence"]["comparison"]["Rws_given_Rsa"] = 11
                elif mutation == "no_windows":
                    checks[I1]["evidence"]["comparison"]["Tw_windows"] = []
                elif mutation == "false_tw_coverage":
                    checks[I1]["nodes"]["Tw"]["status"] = "EXECUTED"
                elif mutation == "false_i1_execution":
                    checks[I1]["executed"] = True
                elif mutation == "no_coverage":
                    evidence["coverage"] = {}
                else:
                    source = "default" if mutation == "wrong_default" else "explicit"
                    row = next(row for row in evidence["input_basis"] if row["source"] == source)
                    row["effective"] = 701
                return result

            with self.subTest(case=case_id, mutation=mutation):
                report = build_report([self.suite[case_id]], run_audit=engine)
                self.assertFalse(report["summary"]["ok"])
                row = report["cases"][0]
                if mutation == "wrong_rws":
                    self.assertEqual(row["actual"]["rws_KpW"], 11)
                    self.assertTrue(any(change["path"] == fragment for change in row["differences"]))
                else:
                    self.assertEqual(row["error"]["stage"], "evidence")
                    self.assertIn(fragment, row["error"]["message"])

    def test_untrusted_baseline_metadata_and_exception_payload_are_private(self):
        baseline = build_report([self.normal])
        baseline["version"]["unrelated"] = "C:/Users/demo/Private/item.txt"
        report = build_report([self.normal], baseline=self.write_baseline(baseline))
        self.assertTrue(report["summary"]["ok"])
        self.assertNotIn("unrelated", report["baseline"]["version"])
        self.assertNotIn("item.txt", json.dumps(report))

        baseline["version"]["python"] = "C:/Users/demo/Private/item.txt"
        report = build_report([self.normal], baseline=self.write_baseline(baseline))
        self.assertIsNotNone(report["baseline"]["error"])
        self.assertNotIn("item.txt", json.dumps(report))

        def engine(_parsed, **_kwargs):
            raise RuntimeError("C:/path with (name)/item.txt\nprivate exception payload")

        report = build_report([self.normal], run_audit=engine)
        self.assertEqual(report["cases"][0]["error"]["type"], "RuntimeError")
        self.assertNotIn("item.txt", json.dumps(report))
        self.assertNotIn("private exception payload", json.dumps(report))

    def test_baseline_marks_missing_new_changed_input_and_changed_expectation(self):
        self.write_baseline(build_report([self.normal, self.anomaly]))
        changed = deepcopy(self.normal)
        changed["input"]["description"] = "新内容"
        changed["expected"]["gain"] += 1
        report = build_report([changed, self.defaulted], baseline=self.path)
        baseline = report["baseline"]
        self.assertEqual(baseline["compared"], 0)
        self.assertEqual({item["kind"] for item in baseline["differences"]},
                         {"case_added", "case_missing", "input_changed", "expected_changed"})

    def test_invalid_baseline_is_reported_without_hiding_current_results(self):
        source = build_report([self.normal])
        selected = build_report([self.normal], selection="T01")
        incompatible = deepcopy(source)
        incompatible["version"]["config_digest"] = "0" * 64
        damaged = deepcopy(source)
        damaged["cases"][0]["input_digest"] = "0" * 64
        unpassed = deepcopy(source)
        unpassed["summary"]["ok"] = False
        wrong_config = deepcopy(source)
        wrong_config["version"]["configuration"]["purpose"] = "other"
        absent_config = deepcopy(source)
        del absent_config["version"]["configuration"]
        for bad in ({}, selected, incompatible, damaged, unpassed, wrong_config, absent_config):
            with self.subTest(baseline=bad.get("schema_version")):
                report = build_report([self.normal], baseline=self.write_baseline(bad))
                self.assertIsNotNone(report["baseline"]["error"])
                self.assertEqual(report["cases"][0]["outcome"], "pass")
                self.assertFalse(report["summary"]["ok"])

    def test_lost_basis_source_is_independently_reported(self):
        for fixture, source in ((self.anomaly, "explicit"), (self.defaulted, "default")):
            def engine(parsed, **kwargs):
                result = audit(parsed, **kwargs)
                basis = next(row for row in result["engineering_audit"]["input_basis"]
                             if row["check"] != I1 and row["source"] == source)
                basis.update(source="not_used", effective=None, reason="not_executed")
                return result

            with self.subTest(source=source):
                row = build_report([fixture], run_audit=engine)["cases"][0]
                self.assertEqual(row["outcome"], "fail")
                self.assertTrue(any(item["path"].startswith("/actual/basis/") for item in row["differences"]))

    def test_damaged_check_or_node_does_not_abort_reporting(self):
        source = build_report([self.anomaly])
        for replacement in (None, {"Tw": None}, []):
            with self.subTest(nodes=replacement):
                bad = deepcopy(source)
                checks = bad["cases"][0]["evidence"]["checks"]
                if replacement == []:
                    checks["bogus"] = []
                else:
                    checks[I1]["nodes"] = replacement
                invalid_baseline = build_report([self.anomaly], baseline=self.write_baseline(bad))
                self.assertEqual(invalid_baseline["cases"][0]["outcome"], "pass")
                self.assertEqual(invalid_baseline["baseline"]["error"]["stage"], "baseline")

        def engine(parsed, **kwargs):
            result = audit(parsed, **kwargs)
            check = next(row for row in result["engineering_audit"]["checks"] if row["check"] == I1)
            check["nodes"]["Tw"] = None
            return result

        bad_current = build_report([self.anomaly], baseline=self.write_baseline(source), run_audit=engine)
        self.assertEqual(bad_current["cases"][0]["error"]["stage"], "evidence")
        self.assertTrue(any(item["kind"] == "execution_changed" for item in bad_current["baseline"]["differences"]))

    def test_duplicates_are_explicit_and_single_case_cannot_compare_suite(self):
        malformed = deepcopy(self.normal)
        malformed["expected"] = {}
        report = build_report([malformed, self.normal])
        self.assertEqual(report["summary"]["errors"], 2)
        self.assertIn("重复", report["cases"][1]["error"]["message"])
        self.write_baseline(build_report([self.normal, self.anomaly]))
        single = build_report([self.normal, self.anomaly], baseline=self.path, selection="T04")
        self.assertEqual([row["id"] for row in single["cases"]], ["T04"])
        self.assertIsNotNone(single["baseline"]["error"])

    def test_cli_nonzero_and_existing_outputs_remain_unchanged(self):
        fixture = deepcopy(self.normal)
        fixture["expected"]["gain"] += 1
        target = self.path.parent / "new"
        argv = ["--out-dir", str(target), "--case", fixture["id"]]
        rendering = SimpleNamespace(render_html=lambda _report: "<html>本地验收</html>")
        with (patch("verification_cases.cases", return_value=[fixture]),
              patch.dict(sys.modules, {"verification_view": rendering}),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            self.assertEqual(main(argv), 1)
            result = (target / "report.json").read_bytes()
            html = (target / "index.html").read_bytes()
            self.assertEqual(main(argv), 2)
        self.assertEqual((target / "report.json").read_bytes(), result)
        self.assertEqual((target / "index.html").read_bytes(), html)


if __name__ == "__main__":
    unittest.main()

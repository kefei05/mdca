"""查询聚合应保留原报告，并与已有查询入口逐项一致。"""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from mdca.audit_result import read_audit_cases
from mdca.locate import explain, locate
from mdca.query_bundle import build_query_bundle
from test_locate import CHECK, report


ROOT = Path(__file__).resolve().parent


class QueryBundleTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "audit.json"

    def invoke(self, *args):
        return subprocess.run([sys.executable, "-B", "-m", "mdca", "query-bundle", str(self.path), *args],
                              cwd=ROOT, capture_output=True, check=False)

    def write(self, document):
        self.path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")

    def bundle(self, *args):
        result = self.invoke(*args)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8"))
        self.assertEqual(result.stderr, b"")
        return json.loads(result.stdout.decode("utf-8"))

    def test_batch_preserves_order_report_and_delegates_all_checks(self):
        reports = [dict(report(None), input_sequence=9), dict(report(), input_sequence=2)]
        document = {"schema": "1.0", "reports": reports,
                    "failures": [{"source": "bad.json", "reason": "坏输入", "sequence": 1}]}
        self.write(document)
        bundle = self.bundle()
        self.assertEqual((bundle["kind"], bundle["version"]), ("mdca.query-bundle", "1.0"))
        self.assertEqual(bundle["failures"], document["failures"])
        self.assertEqual([case["input_sequence"] for case in bundle["cases"]], [9, 2])
        for case, entry in zip(bundle["cases"], read_audit_cases(json.loads(self.path.read_bytes()))):
            source = entry["report"]
            self.assertEqual(case["report"], source)
            self.assertEqual(case["case_id"], source["case_id"])
            self.assertEqual(case["case_hash"], source["provenance"]["case_hash"])
            self.assertEqual(case["locate"], locate(entry))
            self.assertEqual(case["explain"], {check["check"]: explain(entry, check["check"])
                                              for check in source["engineering_audit"]["checks"]})
        self.assertEqual(bundle["cases"][0]["explain"][CHECK]["check"]["status"], "SKIPPED")

    def test_duplicate_ids_require_sequence_only_when_selecting(self):
        self.write({"schema": "1.0", "reports": [dict(report(), input_sequence=2),
                                                 dict(report(None), input_sequence=8)]})
        result = self.invoke("--case", "thermal-test")
        self.assertEqual((result.returncode, result.stdout), (2, b""))
        self.assertIn("--sequence", result.stderr.decode("utf-8"))
        self.assertEqual(self.bundle("--case", "thermal-test", "--sequence", "8")["cases"][0]
                         ["locate"]["status"], "INCOMPLETE")
        self.assertEqual(len(self.bundle()["cases"]), 2)
        self.assertEqual(self.invoke("--sequence", "99").stdout, b"")

    def test_legacy_missing_fields_are_unknown(self):
        old = {"schema": "1.0", "case_id": "legacy", "audit": {"overall_status": "AUDIT_PASS"},
               "consistency": {"coverage": {"audited": [], "skipped": [
                   {"check": CHECK, "missing": ["Tw"], "reason": "旧报告未执行"}]}}}
        self.write(old)
        case = self.bundle()["cases"][0]
        self.assertEqual(case["report"], old)
        self.assertIsNone(case["case_hash"])
        self.assertIsNone(case["input_sequence"])
        self.assertIsNone(case["locate"]["status"])
        self.assertEqual(case["explain"][CHECK]["check"]["status"], "SKIPPED")
        self.assertIsNone(case["explain"][CHECK]["check"]["evidence"])

    def test_empty_batch_preserves_failures_and_selection_errors(self):
        failures = [{"source": "bad", "reason": "读取失败"}]
        for items in ([], failures):
            self.write({"schema": "1.0", "reports": [], "failures": items})
            bundle = self.bundle()
            self.assertEqual(bundle["cases"], [])
            self.assertEqual(bundle["failures"], items)
            result = self.invoke("--case", "missing")
            self.assertEqual((result.returncode, result.stdout), (2, b""))

    def test_bad_input_never_prints_partial_json(self):
        for payload in (
            "{",
            '{"schema":"1.0","reports":[NaN]}',
            '{"schema":"1.0","reports":[],"failures":{}}',
            json.dumps({"schema": "1.0", "reports": [report(), {"case_id": "bad"}]}),
            json.dumps(dict(report(), engineering_audit={"checks": [{"missing_check": True}]})),
            json.dumps(dict(report(), validation={"issues": {}})),
        ):
            with self.subTest(payload=payload[:80]):
                self.path.write_text(payload, encoding="utf-8")
                result = self.invoke()
                self.assertEqual((result.returncode, result.stdout), (2, b""))
                self.assertIn("报告查询失败", result.stderr.decode("utf-8"))

    def test_explicit_file_only_preserves_report_and_ledger_bytes(self):
        doc = report()
        doc["source_file"] = str(self.path.with_name("nonexistent-input.json"))
        doc["provenance"]["sources"] = [{"path": str(self.path.with_name("nonexistent-evidence.json"))}]
        self.write(doc)
        ledger = self.path.with_name("ledger.jsonl")
        ledger.write_bytes(b"sentinel\n")
        before = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in (self.path, ledger)}
        self.assertEqual(self.bundle()["cases"][0]["report"], json.loads(self.path.read_bytes()))
        self.assertEqual({path: hashlib.sha256(path.read_bytes()).hexdigest() for path in before}, before)
        self.assertEqual(set(self.path.parent.iterdir()), set(before))


    def test_python_service_accepts_loaded_document_without_mutating_it(self):
        document = json.loads(json.dumps(report()))
        original = json.dumps(document)
        bundle = build_query_bundle(document, case_id=document["case_id"])
        self.assertEqual(bundle["cases"][0]["locate"]["status"], "BLOCK")
        self.assertEqual(json.dumps(document), original)

    def test_rejects_conflicting_or_invalid_batch_sequences_atomically(self):
        first = dict(report(), input_sequence=1)
        second = dict(report(None), case_id="other", input_sequence=1)
        for reports, failures, summary in (
            ([first, second], [], {}),
            ([first], [{"source": "bad", "sequence": 1}], {}),
            ([first], [{"source": "bad", "sequence": True}], {}),
            ([dict(first, input_sequence=2)], [], {"input_records": 1}),
        ):
            with self.subTest(failures=failures, summary=summary, count=len(reports)):
                self.write({"schema": "1.0", "reports": reports, "failures": failures,
                            "batch_summary": summary})
                result = self.invoke()
                self.assertEqual((result.returncode, result.stdout), (2, b""))
                self.assertIn("序号", result.stderr.decode("utf-8"))

    def test_invalid_engineering_status_is_rejected_instead_of_exported(self):
        doc = report(None)
        doc["engineering_audit"]["status"] = "AUDIT_PASS"
        self.write(doc)
        result = self.invoke()
        self.assertEqual((result.returncode, result.stdout), (2, b""))
        self.assertIn("engineering_audit.status", result.stderr.decode("utf-8"))

    def test_partial_and_required_counts_are_compatible_across_queries(self):
        from mdca.audit_core import audit, parse_case_doc
        from test_audit_p0 import thermal_case

        doc = thermal_case()
        doc["reported"]["Tw"] = 80
        doc["params"]["Pcu"]["value"] = 100
        original = audit(parse_case_doc(doc, "synthetic"), plugins=(), purpose="thermal")
        self.write(original)
        case = self.bundle()["cases"][0]
        located = case["locate"]
        explained = case["explain"][CHECK]
        cov = located["coverage"]
        self.assertEqual(located["status"], explained["status"])
        self.assertEqual(located["status"], "BLOCK")
        self.assertEqual(cov, explained["coverage"])
        self.assertEqual((cov["required_executed"], cov["required_total"]), (2, 2))
        full, partial, skipped = (len(cov["required_fully_executed"]),
                                  cov["required_executed"] - len(cov["required_fully_executed"]),
                                  len(cov["required_unreviewed"]))
        self.assertEqual((full, partial, skipped), (1, 1, 0))
        self.assertEqual(full + partial + skipped, cov["required_total"])
        self.assertEqual(len(cov["not_applicable"]), 2)
        self.assertEqual(cov["required_nodes_unreviewed"], ["Tw"])
        self.assertEqual(explained["check"]["nodes"]["Tw"]["reason"], "no_steady_state")
        self.assertEqual(explained["comparison"]["gain"], 1)
        self.assertNotIn("Tw_residual_K", explained["comparison"])

    def test_programmatic_and_cli_entrypoints_keep_case10_engineering_state(self):
        from mdca.audit_core import parse_case_doc
        from mdca.grading import load_config
        from mdca.review import review_one
        from test_audit_p0 import thermal_case

        original = report(None)
        self.assertEqual(original["audit"]["overall_status"], "AUDIT_PASS")
        self.assertEqual(original["engineering_audit"]["status"], "INCOMPLETE")
        doc = thermal_case(None)
        row = review_one("synthetic", parse_case_doc(doc, "synthetic"), load_config(), (), purpose="thermal")
        self.assertEqual(row["legacy_display"]["status"], "AUDIT_PASS")
        self.assertEqual(row["engineering_audit"]["status"], "INCOMPLETE")
        self.write(original)
        self.assertEqual(self.bundle()["cases"][0]["locate"]["status"], "INCOMPLETE")

        self.write(doc)
        for mode in ("audit", "review"):
            directory = self.path.parent / mode
            result = subprocess.run([sys.executable, "-B", "-m", "mdca", mode, str(self.path),
                                     "--scope", "thermal", "--out-dir", str(directory)],
                                    cwd=ROOT, capture_output=True, check=True)
            saved = json.loads((directory / f"{mode}.json").read_bytes())
            selected = saved if mode == "audit" else saved["rows"][0]
            self.assertEqual(selected["engineering_audit"]["status"], "INCOMPLETE")
            self.assertIn("工程状态 INCOMPLETE", result.stdout.decode("utf-8"))
        self.write(original)

        for mode in ("locate", "explain"):
            args = ["--check", CHECK] if mode == "explain" else []
            result = subprocess.run([sys.executable, "-B", "-m", "mdca", mode, str(self.path),
                                     "--format", "json", *args], cwd=ROOT, capture_output=True, check=True)
            payload = json.loads(result.stdout)
            self.assertEqual((payload["status"], payload["legacy_status"]), ("INCOMPLETE", "AUDIT_PASS"))

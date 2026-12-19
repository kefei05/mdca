"""P1 只读查询与候选排序回归。"""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from mdca import audit, parse_case_doc
from test_audit_p0 import thermal_case

CHECK = "I1_thermal_kcl"
ROOT = Path(__file__).resolve().parent


def report(tw=50):
    return audit(parse_case_doc(thermal_case(tw), "fixture.json"), plugins=(), purpose="thermal")


class LocateTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "audit.json"

    def query(self, mode, doc, *args, fmt="json", code=0):
        self.path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        run = subprocess.run([sys.executable, "-X", "utf8", "-m", "mdca", mode, str(self.path),
                              "--format", fmt, *args], cwd=ROOT, capture_output=True, text=True,
                             encoding="utf-8", check=False)
        self.assertEqual(run.returncode, code, run.stderr + run.stdout)
        return json.loads(run.stdout) if code == 0 and fmt == "json" else run

    def test_same_temperature_candidates_remain_tied(self):
        result = self.query("locate", report())
        candidates = result["findings"][0]["candidates"]
        self.assertEqual([c["id"] for c in candidates], ["kcl_missing_peddy", "unconverged_cold"])
        self.assertEqual([c["priority"] for c in candidates], [1, 1])
        self.assertTrue(all(c["requests"] for c in candidates))
        self.assertEqual(result["status"], "BLOCK")

    def test_independent_evidence_and_same_origin_duplicates(self):
        doc = report()
        raw = doc["engineering_audit"]["original_input"]
        raw["reported"]["Tw"] = {"value": 50, "unit": "C", "palette": {"temp_basis": "mean"}}
        raw["meta"] = {"load_case": "rated"}
        evidence = {
            "finding": "I1_kcl_violation", "candidate": "unconverged_cold",
            "relation": "supports", "observation": "独立铜损读数与冷态值相符",
            "source": {"id": "log", "roots": ["bench-17"], "verified": True},
            "context": {"node": "Tw", "unit": "C", "temp_basis": "mean", "load_case": "rated"},
        }
        doc["candidate_evidence"] = [evidence, {**evidence, "source": {**evidence["source"], "id": "copy"}}]
        candidates = self.query("locate", doc)["findings"][0]["candidates"]
        self.assertEqual(candidates[0]["id"], "unconverged_cold")
        self.assertEqual(candidates[0]["independent_support"], ["bench-17"])
        self.assertEqual(candidates[1]["priority"], 2)
        doc.pop("candidate_evidence")
        self.assertEqual([c["priority"] for c in self.query("locate", doc)["findings"][0]["candidates"]], [1, 1])

    def test_boundary_preserves_saved_precision_and_zero_candidates(self):
        for value, n in ((50.35, 2), (50.35001, 0)):
            result = self.query("locate", report(value))
            finding = result["findings"][0]
            self.assertEqual(finding["comparison"]["Tw_reported_C"], value)
            self.assertEqual(len(finding["candidates"]), n)

    def test_explain_executed_and_skipped_keep_distinct_evidence(self):
        doc = report()
        self.assertEqual(self.query("explain", doc, "--check", CHECK)["check"]["evidence"]["comparison"]
                         ["Tw_model_C"], 53.333333333333336)
        case = thermal_case()
        case["params"]["Pcu"]["unit"] = "kW"
        result = self.query("explain", audit(parse_case_doc(case, "fixture.json"), (), purpose="thermal"),
                            "--check", CHECK)
        self.assertEqual(result["inputs"]["params"]["Pcu"]["unit"], "kW")
        self.assertEqual(result["check"]["rejected_fields"], {"Pcu": ["invalid_unit"]})
        self.assertIsNone(result["check"]["evidence"])
        self.assertIn("I2_implied_resistance", [c["check"] for c in result["other_checks"]])

    def test_duplicate_id_selection_and_no_match(self):
        doc = {"schema": "1.0", "reports": [{**report(), "input_sequence": 2},
                                            {**report(), "input_sequence": 8}]}
        bad = self.query("locate", doc, "--case", "thermal-test", code=2)
        self.assertIn("--sequence", bad.stderr)
        self.assertEqual(self.query("locate", doc, "--sequence", "8")["input_sequence"], 8)
        self.query("locate", doc, "--case", "absent", code=2)
        self.query("explain", doc, "--sequence", "8", "--check", "unknown", code=2)

    def test_legacy_state_unknown_and_read_only(self):
        doc = report()
        doc.pop("engineering_audit")
        self.path.write_text(json.dumps(doc), encoding="utf-8")
        ledger = self.path.with_name("ledger.jsonl")
        ledger.write_bytes(b"unchanged\n")
        expected = {p: hashlib.sha256(p.read_bytes()).digest() for p in (self.path, ledger)}
        for fmt in ("json", "text"):
            result = subprocess.run([sys.executable, "-X", "utf8", "-m", "mdca", "explain",
                                     str(self.path), "--format", fmt, "--check", CHECK],
                                    cwd=ROOT, capture_output=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("报告未记录", result.stdout)
            if fmt == "json":
                self.assertIsNone(json.loads(result.stdout)["status"])
        self.assertEqual({p: hashlib.sha256(p.read_bytes()).digest() for p in expected}, expected)

    def test_counterevidence_unaligned_scope_and_same_source(self):
        doc = report()
        raw = doc["engineering_audit"]["original_input"]
        raw["reported"]["Tw"] = {"value": 50, "unit": "C", "palette": {"temp_basis": "mean"}}
        raw["meta"] = {"load_case": "rated"}
        ctx = {"node": "Tw", "unit": "C", "temp_basis": "mean", "load_case": "rated"}
        base = {"finding": "I1_kcl_violation", "observation": "热流记录", "context": ctx,
                "relation": "supports", "source": {"id": "log", "roots": ["bench"], "verified": True}}
        doc["candidate_evidence"] = [
            {**base, "candidate": "kcl_missing_peddy", "context": {**ctx, "load_case": "peak"}},
            {**base, "candidate": "unconverged_cold", "source": {"id": "derived",
             "roots": [doc["source_file"]], "verified": True}},
        ]
        counter, pending = self.query("locate", doc)["findings"][0]["candidates"]
        self.assertEqual(counter["group"], "counterevidence")
        self.assertIn("scope_conflict:load_case", counter["counterevidence"][0]["reasons"])
        self.assertIsNone(counter["priority"])
        self.assertEqual(pending["independent_support"], [])
        self.assertIn("derived_from_audit_input", pending["pending"][0]["reasons"])

    def test_uncertainty_missing_temperature_and_divergent_gain(self):
        doc = thermal_case(50)
        doc["reported"]["Tw_unc"] = 3
        result = self.query("explain", audit(parse_case_doc(doc, "fixture.json"), (), purpose="thermal"),
                            "--check", CHECK)
        self.assertEqual(result["comparison"]["Tw_limit_K"], 3.5)
        self.assertEqual(result["check"]["evidence"]["declared_uncertainty_K"]["Tw"], 3)
        result = self.query("explain", report(None), "--check", CHECK)
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertEqual(result["check"]["missing_fields"], ["Tw"])
        self.assertIsNone(result["comparison"])
        doc = thermal_case(80)
        doc["params"]["alpha"]["value"] = 0.04
        saved = audit(parse_case_doc(doc, "fixture.json"), (), purpose="thermal")
        result = self.query("explain", saved, "--check", CHECK)
        self.assertEqual(result["comparison"]["gain"], 1)
        self.assertNotIn("Tw_limit_K", result["comparison"])
        self.assertNotIn("Tw_residual_K", result["comparison"])

    def test_legacy_single_fingerprint_and_missing_precision(self):
        doc = {"schema": "1.0", "case_id": "old", "audit": {"overall_status": "AUDIT_BLOCKED"},
               "consistency": {"checks_run": [CHECK], "thermal_single": {
                   "I1_kcl": {"Tw_residual_K": -3.333, "Tw_fingerprint": "unconverged_cold"}},
                   "issues": [{"code": "I1_kcl_violation", "severity": "BLOCK", "message": "legacy",
                               "detail": {"Tw_fingerprint": "unconverged_cold"}}]}}
        result = self.query("locate", doc)
        self.assertEqual(result["findings"][0]["candidates"][0]["id"], "unconverged_cold")
        self.assertIsNone(result["findings"][0]["comparison"])
        self.assertEqual(self.query("explain", doc, "--check", CHECK)["check"]["evidence"]
                         ["Tw_residual_K"], -3.333)
        self.assertIsNone(self.query("explain", doc, "--check", CHECK)["comparison"])

    def test_reference_delta_needs_comparable_unique_evidence(self):
        doc = report()
        raw = doc["engineering_audit"]["original_input"]
        raw["reported"]["Tw"] = {"value": 50, "unit": "C", "palette": {"temp_basis": "mean"}}
        raw["meta"] = {"load_case": "rated"}
        context = {"node": "Tw", "unit": "C", "temp_basis": "mean", "load_case": "rated"}
        value = {**context, "field": "Tw", "value": 50}
        doc["candidate_evidence"] = [
            {"finding": "I1_kcl_violation", "candidate": candidate, "relation": "supports",
             "observation": "同工况独立复核", "source": {"roots": ["bench"], "verified": True},
             "context": context, "unique_comparison": {"unique": True, "declared": value,
                                                       "reference": {**value, "value": reference}}}
            for candidate, reference in (("unconverged_cold", 49), ("kcl_missing_peddy", 50.25))
        ]
        candidates = self.query("locate", doc)["findings"][0]["candidates"]
        self.assertEqual([item["priority"] for item in candidates], [1, 1])
        self.assertEqual([item["difference"]["reference_minus_declared"] for item in candidates], [0.25, -1])
        doc["candidate_evidence"][0]["unique_comparison"]["unique"] = False
        candidates = self.query("locate", doc)["findings"][0]["candidates"]
        self.assertTrue(all(item["difference"] is None for item in candidates))

    def test_same_origin_cannot_support_contradict_or_reject_range(self):
        doc = report()
        doc["source_file"] = "D:/fixtures/accept-04.json"
        raw = doc["engineering_audit"]["original_input"]
        raw["reported"]["Tw"] = {"value": 50, "unit": "C", "palette": {"temp_basis": "mean"}}
        raw["meta"] = {"load_case": "rated"}
        context = {"node": "Tw", "unit": "C", "temp_basis": "mean", "load_case": "rated"}
        variants = [
            (["thermal-test"], "supports", None),
            (["case:thermal-test"], "supports", None),
            ([" thermal-test "], "contradicts", None),
            ([doc["source_file"]], "supports", {"status": "outside", "source": "range-1"}),
            (["d:\\fixtures\\accept-04.json"], "contradicts", None),
            ([doc["provenance"]["case_hash"]], "contradicts", None),
            (["sha256:" + doc["provenance"]["case_hash"].upper()], "supports", None),
            (["thermal-test", "independent"], "supports", None),
            (["independent"], "supports", {"status": "outside", "source": doc["source_file"]}),
        ]
        for roots, relation, bounds in variants:
            with self.subTest(roots=roots, relation=relation, bounds=bounds):
                evidence = {
                    "finding": "I1_kcl_violation", "candidate": "unconverged_cold",
                    "relation": relation, "observation": "待核事实", "context": context,
                    "source": {"id": "note", "roots": roots, "verified": True}, "range": bounds,
                }
                doc["candidate_evidence"] = [evidence]
                candidates = self.query("locate", doc)["findings"][0]["candidates"]
                self.assertEqual([item["priority"] for item in candidates], [1, 1])
                tested = next(item for item in candidates if item["id"] == "unconverged_cold")
                self.assertEqual(tested["independent_support"], [])
                self.assertEqual(tested["counterevidence"], [])
                self.assertIn(evidence, [row.get("record") for row in tested["pending"]])

        original = {**evidence, "range": None,
                    "source": {"id": "mixed", "roots": ["thermal-test", "independent"], "verified": True}}
        independent = {**evidence, "range": {"status": "outside", "source": "bench-range"},
                       "source": {"id": "bench", "roots": ["independent"], "verified": True}}
        doc["candidate_evidence"] = [original, independent]
        candidate = self.query("locate", doc)["findings"][0]["candidates"][0]
        self.assertEqual(candidate["id"], "unconverged_cold")
        self.assertIsNone(candidate["priority"])
        self.assertEqual([item["record"] for item in candidate["counterevidence"]], [independent])
        self.assertIn(original, [item.get("record") for item in candidate["pending"]])

    def test_divergence_comparison_is_shared_by_locate_and_explain(self):
        doc = thermal_case(80)
        doc["params"]["alpha"]["value"] = 0.04
        saved = audit(parse_case_doc(doc, "fixture.json"), (), purpose="thermal")
        located = self.query("locate", saved, "--finding", "I1_feedback_unstable")["findings"][0]
        explained = self.query("explain", saved, "--check", CHECK)
        self.assertEqual(located["comparison"], explained["comparison"])
        self.assertEqual(located["comparison"]["gain"], 1)
        self.assertNotIn("Tw_limit_K", located["comparison"])
        self.assertNotIn("Tw_window_K", located["comparison"])
        self.assertEqual(located["comparison_configuration"]["Tw_limit_K"], 0.5)
        self.assertEqual(located["comparison_raw"]["Tw_window_K"], 0.35)
        for mode, args in (("locate", ("--finding", "I1_feedback_unstable")), ("explain", ("--check", CHECK))):
            self.assertNotIn("Tw_limit_K", self.query(mode, saved, *args, fmt="text").stdout)

    def test_incomplete_without_findings_directs_to_explain(self):
        text = self.query("locate", report(None), fmt="text").stdout
        self.assertIn("仍有未审项", text)
        self.assertIn("explain", text)
        self.assertIn(CHECK, text)
        self.assertIn(CHECK, self.query("locate", report(None))["unreviewed_checks"])

    def test_independent_root_aliases_deduplicate_and_share_across_candidates(self):
        doc = report()
        raw = doc["engineering_audit"]["original_input"]
        raw["reported"]["Tw"] = {"value": 50, "unit": "C", "palette": {"temp_basis": "mean"}}
        raw["meta"] = {"load_case": "rated"}
        context = {"node": "Tw", "unit": "C", "temp_basis": "mean", "load_case": "rated"}

        def evidence(candidate, root):
            return {"finding": "I1_kcl_violation", "candidate": candidate, "relation": "supports",
                    "observation": "核对记录", "context": context,
                    "source": {"roots": [root], "verified": True}}

        first, second = "kcl_missing_peddy", "unconverged_cold"
        variants = [
            ("a1" * 32, "sha256:" + "a1" * 32),
            ("a1" * 32, "A1" * 32),
            ("D:/bench/source.csv", "path:D:/bench/source.csv"),
            ("D:/bench/source.csv", "d:\\BENCH\\source.csv"),
        ]
        for root, alias in variants:
            with self.subTest(alias=alias):
                originals = [evidence(first, root), evidence(first, alias), evidence(second, "other")]
                doc["candidate_evidence"] = originals
                candidates = self.query("locate", doc)["findings"][0]["candidates"]
                self.assertEqual([item["priority"] for item in candidates], [1, 1])
                self.assertEqual(len(candidates[0]["independent_support"]), 1)
                self.assertEqual([item["record"] for item in candidates[0]["support"]], originals[:2])

                doc["candidate_evidence"] = [evidence(first, root), evidence(second, alias),
                                             evidence(second, "other")]
                candidates = self.query("locate", doc)["findings"][0]["candidates"]
                self.assertEqual(candidates[0]["id"], second)
                shared = next(item for item in candidates if item["id"] == first)
                self.assertEqual(shared["distinguishing_support"], [])
                self.assertEqual(candidates[0]["distinguishing_support"], ["other"])

        doc["candidate_evidence"] = [evidence(first, "Batch-42"), evidence(second, "batch-42"),
                                     evidence(second, "other")]
        candidates = self.query("locate", doc)["findings"][0]["candidates"]
        self.assertEqual(candidates[0]["distinguishing_support"], ["batch-42", "other"])
        self.assertEqual(candidates[1]["distinguishing_support"], ["Batch-42"])

    def test_hex_case_id_is_same_origin_unless_explicitly_typed_as_hash(self):
        case_id = hashlib.sha256(b"motor04").hexdigest()
        doc = thermal_case(50)
        doc["case_id"] = case_id
        doc["reported"]["Tw"] = {"value": 50, "unit": "C", "palette": {"temp_basis": "mean"}}
        doc["meta"] = {"load_case": "rated"}
        saved = audit(parse_case_doc(doc, "fixture.json"), plugins=(), purpose="thermal")
        context = {"node": "Tw", "unit": "C", "temp_basis": "mean", "load_case": "rated"}
        for root, expected_group in ((case_id, "pending"), ("case:" + case_id, "pending"),
                                     ("sha256:" + case_id, "supported")):
            with self.subTest(root=root):
                record = {"finding": "I1_kcl_violation", "candidate": "kcl_missing_peddy",
                          "relation": "supports", "observation": "对照记录", "context": context,
                          "source": {"roots": [root], "verified": True}}
                saved["candidate_evidence"] = [record]
                result = self.query("locate", saved, "--case", case_id)
                candidates = result["findings"][0]["candidates"]
                candidate = next(item for item in candidates if item["id"] == "kcl_missing_peddy")
                self.assertEqual(candidate["group"], expected_group)
                if expected_group == "pending":
                    self.assertEqual([item["priority"] for item in candidates], [1, 1])
                    self.assertEqual(candidate["independent_support"], [])
                    self.assertIn("derived_from_audit_input", candidate["pending"][0]["reasons"])
                    self.assertEqual(candidate["pending"][0]["record"]["source"]["roots"], [root])
                else:
                    self.assertEqual([item["priority"] for item in candidates], [1, 2])
                    self.assertEqual(candidate["independent_support"], [root])

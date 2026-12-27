"""P1 只读查询与候选排序回归。"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from mdca import audit, parse_case_doc
from mdca.audit_result import read_audit_cases
from mdca.cli import _query_text
from mdca.locate import explain, locate

from test_audit_p0 import thermal_case
from test_winding_limit_basis import _audit as limit_audit, _case as limit_case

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

    def test_limit_scope_appears_in_both_text_queries_without_changing_json(self):
        ledger = self.path.with_name("ledger.jsonl")
        ledger.write_bytes(b"unchanged\n")
        for source, kind, limit_type in (("params", "hotspot", "mean"),
                                         ("reported", "mean", "hotspot"),
                                         ("_ai_reported", "hotspot", "mean")):
            with self.subTest(source=source):
                doc = limit_audit(limit_case(source=source, winding=kind, limit_type=limit_type))
                entry, = read_audit_cases(doc)
                for mode, args, expected in (("locate", (), locate(entry)),
                                             ("explain", ("--check", CHECK), explain(entry, CHECK))):
                    with self.subTest(mode=mode):
                        actual = self.query(mode, doc, *args)
                        self.assertEqual(actual, json.loads(json.dumps(expected)))
                        before = self.path.read_bytes()
                        text = self.query(mode, doc, *args, fmt="text").stdout
                        self.assertEqual(self.path.read_bytes(), before)
                        self.assertIn("工程状态 INCOMPLETE", text)
                        self.assertIn("必审执行 2/2 · 未审 [] · 未审节点 []", text)
                        self.assertIn("未解决证据 · winding_temperature_type_mismatch", text)
                        self.assertIn("暂缓送审", text)
                        self.assertIn("绕组裕量不可用", text)
                        self.assertIn(f"原申报口径 {source}.Tw.palette.temp_basis={kind} · "
                                      f"limits.temperature_type={limit_type}", text)
        self.assertEqual(ledger.read_bytes(), b"unchanged\n")

    def test_limit_scope_text_does_not_infer_or_show_unverified_paths(self):
        raw = limit_case()
        valid = limit_audit(raw)
        old = deepcopy(valid)
        engineering = old["engineering_audit"]
        engineering.pop("thermal_limit_comparison")
        engineering.update(status="PASS", status_reasons=["required_checks_executed_without_anomaly"],
                           evidence={"complete": True, "unresolved": []})
        same_type = limit_audit(limit_case(winding="mean"))
        for unchanged in (old, same_type):
            text = self.query("locate", unchanged, fmt="text").stdout
            self.assertIn("工程状态 PASS", text)
            self.assertNotIn("裕量不可用", text)
            self.assertNotIn("暂缓送审", text)
            self.assertNotIn("原申报口径", text)

        swapped = deepcopy(valid)
        swapped["engineering_audit"]["thermal_limit_comparison"]["winding"][0]["path"] = "bogus.path"
        changed_value = deepcopy(valid)
        changed_value["engineering_audit"]["original_input"]["params"]["Tw"]["value"] = 120
        no_plugin = deepcopy(valid)
        no_plugin["plugins"]["active"] = []
        no_detail = deepcopy(valid)
        no_detail["engineering_audit"].pop("thermal_limit_comparison")
        string_param = deepcopy(valid)
        string_param["engineering_audit"]["original_input"]["params"]["Tw"]["value"] = "20"

        duplicate = limit_case(source="_ai_reported")
        duplicate["reported"] = {"Tw": deepcopy(duplicate["_ai_reported"]["Tw"])}
        wrong_source = limit_audit(duplicate)
        del wrong_source["engineering_audit"]["original_input"]["reported"]
        wrong_source["engineering_audit"]["thermal_limit_comparison"]["winding"][0]["path"] = "_ai_reported.Tw.palette.temp_basis"

        for corrupt in (swapped, changed_value, no_plugin, no_detail, string_param, wrong_source):
            text = self.query("locate", corrupt, fmt="text").stdout
            self.assertIn("工程状态 INCOMPLETE", text)
            self.assertIn("暂缓送审", text)
            self.assertIn("证据不完整，绕组裕量不可用", text)
            self.assertNotIn("原申报口径", text)
            self.assertNotIn("bogus.path", text)

    def test_query_path_proof_keeps_zero_and_reported_numeric_strings_distinct_from_bool(self):
        raw = limit_case()
        raw["params"]["Tw"]["value"] = 0
        report = limit_audit(raw)
        self.assertIn("原申报口径 params.Tw.palette.temp_basis=hotspot",
                      self.query("locate", report, fmt="text").stdout)
        report["params"]["Tw"]["value"] = False
        text = self.query("locate", report, fmt="text").stdout
        self.assertIn("证据不完整，绕组裕量不可用", text)
        self.assertNotIn("原申报口径", text)
        for source, value in (("reported", "２０"), ("_ai_reported", "2_0")):
            with self.subTest(source=source):
                raw = limit_case(source=source)
                raw[source]["Tw"]["value"] = value
                text = self.query("locate", limit_audit(raw), fmt="text").stdout
                self.assertIn(f"原申报口径 {source}.Tw.palette.temp_basis=hotspot", text)

    def test_query_keeps_block_and_names_actual_uncovered_thermal_nodes(self):
        raw = limit_case(source="reported")
        raw["reported"]["Tw"]["value"] = 22
        blocked = limit_audit(raw)
        text = self.query("locate", blocked, fmt="text").stdout
        self.assertIn("工程状态 BLOCK", text)
        self.assertIn("工程状态原因 · I1_kcl_violation", text)
        self.assertIn("BLOCK · I1_kcl_violation", text)
        self.assertIn("暂缓送审，核对拦截原因", text)
        self.assertIn("绕组裕量不可用", text)

        rotor = limit_case()
        rotor["params"]["Peddy"] = {"value": 1, "unit": "W", "verified": True}
        rotor["params"]["Rrs"] = {"value": 3, "unit": "K/W", "verified": True}
        rotor["params"]["Tw"]["value"] = 20 + 2 / 0.964
        rotor["limits"]["Tr_max"] = 22
        text = self.query("locate", limit_audit(rotor), fmt="text").stdout
        self.assertIn("工程状态 BLOCK", text)
        self.assertIn("工程状态原因 · MODEL_FAIL", text)
        self.assertIn("报告未记录匹配的异常定位条目", text)
        self.assertNotIn("报告没有匹配的异常或复核线索", text)

        raw = limit_case()
        raw["params"]["Peddy"] = {"value": 1, "unit": "W", "interval": [1, 8], "verified": True}
        raw["params"]["Rrs"] = {"value": 3, "unit": "K/W", "verified": True}
        raw["params"]["Rws"]["interval"] = [1, 1.01]
        raw["params"]["Tw"]["value"] = 20 + 2 / 0.964
        interval = limit_audit(raw)
        for mode, args in (("locate", ()), ("explain", ("--check", CHECK))):
            with self.subTest(mode=mode):
                text = self.query(mode, interval, *args, fmt="text").stdout
                self.assertIn("必审执行 2/2 · 未审 [] · 未审节点 []", text)
                self.assertIn("未解决证据 · thermal_interval_uncovered、winding_temperature_type_mismatch", text)
                self.assertIn("热区间未覆盖 Peddy（绕组、转子", text)
                self.assertIn("Rws（转子", text)
                self.assertIn("暂缓送审", text)
                self.assertNotIn("仍有未审项", text)

    def test_archived_limit_proof_checks_status_declarations_and_executed_winding(self):
        raw = limit_case(source="reported")
        raw["params"]["Tw"] = deepcopy(raw["reported"]["Tw"])
        raw["_ai_reported"] = deepcopy(raw["reported"])
        valid = json.loads(json.dumps(limit_audit(raw)))
        entry, = read_audit_cases(valid)
        self.assertIn("原申报口径 reported.Tw", "\\n".join(_query_text(locate(entry), entry)))

        def changed_check(rows, mode):
            check = next(row for row in rows if row["check"] == CHECK)
            node = check["nodes"]["Tw"]
            if mode == "wrong path":
                node["source_paths"] = ["params.Tw"]
            elif mode == "wrong type":
                node["evidence"]["Tw_reported_C"] = "20"
            elif mode == "wrong node value":
                node["evidence"]["Tw_reported_C"] = 21.0
            elif mode == "wrong comparison":
                check["evidence"]["comparison"]["Tw_reported_C"] = 21.0

        for mode in ("status", "wrong status type", "reason", "unresolved", "complete", "declaration",
                     "wrong path", "wrong type", "wrong node value", "wrong comparison"):
            with self.subTest(mode=mode):
                corrupt = deepcopy(valid)
                engineering = corrupt["engineering_audit"]
                if mode == "status":
                    engineering["status"] = "PASS"
                elif mode == "wrong status type":
                    engineering["status_reasons"] = "winding_temperature_type_mismatch"
                elif mode == "reason":
                    engineering["status_reasons"] = []
                elif mode == "unresolved":
                    engineering["evidence"]["unresolved"] = []
                elif mode == "complete":
                    engineering["evidence"]["complete"] = True
                elif mode == "declaration":
                    engineering["declarations"]["Tw"][1]["record"]["palette"]["temp_basis"] = "mean"
                else:
                    # 即使两份执行记录一起改写，仍须对上原值、路径和节点比较。
                    changed_check(engineering["checks"], mode)
                    changed_check(corrupt["consistency"]["execution"], mode)
                original = deepcopy(corrupt)
                entry, = read_audit_cases(corrupt)
                for located in (locate(entry), explain(entry, CHECK)):
                    text = "\\n".join(_query_text(located, entry))
                    self.assertIn("绕组限值比较证据不完整，绕组裕量不可用", text)
                    self.assertIn("暂缓送审", text)
                    self.assertNotIn("原申报口径", text)
                self.assertEqual(corrupt, original)

    def test_archived_limit_proof_can_read_declarations_for_a_skipped_node(self):
        raw = limit_case(source="_ai_reported")
        raw["reported"] = {"Tw": None}
        doc = limit_audit(raw)
        engineering = doc["engineering_audit"]
        for rows in (engineering["checks"], doc["consistency"]["execution"]):
            check = next(row for row in rows if row["check"] == CHECK)
            check.update(status="SKIPPED", executed=False, reason="precondition_unmet", evidence=None)
            check["nodes"]["Tw"].update(status="SKIPPED", reason="precondition_unmet", evidence=None)
        coverage = engineering["coverage"]
        coverage["required_executed"] = 1
        for key in ("required_fully_executed", "executed"):
            coverage[key].remove(CHECK)
        for key in ("required_unreviewed", "unreviewed"):
            coverage[key].append(CHECK)
        coverage["required_nodes_executed"].remove("Tw")
        coverage["required_nodes_unreviewed"].append("Tw")
        for container, field in ((engineering, "status_reasons"), (engineering["evidence"], "unresolved")):
            container[field].extend(["required_checks_not_executed", "required_nodes_not_executed"])

        entry, = read_audit_cases(doc)
        text = "\\n".join(_query_text(explain(entry, CHECK), entry))
        self.assertIn("原申报口径 _ai_reported.Tw", text)
        self.assertIn("节点 Tw · SKIPPED", text)
        self.assertIn("暂缓送审", text)

    def test_archived_interval_gap_cannot_be_overridden_by_summary_status(self):
        raw = limit_case()
        raw["params"]["Peddy"] = {"value": 1, "unit": "W", "interval": [0, 8], "verified": True}
        raw["params"]["Rrs"] = {"value": 3, "unit": "K/W", "verified": True}
        doc = limit_audit(raw)
        entry, = read_audit_cases(doc)
        self.assertIn("热区间未覆盖 Peddy（绕组、转子", "\\n".join(_query_text(locate(entry), entry)))
        for status in ("COVERED", "NOT_ENABLED", "POINT_ONLY", "NOT_EVALUATED", "INCOMPLETE"):
            with self.subTest(status=status):
                corrupt = deepcopy(doc)
                scope = corrupt["engineering_audit"]["thermal_interval_coverage"]
                scope["status"] = status
                if status == "INCOMPLETE":
                    scope["uncovered_axes"] = []
                entry, = read_audit_cases(corrupt)
                for result in (locate(entry), explain(entry, CHECK)):
                    text = "\\n".join(_query_text(result, entry))
                    self.assertIn("热区间覆盖未知（证据冲突）", text)
                    self.assertIn("暂缓送审", text)
                    self.assertNotIn("热区间已覆盖", text)
                    self.assertNotIn("热区间未评估", text)
                    self.assertNotIn("热模型点值", text)

        historical = deepcopy(doc)
        historical["engineering_audit"].pop("thermal_interval_coverage")
        for explicit_null in (False, True):
            with self.subTest(explicit_null=explicit_null):
                legacy = deepcopy(historical)
                if explicit_null:
                    legacy["engineering_audit"]["thermal_interval_coverage"] = None
                entry, = read_audit_cases(legacy)
                for result in (locate(entry), explain(entry, CHECK)):
                    lines = list(_query_text(result, entry))
                    expected = "热区间覆盖未知（证据冲突）" if explicit_null else "热区间覆盖未知"
                    self.assertIn(expected, lines)
                    self.assertTrue(any("未解决证据 · thermal_interval_uncovered" in line for line in lines))
                    self.assertTrue(any("暂缓送审" in line for line in lines))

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

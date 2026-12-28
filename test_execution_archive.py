"""核对读档执行冲突与送审隔离。"""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mdca import audit, grading, parse_case_doc, review
from mdca.audit_loop import audit_loop
from mdca.cli import _query_text
from mdca.execution_archive import execution_archive_conflicts
from mdca.audit_result import read_audit_cases
from mdca.locate import explain
from mdca.query_bundle import build_query_bundle
from mdca.review_compare import compare_reports, read_reference
import test_replay_thermal_receipt as receipt_tests
from test_engineering_display import fixture


FIELD = "execution_archive_conflicts"
CODE = "execution_receipt_conflict"
I1 = "I1_thermal_kcl"
I2 = "I2_implied_resistance"


def report(name="G12", plugins=("thermal",)):
    return json.loads(json.dumps(audit(parse_case_doc(fixture(name), "synthetic.json"),
                                       plugins=plugins, purpose="thermal")))


class ExecutionArchiveTests(unittest.TestCase):
    def test_completed_node_inventory_conflicts_with_explicitly_undeclared_node(self):
        for name in ("Tw", "Ts", "Tr"):
            for node, completed, check, fails in (
                    ({"declared": False}, True, I1, True),
                    ({"declared": True}, True, I1, False),
                    ({"status": "EXECUTED"}, True, I1, False),
                    ({}, True, I1, False),
                    ({"declared": False}, False, I1, False),
                    ({"declared": False}, True, I2, False)):
                with self.subTest(name=name, node=node, completed=completed, check=check):
                    coverage = {"required_nodes": [name]}
                    if completed:
                        coverage["required_nodes_executed"] = [name]
                    row = {"check": check, "nodes": {name: node}}
                    archive = {"consistency": {"execution": [deepcopy(row)]},
                               "engineering_audit": {"checks": [deepcopy(row)], "coverage": coverage}}
                    expected = [{"code": CODE, "path": f"/{path}/0/nodes/{name}/declared", "check": I1}
                                for path in ("consistency/execution", "engineering_audit/checks")] if fails else []
                    self.assertEqual(execution_archive_conflicts(archive), expected)

        archive = report()
        for rows in (archive["consistency"]["execution"], archive["engineering_audit"]["checks"]):
            node = next(row for row in rows if row["check"] == I1)["nodes"]["Tw"]
            node.pop("status", None)
            node["declared"] = False
        graded = grading.grade(archive)
        self.assertEqual((graded["tier"], graded["rule"]), ("manual", CODE))
        self.assertEqual(graded["legacy_grade"]["rule"], "X1_eligible")
        self.assertEqual(archive["engineering_audit"]["status"], "PASS")

    def test_coverage_conflict_does_not_hide_other_electrical_check_evidence(self):
        case = fixture("G12")
        for field, value, unit in (("I_rms", .21, "A"), ("R_phase", 1, "Ohm"), ("P_out", 300, "W"),
                                   ("P_loss", 30, "W"), ("eta", 90, "%")):
            case["params"][field] = {"value": value, "unit": unit, "verified": True}
        archive = json.loads(json.dumps(audit(parse_case_doc(case, "synthetic.json"), purpose="thermal")))
        electrical = {"C2a_copper_loss_ohm": "C2a 已采用", "C3b_efficiency_closure": "C3b 效率依据"}
        for check in electrical:
            for field in ("applicable", "required_unreviewed", "not_applicable"):
                with self.subTest(check=check, field=field):
                    saved = deepcopy(archive)
                    engineering = saved["engineering_audit"]
                    if field == "applicable":
                        next(row for row in engineering["checks"] if row["check"] == check)[field] = False
                    else:
                        engineering["coverage"][field].append(check)
                    conflicts = execution_archive_conflicts(saved)
                    self.assertEqual({item["check"] for item in conflicts}, {check})
                    without_required = deepcopy(saved)
                    del without_required["engineering_audit"]["required_checks"]
                    self.assertEqual(execution_archive_conflicts(without_required), conflicts)
                    entry, = read_audit_cases(saved)
                    for code, message in electrical.items():
                        text = "\n".join(_query_text(explain(entry, code), entry))
                        self.assertEqual(message in text, code != check)

    def test_required_node_identity_and_execution_are_independent_archive_facts(self):
        archive = report()
        for section, field in (("consistency", "execution"), ("engineering_audit", "checks")):
            node = next(row for row in archive[section][field] if row["check"] == I1)["nodes"]["Tw"]
            del node["required"]
            node["status"] = "SKIPPED"
        graded = grading.grade(archive)
        self.assertEqual(graded["tier"], "manual")
        self.assertIn({"code": CODE, "path": "/engineering_audit/coverage/required_nodes_executed", "check": I1},
                      graded[FIELD])
        for section, field in (("consistency", "execution"), ("engineering_audit", "checks")):
            node = next(row for row in archive[section][field] if row["check"] == I1)["nodes"]["Tw"]
            del node["status"]
        self.assertNotIn(FIELD, grading.grade(archive))
        del archive["engineering_audit"]["coverage"]["required_nodes"]
        for section, field in (("consistency", "execution"), ("engineering_audit", "checks")):
            node = next(row for row in archive[section][field] if row["check"] == I1)["nodes"]["Tw"]
            node["required"] = 1
        warnings = grading.grade(archive)[FIELD]
        self.assertEqual(len(warnings), 2)
        self.assertTrue(all(item["path"].endswith("/nodes/Tw/required") for item in warnings))

    def test_required_node_lists_agree_even_without_node_details(self):
        for coverage, fields in (
                ({"required_nodes_executed": ["Tw"], "required_nodes_unreviewed": ["Tw"]},
                 {"required_nodes_executed", "required_nodes_unreviewed"}),
                ({"required_nodes": [], "required_nodes_executed": ["Tw"]}, {"required_nodes_executed"}),
                ({"required_nodes": [], "required_nodes_unreviewed": ["Tw"]}, {"required_nodes_unreviewed"}),
                ({"required_nodes": ["Tw"], "required_nodes_executed": [], "required_nodes_unreviewed": []},
                 {"required_nodes"}),
                ({"required_nodes": ["Tw"], "required_nodes_executed": []}, set()),
                ({"required_nodes_executed": ["Tw"]}, set())):
            warnings = execution_archive_conflicts({"engineering_audit": {"coverage": coverage}})
            self.assertEqual({item["path"].rsplit("/", 1)[1] for item in warnings}, fields)

    def test_unknown_node_role_is_not_inferred_from_non_boolean_flag(self):
        engineering = {"checks": [{"check": I1, "nodes": {"Tw": {"required": 1, "status": "SKIPPED"}}}],
                       "coverage": {"required_nodes_unreviewed": []}}
        self.assertEqual(execution_archive_conflicts({"engineering_audit": engineering}), [])
        engineering["coverage"]["required_nodes_unreviewed"].append("Tw")
        self.assertEqual(execution_archive_conflicts({"engineering_audit": engineering}),
                         [{"code": CODE, "path": "/engineering_audit/checks/0/nodes/Tw/required", "check": I1}])

    def test_required_count_keeps_contested_item_local_and_detects_independent_total_conflict(self):
        for check in (I1, I2):
            with self.subTest(check=check):
                archive = report()
                engineering = archive["engineering_audit"]
                next(row for row in engineering["checks"] if row["check"] == check)["executed"] = False
                warnings = execution_archive_conflicts(archive)
                self.assertEqual({item["check"] for item in warnings}, {check})
                engineering["coverage"]["required_executed"] = 0
                self.assertIn({"code": CODE, "path": "/engineering_audit/coverage/required_executed", "check": None},
                              execution_archive_conflicts(archive))

    def test_fixed_coverage_counts_bound_by_distinct_archived_execution_facts(self):
        for coverage, field in (({"total": 1}, "total"), ({"total": 0}, "total"),
                                ({"total": 11, "skipped_count": 10}, "skipped_count"),
                                ({"audited_count": 0}, "audited_count"),
                                ({"skipped_count": 0}, "skipped_count"),
                                ({"total": 11}, None), ({}, None)):
            with self.subTest(coverage=coverage):
                archive = report()
                archive["consistency"]["coverage"] = coverage
                del archive["consistency"]["checks_run"], archive["engineering_audit"]["coverage"]["executed"]
                graded = grading.grade(archive)
                if field is None:
                    self.assertNotIn(FIELD, graded)
                    self.assertEqual(graded["rule"], "X1_eligible")
                else:
                    self.assertIn({"code": CODE, "path": f"/consistency/coverage/{field}", "check": None},
                                  graded[FIELD])
                    self.assertEqual(graded["tier"], "manual")
                    self.assertEqual(graded["legacy_grade"]["rule"], "X1_eligible")

        optional = ["I3_multipoint_consistency", "I4_topology_reduction"]
        sparse = {"consistency": {"checks_run": optional, "coverage": {"total": 0, "audited_count": 0}}}
        self.assertEqual(execution_archive_conflicts(sparse), [])

    def test_required_nodes_do_not_accept_contradictory_consistent_mirrors(self):
        for key, bad_value in (("declared", False), ("declared", 0), ("declared", 1), ("declared", "false"),
                               ("declared", None), ("required", 1), ("status", "FAIL"), ("status", "PARTIAL")):
            with self.subTest(key=key, value=bad_value):
                archive = report()
                expected = []
                for section, field in (("consistency", "execution"), ("engineering_audit", "checks")):
                    rows = archive[section][field]
                    position = next(index for index, row in enumerate(rows) if row["check"] == I1)
                    rows[position]["nodes"]["Tw"][key] = bad_value
                    expected.append({"code": CODE, "path": f"/{section}/{field}/{position}/nodes/Tw/{key}", "check": I1})
                graded = grading.grade(archive)
                self.assertEqual(graded["tier"], "manual")
                self.assertEqual(graded["legacy_grade"]["rule"], "X1_eligible")
                self.assertEqual(archive["engineering_audit"]["status"], "PASS")
                self.assertEqual(graded[FIELD], expected)
                for section, field in (("consistency", "execution"), ("engineering_audit", "checks")):
                    node = next(row for row in archive[section][field] if row["check"] == I1)["nodes"]["Tw"]
                    del node[key]
                self.assertNotIn(FIELD, grading.grade(archive))

    def test_sparse_coverage_needs_no_inferred_empty_lists(self):
        for coverage, field in (({"total": 1, "audited_count": 2}, "audited_count"),
                                ({"total": 1, "skipped_count": 9}, "skipped_count"),
                                ({"total": 1, "audited": [I1, I2]}, "audited"),
                                ({"total": 1, "skipped": [{"check": I1}, {"check": I2}]}, "skipped")):
            with self.subTest(field=field):
                report = {"consistency": {"coverage": coverage}}
                self.assertIn({"code": CODE, "path": f"/consistency/coverage/{field}", "check": None},
                              execution_archive_conflicts(report))
                del coverage["total"]
                self.assertEqual(execution_archive_conflicts(report), [])
        for coverage, field in (({"required_total": 1, "required_executed": 2}, "required_executed"),
                                ({"required_total": 1, "required_unreviewed": [I1, I2]}, "required_unreviewed"),
                                ({"required_total": 3, "required_executed": 1, "required_unreviewed": [I1]},
                                 "required_executed")):
            with self.subTest(field=field, coverage=coverage):
                report = {"engineering_audit": {"coverage": coverage}}
                self.assertIn({"code": CODE, "path": f"/engineering_audit/coverage/{field}", "check": None},
                              execution_archive_conflicts(report))
                del coverage["required_total"]
                self.assertEqual(execution_archive_conflicts(report), [])
        for report in ({"consistency": {"ran": False, "coverage": {"audited_count": 2}}},
                       {"consistency": {"ran": False}, "engineering_audit": {"coverage": {"required_executed": 2}}}):
            self.assertEqual(execution_archive_conflicts(report),
                             [{"code": CODE, "path": "/consistency/ran", "check": None}])

    def test_legacy_coverage_counts_conflict_without_audited_list(self):
        archive = report()
        coverage = archive["consistency"]["coverage"]
        del coverage["audited"]
        self.assertNotIn(FIELD, grading.grade(archive))
        coverage["audited_count"] = 0
        del archive["engineering_audit"]
        del archive["consistency"]["checks_run"]
        del archive["consistency"]["execution"]
        conflicts = grading.grade(archive)[FIELD]
        self.assertIn({"code": CODE, "path": "/consistency/coverage/audited_count", "check": None}, conflicts)
        del coverage["skipped_count"]
        self.assertIn({"code": CODE, "path": "/consistency/coverage/audited_count", "check": None},
                      grading.grade(archive)[FIELD])
        del coverage["total"]
        self.assertNotIn(FIELD, grading.grade(archive))

        archive = report()
        coverage = archive["consistency"]["coverage"]
        del coverage["skipped"]
        self.assertNotIn(FIELD, grading.grade(archive))
        coverage["total"] = 1
        self.assertIn({"code": CODE, "path": "/consistency/coverage/total", "check": None}, grading.grade(archive)[FIELD])

    def test_repeated_required_check_is_an_execution_conflict(self):
        archive = report()
        archive["engineering_audit"]["required_checks"].append(I1)
        graded = grading.grade(archive)
        self.assertEqual((graded["tier"], graded["rule"]), ("manual", CODE))
        self.assertIn({"code": CODE, "path": "/engineering_audit/required_checks", "check": I1}, graded[FIELD])

    def test_coverage_conflicts_hold_original_pass(self):
        for section, field, value in (
                ("consistency", "audited", []),
                ("consistency", "audited_count", 0),
                ("consistency", "skipped", []),
                ("consistency", "skipped_count", 0),
                ("consistency", "total", 0),
                ("engineering_audit", "required_total", 0),
                ("engineering_audit", "required_executed", 0),
                ("engineering_audit", "required_fully_executed", []),
                ("engineering_audit", "required_nodes_executed", []),
                ("engineering_audit", "required_nodes_unreviewed", ["OTHER"])):
            with self.subTest(field=field):
                archive = report()
                archive[section]["coverage"][field] = value
                graded = grading.grade(archive)
                self.assertEqual((graded["tier"], graded["rule"]), ("manual", CODE))
                self.assertEqual(graded["legacy_grade"]["rule"], "X1_eligible")
                self.assertIn(f"/{section}/coverage/{field}", {item["path"] for item in graded[FIELD]})
                self.assertEqual(archive["engineering_audit"]["status"], "PASS")
                del archive[section]["coverage"][field]
                self.assertNotIn(FIELD, grading.grade(archive))

    def test_missing_and_malformed_run_survive_compact_review_roundtrip(self):
        case = parse_case_doc(fixture("G12"), "synthetic.json")
        for value in (None, 42):
            with self.subTest(value=value), TemporaryDirectory(dir=Path(__file__).resolve().parent) as folder:
                archive = report()
                if value is None:
                    del archive["consistency"]["checks_run"]
                else:
                    archive["consistency"]["checks_run"] = value
                with patch("mdca.review.audit", return_value=archive):
                    row = review.review_one("synthetic.json", case, grading.load_config(), ("thermal",), purpose="thermal")
                self.assertNotIn("checks_run", row)
                compact = review._review_json_row(row, None)
                path = Path(folder) / "review.json"
                artifact = {"generated_by": "review.py", "schema": "1.0", "rows": [compact], "versions": {}}
                path.write_text(json.dumps(artifact), encoding="utf-8")
                loaded = read_reference(path)
                summary = compare_reports(loaded, loaded)
                if value is None:
                    self.assertNotIn(FIELD, summary)
                    self.assertNotIn("执行凭据冲突", "\n".join(review.review_lines(row)))
                else:
                    self.assertIn(FIELD, summary)
                    self.assertIn("执行凭据冲突", "\n".join(review.review_lines(row)))

    def test_recorded_bad_warning_is_not_dropped(self):
        for warning in (42, [{"code": CODE, "path": "/unrecognized", "check": I1}]):
            row = {"case_id": "sample", "block_codes": [], "review_codes": [], FIELD: warning}
            summary = compare_reports({"rows": [row], "versions": {}}, {"rows": [row], "versions": {}})
            issue, = summary[FIELD][0]["after"]
            self.assertEqual(issue, {"code": CODE, "path": "/" + FIELD, "check": None})

    def test_execution_mirrors_localize_disagreement_without_order_assumption(self):
        archive = report()
        legacy = archive["consistency"]["execution"]
        modern = archive["engineering_audit"]["checks"]
        legacy.reverse()
        self.assertNotIn(FIELD, grading.grade(archive))
        left = next(index for index, check in enumerate(legacy) if check["check"] == I1)
        right = next(index for index, check in enumerate(modern) if check["check"] == I1)
        legacy[left]["status"] = "PARTIAL"
        paths = {item["path"] for item in grading.grade(archive)[FIELD] if item["check"] == I1}
        self.assertIn(f"/consistency/execution/{left}/status", paths)
        self.assertIn(f"/engineering_audit/checks/{right}/status", paths)
        legacy[left]["status"] = "EXECUTED"
        legacy[left]["nodes"]["Tw"]["status"] = "SKIPPED"
        paths = {item["path"] for item in grading.grade(archive)[FIELD] if item["check"] == I1}
        self.assertIn(f"/consistency/execution/{left}/nodes/Tw/status", paths)
        self.assertIn(f"/engineering_audit/checks/{right}/nodes/Tw/status", paths)
        legacy[left]["nodes"]["Tw"]["status"] = "EXECUTED"
        modern[right]["required"] = False
        self.assertIn(f"/engineering_audit/checks/{right}/required",
                      {item["path"] for item in grading.grade(archive)[FIELD]})
        del archive["engineering_audit"]
        del archive["consistency"]["checks_run"]
        del archive["consistency"]["execution"]
        self.assertNotIn(FIELD, grading.grade(archive))
        archive["consistency"]["ran"] = False
        self.assertIn({"code": CODE, "path": "/consistency/ran", "check": I1}, grading.grade(archive)[FIELD])

    def test_false_run_and_empty_run_list_hold_externally_eligible_report(self):
        original = report()
        self.assertEqual(grading.grade(original)["rule"], "X1_eligible")
        for key, value in (("ran", False), ("checks_run", [])):
            with self.subTest(key=key):
                archive = deepcopy(original)
                archive["consistency"][key] = value
                before = deepcopy(archive)
                graded = grading.grade(archive)
                self.assertEqual((graded["tier"], graded["rule"]), ("manual", CODE))
                self.assertEqual(graded["legacy_grade"]["rule"], "X1_eligible")
                conflicts = graded[FIELD]
                self.assertTrue(any(issue["path"] == "/consistency/" + key for issue in conflicts))
                case, = build_query_bundle(archive)["cases"]
                self.assertEqual(case[FIELD], conflicts)
                self.assertEqual(case["locate"][FIELD], conflicts)
                self.assertEqual(case["explain"][I1][FIELD], conflicts)
                self.assertEqual(case["report"], before)
                self.assertEqual(case["locate"]["status"], "PASS")
                self.assertEqual(case["explain"][I1]["check"]["status"], "EXECUTED")
                self.assertEqual(archive, before)

    def test_modern_partial_skipped_disabled_and_missing_old_declarations(self):
        for name in ("G12", "G21", "G22", "G23"):
            for plugins in ((), ("thermal",)):
                with self.subTest(name=name, plugins=plugins):
                    archive = report(name, plugins)
                    self.assertNotIn(FIELD, grading.grade(archive))
                    for key in ("ran", "checks_run", "execution"):
                        archive["consistency"].pop(key, None)
                    self.assertNotIn(FIELD, grading.grade(archive))

    def test_text_and_projection_keep_block_and_independent_findings(self):
        archive = report("G23")
        archive["consistency"]["ran"] = False
        entry, = read_audit_cases(archive)
        result = explain(entry, I1)
        text = "\n".join(_query_text(result, entry))
        self.assertIn("原记录工程状态 BLOCK", text)
        self.assertIn("暂缓送审", text)
        self.assertIn("/consistency/ran", text)
        self.assertIn("I1_kcl_violation", text)
        self.assertEqual(result["findings"][0]["code"], "I1_kcl_violation")
        graded_text = "\n".join(grading._grading_lines([archive], grading.load_config()))
        self.assertIn("原记录工程状态 BLOCK", graded_text)
        self.assertIn("旧版规则 X1_eligible", graded_text)
        self.assertNotIn("可评估送审", graded_text)

    def test_explicit_execution_shape_conflicts_are_localized(self):
        from mdca.execution_archive import execution_archive_conflicts

        for path, change in (
                ("/consistency/checks_run", lambda report: report["consistency"]["checks_run"].append(I1)),
                ("/engineering_audit/coverage/not_applicable",
                 lambda report: report["engineering_audit"]["coverage"]["not_applicable"].append(I1)),
                ("/engineering_audit/coverage/executed",
                 lambda report: report["engineering_audit"]["coverage"]["executed"].remove(I1)),
                ("/consistency/execution", lambda report: report["consistency"]["execution"].clear())):
            with self.subTest(path=path):
                archive = report()
                change(archive)
                self.assertIn({"code": CODE, "path": path, "check": I1}, execution_archive_conflicts(archive))
        archive = report("G22")
        archive["engineering_audit"]["coverage"]["required_fully_executed"].append(I1)
        self.assertIn({"code": CODE, "path": "/engineering_audit/coverage/required_fully_executed", "check": I1},
                      execution_archive_conflicts(archive))

    def test_compact_review_cannot_claim_the_conflicting_round_resolved(self):
        original = report("G23")
        corrected = report()
        before = dict(case_id="sample", status="POINT_PASS", tier="external", **{
            "class": "G", "checks_run": original["consistency"]["checks_run"],
            "engineering_audit": original["engineering_audit"], "block_codes": ["I1_kcl_violation"],
            "review_codes": [], "fingerprints": []})
        after = {**before, "engineering_audit": corrected["engineering_audit"], "checks_run": [], "block_codes": []}
        result = compare_reports({"rows": [before], "versions": {}}, {"rows": [after], "versions": {}})
        self.assertEqual((result["changes"], result["unchanged_count"]), ([], 0))
        warning, = result[FIELD]
        self.assertEqual(warning["before"], [])
        self.assertTrue(any(item["path"] == "/checks_run" for item in warning["after"]))


class ExecutionArchiveApiTests(unittest.TestCase):
    archive = receipt_tests.ReplayReceiptEvidenceTests.archive

    def request(self, **data):
        return audit_loop(self.root, json.dumps(data, allow_nan=False).encode("utf-8"))

    def test_node_completion_without_declaration_holds_replay_comparison(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as folder:
            self.root = Path(folder)

            def contradict(archive):
                for rows in (archive["consistency"]["execution"], archive["engineering_audit"]["checks"]):
                    node = next(row for row in rows if row["check"] == I1)["nodes"]["Tw"]
                    node.pop("status", None)
                    node["declared"] = False

            original = self.archive(receipt_tests.document(bad_i1=True))
            changed = self.archive(receipt_tests.document(), change_report=contradict)
            result = self.request(action="compare", before=original, after=changed)["comparison"]
            self.assertFalse(result["comparable"])
            pair, = result["entries"]
            self.assertEqual(pair["comparison"], "needs_review")
            self.assertEqual(pair["after"]["engineering_status"], "PASS")
            self.assertEqual(pair["coverage_events"], [])
            self.assertEqual(len(pair["archive_warnings"]), 2)
            self.assertTrue(all(warning["code"] == CODE and warning["check"] == I1
                                and warning["path"].endswith("/nodes/Tw/declared")
                                for warning in pair["archive_warnings"]))

    def test_compare_and_raw_report_keep_execution_and_thermal_warnings_separate(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as folder:
            self.root = Path(folder)

            def broken(report):
                report["consistency"]["checks_run"] = []
                receipt_tests._broken_temperature(report)

            original = self.archive(receipt_tests.document(bad_i1=True))
            damaged = self.archive(receipt_tests.document(), change_report=broken)
            raw = self.request(action="report", ref=damaged, sequence=1)
            self.assertEqual(raw["report"]["consistency"]["checks_run"], [])
            self.assertEqual(raw["report"]["temperature"]["rotor_point_C"], 99)
            self.assertNotIn(FIELD, raw["report"])
            self.assertTrue(raw[FIELD])
            case, = self.request(action="open", ref=damaged)["run"]["cases"]
            self.assertEqual(case[FIELD], raw[FIELD])
            self.assertEqual(case["archive_warning"], "invalid_thermal_equilibrium")
            result = self.request(action="compare", before=original, after=damaged)["comparison"]
            self.assertFalse(result["comparable"])
            pair, = result["entries"]
            self.assertEqual(pair["comparison"], "needs_review")
            self.assertEqual(pair["coverage_events"], [])
            self.assertEqual(pair["changes"], [])
            self.assertEqual({row["code"] for row in pair["archive_warnings"]}, {CODE, "invalid_thermal_equilibrium"})

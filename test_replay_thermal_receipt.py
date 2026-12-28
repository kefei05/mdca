"""回放核对归档原报告和稳定视图，局部隔离不能互证的证据。"""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mdca.audit_loop import audit_loop
from mdca.replay import AuditConfig, AuditInput, BuildIdentity, _publish, archive_run, audit, compare_runs, replay_run
from mdca.replay_compare import audit_view, compare_entries
from test_audit_loop import _case
from test_thermal_receipt import _rotor_document


_THERMAL = "invalid_thermal_equilibrium"
_VIEW = "audit_view_evidence_conflict"
_RESTRICTED = "archive_evidence_conflict"
_EXECUTION = "execution_receipt_conflict"
_I1 = "I1_thermal_kcl"
_I1_PATH = "/checks/" + _I1
_I2 = "I2_implied_resistance"
_I2_PATH = "/checks/" + _I2
_ROOT = Path(__file__).resolve().parent


def document(*, limit=65, bad_i1=False):
    doc = _rotor_document(limit=limit)
    doc["case_id"] = "SYN-REPLAY-RECEIPT"
    doc["params"]["alpha"]["value"] = -0.002
    doc["reported"].update(Tw=45 if bad_i1 else 44.04, Tr=43.52)
    return doc


def _broken_temperature(report):
    report["temperature"]["rotor_point_C"] = 99
    report["verdict_point"]["winding_precision"]["margin_K"] = 999


def _event_keys(entry):
    return {(row["code"], row["path"]) for row in entry["coverage_events"]}


class ReplayReceiptEvidenceTests(unittest.TestCase):
    def setUp(self):
        storage = TemporaryDirectory(dir=_ROOT)
        self.addCleanup(storage.cleanup)
        self.root = Path(storage.name)

    def request(self, **data):
        return audit_loop(self.root, json.dumps(data, allow_nan=False).encode("utf-8"))

    def archive(self, doc, *, change_report=None, change_view=None, manifest_state=None,
                commit=None, point="op", plugins=("thermal",)):
        def audited(*args, **kwargs):
            report = audit(*args, **kwargs)
            if change_report:
                change_report(report)
            return report

        def projected(report):
            view = deepcopy(audit_view(report))
            if change_view:
                change_view(view)
            return view

        def published(*args, **kwargs):
            if commit:
                kwargs["build"] = BuildIdentity(commit)
            return archive_run(*args, **kwargs)

        def publish_manifest(directory, manifest):
            if manifest_state is not None:
                manifest["entries"][0].update(manifest_state)
            return _publish(directory, manifest)

        with patch("mdca.audit_loop.AuditConfig", side_effect=lambda purpose: AuditConfig(plugins, purpose)), \
                patch("mdca.replay.audit", side_effect=audited), \
                patch("mdca.replay.audit_view", side_effect=projected), \
                patch("mdca.replay._publish", side_effect=publish_manifest), \
                patch("mdca.audit_loop.archive_run", side_effect=published):
            return self.request(action="run", confirmed=True, design_id="synthetic", version="v1",
                                point_id=point, cases=[_case(doc)])["run"]["ref"]

    def snapshot(self):
        return {p.relative_to(self.root): sha256(p.read_bytes()).hexdigest()
                for p in self.root.rglob("*") if p.is_file()}

    def compare(self, before, after):
        state = self.snapshot()
        with patch("mdca.replay.audit", side_effect=AssertionError("回放比较重新审计")), \
                patch("mdca.thermal.solve_three", side_effect=AssertionError("回放比较重新求解")):
            result = self.request(action="compare", before=before, after=after)
        self.assertEqual(self.snapshot(), state)
        return result

    def assert_thermal_warning(self, result, side, state):
        entry, = result["comparison"]["entries"]
        self.assertIn({"side": side, "code": _THERMAL, "path": "/report"}, entry.get("archive_warnings", []))
        self.assertFalse(result["comparison"]["comparable"])
        self.assertEqual(result[side]["cases"][0].get("archive_warning"), _THERMAL)
        self.assertEqual(result[side]["cases"][0]["engineering_status"], state)
        self.assertEqual(entry[side]["engineering_status"], state)
        self.assertEqual(entry[side]["report"]["file"], "000001.report.json")
        paths = {item["path"] for item in entry["changes"]}
        self.assertFalse(any(p.startswith(("/report/temperature", "/report/verdict_point", "/report/box_coupling",
                                           "/report/stress_tests", "/report/verdict_box")) for p in paths), paths)
        return entry

    def test_receipt_warning_holds_pass_and_block_in_both_directions(self):
        for limit, status in ((65, "PASS"), (43, "BLOCK")):
            doc = document(limit=limit)
            control = self.archive(doc)
            damaged = self.archive(doc, change_report=_broken_temperature)
            for before, after, side in ((control, damaged, "after"), (damaged, control, "before")):
                with self.subTest(side=side, status=status):
                    result = self.compare(before, after)
                    entry = self.assert_thermal_warning(result, side, status)
                    self.assertEqual(entry["engineering_comparability"], _RESTRICTED)
                    self.assertEqual(entry["changes"], [])
                    self.assertEqual(entry["coverage_events"], [])
            raw = self.request(action="report", ref=damaged, sequence=1)
            self.assertEqual(raw["report"]["temperature"]["rotor_point_C"], 99)
            self.assertEqual(raw["report"]["verdict_point"]["winding_precision"]["margin_K"], 999)
            self.assertEqual(self.request(action="open", ref=damaged)["run"]["cases"][0].get("archive_warning"), _THERMAL)

    def test_independent_i1_resolution_survives_in_same_scope_but_not_across_build(self):
        bad = self.archive(document(bad_i1=True), commit="a" * 40)
        for commit in ("a" * 40, "b" * 40):
            with self.subTest(commit=commit):
                conflicting = self.archive(document(), change_report=_broken_temperature, commit=commit)
                result = self.compare(bad, conflicting)
                entry = self.assert_thermal_warning(result, "after", "PASS")
                if commit == "a" * 40:
                    self.assertEqual(entry["engineering_comparability"], _RESTRICTED)
                    self.assertIn(("anomaly_resolved", _I1_PATH), _event_keys(entry))
                    self.assertTrue(any(c["path"].startswith(_I1_PATH) for c in entry["changes"]))
                else:
                    self.assertEqual(entry["engineering_comparability"], "version_changed")
                    self.assertNotIn(("anomaly_resolved", _I1_PATH), _event_keys(entry))

    def test_view_cannot_fake_check_or_node_resolution_or_lost_coverage(self):
        doc = document(bad_i1=True)
        def node_flags(report):
            i1 = next(row for row in report["engineering_audit"]["checks"] if row["check"] == _I1)
            i1["nodes"]["Tw"]["anomaly"] = True

        def contradict(view):
            view["checks"][_I1]["anomaly"] = False
            view["checks"][_I1]["nodes"]["Tw"]["anomaly"] = False
            view["checks"][_I1]["nodes"]["Tr"].update(status="SKIPPED", declared=False)

        control = self.archive(doc, change_report=node_flags)
        damaged = self.archive(doc, change_report=node_flags, change_view=contradict)
        for before, after, side in ((control, damaged, "after"), (damaged, control, "before")):
            with self.subTest(side=side):
                result = self.compare(before, after)
                entry, = result["comparison"]["entries"]
                self.assertFalse(result["comparison"]["comparable"])
                self.assertEqual(entry["engineering_comparability"], _RESTRICTED)
                self.assertEqual(entry["before"]["engineering_status"], "BLOCK")
                self.assertEqual(entry["after"]["engineering_status"], "BLOCK")
                self.assertCountEqual(entry.get("archive_warnings", []),
                                      [{"side": side, "code": _VIEW, "path": p} for p in
                                       (_I1_PATH, _I1_PATH + "/nodes/Tw", _I1_PATH + "/nodes/Tr")])
                self.assertEqual(entry["coverage_events"], [])
                self.assertEqual(entry["changes"], [])

    def test_view_cannot_hide_real_lost_coverage_and_does_not_stop_other_checks(self):
        before_doc = document(bad_i1=True)
        after_doc = document()
        del after_doc["reported"]["Tr"]

        def contradict(view):
            view["checks"][_I2]["nodes"]["Tr"].update(status="SKIPPED", declared=True)
            view["checks"][_I1]["nodes"]["Tr"].update(status="EXECUTED", declared=True)

        before = self.archive(before_doc)
        after = self.archive(after_doc, change_view=contradict)
        entry, = self.compare(before, after)["comparison"]["entries"]
        self.assertIn(("coverage_lost", _I1_PATH + "/nodes/Tr"), _event_keys(entry))
        self.assertIn(("coverage_lost", _I2_PATH + "/nodes/Tr"), _event_keys(entry))
        self.assertNotIn(("anomaly_resolved", _I1_PATH), _event_keys(entry))
        self.assertIn({"side": "after", "code": _VIEW, "path": _I2_PATH + "/nodes/Tr"},
                      entry.get("archive_warnings", []))

    def test_stale_temperature_and_aggregate_are_not_reported_as_changes_in_a_valid_raw_report(self):
        doc = document(bad_i1=True)

        def contradict(view):
            view["report"]["temperature"]["rotor_point_C"] = 99
            view["report"]["verdict_point"]["winding_precision"]["margin_K"] = 999
            view["engineering"]["anomalies"] = []
            view["engineering"]["thermal_interval_coverage"]["rotor"]["point_C"] = 99

        before = self.archive(doc)
        after = self.archive(doc, change_view=contradict)
        result = self.compare(before, after)
        entry, = result["comparison"]["entries"]
        self.assertFalse(result["comparison"]["comparable"])
        self.assertEqual(entry["engineering_comparability"], _RESTRICTED)
        self.assertEqual(entry.get("archive_warnings"), [{"side": "after", "code": _VIEW, "path": "/report"}])
        self.assertEqual(entry["changes"], [])
        self.assertEqual(entry["coverage_events"], [])
        self.assertNotIn("archive_warning", result["after"]["cases"][0])

    def test_old_report_without_check_proof_cannot_establish_resolution(self):
        doc = document(bad_i1=True)
        expected_warnings = []

        def no_scope(variant):
            def change(report):
                engineering = report["engineering_audit"]
                if variant == "missing":
                    del engineering["checks"]
                    del engineering["status"]
                    del engineering["version"]
                    del engineering["coverage"]
                elif variant == "empty":
                    engineering["checks"] = []
                    expected_warnings.extend(
                        {"side": "after", "code": _EXECUTION, "path": "/engineering_audit/checks", "check": check}
                        for check in (_I1, _I2))
                else:
                    checks = engineering["checks"]
                    position = len(checks)
                    checks.append(deepcopy(next(check for check in checks if check["check"] == _I1)))
                    expected_warnings.extend(
                        {"side": "after", "code": _EXECUTION, "path": f"{path}/{position}/check", "check": _I1}
                        for path in ("/consistency/execution", "/engineering_audit/checks"))
            return change

        def projected(view):
            view["precision"] = "native_report"
            if "version" not in view["engineering"]:
                view["status"] = "PASS"
                view["coverage"] = {"required_total": 999}
            view["checks"][_I1] = {"check": _I1, "status": "EXECUTED", "executed": True, "anomaly": False}

        before = self.archive(doc)
        for variant in ("missing", "empty", "duplicate"):
            with self.subTest(variant=variant):
                expected_warnings.clear()
                after = self.archive(doc, change_report=no_scope(variant), change_view=projected)
                result = self.compare(before, after)
                entry, = result["comparison"]["entries"]
                self.assertFalse(result["comparison"]["comparable"])
                expected = "context_unavailable" if variant == "missing" else _RESTRICTED
                self.assertEqual(entry["engineering_comparability"], expected)
                self.assertEqual(entry["after"]["engineering_status"], "UNKNOWN" if variant == "missing" else "BLOCK")
                if variant == "missing":
                    self.assertNotIn("archive_warnings", entry)
                else:
                    self.assertEqual(entry["archive_warnings"], expected_warnings)
                    self.assertEqual(entry["comparison"], "needs_review")
                self.assertEqual(entry["coverage_events"], [])
                self.assertFalse(any(change["path"].startswith(_I1_PATH) for change in entry["changes"]))
                self.assertNotIn("999", json.dumps(entry["changes"]))

    def test_projection_metrics_and_consistency_rebuild_from_the_report(self):
        doc = document(bad_i1=True)
        before = self.archive(doc)

        def contradict(view):
            check = view["checks"][_I1]
            check["evidence"]["comparison"]["Tw_model_C"] = 999
            check["nodes"]["Tw"]["evidence"]["Tw_model_C"] = 999
            view["consistency"]["thermal_single"]["I1_kcl"]["comparison"]["Tw_model_C"] = 999
            view["consistency"]["checks_run"] = []
            view["report"]["params"]["Pcu"]["value"] = 999
            view["checks"]["SYN-EXTRA/PRIVATE-TEST"] = deepcopy(check)

        damaged = self.archive(doc, change_view=contradict)
        for left, right, side in ((before, damaged, "after"), (damaged, before, "before")):
            with self.subTest(side=side):
                result = self.compare(left, right)
                entry, = result["comparison"]["entries"]
                self.assertFalse(result["comparison"]["comparable"])
                self.assertEqual(entry["engineering_comparability"], _RESTRICTED)
                self.assertEqual(entry["changes"], [])
                self.assertEqual(entry["coverage_events"], [])
                self.assertCountEqual(entry["archive_warnings"], [
                    {"side": side, "code": _VIEW, "path": path}
                    for path in ("/checks", _I1_PATH, _I1_PATH + "/nodes/Tw", "/report")
                ])
                self.assertNotIn("PRIVATE-TEST", json.dumps(entry))

    def test_missing_optional_projection_subtrees_are_compatible(self):
        doc = document()
        before = self.archive(doc)

        def absent(view):
            del view["report"]["temperature"]
            del view["engineering"]["thermal_interval_coverage"]
            view["report"]["params"]["Pcu"]["unrecognized"] = "SYN-IGNORED"

        other = self.archive(doc, change_view=absent)
        result = self.compare(before, other)
        entry, = result["comparison"]["entries"]
        self.assertTrue(result["comparison"]["comparable"])
        self.assertEqual(entry["comparison"], "same_engineering")
        self.assertEqual(entry["changes"], [])
        self.assertNotIn("archive_warnings", entry)

    def test_wrong_manifest_states_cannot_override_raw_report_in_comparison_or_open(self):
        doc = document(bad_i1=True)
        before = self.archive(doc)
        damaged = self.archive(doc, manifest_state={"engineering_status": "PASS", "execution_status": "INPUT_ERROR"})
        saved = self.request(action="open", ref=damaged)["run"]["cases"][0]
        self.assertEqual((saved["engineering_status"], saved["execution_status"]), ("BLOCK", "COMPLETED"))
        self.assertEqual(saved.get("archive_warnings"), [{"code": _VIEW, "path": "/report"}])
        for left, right, side in ((before, damaged, "after"), (damaged, before, "before")):
            with self.subTest(side=side):
                result = self.compare(left, right)
                entry, = result["comparison"]["entries"]
                self.assertFalse(result["comparison"]["comparable"])
                self.assertEqual(entry["engineering_comparability"], _RESTRICTED)
                self.assertNotEqual(entry["comparison"], "execution_unavailable")
                self.assertEqual((entry[side]["engineering_status"], entry[side]["execution_status"]),
                                 ("BLOCK", "COMPLETED"))
                self.assertEqual(entry.get("archive_warnings"), [{"side": side, "code": _VIEW, "path": "/report"}])

    def test_legitimate_replay_configuration_and_case_binding_keep_existing_semantics(self):
        doc = document()
        before = self.archive(doc)
        original = self.root / before["run_id"]
        replayed = replay_run(original, self.root)
        same, = compare_runs(original, replayed)["entries"]
        self.assertEqual(same["comparison"], "same_engineering")
        self.assertEqual(same["engineering_comparability"], "comparable")
        self.assertNotIn("archive_warnings", same)

        other_config = self.archive(doc, plugins=())
        switched, = compare_runs(original, self.root / other_config["run_id"])["entries"]
        self.assertEqual(switched["engineering_comparability"], "configuration_changed")
        self.assertNotIn("archive_warnings", switched)

        def archive_bound(case_id):
            document_with_id = dict(doc, case_id=case_id)
            path = self.root / (case_id + ".json")
            path.write_text(json.dumps(document_with_id, allow_nan=False), encoding="utf8")
            return archive_run([AuditInput("synthetic-link", path, AuditConfig(("thermal",), "thermal"),
                                           retain_input=True)], self.root)

        first, second = [archive_bound(name) for name in ("SYN-ONE", "SYN-TWO")]
        unverified, = compare_runs(first, second)["entries"]
        self.assertEqual(unverified["engineering_comparability"], "pairing_not_verified")
        self.assertEqual(unverified["coverage_events"], [])
        self.assertNotIn("archive_warnings", unverified)

    def test_mapping_comparison_cannot_pick_up_audit_only_status_or_warnings(self):
        row = {"kind": "mapping", "sequence": 1, "archive_status": "archived", "key_sha256": "1" * 64,
               "configuration": {"mapping_version": "synthetic"}}
        before = {"run_id": "before", "build": {"code_sha256": "2" * 64}, "entries": [row]}
        after = dict(before, run_id="after")
        view = {"kind": "mapping", "targets": {}, "equivalence_verified": True, "confirmation_set": []}
        candidate = {**view, "_archive_states": {"engineering_status": "PASS", "execution_status": "INPUT_ERROR"}}
        entry, = compare_entries(before, after, {1: (view, None)}, {1: (candidate, None)})["entries"]
        self.assertEqual(entry["comparison"], "same_engineering")
        self.assertIsNone(entry["after"]["engineering_status"])
        self.assertIsNone(entry["after"]["execution_status"])
        self.assertNotIn("archive_warnings", entry)
        self.assertEqual(entry["changes"], [])

    def test_session_context_change_still_takes_precedence_with_same_case_id(self):
        before = self.archive(document(bad_i1=True), point="op-first")
        after = self.archive(document(), change_report=_broken_temperature, point="op-second")
        result = self.compare(before, after)
        entry = self.assert_thermal_warning(result, "after", "PASS")
        self.assertEqual(entry["engineering_comparability"], "operating_context_changed")
        self.assertEqual(entry["changes"], [])
        self.assertNotIn(("anomaly_resolved", _I1_PATH), _event_keys(entry))

    def test_verified_view_context_overwrites_stored_internal_fields_and_legacy_stays_usable(self):
        doc = document()
        def old(report):
            for key in ("model", "temperature", "verdict_point", "stress_tests"):
                report.pop(key, None)

        def fake(view):
            view["_declared_input"] = {"case_id": "synthetic-other", "params": {}}
            view["_input_basis"] = [{"not": "actual"}]
            view["_archive_warning"] = _THERMAL
            view["_view_conflicts"] = ["/checks/I1_attack"]
            view["_extra"] = "unknown"

        before = self.archive(doc, change_report=old)
        after = self.archive(doc, change_report=old, change_view=fake)
        entry, = self.compare(before, after)["comparison"]["entries"]
        self.assertEqual(entry["comparison"], "same_engineering")
        self.assertEqual(entry["engineering_comparability"], "comparable")
        self.assertEqual(entry["changes"], [])
        self.assertNotIn("archive_warnings", entry)
        self.assertNotIn("archive_warning", self.request(action="open", ref=after)["run"]["cases"][0])
        direct, = compare_runs(self.root / before["run_id"], self.root / after["run_id"])["entries"]
        self.assertEqual(direct["changes"], [])


if __name__ == "__main__":
    unittest.main()

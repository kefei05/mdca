"""两种比较入口和离线包的 I2 同口径反推核对。"""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mdca.audit_loop import audit_loop
from mdca.audit_packet import _Projection
from mdca.replay_compare import _coverage_events
from test_audit_loop import _case
from test_audit_packet_archive import archive_effects
from test_design_compare import _CONTEXT, _SCORING
from test_replay import thermal_case


I2 = "I2_implied_resistance"
I2_PATH = "/checks/" + I2
GIVEN_RSA = "Rws_given_Rsa"
ORIGINAL = "I2_negative_implied_Rws"
FROM_TS = "I2_negative_implied_R"
NEEDS_REVIEW = "anomaly_resolution_needs_review"


def _i2_check(report):
    return next(row for row in report["engineering_audit"]["checks"] if row["check"] == I2)


def _temperature(value, method="measured"):
    return {"value": value, "unit": "C", "palette": {"method": method}}


class I2ComparisonTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "audit"
        self.document = thermal_case("SYN-I2", 40)
        self.document["params"]["Peddy"]["value"] = 0
        self.document["reported"]["Tw"] = _temperature(40)

    def request(self, action, **payload):
        return audit_loop(self.root, json.dumps({"action": action, **payload}).encode("utf-8"))

    def archive(self, *, point="op"):
        return self.request("run", confirmed=True, design_id="synth", version="v1", point_id=point,
                            cases=[_case(self.document)])["run"]["ref"]

    def revise(self, before, field, value):
        edit = {"mode": "manual", "value": str(value), "unit": "C", "method": "measured",
                "evidence": "SYN-AMENDMENT"}
        payload = {"ref": before, "sequence": 1, "reason": "SYN-I2", "edits": {"reported." + field: edit}}
        preview = self.request("preview_revision", **payload)
        self.assertTrue(preview["ready"], preview["issues"])
        return self.request("run_revision", **payload, confirmed=True, preview_token=preview["preview_token"])

    def comparison(self, before, after):
        entry, = self.request("compare", before=before, after=after)["comparison"]["entries"]
        return entry

    def design(self, before, after):
        result = self.request("compare_designs", items=[{"ref": ref, "sequence": 1} for ref in (before, after)],
                              context=_CONTEXT, scoring=_SCORING)
        return result["comparison"]["cases"][1]

    def packet(self, before, after):
        return self.request("review_packet", source_ref=before, ref=after, sequence=1)["packet"]

    def report(self, ref):
        return self.request("report", ref=ref, sequence=1)["report"]

    def snapshot(self):
        return {path.relative_to(self.root): sha256(path.read_bytes()).hexdigest()
                for path in self.root.rglob("*") if path.is_file()}

    def i2_events(self, events):
        return [event for event in events if event["path"] == I2_PATH]

    def assert_review(self, event, reason):
        self.assertEqual((event["code"], event["finding_code"], event["reason"]), (NEEDS_REVIEW, ORIGINAL, reason))

    def test_revision_switches_the_inversion_in_both_comparisons_without_rewriting_archives(self):
        before = self.archive()
        for temperature in (35, 45):
            with self.subTest(Ts=temperature):
                result = self.revise(before, "Ts", temperature)
                after = result["run"]["ref"]
                snapshot = self.snapshot()
                with patch("mdca.replay.audit", side_effect=AssertionError("比较重新审计")):
                    entry = self.comparison(before, after)
                    design = self.design(before, after)
                    packet = self.packet(before, after)
                event, = self.i2_events(entry["coverage_events"])
                revision_event, = self.i2_events(result["comparison"]["entries"][0]["coverage_events"])
                self.assertEqual(revision_event, event)
                self.assertEqual(entry["engineering_comparability"], "comparable")
                self.assert_review(event, "i2_rws_basis_changed")
                self.assertEqual(event.get("original_code"), "anomaly_resolved" if temperature == 35 else None)
                self.assertEqual(event["before"], _i2_check(self.report(before)))
                self.assertEqual(event["after"], _i2_check(self.report(after)))
                self.assertEqual(event["after"]["finding_codes"], [FROM_TS] if temperature == 45 else [])
                self.assertEqual(packet["before"]["state"], "BLOCK")
                self.assertEqual(packet["after"]["state"], "BLOCK")
                projected, = [row for row in packet["events"] if row["check_id"] == I2 and row["node"] is None]
                self.assertEqual(projected, {"code": NEEDS_REVIEW, "check_id": I2, "node": None,
                                             "finding_code": ORIGINAL, "reason": "i2_rws_basis_changed"})
                self.assertEqual(design["comparability"]["status"], "comparable")
                self.assertEqual(design["score"]["status"], "paused")
                design_events = [row for row in design["events"] if row.get("finding_code")]
                previous, = [row for row in design_events if row["finding_code"] == ORIGINAL]
                self.assert_review(previous, "i2_rws_basis_changed")
                self.assertTrue(previous["review_required"])
                added = [row["finding_code"] for row in design_events if row["code"] == "anomaly_added"]
                self.assertEqual(added, [FROM_TS] if temperature == 45 else [])
                self.assertEqual(self.snapshot(), snapshot)

    def test_same_path_unchanged_and_positive_use_existing_events(self):
        before = self.archive()
        persistent = self.revise(before, "Tw", 41)
        remains, = self.i2_events(persistent["comparison"]["entries"][0]["coverage_events"])
        self.assertEqual((remains["code"], remains["before"], remains["after"]),
                         ("anomaly_persists", [ORIGINAL], [ORIGINAL]))
        fixed = self.revise(before, "Tw", 50.2)["run"]["ref"]
        entry = self.comparison(before, fixed)
        resolved, = self.i2_events(entry["coverage_events"])
        self.assertEqual(resolved["code"], "anomaly_resolved")
        self.assertNotIn("finding_code", resolved)
        design = self.design(before, fixed)
        self.assertEqual(design["comparability"]["status"], "comparable")
        resolved, = [row for row in design["events"] if row.get("finding_code") == ORIGINAL]
        self.assertEqual(resolved["code"], "anomaly_resolved")
        self.assertNotIn("reason", resolved)

    def test_missing_original_and_current_exact_records_remain_open(self):
        def missing_exact(report):
            del _i2_check(report)["evidence"]["comparison"]["exact"][GIVEN_RSA]

        clean_before = self.archive()
        with archive_effects(plugins=(), report_change=missing_exact):
            old_archive = self.archive()
        fixed = self.revise(clean_before, "Tw", 50.2)["run"]["ref"]
        with archive_effects(plugins=(), report_change=missing_exact):
            missing_current = self.revise(clean_before, "Tw", 50.2)["run"]["ref"]
        for before, after, reason in ((old_archive, fixed, "i2_rws_before_unavailable"),
                                      (clean_before, missing_current, "i2_rws_after_unavailable")):
            with self.subTest(reason=reason):
                event, = self.i2_events(self.comparison(before, after)["coverage_events"])
                self.assert_review(event, reason)
                event, = [row for row in self.design(before, after)["events"] if row.get("finding_code") == ORIGINAL]
                self.assert_review(event, reason)
        event, = [row for row in self.packet(clean_before, missing_current)["events"] if row["check_id"] == I2]
        self.assert_review(event, "i2_rws_after_unavailable")

    def test_only_bounds_and_comparability_and_weakening_take_distinct_paths(self):
        del self.document["params"]["Rsa"]["palette"]
        before = self.archive()
        saved = self.document["params"].pop("Rsa")
        restricted = self.archive()
        event, = self.i2_events(self.comparison(before, restricted)["coverage_events"])
        self.assert_review(event, "i2_rws_after_unavailable")
        event, = [row for row in self.design(before, restricted)["events"] if row.get("finding_code") == ORIGINAL]
        self.assert_review(event, "i2_rws_after_unavailable")
        self.document["params"]["Rsa"] = saved
        self.document["reported"]["Ts"] = _temperature(35)
        self.document["params"].pop("Peddy")
        weak = self.archive()
        event, = self.i2_events(self.comparison(before, weak)["coverage_events"])
        self.assertEqual((event["code"], event["reason"]), (NEEDS_REVIEW, "input_basis_weakened"))
        self.assertNotIn("finding_code", event)
        design = self.design(before, weak)
        self.assertTrue(any(row["code"] == "basis_weakened" and row["check_id"] == I2 for row in design["events"]))
        self.assertFalse(any(row.get("finding_code") == ORIGINAL for row in design["events"]))
        changed_point = self.archive(point="different")
        entry = self.comparison(before, changed_point)
        self.assertEqual(entry["engineering_comparability"], "operating_context_changed")
        self.assertFalse(self.i2_events(entry["coverage_events"]))
        design = self.design(before, changed_point)
        self.assertEqual(design["comparability"]["status"], "incomparable")
        self.assertFalse(any(row.get("finding_code") == ORIGINAL for row in design["events"]))

    def test_precision_and_conflicting_markers(self):
        def narrow(report):
            check = _i2_check(report)
            evidence = check["evidence"]
            evidence["Rws_implied_given_Rsa_KpW"] = 0.0
            comparison = evidence["comparison"]
            comparison["exact"][GIVEN_RSA] = str(10 ** 400)
            comparison[GIVEN_RSA] = None
            comparison.setdefault("projection_unavailable", {})[GIVEN_RSA] = "outside_float_range"

        def contradictory(report):
            narrow(report)
            _i2_check(report)["evidence"]["comparison"]["nonpositive"][GIVEN_RSA] = True

        def contradictory_projection(report):
            _i2_check(report)["evidence"]["comparison"][GIVEN_RSA] = .65

        before = self.archive()
        with archive_effects(plugins=(), report_change=narrow):
            fixed = self.revise(before, "Tw", 50.2)["run"]["ref"]
        resolved, = self.i2_events(self.comparison(before, fixed)["coverage_events"])
        self.assertEqual(resolved["code"], "anomaly_resolved")
        with archive_effects(plugins=(), report_change=contradictory):
            contradictory_current = self.revise(before, "Tw", 50.2)["run"]["ref"]
        event, = self.i2_events(self.comparison(before, contradictory_current)["coverage_events"])
        self.assert_review(event, "i2_rws_after_unavailable")
        with archive_effects(plugins=(), report_change=contradictory_projection):
            contradictory_before = self.archive()
        event, = self.i2_events(self.comparison(contradictory_before, fixed)["coverage_events"])
        self.assert_review(event, "i2_rws_before_unavailable")
        event, = [row for row in self.design(contradictory_before, fixed)["events"]
                  if row.get("finding_code") == ORIGINAL]
        self.assert_review(event, "i2_rws_before_unavailable")

    def test_malformed_i2_finding_codes_do_not_stop_design_comparison(self):
        def unreadable(report):
            _i2_check(report)["finding_codes"] = 17

        with archive_effects(plugins=(), report_change=unreadable):
            before = self.archive()
        self.document["reported"]["Ts"] = _temperature(35)
        after = self.archive()
        entry = self.comparison(before, after)
        self.assertEqual(entry["engineering_comparability"], "comparable")
        design = self.design(before, after)
        self.assertEqual(design["comparability"]["status"], "comparable")
        self.assertFalse(any(event.get("finding_code") for event in design["events"]))

    def test_invalid_i2_finding_list_items_do_not_hide_valid_findings(self):
        def anomaly_events(before, after):
            design = self.design(before, after)
            self.assertEqual(design["comparability"]["status"], "comparable")
            return [(event["code"], event.get("finding_code")) for event in design["events"]
                    if event["check_id"] == I2 and event.get("finding_code")]

        original = self.archive()
        self.document["reported"]["Ts"] = _temperature(35)
        positive = self.archive()
        self.document["reported"]["Ts"] = _temperature(45)
        for invalid in (None, 0):
            with self.subTest(invalid=invalid):
                def append_invalid(report):
                    _i2_check(report)["finding_codes"].append(invalid)

                with archive_effects(plugins=(), report_change=append_invalid):
                    negative = self.archive()
                self.assertEqual(anomaly_events(positive, negative), [("anomaly_added", FROM_TS)])
                self.assertEqual(anomaly_events(negative, positive), [("anomaly_resolved", FROM_TS)])
                self.assertEqual(anomaly_events(original, negative),
                                 [("anomaly_added", FROM_TS), (NEEDS_REVIEW, ORIGINAL)])

    def test_unreadable_finding_lists_do_not_crash_replay_comparison(self):
        before = {"executed": True, "status": "EXECUTED", "anomaly": True}
        after = {"executed": True, "status": "EXECUTED", "anomaly": False, "finding_codes": []}
        for value in (17, True, ORIGINAL + "_suffix"):
            with self.subTest(value=value):
                before["finding_codes"] = value
                event, = _coverage_events({"checks": {I2: before}}, {"checks": {I2: after}}, comparable=True)
                self.assertEqual(event["code"], "anomaly_resolved")
        before["finding_codes"] = [ORIGINAL]
        after["finding_codes"] = 17
        event, = _coverage_events({"checks": {I2: before}}, {"checks": {I2: after}}, comparable=True)
        self.assert_review(event, "i2_rws_before_unavailable")

    def test_legacy_i2_finding_list_can_support_review_through_the_engineering_record(self):
        for mode in ("missing", "empty"):
            with self.subTest(mode=mode):
                def remove_finding(report):
                    check = _i2_check(report)
                    if mode == "missing":
                        del check["finding_codes"]
                    else:
                        check["finding_codes"] = []

                with archive_effects(plugins=(), report_change=remove_finding):
                    before = self.archive()
                switched = self.revise(before, "Ts", 35)["run"]["ref"]
                event, = self.i2_events(self.comparison(before, switched)["coverage_events"])
                self.assert_review(event, "i2_rws_basis_changed")
                self.assertTrue(event["before"]["anomaly"])
                self.assertEqual(event["before"].get("finding_codes"), None if mode == "missing" else [])
                event, = [row for row in self.design(before, switched)["events"]
                          if row.get("finding_code") == ORIGINAL]
                self.assert_review(event, "i2_rws_basis_changed")
                self.assertNotIn("original_code", event)
                packet = self.packet(before, switched)
                self.assertIn(ORIGINAL, packet["before"]["anomalies"])
                check, = [row for row in packet["before"]["checks"] if row["check_id"] == I2]
                self.assertEqual(check["anomalies"], [])
                event, = [row for row in packet["events"] if row["check_id"] == I2 and row["node"] is None]
                self.assert_review(event, "i2_rws_basis_changed")
                positive = self.revise(before, "Tw", 50.2)["run"]["ref"]
                self.assertFalse(any(row.get("finding_code") == ORIGINAL
                                     for row in self.design(before, positive)["events"]))

    def test_i2_stays_reported_in_engineering_even_when_a_round_omits_its_line_finding(self):
        def empty_findings(report):
            _i2_check(report)["finding_codes"] = []

        recorded = self.archive()
        self.document["reported"]["Tw"] = _temperature(41)
        with archive_effects(plugins=(), report_change=empty_findings):
            legacy = self.archive()
        for before, after in ((legacy, recorded), (recorded, legacy)):
            with self.subTest(before=before):
                self.assertFalse(self.i2_events(self.comparison(before, after)["coverage_events"]))
                self.assertFalse(any(row.get("finding_code") == ORIGINAL
                                     for row in self.design(before, after)["events"]))

    def test_new_packet_reasons_require_exact_event_finding_and_path(self):
        accepted = {"code": NEEDS_REVIEW, "path": I2_PATH, "finding_code": ORIGINAL,
                    "reason": "i2_rws_basis_changed"}
        events = [accepted, {**accepted, "path": I2_PATH + "/nodes/Tw"},
                  {**accepted, "path": "/checks/I1_thermal_kcl"},
                  {**accepted, "finding_code": FROM_TS},
                  {**accepted, "code": "coverage_lost"}]
        projector = _Projection()
        scoped, *others = projector.events({"coverage_events": events})
        self.assert_review(scoped, "i2_rws_basis_changed")
        self.assertEqual(projector.notices, {"details_omitted"})
        for event in others:
            self.assertIsNone(event["reason"])
            self.assertNotIn("finding_code", event)
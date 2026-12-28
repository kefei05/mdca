"""损坏的 I2 异常码字段不会中断补件回执或其他案例的比较。"""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mdca.audit_loop import audit_loop
from test_audit_loop import _case
from test_audit_packet_archive import archive_effects
from test_design_compare import _CONTEXT, _SCORING
from test_i2_comparison import FROM_TS, I2, I2_PATH, NEEDS_REVIEW, ORIGINAL, _temperature
from test_replay import thermal_case


_MISSING = object()


class I2FindingCodesTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "runs"
        self.document = thermal_case("SYN-I2", 40)
        self.document["params"]["Peddy"]["value"] = 0
        self.document["reported"]["Tw"] = _temperature(40)

    def request(self, action, **payload):
        return audit_loop(self.root, json.dumps({"action": action, **payload}).encode("utf-8"))

    def archive(self, *documents):
        return self.request("run", confirmed=True, design_id="synth", version="v1", point_id="op",
                            cases=[_case(document) for document in documents])["run"]["ref"]

    def damage(self, value, *, first_only=False):
        changed = False

        def report_change(report):
            nonlocal changed
            if first_only and changed:
                return
            for rows in (report["engineering_audit"]["checks"], report["consistency"]["execution"]):
                check, = (row for row in rows if row["check"] == I2)
                if value is _MISSING:
                    check.pop("finding_codes", None)
                else:
                    check["finding_codes"] = deepcopy(value)
            changed = True

        return archive_effects(plugins=(), report_change=report_change)

    def confirm(self, source, field, value):
        edit = {"mode": "manual", "value": str(value), "unit": "C", "method": "measured",
                "evidence": "SYN-AMENDMENT"}
        payload = {"ref": source, "sequence": 1, "reason": "SYN-I2", "edits": {"reported." + field: edit}}
        preview = self.request("preview_revision", **payload)
        self.assertTrue(preview["ready"], preview["issues"])
        return dict(payload, confirmed=True, preview_token=preview["preview_token"])

    def test_switching_basis_returns_receipt_without_false_resolution(self):
        variants = ([ORIGINAL], _MISSING, [], [{}, [], None, 7, ORIGINAL],
                    [None, {}], None, 7, ORIGINAL, {ORIGINAL: True}, [""], ["SYN-UNKNOWN-CODE"], [FROM_TS])
        for codes in variants:
            with self.subTest(codes=codes), self.damage(codes, first_only=True):
                source = self.archive(self.document)
                confirmation = self.confirm(source, "Ts", 35)
                first = self.request("run_revision", **confirmation)
                ref = first["run"]["ref"]
                receipt_count = len(list(self.root.glob("*/.audit-loop.complete")))
                self.assertEqual(self.request("run_revision", **confirmation), first)
                self.assertEqual(len(list(self.root.glob("*/.audit-loop.complete"))), receipt_count)

                comparison = self.request("compare", before=source, after=ref)["comparison"]
                for result in (first["comparison"], comparison):
                    event, = [event for event in result["entries"][0]["coverage_events"]
                              if event["path"] == I2_PATH]
                    self.assertEqual((event["code"], event["finding_code"], event["reason"]),
                                     (NEEDS_REVIEW, ORIGINAL, "i2_rws_basis_changed"))
                packet = self.request("review_packet", ref=ref, source_ref=source, sequence=1)["packet"]
                projected, = (check for check in packet["before"]["checks"] if check["check_id"] == I2)
                expected = [ORIGINAL] if isinstance(codes, list) and ORIGINAL in codes else []
                self.assertEqual(projected["anomalies"], expected)
                if codes is not _MISSING and codes not in ([ORIGINAL], []):
                    self.assertIn("details_omitted", packet["notices"])
                self.assertEqual(packet["before"]["state"], "BLOCK")
                self.assertFalse(any(event["code"] == "anomaly_resolved" and event["check_id"] == I2
                                     for event in packet["events"]))

    def test_persistence_requires_both_rows_to_contain_the_string(self):
        for codes, persists in (([ORIGINAL], True), ([{}, [], False, ORIGINAL], True),
                                ([{}, None], False), ({ORIGINAL: True}, False),
                                (ORIGINAL, False), (None, False), (_MISSING, False), ([], False)):
            with self.subTest(codes=codes), self.damage(codes, first_only=True):
                source = self.archive(self.document)
                result = self.request("run_revision", **self.confirm(source, "Tw", 41))
                events = [event for event in result["comparison"]["entries"][0]["coverage_events"]
                          if event["path"] == I2_PATH and event["code"] == "anomaly_persists"]
                self.assertEqual([event["after"] for event in events], [[ORIGINAL]] if persists else [])

    def test_damaged_current_list_does_not_prove_resolution(self):
        for codes in (_MISSING, None, 7, {ORIGINAL: True}, [{}, False]):
            with self.subTest(codes=codes):
                source = self.archive(self.document)
                confirmation = self.confirm(source, "Tw", 50.2)
                with self.damage(codes):
                    result = self.request("run_revision", **confirmation)
                ref = result["run"]["ref"]
                self.assertEqual(self.request("run_revision", **confirmation), result)
                comparison = self.request("compare", before=source, after=ref)["comparison"]
                for response in (comparison, result["comparison"]):
                    self.assertFalse(any(event["path"] == I2_PATH and event["code"] == "anomaly_resolved"
                                         for event in response["entries"][0]["coverage_events"]))
                packet = self.request("review_packet", ref=ref, source_ref=source, sequence=1)["packet"]
                check, = (check for check in packet["after"]["checks"] if check["check_id"] == I2)
                self.assertEqual(check["anomalies"], [])

    def test_foreign_code_cannot_persist_or_be_exported_as_i2(self):
        foreign = "I1_kcl_violation"
        for native in ([], [ORIGINAL]):
            with self.subTest(native=native):
                with self.damage([{}, foreign, *native]):
                    source = self.archive(self.document)
                confirmation = self.confirm(source, "Tw", 41)
                with self.damage([[], foreign, *native]):
                    result = self.request("run_revision", **confirmation)
                ref = result["run"]["ref"]
                events = [event for event in result["comparison"]["entries"][0]["coverage_events"]
                          if event["path"] == I2_PATH and event["code"] == "anomaly_persists"]
                self.assertEqual([event["after"] for event in events], [native] if native else [])
                packet = self.request("review_packet", ref=ref, source_ref=source, sequence=1)["packet"]
                self.assertIn("details_omitted", packet["notices"])
                for side in ("before", "after"):
                    check, = (check for check in packet[side]["checks"] if check["check_id"] == I2)
                    self.assertEqual(check["anomalies"], native)

    def test_design_cannot_change_i2_anomaly_still_in_both_engineering_lists(self):
        self.document["reported"]["Ts"] = _temperature(45)
        before = self.archive(self.document)
        self.document["reported"]["Ts"] = _temperature(44)
        for damaged in (_MISSING, [], [{}], [None], ["I1_kcl_violation"]):
            with self.subTest(damaged=damaged), self.damage(damaged):
                after = self.archive(self.document)
                for source, target in ((before, after), (after, before)):
                    result = self.request(
                        "compare_designs", items=[{"ref": ref, "sequence": 1} for ref in (source, target)],
                        context=_CONTEXT, scoring=_SCORING,
                    )["comparison"]["cases"][1]
                    self.assertEqual(result["comparability"]["status"], "comparable")
                    self.assertFalse(any(event.get("finding_code") and event["check_id"] == I2
                                         for event in result["events"]))

    def test_design_batch_keeps_valid_neighbor_events(self):
        target = deepcopy(self.document)
        target["reported"]["Ts"] = _temperature(35)
        neighbor = {**self.document, "case_id": "SYN-I2-neighbor"}
        with self.damage(None, first_only=True):
            batch = self.archive(target, neighbor)
        reference = self.archive(self.document)
        valid_target = self.archive(target)
        result = self.request(
            "compare_designs", items=[{"ref": ref, "sequence": seq}
                                      for ref, seq in ((reference, 1), (batch, 1), (batch, 2), (valid_target, 1))],
            context=_CONTEXT, scoring=_SCORING,
        )["comparison"]["cases"]
        self.assertTrue(all(row["comparability"]["status"] == "comparable" for row in result[1:]))
        self.assertFalse(any(event.get("finding_code") for event in result[1]["events"]))
        self.assertFalse(any(event.get("finding_code") for event in result[2]["events"]))
        event, = [event for event in result[3]["events"] if event.get("finding_code") == ORIGINAL]
        self.assertEqual((event["code"], event["reason"]), (NEEDS_REVIEW, "i2_rws_basis_changed"))

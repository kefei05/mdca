"""离线包不发布选中案例的争议归档比较。"""

from contextlib import ExitStack, contextmanager
from copy import deepcopy
from hashlib import sha256
from http import HTTPStatus
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mdca.audit_loop import AuditLoopError, audit_loop
from mdca.replay import AuditConfig, _publish, audit
from mdca.replay_compare import audit_view
from test_audit_loop import _case
from test_replay_thermal_receipt import _broken_temperature, document


_INVALID = "invalid_thermal_equilibrium"
_VIEW = "audit_view_evidence_conflict"
_RESTRICTED = "archive_evidence_conflict"
_PACKET_CONFLICT = "audit_packet_archive_conflict"
_I1 = "I1_thermal_kcl"


@contextmanager
def archive_effects(*, plugins=("thermal",), report_change=None, view_change=None, manifest_change=None):
    """生成时制造单项矛盾，让工件、清单和会话回执自然绑定。"""
    def audited(*args, **kwargs):
        report = audit(*args, **kwargs)
        if report_change:
            report_change(report)
        return report

    def projected(report):
        view = deepcopy(audit_view(report))
        if view_change:
            view_change(view)
        return view

    def published(directory, manifest):
        if manifest_change:
            manifest_change(manifest)
        return _publish(directory, manifest)

    with ExitStack() as stack:
        stack.enter_context(patch("mdca.audit_loop.AuditConfig", side_effect=lambda purpose: AuditConfig(plugins, purpose)))
        stack.enter_context(patch("mdca.replay.audit", side_effect=audited))
        stack.enter_context(patch("mdca.replay.audit_view", side_effect=projected))
        stack.enter_context(patch("mdca.replay._publish", side_effect=published))
        yield


class AuditPacketArchiveTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "runs"

    def request(self, action, **values):
        data = json.dumps({"action": action, **values}, allow_nan=False).encode("utf-8")
        return audit_loop(self.root, data)

    def archive(self, *documents, **effects):
        with archive_effects(**effects):
            return self.request("run", confirmed=True, design_id="synthetic", version="v1", point_id="op",
                                cases=[_case(doc) for doc in documents])["run"]["ref"]

    def revise(self, ref, *, sequence=1, value="44.039", **effects):
        edit = {"mode": "manual", "value": value, "unit": "C", "method": "measured", "evidence": "SYN-PACKET"}
        revision = {"ref": ref, "sequence": sequence, "reason": "SYN-PACKET", "edits": {"reported.Tw": edit}}
        with archive_effects(**effects):
            preview = self.request("preview_revision", **revision)
            self.assertTrue(preview["ready"], preview["issues"])
            result = self.request("run_revision", **revision, confirmed=True, preview_token=preview["preview_token"])
        return result["run"]["ref"]

    def packet(self, before, after, *, sequence=1):
        return self.request("review_packet", ref=after, source_ref=before, sequence=sequence)

    def assert_refused(self, before, after, sequence=1, *, code=_PACKET_CONFLICT):
        def hashes():
            return {p.relative_to(self.root): sha256(p.read_bytes()).hexdigest()
                    for p in self.root.rglob("*") if p.is_file()}

        saved = hashes()
        with patch("mdca.replay.audit", side_effect=AssertionError("离线包重新审计")), \
                self.assertRaises(AuditLoopError) as failure:
            self.packet(before, after, sequence=sequence)
        self.assertEqual((failure.exception.status, failure.exception.code), (HTTPStatus.CONFLICT, code))
        self.assertEqual(hashes(), saved)

    def test_packet_refuses_missing_required_execution_state_without_rewriting_archive(self):
        before = self.archive(document())
        for node in (None, "Tw"):
            with self.subTest(node=node):
                def omit_status(report):
                    for rows in (report["consistency"]["execution"], report["engineering_audit"]["checks"]):
                        row = next(item for item in rows if item["check"] == _I1)
                        record = row["nodes"][node] if node else row
                        record.pop("status", None)

                if node is None:
                    with self.assertRaises(AuditLoopError) as failure:
                        self.revise(before, report_change=omit_status)
                    self.assertEqual((failure.exception.status, failure.exception.code),
                                     (HTTPStatus.CONFLICT, "audit_archive_mismatch"))
                else:
                    after = self.revise(before, report_change=omit_status)
                    self.assert_refused(before, after, code="audit_archive_mismatch")

    def test_both_pass_still_cannot_export_if_either_thermal_receipt_conflicts(self):
        for side in ("before", "after"):
            with self.subTest(side=side):
                source = {"report_change": _broken_temperature} if side == "before" else {}
                target = {"report_change": _broken_temperature} if side == "after" else {}
                before = self.archive(document(), **source)
                after = self.revise(before, **target)
                compared = self.request("compare", before=before, after=after)["comparison"]
                edge, = compared["entries"]
                self.assertEqual([edge[name]["engineering_status"] for name in ("before", "after")], ["PASS", "PASS"])
                self.assertEqual(edge["engineering_comparability"], _RESTRICTED)
                self.assertIn({"side": side, "code": _INVALID, "path": "/report"}, edge["archive_warnings"])
                self.assert_refused(before, after)
                affected = before if side == "before" else after
                visible = self.request("report", ref=affected, sequence=1)["report"]
                self.assertEqual(visible["temperature"]["rotor_point_C"], 99)

    def test_view_conflict_detected_when_configuration_reason_takes_precedence(self):
        def stale(view):
            view["checks"][_I1]["evidence"]["comparison"]["Tw_model_C"] = 999

        before = self.archive(document(), view_change=stale)
        after = self.revise(before, plugins=())
        compared = self.request("compare", before=before, after=after)
        edge, = compared["comparison"]["entries"]
        self.assertEqual(edge["engineering_comparability"], "configuration_changed")
        self.assertIn({"side": "before", "code": _VIEW, "path": "/checks/" + _I1}, edge["archive_warnings"])
        selected_case, = compared["before"]["cases"]
        self.assertNotIn("archive_warning", selected_case)
        self.assertNotIn("archive_warnings", selected_case)
        self.assert_refused(before, after)

    def test_selected_manifest_conflict_retains_independent_event_in_live_comparison(self):
        def wrong_state(manifest):
            manifest["entries"][0]["engineering_status"] = "BLOCK"

        before = self.archive(document(bad_i1=True))
        after = self.revise(before, manifest_change=wrong_state)
        compared = self.request("compare", before=before, after=after)
        edge, = compared["comparison"]["entries"]
        self.assertEqual(edge["after"]["engineering_status"], "PASS")
        self.assertEqual(compared["after"]["cases"][0]["archive_warnings"], [{"code": _VIEW, "path": "/report"}])
        self.assertIn(("anomaly_resolved", "/checks/" + _I1),
                      [(event["code"], event["path"]) for event in edge["coverage_events"]])
        self.assert_refused(before, after)

    def test_conflict_in_unselected_source_case_does_not_block_clean_revision(self):
        damaged = dict(document(), case_id="SYN-DAMAGED")
        selected = dict(document(), case_id="SYN-SELECTED")

        def break_other(report):
            if report["case_id"] == damaged["case_id"]:
                _broken_temperature(report)

        before = self.archive(damaged, selected, report_change=break_other)
        after = self.revise(before, sequence=2)
        compared = self.request("compare", before=before, after=after)
        edge, = compared["comparison"]["entries"]
        self.assertEqual(compared["before"]["cases"][0]["archive_warning"], _INVALID)
        self.assertEqual(edge["before"]["case_sequence"], 2)
        self.assertNotIn("archive_warnings", edge)
        result = self.packet(before, after, sequence=2)
        self.assertEqual(result["binding"]["sequence"], 2)
        self.assertEqual(result["packet"]["version"], 1)
        self.assertEqual(result["packet"]["comparability"], "comparable")
        self.assert_refused(before, after, sequence=1, code="audit_archive_mismatch")

    def test_conflict_free_configuration_change_keeps_existing_packet_semantics(self):
        before = self.archive(document())
        after = self.revise(before, plugins=())
        compared = self.request("compare", before=before, after=after)
        edge, = compared["comparison"]["entries"]
        self.assertEqual(edge["engineering_comparability"], "configuration_changed")
        self.assertNotIn("archive_warnings", edge)
        packet = self.packet(before, after)["packet"]
        self.assertEqual(packet["version"], 1)
        self.assertEqual(packet["comparability"], "configuration_changed")
        self.assertEqual([packet[side]["state"] for side in ("before", "after")], ["PASS", "PASS"])


if __name__ == "__main__":
    unittest.main()

"""合成归档的热审节点损坏、隔离与补件回执回归。"""

from copy import deepcopy
from http import HTTPStatus
import unittest

import test_audit_loop as loop_tests
from test_audit_packet_archive import archive_effects
from test_design_compare import _CONTEXT, _SCORING, thermal_case


_FIELD = "archive_structure_issues"
_CODE = "audit_archive_structure_unavailable"
_CHECKS = ("I1_thermal_kcl", "I2_implied_resistance")
_COPIES = (("engineering_audit", "checks"), ("consistency", "execution"))


def _temperature_case(case_id, temperature):
    row = thermal_case(case_id, temperature)
    row["params"]["Peddy"]["value"] = 0
    return row


def _change(check_id, mode, copies=_COPIES, case_id="SYN-A"):
    def mutate(report):
        if report["case_id"] != case_id:
            return
        report["engineering_audit"]["checks"] = deepcopy(report["engineering_audit"]["checks"])
        for section, key in copies:
            check = next(row for row in report[section][key] if row["check"] == check_id)
            if mode == "null_node":
                check["nodes"]["Tw"] = None
            elif mode == "non_object_nodes":
                check["nodes"] = ["SYN-PRIVATE-VALUE"]
            elif mode == "missing_declared":
                del check["nodes"]["Tw"]["declared"]
            elif mode == "empty_node":
                check["nodes"]["Tw"] = {}
    return mutate


class ArchiveNodeStructureTests(unittest.TestCase):
    setUp = loop_tests.AuditLoopTests.setUp
    request = loop_tests.AuditLoopTests.request
    start = loop_tests.AuditLoopTests.start

    def call(self, action, **values):
        status, body = self.request({"action": action, **values})
        self.assertEqual(status, HTTPStatus.OK, (action, body))
        return body

    def archive(self, *documents, mutate=None, preflight_failure=False):
        forms = [{"read_error": "invalid_case_utf8"}] if preflight_failure else []
        forms.extend(loop_tests._case(doc) for doc in documents)
        with archive_effects(plugins=(), report_change=mutate):
            return self.start(forms, design_id="synthetic", point_id="op")["ref"]

    def snapshot(self):
        return {path.relative_to(self.root): path.read_bytes()
                for path in self.root.rglob("*") if path.is_file()}

    def edit(self, ref, sequence):
        return {"ref": ref, "sequence": sequence, "reason": "SYN correction",
                "edits": {"reported.Tw": {"mode": "manual", "value": "50.21", "unit": "C",
                                          "method": "measured", "evidence": "SYN-EVIDENCE"}}}

    def assert_issue(self, rows, check, *, node="Tw", sources=2):
        issue, = rows
        self.assertEqual((issue["code"], issue["check_id"], issue.get("node")), (_CODE, check, node))
        suffix = "/nodes" + ("/" + node if node else "")
        self.assertEqual(issue["path"], f"/checks/{check}{suffix}")
        self.assertEqual(len(issue["sources"]), sources)
        for source in issue["sources"]:
            self.assertRegex(source, r"^/(engineering_audit/checks|consistency/execution)/[0-9]+" + suffix + "$")

    def test_unpaired_and_matched_bad_case_cannot_infer_coverage(self):
        a, b = _temperature_case("SYN-A", 50.19), _temperature_case("SYN-B", 50.2)
        revised_b = _temperature_case("SYN-B", 50.22)
        only_b, both = self.archive(revised_b), self.archive(a, revised_b)
        for check in _CHECKS:
            with self.subTest(check=check):
                old = self.archive(a, b, mutate=_change(check, "null_node"))
                original = self.snapshot()
                opened = self.call("open", ref=old)["run"]
                raw = self.call("report", ref=old, sequence=1)
                text = self.call("report", ref=old, sequence=1, report_format="json_text")
                self.assert_issue(opened["cases"][0][_FIELD], check)
                self.assertEqual(raw[_FIELD], opened["cases"][0][_FIELD])
                self.assertEqual(text[_FIELD], raw[_FIELD])
                self.assertEqual(opened["cases"][0]["engineering_status"], "PASS")
                for before, after, side in ((old, only_b, "before"), (only_b, old, "after"),
                                            (old, both, "before"), (both, old, "after")):
                    result = self.call("compare", before=before, after=after)["comparison"]
                    self.assertFalse(result["comparable"])
                    bad, = (entry for entry in result["entries"] if entry["comparison"] == "unavailable")
                    self.assertEqual(bad["engineering_comparability"], "context_unavailable")
                    self.assertEqual((bad["changes"], bad["coverage_events"]), ([], []))
                    trace = bad[side][0] if isinstance(bad[side], list) else bad[side]
                    self.assertEqual((trace["case_sequence"], trace["case_id"]), (1, "SYN-A"))
                    self.assert_issue(trace[_FIELD], check)
                    healthy, = (entry for entry in result["entries"] if entry is not bad)
                    self.assertEqual(healthy["engineering_comparability"], "comparable")
                    self.assertEqual(healthy["after"]["case_id"], "SYN-B")
                self.assertEqual(self.snapshot(), original)

    def test_healthy_revision_is_published_once_and_packet_is_readable(self):
        a, b = _temperature_case("SYN-A", 50.19), _temperature_case("SYN-B", 50.2)
        for index, check in enumerate(_CHECKS, 1):
            with self.subTest(check=check):
                documents = (a, b) if index == 1 else (b, a)
                old = self.archive(*documents, mutate=_change(check, "null_node"), preflight_failure=True)
                original = self.snapshot()
                run_dirs = set(self.root.iterdir())
                sequence = 4 - index
                edit = self.edit(old, sequence)
                preview = self.call("preview_revision", **edit)
                confirmation = {**edit, "confirmed": True, "preview_token": preview["preview_token"]}
                result = self.call("run_revision", **confirmation)
                published = self.snapshot()
                self.assertEqual(len(set(self.root.iterdir()) - run_dirs), 1)
                self.assertEqual(self.call("run_revision", **confirmation), result)
                new = result["run"]["ref"]
                self.assertTrue(result["comparison"]["comparable"])
                pair, = result["comparison"]["entries"]
                self.assertEqual(pair["before"]["case_sequence"], sequence)
                self.assertEqual(pair["before"]["sequence"], sequence - 1)
                self.assertEqual(self.call("open", ref=new)["run"]["ref"], new)
                report = self.call("report", ref=new, sequence=1)["report"]
                self.assertEqual(report["engineering_audit"]["original_input"]["reported"]["Tw"], 50.21)
                comparison = self.call("compare", before=old, after=new)["comparison"]
                self.assertEqual(comparison, result["comparison"])
                packet = self.call("review_packet", ref=new, source_ref=old, sequence=sequence)["packet"]
                self.assertEqual(packet["after"]["state"], "PASS")
                self.assertEqual({path: published[path] for path in original}, original)
                self.assertEqual(self.snapshot(), published)

    def test_bad_selected_revision_is_rejected_with_bounded_source_before_write(self):
        check = _CHECKS[1]
        original = self.archive(_temperature_case("SYN-A", 50.19),
                                mutate=_change(check, "non_object_nodes", _COPIES[:1]))
        saved = self.snapshot()
        edit = self.edit(original, 1)
        for action, values in (("revision", {"ref": original, "sequence": 1}), ("preview_revision", edit),
                               ("run_revision", {**edit, "confirmed": True, "preview_token": "stale"})):
            with self.subTest(action=action):
                status, body = self.request({"action": action, **values})
                self.assertEqual((status, body["error"]), (HTTPStatus.CONFLICT, _CODE))
                self.assertEqual(body["details"]["sequence"], 1)
                self.assertEqual(body["details"]["side"], "before")
                issues = body["details"][_FIELD]
                self.assert_issue(issues, check, node=None, sources=1)
                self.assertTrue(issues[0]["sources"][0].startswith("/engineering_audit/checks/"))
                self.assertNotIn("SYN-PRIVATE-VALUE", str(body))
        self.assertEqual(self.snapshot(), saved)

    def test_packet_rejects_bad_bound_after_side_and_keeps_execution_conflict_priority(self):
        original = self.archive(_temperature_case("SYN-A", 50.19))
        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                def mutate(report):
                    _change(_CHECKS[1], "null_node", _COPIES[:1])(report)
                    if explicit:
                        report["consistency"]["checks_run"] = []

                edit = self.edit(original, 1)
                preview = self.call("preview_revision", **edit)
                with archive_effects(plugins=(), report_change=mutate):
                    result = self.call("run_revision", **edit, confirmed=True, preview_token=preview["preview_token"])
                pair, = result["comparison"]["entries"]
                expected = "needs_review" if explicit else "unavailable"
                self.assertEqual(pair["comparison"], expected)
                self.assertEqual(pair["coverage_events"], [])
                self.assert_issue(pair["after"][_FIELD], _CHECKS[1], sources=1)
                saved = self.snapshot()
                status, body = self.request({"action": "review_packet", "ref": result["run"]["ref"],
                                             "source_ref": original, "sequence": 1})
                code = "audit_packet_archive_conflict" if explicit else _CODE
                self.assertEqual((status, body.get("error")), (HTTPStatus.CONFLICT, code))
                self.assertEqual((body["details"]["sequence"], body["details"]["side"]), (1, "after"))
                self.assert_issue(body["details"][_FIELD], _CHECKS[1], sources=1)
                self.assertEqual(self.snapshot(), saved)

    def test_design_comparison_keeps_healthy_peer_scores_and_bad_baseline_unusable(self):
        docs = (_temperature_case("SYN-A", 50.19), _temperature_case("SYN-B", 50.2),
                _temperature_case("SYN-C", 50.21))
        ref = self.archive(*docs, mutate=_change(_CHECKS[0], "null_node"))

        def compare(*sequences):
            return self.call("compare_designs", items=[{"ref": ref, "sequence": seq} for seq in sequences],
                             context=_CONTEXT, scoring=_SCORING)["comparison"]["cases"]

        clean = compare(2, 3)
        with_bad = compare(2, 3, 1)
        self.assertEqual(with_bad[:2], clean)
        self.assertEqual([row["score"]["status"] for row in clean], ["scored", "scored"])
        self.assert_issue(with_bad[2][_FIELD], _CHECKS[0])
        self.assertEqual(with_bad[2]["engineering_status"], "PASS")
        for row in (with_bad[2], *compare(1, 2, 3)):
            self.assertIn(_CODE, {reason["code"] for reason in row["comparability"]["reasons"]})
            self.assertEqual(row["events"], [])
            self.assertFalse(any(value is not None for value in row["deltas"].values()))
            self.assertEqual(row["score"]["status"], "paused")

    def test_legacy_empty_node_and_missing_declared_are_not_structure_damage(self):
        a = _temperature_case("SYN-A", 50.19)
        for mode in ("empty_node", "missing_declared"):
            with self.subTest(mode=mode):
                ref = self.archive(a, mutate=_change(_CHECKS[0], mode))
                self.assertNotIn(_FIELD, self.call("open", ref=ref)["run"]["cases"][0])
                self.assertNotIn(_FIELD, self.call("report", ref=ref, sequence=1))
                self.assertTrue(self.call("revision", ref=ref, sequence=1)["can_revise"])
                self.assertTrue(self.call("preview_revision", **self.edit(ref, 1))["ready"])

    def test_compatibility_copy_damage_is_diagnostic_only(self):
        a, b = _temperature_case("SYN-A", 50.19), _temperature_case("SYN-B", 50.2)
        clean = self.archive(a, b)
        old = self.archive(a, b, mutate=_change(_CHECKS[1], "non_object_nodes", _COPIES[1:]))
        original = self.call("report", ref=old, sequence=1)
        self.assert_issue(original[_FIELD], _CHECKS[1], node=None, sources=1)
        self.assertTrue(original[_FIELD][0]["sources"][0].startswith("/consistency/execution/"))

        def compare(ref):
            return self.call("compare_designs", items=[{"ref": ref, "sequence": seq} for seq in (1, 2)],
                             context=_CONTEXT, scoring=_SCORING)["comparison"]["cases"]

        for fresh, legacy in zip(compare(clean), compare(old)):
            for key in ("comparability", "score", "deltas", "events"):
                self.assertEqual(legacy[key], fresh[key])
        fresh_packet = None
        for ref in (clean, old):
            edit = self.edit(ref, 1)
            preview = self.call("preview_revision", **edit)
            result = self.call("run_revision", **edit, confirmed=True, preview_token=preview["preview_token"])
            packet = self.call("review_packet", ref=result["run"]["ref"], source_ref=ref, sequence=1)["packet"]
            if fresh_packet is None:
                fresh_packet = packet
            else:
                self.assertEqual(packet, fresh_packet)


if __name__ == "__main__":
    unittest.main()

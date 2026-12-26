"""P4.2 合成案例、回执绑定和覆盖回归。"""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mdca.audit_loop import AuditLoopError, audit_loop
from verification_cases import cases


def _manual(value, unit):
    return {"mode": "manual", "value": value, "unit": unit,
            "method": "measured", "evidence": "SYN-REV-001"}


class AuditRevisionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "audit"
        self.data = {case["id"]: case["input"] for case in cases()}

    def request(self, action, **values):
        return audit_loop(self.root, json.dumps({"action": action, **values}).encode())

    def archive(self, *ids):
        inputs = []
        for name in ids:
            text = json.dumps(self.data[name])
            inputs.append({"text": text, "sha256": sha256(text.encode()).hexdigest()})
        return self.request("run", confirmed=True, design_id="SYN", version="v1",
                            point_id="steady", cases=inputs)["run"]["ref"]

    def revision(self, ref, sequence, edits):
        values = {"ref": ref, "sequence": sequence, "reason": "SYN verified correction", "edits": edits}
        preview = self.request("preview_revision", **values)
        self.assertTrue(preview["ready"], preview["issues"])
        return {**values, "confirmed": True, "preview_token": preview["preview_token"]}

    def test_t10_and_t12_with_old_bytes_and_coverage(self):
        old = self.archive("T04", "T10", "T11", "T12")
        folder = self.root / old["run_id"]
        original = {file.name: file.read_bytes() for file in folder.iterdir()}
        t10 = self.request("revision", ref=old, sequence=2)
        self.assertEqual(t10["status"], "INCOMPLETE")
        tw = next(row for row in t10["rows"] if row["field"] == "reported.Tw")
        self.assertEqual((tw["state"], tw["value"]), ("missing", None))
        payload = self.revision(old, 2, {"reported.Tw": _manual("70", "C")})
        result = self.request("run_revision", **payload)
        self.assertEqual(self.request("run_revision", **payload)["run"]["ref"], result["run"]["ref"])
        self.assertEqual(result["run"]["cases"][0]["engineering_status"], "BLOCK")
        self.assertEqual(result["source"]["sequence"], 2)
        self.assertEqual(sum(result["comparison"]["counts"].values()), 1)
        self.assertEqual(len(result["comparison"]["entries"]), 1)
        comparison = result["comparison"]["entries"][0]
        self.assertEqual(sum(event["code"] == "coverage_gained" for event in comparison["coverage_events"]), 2)
        t12 = self.request("revision", ref=old, sequence=4)
        cu = next(row for row in t12["rows"] if row["field"] == "params.Pcu")
        self.assertEqual((cu["state"], cu["value"], cu["unit"], cu["target_unit"]),
                         ("rejected", 10, "kW", "W"))
        fixed = self.request("run_revision", **self.revision(old, 4, {"params.Pcu": _manual("10", "W")}))
        self.assertEqual(fixed["changes"][0]["after"]["value"], 10)
        row = fixed["comparison"]["entries"][0]
        self.assertEqual(row["engineering_comparability"], "measurement_basis_changed")
        self.assertEqual(sum(event["code"] == "coverage_gained" for event in row["coverage_events"]), 2)
        self.assertFalse(any(event["code"] == "anomaly_resolved" for event in row["coverage_events"]))
        self.assertEqual({file.name: file.read_bytes() for file in folder.iterdir()}, original)

    def test_t04_and_t11(self):
        old = self.archive("T04", "T11")
        t04 = self.request("revision", ref=old, sequence=1)
        self.assertEqual({row["fingerprint"] for row in t04["candidates"]},
                         {"kcl_missing_peddy", "unconverged_cold"})
        self.assertEqual(t04["events"].count("I1_kcl_violation"), 1)
        t11 = self.request("revision", ref=old, sequence=2)
        self.assertEqual(t11["status"], "BLOCK")
        self.assertEqual([row["status"] for row in t11["checks"]], ["PARTIAL", "EXECUTED"])
        self.assertNotIn("Tw_residual_K", t11["checks"][0]["evidence"])
        payload = self.revision(old, 1, {"reported.Tw": {"mode": "remove", "evidence": "SYN-NO-TW"}})
        result = self.request("run_revision", **payload)
        events = {event["code"] for event in result["comparison"]["entries"][0]["coverage_events"]}
        self.assertIn("coverage_lost", events)
        self.assertNotIn("anomaly_resolved", events)

    def test_revision_and_existing_receipt_expose_public_comparison_paths(self):
        old = self.archive("T12")
        payload = self.revision(old, 1, {"params.Pcu": _manual("10", "W")})
        initial = self.request("run_revision", **payload)
        repeated = self.request("run_revision", **payload)
        self.assertEqual(initial, repeated)
        row, = initial["comparison"]["entries"]
        self.assertEqual(row["engineering_comparability"], "measurement_basis_changed")
        self.assertEqual(row["comparability_paths"], ["/params/Pcu/unit"])

    def test_verified_parameter_requires_fresh_decision_and_evidence(self):
        prior = self.data["T04"]["params"]["Pcu"]
        prior.update(verified=True, conservatism="conservative")
        old = self.archive("T04")
        # 数值不变、仅改来源和方法也需要重申验证状态。
        edit = _manual("10", "W")
        payload = {"ref": old, "sequence": 1, "reason": "SYN correction", "edits": {"params.Pcu": edit}}
        for extra, expected in (({}, "verification_required"), ({"verified": 1}, "invalid_record"),
                                ({"verified": "true"}, "invalid_record"), ({"verified": None}, "invalid_record"),
                                ({"verified": True, "evidence": prior["source"]}, "new_evidence_required"),
                                ({"verified": False, "evidence": prior["source"]}, "new_evidence_required")):
            with self.subTest(extra=extra):
                preview = self.request("preview_revision", **{**payload, "edits": {"params.Pcu": {**edit, **extra}}})
                self.assertFalse(preview["ready"])
                self.assertEqual(preview["issues"], [{"field": "params.Pcu", "code": expected}])
                self.assertNotIn("preview_token", preview)

        for verified in (True, False):
            with self.subTest(verified=verified):
                updated = {**edit, "verified": verified}
                confirmation = self.revision(old, 1, {"params.Pcu": updated})
                with self.assertRaisesRegex(AuditLoopError, "audit_revision_preview_mismatch"):
                    self.request("run_revision", **{**confirmation, "edits": {
                        "params.Pcu": {**updated, "verified": not verified}}})
                result = self.request("run_revision", **confirmation)
                change, = result["changes"]
                self.assertEqual(change["after"]["evidence"], updated)
                self.assertIs(change["after"]["raw"]["verified"], verified)
                self.assertEqual(change["before"]["raw"]["conservatism"], "conservative")
                self.assertEqual(change["after"]["raw"].get("conservatism"),
                                 "conservative" if verified else None)
                new = result["run"]["ref"]
                report = self.request("report", ref=new, sequence=1)["report"]
                archived = report["engineering_audit"]["original_input"]["params"]["Pcu"]
                self.assertEqual(archived, change["after"]["raw"])
                findings = {issue["code"] for issue in report["validation"]["issues"]}
                self.assertEqual("V2_unverified" in findings, not verified)
                packet = self.request("review_packet", source_ref=old, ref=new, sequence=1)["packet"]
                self.assertEqual([row["field"] for row in packet["changes"]], ["params.Pcu"])

    def test_verified_edit_checks_evidence_identity_without_rewriting_originals(self):
        document = self.data["T04"]
        document["params"]["Pcu"].update(verified=True, source="SYN-A  ")
        document["audit_draft"] = {"fields": {"params.Pcu": {"evidence": "SYN B"}}}
        old = self.archive("T04")
        fields = {"ref": old, "sequence": 1, "reason": "SYN correction"}
        for verified in (True, False):
            for evidence in ("SYN-A", "  SYN-A ", "SYN-A\u200b", "\u2060 SYN B ", "SYN\u200b B"):
                with self.subTest(verified=verified, evidence=evidence):
                    edit = {**_manual("12", "W"), "verified": verified, "evidence": evidence}
                    preview = self.request("preview_revision", **fields, edits={"params.Pcu": edit})
                    self.assertEqual(preview["issues"], [{"field": "params.Pcu", "code": "new_evidence_required"}])
                    self.assertNotIn("preview_token", preview)

        for evidence in ("syn-A", "SYN.A", "SYN  B", "  SYN-C  "):
            with self.subTest(evidence=evidence):
                edit = {**_manual("12", "W"), "verified": True, "evidence": evidence}
                preview = self.request("preview_revision", **fields, edits={"params.Pcu": edit})
                self.assertTrue(preview["ready"], preview["issues"])
                change, = preview["changes"]
                self.assertEqual(change["before"]["raw"]["source"], "SYN-A  ")
                self.assertEqual(change["before"]["evidence"]["evidence"], "SYN B")
                self.assertEqual(change["after"]["raw"]["source"], evidence)
                self.assertEqual(change["after"]["evidence"]["evidence"], evidence)

        document["params"]["Pcu"]["source"] = None
        document["audit_draft"]["fields"]["params.Pcu"]["evidence"] = 5
        other = self.archive("T04")
        edit = {**_manual("12", "W"), "verified": False}
        preview = self.request("preview_revision", **{**fields, "ref": other}, edits={"params.Pcu": edit})
        self.assertTrue(preview["ready"], preview["issues"])

    def test_verified_edit_cannot_promote_other_inputs(self):
        self.data["T04"]["params"]["Pcu"]["verified"] = False
        old = self.archive("T04")
        for path, value, unit in (("params.Pcu", "10", "W"), ("params.Pfe", "1", "W"),
                                  ("reported.Tw", "50", "C")):
            with self.subTest(path=path):
                result = self.request("preview_revision", ref=old, sequence=1, reason="SYN correction",
                                      edits={path: {**_manual(value, unit), "verified": True}})
                self.assertFalse(result["ready"])
                self.assertEqual(result["issues"], [{"field": path, "code": "invalid_record"}])

    def test_legacy_verified_revision_without_decision_still_rebuilds(self):
        from mdca.audit_revision import _prepare

        self.data["T04"]["params"]["Pcu"].update(verified=True, conservatism="conservative")
        old = self.archive("T04")
        with patch("mdca.audit_revision._prepare", side_effect=lambda *args: _prepare(*args, archived=True)):
            confirmation = self.revision(old, 1, {"params.Pcu": _manual("12", "W")})
            result = self.request("run_revision", **confirmation)
        change, = result["changes"]
        self.assertNotIn("verified", change["after"]["evidence"])
        self.assertIs(change["after"]["raw"]["verified"], True)
        packet = self.request("review_packet", source_ref=old, ref=result["run"]["ref"], sequence=1)["packet"]
        self.assertEqual([row["field"] for row in packet["changes"]], ["params.Pcu"])

    def test_old_confirmation_and_tampering(self):
        old = self.archive("T10")
        payload = self.revision(old, 1, {"reported.Tw": _manual("70", "C")})
        current = self.revision(old, 1, {"reported.Tw": _manual("71", "C")})
        with self.assertRaisesRegex(AuditLoopError, "audit_revision_preview_mismatch"):
            self.request("run_revision", **payload)
        with self.assertRaisesRegex(AuditLoopError, "audit_confirmation_required"):
            self.request("run_revision", **{**current, "confirmed": False})
        with patch("mdca.audit_revision.monotonic", return_value=float("inf")):
            with self.assertRaisesRegex(AuditLoopError, "audit_revision_preview_mismatch"):
                self.request("run_revision", **current)
        with self.assertRaisesRegex(AuditLoopError, "audit_archive_mismatch"):
            self.request("revision", sequence=1, ref={**old, "sha256": "0" * 64})

    def test_unknown_fields_preserved_and_alternate_declaration_paused(self):
        self.data["T04"]["params"]["Pcu"]["custom"] = {"label": "keep"}
        self.data["T10"]["_ai_reported"] = {"Tw": 50}
        old = self.archive("T04", "T10")
        changed = self.request("run_revision", **self.revision(old, 1, {"params.Pcu": _manual("11", "W")}))
        self.assertEqual(changed["changes"][0]["after"]["raw"]["custom"], {"label": "keep"})
        result = self.request("preview_revision", ref=old, sequence=2, reason="SYN reason",
                              edits={"reported.Tw": _manual("70", "C")})
        self.assertFalse(result["ready"])
        self.assertEqual(result["issues"][0]["code"], "field_not_editable")

    def test_t04_weakened_basis_and_verified_repair(self):
        old = self.archive("T04")
        outcomes = (
            ({"reported.Tw_unc": _manual("5", "K")}, "anomaly_resolution_needs_review"),
            ({"params.Peddy": {"mode": "remove", "evidence": "SYN-OMIT"}}, "anomaly_resolution_needs_review"),
            ({"reported.Tw": _manual("53.333", "C"),
              "params.Pcu": {**_manual("10", "W"), "convergence": "not_converged"}},
             "anomaly_resolution_needs_review"),
            ({"reported.Tw": _manual("53.333", "C")}, "anomaly_resolved"),
        )
        for edits, expected in outcomes:
            with self.subTest(edits=edits):
                payload = self.revision(old, 1, edits)
                result = self.request("run_revision", **payload)
                events = result["comparison"]["entries"][0]["coverage_events"]
                self.assertIn(expected, {event["code"] for event in events})

    def test_revised_cases_still_compare_as_designs(self):
        from test_design_compare import _CONTEXT, _SCORING

        items = []
        for value in ("53.333", "53.4"):
            old = self.archive("T10")
            result = self.request("run_revision", **self.revision(old, 1, {"reported.Tw": _manual(value, "C")}))
            items.append({"ref": result["run"]["ref"], "sequence": 1})
        comparison = self.request("compare_designs", items=items, context=_CONTEXT, scoring=_SCORING)
        self.assertEqual(comparison["comparison"]["cases"][1]["comparability"]["status"], "comparable")

    def test_conflicting_draft_identity_blocks_edits(self):
        self.data["T04"]["audit_draft"] = {"identity": {"point_id": "other"}, "fields": {}}
        old = self.archive("T04")
        self.assertFalse(self.request("revision", ref=old, sequence=1)["can_revise"])
        preview = self.request("preview_revision", ref=old, sequence=1, reason="SYN repair",
                               edits={"reported.Tw": _manual("53.333", "C")})
        self.assertFalse(preview["ready"])

    def test_retained_unverified_or_unconverged_basis_needs_review(self):
        for flags in ({"palette": {"method": "analytic", "convergence": "not_converged"}},
                      {"verified": False, "conservatism": "conservative"}):
            with self.subTest(flags=flags):
                case = next(case["input"] for case in cases() if case["id"] == "T04")
                self.data["T04"] = case
                case["params"]["Pcu"].update(flags)
                old = self.archive("T04")
                payload = self.revision(old, 1, {"reported.Tw": _manual("53.333", "C")})
                result = self.request("run_revision", **payload)
                self.assertEqual(result["run"]["cases"][0]["engineering_status"], "PASS")
                events = {event["code"] for event in result["comparison"]["entries"][0]["coverage_events"]}
                self.assertIn("anomaly_resolution_needs_review", events)
                self.assertNotIn("anomaly_resolved", events)

    def test_withdrawn_optional_nodes_are_coverage_loss(self):
        for node in ("Ts", "Tr"):
            with self.subTest(node=node):
                case = next(case["input"] for case in cases() if case["id"] == "T01")
                self.data["T01"] = case
                case["reported"][node] = 70
                if node == "Tr":
                    case["params"]["Rrs"] = {"value": 1.5, "unit": "K/W"}
                old = self.archive("T01")
                payload = self.revision(old, 1, {"reported." + node: {"mode": "remove", "evidence": "SYN-RETRACT"}})
                result = self.request("run_revision", **payload)
                events = result["comparison"]["entries"][0]["coverage_events"]
                self.assertTrue(any(event["code"] == "coverage_lost" and event["path"].endswith("/" + node)
                                    for event in events))
                self.assertFalse(any(event["code"] in ("coverage_gained", "anomaly_resolved") for event in events))

    def test_rrs_can_be_added_and_reported_temperature_method_change_needs_review(self):
        self.data["T01"]["reported"]["Tr"] = 70
        old = self.archive("T01")
        catalog = self.request("revision", ref=old, sequence=1)
        rrs = next(row for row in catalog["rows"] if row["field"] == "params.Rrs")
        self.assertEqual((rrs["state"], rrs["target_unit"], rrs["editable"]), ("missing", "K/W", True))
        self.assertTrue(rrs["required"])
        self.assertTrue(any(item["check_id"] == "I1_thermal_kcl" and item.get("node") == "Tr"
                            and item["missing"] for item in rrs["reasons"]))
        self.revision(old, 1, {"params.Rrs": _manual("1.5", "K/W")})

        self.data["T04"]["audit_draft"] = {"fields": {"reported.Tw": _manual("50", "C")}}
        old = self.archive("T04")
        payload = self.revision(old, 1, {"reported.Tw": {**_manual("53.333", "C"), "method": "fem_transient",
                                                       "evidence": "SYN-TRANSIENT-001"}})
        result = self.request("run_revision", **payload)
        events = {event["code"] for event in result["comparison"]["entries"][0]["coverage_events"]}
        self.assertIn("anomaly_resolution_needs_review", events)
        self.assertNotIn("anomaly_resolved", events)

    def test_revision_reports_newly_executed_rotor_node_with_or_without_parent_gain(self):
        from test_replay import thermal_case

        path = "/checks/I1_thermal_kcl"
        for stator_reported in (False, True):
            with self.subTest(stator_reported=stator_reported):
                document = thermal_case()
                document["reported"]["Tr"] = 49.1666666667
                if stator_reported:
                    document["reported"]["Ts"] = 47.66666666667
                self.data["rotor"] = document
                old = self.archive("rotor")
                payload = self.revision(old, 1, {"params.Rrs": _manual("1", "K/W")})
                result = self.request("run_revision", **payload)
                new = result["run"]["ref"]
                statuses = []
                for ref in (old, new):
                    report = self.request("report", ref=ref, sequence=1)["report"]
                    check = next(row for row in report["engineering_audit"]["checks"] if row["check"] == "I1_thermal_kcl")
                    statuses.append((check["status"], check["nodes"]["Tr"]["status"]))
                self.assertEqual(statuses, [("PARTIAL", "SKIPPED"),
                                            ("PARTIAL" if stator_reported else "EXECUTED", "EXECUTED")])
                entry, = result["comparison"]["entries"]
                self.assertEqual(entry["engineering_comparability"], "comparable")
                expected = [] if stator_reported else [
                    {"code": "coverage_gained", "path": path, "before": "PARTIAL", "after": "EXECUTED"},
                ]
                expected.append({"code": "coverage_gained", "path": path + "/nodes/Tr",
                                 "before": "SKIPPED", "after": "EXECUTED"})
                self.assertEqual(entry["coverage_events"], expected)
                packet = self.request("review_packet", source_ref=old, ref=new, sequence=1)["packet"]
                self.assertEqual(packet["events"], [
                    {"code": "coverage_gained", "check_id": "I1_thermal_kcl",
                     "node": event["path"].split("/")[-1] if "/nodes/" in event["path"] else None, "reason": None}
                    for event in expected
                ])

    def test_rotor_node_gain_is_suppressed_when_prior_coverage_is_lost(self):
        from test_replay import thermal_case

        document = thermal_case()
        document["reported"]["Tr"] = 49.1666666667
        self.data["rotor"] = document
        old = self.archive("rotor")
        result = self.request("run_revision", **self.revision(old, 1, {
            "params.Rrs": _manual("1", "K/W"),
            "reported.Tw": {"mode": "remove", "evidence": "SYN-WITHDRAW-TW"},
        }))
        new = result["run"]["ref"]
        report = self.request("report", ref=new, sequence=1)["report"]
        check = next(row for row in report["engineering_audit"]["checks"] if row["check"] == "I1_thermal_kcl")
        self.assertEqual(check["nodes"]["Tr"]["status"], "EXECUTED")
        entry, = result["comparison"]["entries"]
        self.assertTrue(any(event["code"] == "coverage_lost" and event["path"] == "/checks/I1_thermal_kcl/nodes/Tw"
                            for event in entry["coverage_events"]))
        self.assertFalse(any(event["code"] in ("coverage_gained", "anomaly_resolved")
                             for event in entry["coverage_events"]))

    def test_rotor_node_gain_requires_prior_declaration_and_bound_comparable_round(self):
        from test_replay import thermal_case

        document = thermal_case()
        self.data["rotor"] = document
        before = self.archive("rotor")
        result = self.request("run_revision", **self.revision(before, 1, {
            "params.Rrs": _manual("1", "K/W"),
            "reported.Tr": _manual("49.1666666667", "C"),
        }))
        entry, = result["comparison"]["entries"]
        self.assertEqual(entry["engineering_comparability"], "comparable")
        self.assertFalse(any(event["code"] == "coverage_gained" for event in entry["coverage_events"]))

        document["reported"]["Tr"] = 49.1666666667
        before = self.archive("rotor")
        result = self.request("run_revision", **self.revision(before, 1, {"params.Rrs": _manual("1", "K/W")}))
        after = result["run"]["ref"]
        text = json.dumps(document)
        for point, expected in (("steady", "comparable"), ("other", "operating_context_changed")):
            with self.subTest(point=point):
                unrelated = self.request("run", confirmed=True, design_id="SYN", version="v1",
                                         point_id=point, cases=[{"text": text, "sha256": sha256(text.encode()).hexdigest()}])
                comparison = self.request("compare", before=unrelated["run"]["ref"], after=after)
                entry, = comparison["comparison"]["entries"]
                self.assertEqual(entry["engineering_comparability"], expected)
                self.assertFalse(any(event["code"] == "coverage_gained" and "/nodes/" in event["path"]
                                     for event in entry["coverage_events"]))

    def test_revision_comparison_respects_declared_operating_context(self):
        for field, before, after in (("cooling", "air", "water"), ("speed_rpm", 1000, 3000),
                                     ("torque_Nm", 2, 3), ("steady", True, False)):
            with self.subTest(field=field):
                document = next(item["input"] for item in cases() if item["id"] == "T04")
                self.data["T04"] = document
                document[field] = before
                first = self.archive("T04")
                document[field] = after
                source = self.archive("T04")
                args = self.revision(source, 1, {"reported.Tw": _manual("53.333", "C")})
                result = self.request("run_revision", **args)
                target = result["run"]["ref"]
                comparison = self.request("compare", before=first, after=target)["comparison"]
                entry, = comparison["entries"]
                self.assertEqual(entry["engineering_comparability"], "operating_context_changed")
                self.assertIn("/" + field, entry["comparability_paths"])
                self.assertFalse(any(event["code"] == "anomaly_resolved" for event in entry["coverage_events"]))
                direct, = result["comparison"]["entries"]
                if field != "steady":
                    self.assertEqual(direct["engineering_comparability"], "comparable")
                    self.assertTrue(any(event["code"] == "anomaly_resolved" for event in direct["coverage_events"]))
                self.assertNotIn(field, result["source"]["operating_condition"])
                self.assertIn("packet", self.request("review_packet", source_ref=source, ref=target, sequence=1))

    def test_revision_packet_cannot_resolve_findings_with_conflicting_context(self):
        for claims, paths in (
            ({"cooling": "water", "meta": {"cooling": "air"}}, ["/cooling", "/meta/cooling"]),
            ({"n_rpm": 1000, "speed_rpm": 3000}, ["/n_rpm", "/speed_rpm"]),
        ):
            with self.subTest(claims=claims):
                self.data["T04"] = {**next(item["input"] for item in cases() if item["id"] == "T04"), **claims}
                old = self.archive("T04")
                result = self.request("run_revision", **self.revision(old, 1, {"reported.Tw": _manual("53.333", "C")}))
                entry, = result["comparison"]["entries"]
                self.assertEqual(entry["engineering_comparability"], "operating_context_changed")
                self.assertEqual(entry["comparability_paths"], paths)
                self.assertFalse(any(event["code"] == "anomaly_resolved" for event in entry["coverage_events"]))
                packet = self.request("review_packet", source_ref=old, ref=result["run"]["ref"], sequence=1)["packet"]
                self.assertEqual(packet["comparability"], "operating_context_changed")
                self.assertFalse(any(event["code"] == "anomaly_resolved" for event in packet["events"]))

    def test_revision_comparison_handles_withdrawn_invalid_and_equivalent_context(self):
        for initial, revised, expected, path in (
            ({"cooling": "air"}, {}, "context_unavailable", "/cooling"),
            ({"speed_rpm": 1000}, {}, "context_unavailable", "/speed_rpm"),
            ({"speed_rpm": 1000}, {"speed_rpm": {"value": 1000, "unit": "Hz"}},
             "context_unavailable", "/speed_rpm"),
            ({"meta": {"speed_rpm": 1000}}, {"meta": {"speed_rpm": 3000}},
             "operating_context_changed", "/meta/speed_rpm"),
            ({"speed_rpm": 1000}, {"n_rpm": {"value": 1000, "unit": "rpm"}}, "comparable", None),
        ):
            with self.subTest(initial=initial, revised=revised):
                original = next(item["input"] for item in cases() if item["id"] == "T04")
                self.data["T04"] = {**original, **initial}
                first = self.archive("T04")
                self.data["T04"] = {**original, **revised}
                source = self.archive("T04")
                result = self.request("run_revision", **self.revision(source, 1, {"reported.Tw": _manual("53.333", "C")}))
                response = self.request("compare", before=first, after=result["run"]["ref"])
                entry, = response["comparison"]["entries"]
                self.assertEqual(entry["engineering_comparability"], expected)
                self.assertEqual(entry.get("comparability_paths", []), [path] if path else [])
                self.assertEqual(any(event["code"] == "anomaly_resolved" for event in entry["coverage_events"]),
                                 expected == "comparable")

    def test_revision_packet_respects_conflicting_temperature_types(self):
        for claims, path in (({"temperature_type": "hotspot"}, "/temperature_type"),
                             ({"meta": {"temperature_type": "hotspot"}}, "/meta/temperature_type")):
            with self.subTest(path=path):
                self.data["T04"] = {**next(item["input"] for item in cases() if item["id"] == "T04"), **claims}
                old = self.archive("T04")
                result = self.request("run_revision", **self.revision(old, 1, {"reported.Tw": _manual("53.333", "C")}))
                entry, = result["comparison"]["entries"]
                self.assertEqual(entry["engineering_comparability"], "operating_context_changed")
                self.assertEqual(entry["comparability_paths"], sorted(["/limits/temperature_type", path]))
                self.assertFalse(any(event["code"] == "anomaly_resolved" for event in entry["coverage_events"]))
                packet = self.request("review_packet", source_ref=old, ref=result["run"]["ref"], sequence=1)["packet"]
                self.assertEqual(packet["comparability"], "operating_context_changed")
                self.assertFalse(any(event["code"] == "anomaly_resolved" for event in packet["events"]))

    def test_comparison_rejects_conflicting_point_identity_and_unitless_speed_alias(self):
        original = next(item["input"] for item in cases() if item["id"] == "T04")
        for before, after, classification, paths in (
            ({"point_id": "steady", "meta": {"point_id": "other", "operating_point_id": "third"}},
             {"point_id": "steady", "meta": {"point_id": "other", "operating_point_id": "third"}},
             "operating_context_changed", ["/meta/operating_point_id", "/meta/point_id", "/point_id"]),
            ({"meta": {"temperature_type": "mean"}}, {"meta": {"temperature_type": "hotspot"}},
             "operating_context_changed", ["/limits/temperature_type", "/meta/temperature_type"]),
            ({"params": {**original["params"], "speed_rpm": {"value": 1000}}},
             {"params": {**original["params"], "speed_rpm": {"value": 3000}}},
             "context_unavailable", ["/params/speed_rpm/value"]),
            ({}, {"meta": {"point_id": "steady", "operating_point_id": "steady"}},
             "comparable", []),
        ):
            with self.subTest(before=before, after=after):
                self.data["T04"] = {**original, **before}
                old = self.archive("T04")
                self.data["T04"] = {**original, **after, "reported": {"Tw": 53.333}}
                new = self.archive("T04")
                response = self.request("compare", before=old, after=new)
                entry, = response["comparison"]["entries"]
                self.assertEqual(entry["engineering_comparability"], classification)
                self.assertEqual(entry.get("comparability_paths", []), paths)
                self.assertEqual(any(event["code"] == "anomaly_resolved" for event in entry["coverage_events"]),
                                 classification == "comparable")

    def test_comparison_does_not_resolve_anomaly_after_identity_withdrawal(self):
        original = next(item["input"] for item in cases() if item["id"] == "T04")
        for prior, current, expected_paths in (
            ({"operating_point_id": "steady"}, {}, ["/operating_point_id"]),
            ({"point_id": "steady"}, {"point_id": ""}, ["/point_id"]),
            ({"meta": {"point_id": "steady"}}, {"meta": {"point_id": 0}}, ["/meta/point_id"]),
            ({"point_id": "steady"}, {"point_id": "pending"}, ["/point_id"]),
            ({"point_id": "steady", "meta": {"operating_point_id": "steady"}}, {},
             ["/meta/operating_point_id", "/point_id"]),
            ({"operating_point_id": "steady"}, {"meta": {"point_id": "steady"}}, []),
            ({"operating_point_id": "steady"}, {"operating_point": "steady"}, []),
            ({}, {"operating_point_id": "steady"}, []),
            ({}, {}, []),
        ):
            with self.subTest(prior=prior, current=current):
                self.data["T04"] = {**original, **prior}
                before = self.archive("T04")
                self.data["T04"] = {**original, **current, "reported": {"Tw": 53.333}}
                after = self.archive("T04")
                response = self.request("compare", before=before, after=after)
                entry, = response["comparison"]["entries"]
                self.assertEqual(entry["engineering_comparability"],
                                 "context_unavailable" if expected_paths else "comparable")
                self.assertEqual(entry.get("comparability_paths", []), expected_paths)
                self.assertEqual(any(event["code"] == "anomaly_resolved" for event in entry["coverage_events"]),
                                 not expected_paths)

    def test_comparison_checks_new_identity_against_archive_and_rejects_invalid_temperature_type(self):
        original = next(item["input"] for item in cases() if item["id"] == "T04")
        for prior, current, expected, expected_path in (
            ({}, {"meta": {"point_id": "other"}}, "operating_context_changed", "/meta/point_id"),
            ({"meta": {"temperature_type": "mean"}}, {"meta": {"temperature_type": "unknown"}},
             "context_unavailable", "/meta/temperature_type"),
            ({"meta": {"temperature_type": "unknown"}}, {"meta": {"temperature_type": "mean"}},
             "context_unavailable", "/meta/temperature_type"),
            ({}, {"limits": {"Tw_max": 155}}, "context_unavailable", "/limits/temperature_type"),
            ({"meta": {"operating_point": {"id": "steady", "speed_rpm": 1000}}},
             {"meta": {"operating_point": {"id": "steady", "speed_rpm": 3000}}},
             "operating_context_changed", "/meta/operating_point"),
        ):
            with self.subTest(prior=prior, current=current):
                self.data["T04"] = {**original, **prior}
                before = self.archive("T04")
                self.data["T04"] = {**original, **current, "reported": {"Tw": 53.333}}
                after = self.archive("T04")
                response = self.request("compare", before=before, after=after)
                entry, = response["comparison"]["entries"]
                self.assertEqual(entry["engineering_comparability"], expected)
                self.assertEqual(entry["comparability_paths"], [expected_path])
                self.assertFalse(any(event["code"] == "anomaly_resolved" for event in entry["coverage_events"]))

    def test_unit_change_cannot_inherit_archived_interval(self):
        from mdca.audit_revision import _prepare

        self.data["T01"]["params"]["Pcu"].update(value=.010, unit="kW", interval=[.009, .011],
                                                   verified=True, source="SYN-OLD-KW")
        old = self.archive("T01")
        folder = self.root / old["run_id"]
        original = {file.name: file.read_bytes() for file in folder.iterdir()}
        payload = {"ref": old, "sequence": 1, "reason": "SYN unit correction",
                   "edits": {"params.Pcu": {**_manual("10", "W"), "verified": True}}}

        catalog = self.request("revision", ref=old, sequence=1)
        row = next(item for item in catalog["rows"] if item["field"] == "params.Pcu")
        self.assertFalse(row["editable"])
        self.assertEqual(row["edit_block_reason"], "interval_unit_change_requires_reentry")
        self.assertEqual(row["raw"]["interval"], [.009, .011])

        preview = self.request("preview_revision", **payload)
        self.assertEqual(preview["issues"], [{"field": "params.Pcu", "code": "interval_unit_change_requires_reentry"}])
        self.assertFalse(preview["ready"])
        self.assertNotIn("preview_token", preview)

        with patch("mdca.audit_revision._prepare", side_effect=lambda *args: _prepare(*args, archived=True)):
            legacy_preview = self.request("preview_revision", **payload)
            self.assertTrue(legacy_preview["ready"], legacy_preview["issues"])
        confirmation = {**payload, "confirmed": True, "preview_token": legacy_preview["preview_token"]}
        with self.assertRaisesRegex(AuditLoopError, "audit_revision_preview_mismatch"):
            self.request("run_revision", **confirmation)
        self.assertEqual([path.name for path in self.root.iterdir()], [old["run_id"]])

        with patch("mdca.audit_revision._prepare", side_effect=lambda *args: _prepare(*args, archived=True)):
            legacy = self.request("run_revision", **confirmation)
        packet = self.request("review_packet", source_ref=old, ref=legacy["run"]["ref"], sequence=1)["packet"]
        self.assertEqual([change["field"] for change in packet["changes"]], ["params.Pcu"])
        archival_report = self.request("report", ref=legacy["run"]["ref"], sequence=1)["report"]
        self.assertEqual(archival_report["engineering_audit"]["original_input"]["params"]["Pcu"]["interval"],
                         [.009, .011])
        self.assertEqual({file.name: file.read_bytes() for file in folder.iterdir()}, original)

    def test_same_unit_preserves_interval_and_no_interval_allows_unit_correction(self):
        for unit, interval, declared in (("W", [9, 11], True), ("kW", None, False), ("kW", None, True)):
            with self.subTest(unit=unit, interval=interval, declared=declared):
                record = self.data["T01"]["params"]["Pcu"]
                record.update(unit=unit, value=10 if interval else .010)
                if declared:
                    record["interval"] = interval
                else:
                    record.pop("interval", None)
                old = self.archive("T01")
                catalog = self.request("revision", ref=old, sequence=1)
                row = next(item for item in catalog["rows"] if item["field"] == "params.Pcu")
                self.assertTrue(row["editable"])
                self.assertNotIn("edit_block_reason", row)
                result = self.request("run_revision", **self.revision(old, 1, {"params.Pcu": _manual("10", "W")}))
                raw = result["changes"][0]["after"]["raw"]
                self.assertEqual(raw.get("interval"), interval)
                self.assertEqual(raw["unit"], "W")
                self.assertEqual(raw["value"], 10)

    def test_interval_with_unknown_original_unit_cannot_be_inherited(self):
        from mdca.audit_revision import _edit_record
        from mdca.audit_draft import _evidence

        for fields in ({}, {"unit": ""}, {"unit": "Hz"}, {"unit": None}):
            with self.subTest(fields=fields):
                before = {"editable": True, "raw": {"value": 10, "interval": [9, 11], **fields}}
                self.assertEqual(_edit_record("params.Pcu", _manual("10", "W"), before, _evidence, archived=False),
                                 ("interval_unit_change_requires_reentry", None))

    def test_prior_interval_evidence_is_previewed_bound_and_kept_out_of_revision(self):
        from mdca import audit_packet
        from mdca.audit_revision import _prepare

        self.data["T01"]["params"]["Pcu"].update(value=.010, unit="kW", interval=[.009, .011],
                                                   source="SYN-PRIVATE-LOSS")
        self.data["T01"]["params"]["A_case"] = {"value": .2, "unit": "m2", "interval": [.1, .3],
                                                "source": "SYN-PRIVATE-AREA"}
        a = self.archive("T01")
        with patch("mdca.audit_revision._prepare", side_effect=lambda *args: _prepare(*args, archived=True)):
            b = self.request("run_revision", **self.revision(a, 1, {"params.Pcu": _manual("10", "W")}))["run"]["ref"]
        fields = {"ref": b, "sequence": 1, "reason": "SYN measured temperature",
                  "edits": {"reported.Tw": _manual("53.333", "C")}}
        expected = [
            {"field": "params.A_case", "value": .2, "unit": "m2",
             "interval_review": {"bounds": [.1, .3], "v5": None, "origin": "none"}},
            {"field": "params.Pcu", "value": 10, "unit": "W",
             "interval_review": {"bounds": [.009, .011], "v5": "WARN", "origin": "inherited"}},
        ]
        catalog = self.request("revision", ref=b, sequence=1)
        self.assertEqual(sorted(catalog["interval_reviews"], key=lambda item: item["field"]), expected)
        self.assertFalse(any("interval_review" in row or row["field"] == "params.A_case" for row in catalog["rows"]))
        preview = self.request("preview_revision", **fields)
        self.assertTrue(preview["ready"], preview["issues"])
        self.assertEqual(preview["interval_reviews"], catalog["interval_reviews"])
        self.assertNotIn("SYN-PRIVATE", json.dumps(preview["interval_reviews"]))
        self.assertNotIn(a["run_id"], json.dumps(preview["interval_reviews"]))

        real_load = audit_packet._load
        def missing_ancestor(root, ref, **kwargs):
            if ref == a:
                raise AuditLoopError(404, "audit_run_not_found")
            return real_load(root, ref, **kwargs)

        with patch.object(audit_packet, "_load", side_effect=missing_ancestor):
            with self.assertRaisesRegex(AuditLoopError, "audit_revision_preview_mismatch"):
                self.request("run_revision", **fields, confirmed=True, preview_token=preview["preview_token"])
            self.assertEqual(len(list(self.root.iterdir())), 2)
            refreshed = self.request("preview_revision", **fields)
            self.assertTrue(refreshed["ready"], refreshed["issues"])
            self.assertEqual({row["interval_review"]["origin"] for row in refreshed["interval_reviews"]},
                             {"unresolved"})
            confirmed = {**fields, "confirmed": True, "preview_token": refreshed["preview_token"]}
            result = self.request("run_revision", **confirmed)
        self.assertEqual(len(list(self.root.iterdir())), 3)
        self.assertNotIn("interval_review", json.dumps(result))
        self.assertEqual(self.request("run_revision", **confirmed), result)
        self.assertEqual(len(list(self.root.iterdir())), 3)

    def test_revision_interval_projection_is_optional_and_caps_ancestor_reads(self):
        from mdca import audit_packet

        original = self.archive("T01")
        with patch.object(audit_packet, "_load", wraps=audit_packet._load) as load:
            catalog = self.request("revision", ref=original, sequence=1)
            preview = self.request("preview_revision", ref=original, sequence=1, reason="SYN temperature",
                                   edits={"reported.Tw": _manual("52", "C")})
        self.assertNotIn("interval_reviews", catalog)
        self.assertNotIn("interval_reviews", preview)
        self.assertEqual(load.call_count, 0)

        self.data["T01"]["params"]["Pcu"]["interval"] = [9, 11]
        self.data["T01"]["params"]["Pfe"]["interval"] = [0, 4]
        prior = self.archive("T01")
        for index in range(4):
            plan = {"reported.Tw": {**_manual(str(50 + index), "C"), "evidence": f"SYN-HISTORY-{index}"}}
            prior = self.request("run_revision", **self.revision(prior, 1, plan))["run"]["ref"]
        with patch.object(audit_packet, "_load", wraps=audit_packet._load) as load:
            catalog = self.request("revision", ref=prior, sequence=1)
        self.assertEqual(load.call_count, 3)
        self.assertEqual({row["field"]: row["interval_review"]["origin"] for row in catalog["interval_reviews"]},
                         {"params.Pcu": "unresolved", "params.Pfe": "unresolved"})

    def test_fresh_preview_after_completed_confirmation_uses_fresh_token(self):
        old = self.archive("T10")
        edits = {"reported.Tw": _manual("53.333", "C")}
        first = self.revision(old, 1, edits)
        result = self.request("run_revision", **first)
        second = self.revision(old, 1, edits)
        self.assertNotEqual(first["preview_token"], second["preview_token"])
        self.assertEqual(self.request("run_revision", **first)["run"]["ref"], result["run"]["ref"])
        self.assertNotEqual(self.request("run_revision", **second)["run"]["ref"], result["run"]["ref"])

    def test_new_i1_finding_is_not_reported_as_old_finding_persisting(self):
        old = self.archive("T11")
        payload = self.revision(old, 1, {"params.Pcu": {**_manual("10", "W"), "method": "analytic"}})
        result = self.request("run_revision", **payload)
        report = self.request("report", ref=result["run"]["ref"], sequence=1)["report"]
        self.assertIn("I1_kcl_violation", report["engineering_audit"]["anomalies"])
        self.assertNotIn("I1_feedback_unstable", report["engineering_audit"]["anomalies"])
        events = result["comparison"]["entries"][0]["coverage_events"]
        self.assertFalse(any(event["code"] == "anomaly_persists" and event["path"] == "/checks/I1_thermal_kcl"
                             for event in events))

    def test_archive_model_binding_survives_a_second_revision(self):
        data = json.dumps(self.data["T10"])
        model = "a" * 64
        old = self.request("run", confirmed=True, design_id="SYN", version="v1", point_id="steady",
                           evidence={"model_sha256": model},
                           cases=[{"text": data, "sha256": sha256(data.encode()).hexdigest()}])["run"]["ref"]
        payload = self.revision(old, 1, {"reported.Tw": _manual("53.333", "C")})
        revised = self.request("run_revision", **payload)["run"]["ref"]
        catalog = self.request("revision", ref=revised, sequence=1)
        self.assertEqual(catalog["source"]["model_sha256"], model)
        self.assertTrue(catalog["can_revise"])

    def test_removal_evidence_is_bound_before_and_after_submission(self):
        old = self.archive("T04")
        edits = {"reported.Tw": {"mode": "remove", "evidence": "SYN-RETRACT-A"}}
        payload = self.revision(old, 1, edits)
        changed = {**payload, "edits": {"reported.Tw": {"mode": "remove", "evidence": "SYN-RETRACT-B"}}}
        with self.assertRaisesRegex(AuditLoopError, "audit_revision_preview_mismatch"):
            self.request("run_revision", **changed)
        result = self.request("run_revision", **payload)
        self.assertEqual(result["changes"][0]["after"]["evidence"]["evidence"], "SYN-RETRACT-A")
        with self.assertRaisesRegex(AuditLoopError, "audit_revision_preview_mismatch"):
            self.request("run_revision", **changed)
        self.assertEqual(self.request("run_revision", **payload)["run"]["ref"], result["run"]["ref"])

    def test_invalid_evidence_cannot_reuse_valid_revision_confirmation(self):
        old = self.archive("T04")
        for record in (_manual("53.333", "C"), {"mode": "remove", "evidence": "SYN-RETRACT"}):
            with self.subTest(mode=record["mode"]):
                payload = self.revision(old, 1, {"reported.Tw": record})
                invalid_edit = {"reported.Tw": {**record, "evidence": "待\u200b补充"}}
                for _ in range(2):
                    with self.assertRaisesRegex(AuditLoopError, "audit_revision_preview_mismatch"):
                        self.request("run_revision", **{**payload, "edits": invalid_edit})
                    with self.assertRaisesRegex(AuditLoopError, "invalid_audit_request"):
                        self.request("run_revision", **{**payload, "reason": "Ｎ．Ａ．"})
                    run = self.request("run_revision", **payload)
                    self.assertEqual(run["changes"][0]["after"]["evidence"]["evidence"], record["evidence"])
                preview = self.request("preview_revision", ref=old, sequence=1,
                                       reason=payload["reason"], edits=invalid_edit)
                code = "invalid_removal" if record["mode"] == "remove" else "missing_evidence"
                self.assertEqual(preview["issues"], [{"field": "reported.Tw", "code": code}])

    def test_review_qualification_survives_replay_and_revision_chain(self):
        old = self.archive("T10", "T04", "T11", "T12")
        changes = {"reported.Tw_unc": _manual("5", "K")}
        first = self.request("run_revision", **self.revision(old, 2, changes))
        ref = first["run"]["ref"]
        self.assertEqual(first["source"]["ref"], old)
        self.assertEqual(first["source"]["sequence"], 2)
        original = self.request("open", ref=first["source"]["ref"])["run"]
        self.assertEqual(original["cases"][first["source"]["sequence"] - 1]["case_id"], "T04")
        replay = self.request("replay", ref=ref, confirmed=True)["run"]
        self.assertEqual(replay["revision"]["source"]["ref"], old)
        second = self.request("run_revision", **self.revision(ref, 1, {"limits.Tw_max": _manual("150", "C")}))
        for target in (ref, replay["ref"], second["run"]["ref"]):
            with self.subTest(target=target):
                comparison = self.request("compare", before=old, after=target)["comparison"]
                entry = next(row for row in comparison["entries"] if row.get("after"))
                events = {event["code"] for event in entry["coverage_events"]}
                self.assertIn("anomaly_resolution_needs_review", events)
                self.assertNotIn("anomaly_resolved", events)

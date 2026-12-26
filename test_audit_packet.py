"""P4.3 双轮热审包的归档绑定和脱敏回归。"""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mdca.audit_loop import AuditLoopError, audit_loop
from verification_cases import cases


class AuditPacketTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "audit"
        self.documents = {row["id"]: row["input"] for row in cases()}

    def request(self, action, **values):
        return audit_loop(self.root, json.dumps({"action": action, **values}).encode())

    def archive(self, *names):
        inputs = []
        for name in names:
            content = json.dumps(self.documents[name])
            inputs.append({"text": content, "sha256": sha256(content.encode()).hexdigest()})
        return self.request("run", confirmed=True, design_id="SYN-PRIVATE-DESIGN", version="SYN-VERSION",
                            point_id="SYN-PRIVATE-POINT", cases=inputs)["run"]["ref"]

    def revise(self, ref, sequence, field, value=None, unit="C", *, evidence="SYN-NEW-EVIDENCE"):
        edit = ({"evidence": "SYN-RETRACTION", "mode": "remove"} if value is None else
                {"evidence": evidence, "mode": "manual"})
        if value is not None:
            edit.update(value=value, unit=unit, method="measured")
        payload = {"ref": ref, "sequence": sequence, "edits": {field: edit}, "reason": "SYN-PRIVATE-REASON"}
        preview = self.request("preview_revision", **payload)
        self.assertTrue(preview["ready"], preview["issues"])
        return self.request("run_revision", **payload, preview_token=preview["preview_token"],
                            confirmed=True)["run"]["ref"]

    def packet(self, before, after, sequence=1):
        return self.request("review_packet", ref=after, source_ref=before, sequence=sequence)

    def test_interval_packet_distinguishes_unit_change_and_inherited_review(self):
        from mdca.audit_revision import _prepare

        self.documents["T01"]["params"]["Pcu"].update(value=.010, unit="kW",
                                                       interval=[.009, .011], source="SYN-PRIVATE-INTERVAL")
        a = self.archive("T01")
        with patch("mdca.audit_revision._prepare", side_effect=lambda *args: _prepare(*args, archived=True)):
            b = self.revise(a, 1, "params.Pcu", "10", "W")
        c = self.revise(b, 1, "reported.Tw", "53.333", "C")

        def interval(packet, side):
            row = next(row for row in packet[side]["declarations"] if row["field"] == "params.Pcu")
            return row["interval_review"]

        snapshot = {file.relative_to(self.root): file.read_bytes() for file in self.root.rglob("*") if file.is_file()}
        direct = self.packet(a, b)["packet"]
        self.assertEqual(direct["after"]["state"], "PASS")
        self.assertEqual(interval(direct, "before"), {"bounds": [.009, .011], "v5": None, "origin": "none"})
        self.assertEqual(interval(direct, "after"), {"bounds": [.009, .011], "v5": "WARN", "origin": "unit_change"})
        followup = self.packet(b, c)["packet"]
        for side in ("before", "after"):
            self.assertEqual(interval(followup, side), {"bounds": [.009, .011], "v5": "WARN", "origin": "inherited"})
            unrelated = next(row for row in followup[side]["declarations"] if row["field"] == "params.Pfe")
            self.assertNotIn("interval_review", unrelated)
        for packet in (direct, followup):
            for secret in ("SYN-PRIVATE-INTERVAL", a["run_id"], b["run_id"], c["run_id"], a["sha256"]):
                self.assertNotIn(secret, json.dumps(packet))
        self.assertEqual({file.relative_to(self.root): file.read_bytes()
                          for file in self.root.rglob("*") if file.is_file()}, snapshot)

        import mdca.audit_packet as packet_module
        real_load = packet_module._load
        def missing_parent(root, ref, **kwargs):
            if ref == a:
                raise AuditLoopError(404, "audit_run_not_found")
            return real_load(root, ref, **kwargs)
        with patch.object(packet_module, "_load", side_effect=missing_parent) as load:
            unresolved = self.packet(b, c)["packet"]
        self.assertEqual(load.call_count, 3)
        for side in ("before", "after"):
            self.assertEqual(interval(unresolved, side), {"bounds": [.009, .011], "v5": "WARN", "origin": "unresolved"})

    def test_packet_includes_readonly_source_interval_missing_from_revision_catalog(self):
        self.documents["T01"]["params"]["A_case"] = {
            "value": .2, "unit": "m2", "interval": [.1, .3], "source": "SYN-PRIVATE-AREA",
            "verified": True, "palette": {"method": "measured"},
        }
        original = self.archive("T01")
        before = self.revise(original, 1, "reported.Tw", "53.3333", "C", evidence="SYN-TEMP-FIRST")
        after = self.revise(before, 1, "reported.Tw", "53.3334", "C")
        for ref in (original, before, after):
            catalog = self.request("revision", ref=ref, sequence=1)
            self.assertFalse(any(row["field"] == "params.A_case" for row in catalog["rows"]))

        for source, revised in ((original, before), (before, after)):
            packet = self.packet(source, revised)["packet"]
            for side in ("before", "after"):
                rows = [row for row in packet[side]["declarations"] if row["field"] == "params.A_case"]
                area, = rows
                self.assertEqual((area["value"], area["unit"], area["state"]), (.2, "m2", "retained"))
                self.assertEqual(area["interval_review"], {"bounds": [.1, .3], "v5": None, "origin": "none"})
                self.assertTrue(area["evidence_alias"].startswith(f"E-{side}-"))
            self.assertNotIn("SYN-PRIVATE-AREA", json.dumps(packet))

    def test_interval_packet_preserves_reported_temperature_history_without_v5(self):
        from mdca.audit_revision import _prepare

        self.documents["T04"]["reported"].update(
            Tw={"value": 323.15, "unit": "K", "interval": [322.15, 324.15],
                "source": "SYN-OLD-TEMP", "palette": {"method": "measured"}},
            Tw_unc=0.4,
        )
        a = self.archive("T04")
        with patch("mdca.audit_revision._prepare", side_effect=lambda *args: _prepare(*args, archived=True)):
            b = self.revise(a, 1, "reported.Tw", "53.333", "C")
        c = self.revise(b, 1, "params.Pfe", "1", "W")
        for refs, states in (((a, b), ("none", "unit_change")), ((b, c), ("inherited", "inherited"))):
            with self.subTest(states=states):
                packet = self.packet(*refs)["packet"]
                self.assertEqual(packet["after"]["state"], "PASS")
                for side, origin in zip(("before", "after"), states):
                    rows = {row["field"]: row for row in packet[side]["declarations"]}
                    self.assertEqual(rows["reported.Tw"]["interval_review"],
                                     {"bounds": [322.15, 324.15], "v5": None, "origin": origin})
                    self.assertNotIn("interval_review", rows["reported.Tw_unc"])
                self.assertNotIn("SYN-OLD-TEMP", json.dumps(packet))

    def test_interval_packet_distinguishes_equal_units_from_v5_and_unbound_history(self):
        self.documents["T01"]["params"]["Pcu"].update(unit=" W ", interval=[11, 12])
        a = self.archive("T01")
        b = self.revise(a, 1, "params.Pcu", "10", "W")
        packet = self.packet(a, b)["packet"]
        for side in ("before", "after"):
            row = next(row for row in packet[side]["declarations"] if row["field"] == "params.Pcu")
            self.assertEqual(row["interval_review"], {"bounds": [11, 12], "v5": "WARN", "origin": "none"})
            self.assertEqual(row["unit"], "W")
        with patch("mdca.audit_loop._revision_input", side_effect=lambda data, _: data):
            unbound = self.revise(a, 1, "params.Pcu", "10", "W")
        packet = self.packet(a, unbound)["packet"]
        row = next(row for row in packet["after"]["declarations"] if row["field"] == "params.Pcu")
        self.assertEqual(row["interval_review"]["origin"], "unresolved")

    def test_interval_packet_caps_history_reads_for_both_rounds(self):
        import mdca.audit_packet as packet_module

        self.documents["T01"]["params"]["Pcu"]["interval"] = [9, 11]
        self.documents["T01"]["params"]["Pfe"]["interval"] = [0, 4]
        prior = self.archive("T01")
        for number in range(4):
            prior = self.revise(prior, 1, "reported.Tw", str(50 + number), "C", evidence=f"SYN-HISTORY-{number}")
        after = self.revise(prior, 1, "reported.Tw", "54", "C")
        with patch.object(packet_module, "_load", wraps=packet_module._load) as load:
            packet = self.packet(prior, after)["packet"]
        self.assertEqual(load.call_count, 5)
        for side in ("before", "after"):
            reviews = {row["field"]: row["interval_review"] for row in packet[side]["declarations"]
                       if "interval_review" in row}
            self.assertEqual(reviews, {
                "params.Pcu": {"bounds": [9, 11], "v5": None, "origin": "unresolved"},
                "params.Pfe": {"bounds": [0, 4], "v5": None, "origin": "unresolved"},
            })

    def test_packet_without_intervals_does_not_load_history(self):
        import mdca.audit_packet as packet_module

        original = self.archive("T01")
        before = self.revise(original, 1, "reported.Tw", "52", "C", evidence="SYN-ORIGINAL-CORRECTION")
        after = self.revise(before, 1, "reported.Tw", "53", "C")
        with patch.object(packet_module, "_load", wraps=packet_module._load) as load:
            packet = self.packet(before, after)["packet"]
        self.assertEqual(load.call_count, 2)
        self.assertTrue(all("interval_review" not in row for side in ("before", "after")
                            for row in packet[side]["declarations"]))

    def test_verification_projection_requires_an_explicit_bound_decision(self):
        from mdca.audit_revision import _prepare

        self.documents["T04"]["params"]["Pcu"].update(verified=True, source="SYN-OLD-SOURCE")
        original = self.archive("T04")
        for decision, bound, expected in (
            (None, True, "legacy_unrecorded"),
            (True, True, "declared_verified"),
            (False, True, "declared_unverified"),
            (True, False, "legacy_unrecorded"),
        ):
            with self.subTest(decision=decision, bound=bound):
                edit = {"evidence": "SYN-NEW-EVIDENCE", "mode": "manual", "value": "12",
                        "unit": "W", "method": "measured"}
                if decision is not None:
                    edit["verified"] = decision
                payload = {"ref": original, "sequence": 1, "reason": "SYN-PRIVATE-REASON", "edits": {
                    "params.Pcu": edit,
                    "params.Pfe": {**edit, "value": "1"},
                }}
                payload["edits"]["params.Pfe"].pop("verified", None)
                with patch("mdca.audit_revision._prepare", side_effect=lambda *args: _prepare(
                        *args, archived=decision is None)):
                    preview = self.request("preview_revision", **payload)
                    self.assertTrue(preview["ready"], preview["issues"])
                    confirmation = {**payload, "preview_token": preview["preview_token"], "confirmed": True}
                    if bound:
                        revised = self.request("run_revision", **confirmation)
                    else:
                        with patch("mdca.audit_loop._revision_input", side_effect=lambda data, _: data):
                            revised = self.request("run_revision", **confirmation)
                ref = revised["run"]["ref"]
                packet = self.packet(original, ref)["packet"]
                self.assertEqual(packet["version"], 1)
                verified_change, other_change = packet["changes"]
                self.assertEqual(verified_change["field"], "params.Pcu")
                self.assertEqual(verified_change["verification"], expected)
                self.assertEqual("unbound_revision_evidence" in packet["notices"], not bound)
                self.assertEqual(other_change["field"], "params.Pfe")
                self.assertNotIn("verification", other_change)
                serialized = json.dumps(packet)
                for private in ("SYN-OLD-SOURCE", "SYN-NEW-EVIDENCE", "SYN-PRIVATE-REASON", ref["run_id"]):
                    self.assertNotIn(private, serialized)

    def test_mixed_source_repaired_t04_offline_packet_has_no_private_material(self):
        document = self.documents["T04"]
        document["case_id"] = "SYN-PRIVATE-CASE"
        document["meta"] = {"note": "/synthetic/private/plan.md"}
        document["params"]["Pcu"]["source"] = "C:\\synthetic\\private\\losses.csv"
        document["audit_draft"] = {"fields": {
            "reported.Tw": {"mode": "manual", "method": "measured", "value": "50", "unit": "C",
                            "evidence": "SYN-OLD-EVIDENCE"},
        }}
        before = self.archive("T11", "T04", "T12")
        after = self.revise(before, 2, "reported.Tw", "53.333")
        contents = {path.relative_to(self.root): sha256(path.read_bytes()).hexdigest()
                    for path in self.root.rglob("*") if path.is_file()}
        result = self.packet(before, after, 2)
        self.assertEqual(result["binding"], {"ref": after, "source_ref": before, "sequence": 2})
        packet = result["packet"]
        self.assertEqual((packet["before"]["state"], packet["after"]["state"]), ("BLOCK", "PASS"))
        candidates = packet["before"]["candidates"]
        self.assertEqual({item["code"] for item in candidates}, {"kcl_missing_peddy", "unconverged_cold"})
        self.assertEqual(len(candidates), 2)
        self.assertIn("anomaly_resolved", {event["code"] for event in packet["events"]})
        change = packet["changes"][0]
        self.assertEqual((change["before"]["value"], change["after"]["value"]), (50, 53.333))
        self.assertRegex(change["before"]["evidence_alias"], "^E-before-[0-9]+$")
        self.assertRegex(change["after"]["evidence_alias"], "^E-after-[0-9]+$")
        offline = json.dumps(packet, ensure_ascii=False)
        for secret in ("SYN-", "synthetic", "private", "losses.csv", "plan.md",
                       before["run_id"], before["sha256"], after["run_id"], after["sha256"]):
            self.assertNotIn(secret, offline)
        self.assertEqual(contents, {path.relative_to(self.root): sha256(path.read_bytes()).hexdigest()
                                    for path in self.root.rglob("*") if path.is_file()})

    def test_missing_temperature_and_retraction_keep_unreviewed_coverage(self):
        before = self.archive("T10")
        after = self.revise(before, 1, "reported.Tw", "70")
        restored = self.packet(before, after)["packet"]
        self.assertEqual(restored["before"]["coverage"]["required_unreviewed"], 2)
        self.assertEqual(restored["after"]["state"], "BLOCK")
        self.assertEqual(restored["before"]["checks"][0]["comparison"], None)
        self.assertEqual({item["field"] for item in restored["requests"]}, {"reported.Tw"})
        self.assertEqual({item["side"] for item in restored["requests"]}, {"before"})
        withdrawn = self.revise(after, 1, "reported.Tw")
        packet = self.packet(after, withdrawn)["packet"]
        self.assertIn("coverage_lost", {event["code"] for event in packet["events"]})
        self.assertNotIn("anomaly_resolved", {event["code"] for event in packet["events"]})
        self.assertIsNone(packet["changes"][0]["after"]["value"])

    def test_t11_partial_no_temperature_residual_and_t12_original_units(self):
        before = self.archive("T11", "T12")
        after = self.revise(before, 1, "limits.Tw_max", "150")
        result = self.packet(before, after)["packet"]
        original = result["before"]
        self.assertEqual(original["state"], "BLOCK")
        self.assertEqual(original["coverage"]["required_partial"], 1)
        i1, i2 = original["checks"]
        self.assertEqual(i1["feedback"], {"gain": 1.0, "threshold": 1.0})
        self.assertIsNone(i1["comparison"])
        self.assertEqual(next(node for node in i1["nodes"] if node["node"] == "Tw")["reason"], "no_steady_state")
        self.assertIsNotNone(i2["resistance"])
        corrected = self.revise(before, 2, "params.Pcu", "10", "W")
        packet = self.packet(before, corrected, 2)["packet"]
        original, revised = (packet["changes"][0][side] for side in ("before", "after"))
        self.assertEqual((original["value"], original["unit"]), (10, "kW"))
        self.assertEqual((revised["value"], revised["unit"]), (10, "W"))
        self.assertEqual(packet["comparability"], "measurement_basis_changed")
        self.assertIn("invalid_unit", {request["reason"] for request in packet["requests"]})

    def test_unknown_unit_does_not_leave_the_process(self):
        self.documents["T12"]["params"]["Pcu"]["unit"] = "VIRTUAL-PRIVATE-UNIT"
        original = self.archive("T12")
        revised = self.revise(original, 1, "params.Pcu", "10", "W")
        packet = self.packet(original, revised)["packet"]
        self.assertNotIn("VIRTUAL-PRIVATE-UNIT", json.dumps(packet))
        self.assertIsNone(packet["changes"][0]["before"]["unit"])
        self.assertIn("details_omitted", packet["notices"])

    def test_invalid_bindings_and_reissued_false_changes_are_refused(self):
        original = self.archive("T04", "T11")
        other = self.archive("T04")
        revised = self.revise(original, 1, "reported.Tw", "53.333")
        for source, target, sequence in ((other, revised, 1), (original, revised, 2),
                                         (original, other, 1), (original, {**revised, "sha256": "0" * 64}, 1)):
            with self.subTest(sequence=sequence):
                with self.assertRaisesRegex(AuditLoopError, "audit_archive_mismatch"):
                    self.packet(source, target, sequence)
        folder = self.root / revised["run_id"]
        path = folder / "audit-loop.json"
        receipt = json.loads(path.read_bytes())
        receipt["revision"]["changes"][0]["after"]["evidence"]["value"] = "55"
        changed = json.dumps(receipt).encode()
        path.write_bytes(changed)
        digest = sha256(changed).hexdigest()
        (folder / ".audit-loop.complete").write_bytes(digest.encode("ascii"))
        with self.assertRaisesRegex(AuditLoopError, "audit_archive_mismatch"):
            self.packet(original, {**revised, "sha256": digest})

    def test_declared_rotor_missing_input_distinguishes_necessary_from_auxiliary(self):
        self.documents["T01"]["reported"]["Tr"] = 70
        before = self.archive("T01")
        after = self.revise(before, 1, "params.Rrs", "1.5", "K/W")
        packet = self.packet(before, after)["packet"]
        requests = {(row["side"], row["check_id"], row["node"], row["field"], row["required"])
                    for row in packet["requests"]}
        self.assertIn(("before", "I1_thermal_kcl", "Tr", "params.Rrs", True), requests)
        self.assertIn(("before", "I2_implied_resistance", "Tr", "reported.Ts", False), requests)
        self.assertFalse(any(side == "after" and field == "params.Rrs" for side, _, _, field, _ in requests))
        self.assertFalse(any(node == "Ts" and required for _, _, node, _, required in requests))

    def test_reissued_removal_evidence_is_refused_and_legacy_is_identified(self):
        from unittest.mock import patch

        original = self.archive("T04")
        revised = self.revise(original, 1, "reported.Tw")
        result = self.packet(original, revised)["packet"]
        self.assertIsNotNone(result["changes"][0]["after"]["evidence_alias"])
        folder = self.root / revised["run_id"]
        receipt_path = folder / "audit-loop.json"
        receipt = json.loads(receipt_path.read_bytes())
        receipt["revision"]["changes"][0]["after"]["evidence"]["evidence"] = "SYN-FAKE-RETRACTION"
        changed = json.dumps(receipt).encode()
        receipt_path.write_bytes(changed)
        digest = sha256(changed).hexdigest()
        (folder / ".audit-loop.complete").write_bytes(digest.encode("ascii"))
        with self.assertRaisesRegex(AuditLoopError, "audit_archive_mismatch"):
            self.packet(original, {**revised, "sha256": digest})

        with patch("mdca.audit_loop._revision_input", side_effect=lambda data, _: data):
            legacy = self.revise(original, 1, "reported.Tw")
        packet = self.packet(original, legacy)["packet"]
        self.assertIsNone(packet["changes"][0]["after"]["evidence_alias"])
        self.assertIn("unbound_revision_evidence", packet["notices"])

    def test_archived_placeholder_evidence_still_rebuilds_packet(self):
        from unittest.mock import patch
        from mdca.audit_draft import _legacy_evidence
        from mdca.audit_revision import _prepare

        original = self.archive("T10")
        payload = {"ref": original, "sequence": 1, "reason": "待核实", "edits": {
            "reported.Tw": {"mode": "manual", "method": "measured", "value": "70",
                            "unit": "C", "evidence": "待补"}
        }}
        with self.assertRaisesRegex(AuditLoopError, "invalid_audit_request"):
            _prepare(payload, None, None)
        with patch("mdca.audit_revision._evidence", _legacy_evidence):
            preview = self.request("preview_revision", **payload)
            self.assertTrue(preview["ready"], preview["issues"])
            revised = self.request("run_revision", **payload, preview_token=preview["preview_token"],
                                   confirmed=True)["run"]["ref"]
        packet = self.packet(original, revised)["packet"]
        self.assertIsNotNone(packet["changes"][0]["after"]["evidence_alias"])
        self.assertNotIn("待补", json.dumps(packet, ensure_ascii=False))
        self.assertNotIn("待核实", json.dumps(packet, ensure_ascii=False))

    def test_unknown_anomaly_is_omitted_with_notice_and_block_unchanged(self):
        from unittest.mock import patch

        original = self.archive("T04")
        revised = self.revise(original, 1, "limits.Tw_max", "150")
        from mdca import audit_packet

        real = audit_packet._verified_edge

        def project_unknown(*args):
            before, after, changes, comparison, bound = real(*args)
            before["events"].append("VIRTUAL-PRIVATE-UNKNOWN")
            return before, after, changes, comparison, bound

        with patch("mdca.audit_packet._verified_edge", side_effect=project_unknown):
            packet = self.packet(original, revised)["packet"]
        self.assertEqual(packet["before"]["state"], "BLOCK")
        self.assertIn("I1_kcl_violation", packet["before"]["anomalies"])
        self.assertIn("details_omitted", packet["notices"])
        self.assertNotIn("VIRTUAL-PRIVATE-UNKNOWN", json.dumps(packet))

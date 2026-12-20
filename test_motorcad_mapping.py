"""P3.2 映射契约的合成输入验收。"""

from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest

from mdca.motorcad import parse_mot
from mdca.motorcad_mapping import MAPPING_RULES, MAPPING_VERSION, MappingConfirmation, preview_mapping


class MotorCadMappingTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "private-input-name.mot"

    def read(self, text):
        self.path.write_bytes(text.encode("utf-8-sig"))
        return parse_mot(self.path.resolve())

    def target(self, preview, name):
        return next(target for target in preview.targets if target.target == name)

    def claim(self, doc, target, line, **overrides):
        rule = next(rule for rule in MAPPING_RULES if rule.target == target)
        record = next(r for r in doc.records if r.line_number == line)
        confirmation = MappingConfirmation(doc.file_sha256, MAPPING_VERSION, target, line, record.key,
                                           rule.unit, "saved_result", "verified rated condition", rule.basis,
                                           "synthetic agreed definition for " + rule.basis, ("local measurement record",))
        return replace(confirmation, **overrides)

    def test_exact_sources_and_ancillary_records_without_implicit_confirmation(self):
        doc = self.read("[Miscellaneous]\nShaftSpeed=6000\nShaft_Speed=6000\n"
                        "[Through_Vent]\nShaft_Speed=3000\n[Magnetics]\nMagTurnsConductor=6\n"
                        "ParallelPaths=2\nWindingConnection=0\nSupplyVoltage=48\nDCBusVoltage=400\n"
                        "[BPM_Rating_Test]\nIph_[1pu]=243.16013903956\n[Other]\nShaftSpeed=2\n"
                        "[Cooling]\nAmbient_Temperature=22\n")
        preview = preview_mapping(doc)
        self.assertEqual([t.target for t in preview.targets], [rule.target for rule in MAPPING_RULES])
        speed = self.target(preview, "params.n_rpm")
        self.assertEqual([(c.raw_value, c.source.line_number, c.source.section_line_number) for c in speed.candidates],
                         [("6000", 2, 1), ("6000", 3, 1)])
        self.assertEqual([(c.raw_value, c.source.line_number) for c in speed.references], [("3000", 5)])
        turns = self.target(preview, "params.N_coil")
        self.assertEqual([c.source.key for c in turns.references], ["ParallelPaths", "WindingConnection"])
        self.assertEqual([c.source.key for c in self.target(preview, "params.U_bus").candidates], ["DCBusVoltage"])
        self.assertEqual(self.target(preview, "params.Ta").status, "missing")
        self.assertEqual(speed.status, "pending")
        self.assertEqual(speed.candidates[0].role, "unknown")
        self.assertIsNone(speed.candidates[0].source_unit)
        self.assertIn("ambiguous_source", speed.reason_codes)
        for target in preview.targets:
            self.assertIsNone(target.selected)
            self.assertTrue(target.missing_evidence)
        self.assertEqual({entry.target for entry in preview.evidence_requests if entry.schema_required},
                         {"params.Pcu", "params.Pfe", "params.Ta", "limits.Tw_max"})

    def test_same_value_distinct_sources_require_explicit_disambiguation(self):
        doc = self.read("[Losses_At_RPM_Ref]\nArmature_Copper_Loss_@Ref_Speed=3247.0534382098\n"
                        "Stator_Copper_Loss_@Ref_Speed=3247.0534382098\n")
        target_name = "params.Pcu"
        claim = self.claim(doc, target_name, 3)
        pending = self.target(preview_mapping(doc, [claim]), target_name)
        self.assertEqual([c.raw_value for c in pending.candidates], ["3247.0534382098"] * 2)
        self.assertEqual(pending.status, "pending")
        self.assertIsNone(pending.selected)
        resolved = replace(claim, disambiguates=(2,))
        preview = preview_mapping(doc, [resolved])
        result = self.target(preview, target_name)
        self.assertEqual(result.status, "confirmed")
        self.assertEqual(result.selected.value, 3247.0534382098)
        self.assertEqual(result.selected.raw_value, "3247.0534382098")
        self.assertEqual(result.selected.source.file_sha256, doc.file_sha256)
        self.assertEqual(result.selected.source.line_number, 3)
        self.assertEqual(result.selected.evidence.disambiguates, (2,))
        self.assertEqual(result.selected.conversion, "identity")
        self.assertEqual(result.selected.evidence.evidence_refs, ("confirmation/1/evidence_refs/1",))
        self.assertEqual(preview.to_json(), preview_mapping(doc, [resolved]).to_json())
        self.assertIsNone(self.target(preview_mapping(doc), target_name).selected)
        self.assertEqual(doc.records[1].raw_value, result.selected.raw_value)

    def test_conflict_priority_uses_original_decimal_precision(self):
        doc = self.read("[Miscellaneous]\nShaftSpeed=6000.000000000000000001\nShaft_Speed=6000.000000000000000002\n")
        name = "params.n_rpm"
        first = self.claim(doc, name, 2, disambiguates=(3,))
        second = self.claim(doc, name, 3)
        result = self.target(preview_mapping(doc, [first, second]), name)
        self.assertEqual(result.status, "conflict")
        self.assertIn("source_conflict", result.reason_codes)
        self.assertIsNone(result.selected)
        self.assertEqual([c.source.line_number for c in result.candidates], [2, 3])

    def test_contradictory_declarations_and_invalid_current_palette(self):
        doc = self.read("[Magnetics]\nRMSCurrent=20\n")
        name = "params.I_rms"
        claim = self.claim(doc, name, 2)
        variations = ((claim, replace(claim, source_unit="mA")),
                      (claim, replace(claim, role="input")),
                      (replace(claim, palette=(("current_basis", "peak"),)),))
        for confirmations in variations:
            with self.subTest(confirmations=confirmations):
                target = self.target(preview_mapping(doc, confirmations), name)
                self.assertEqual(target.status, "conflict")
                self.assertIn("source_conflict", target.reason_codes)
                self.assertEqual(len(target.candidates[0].confirmations), len(confirmations))
                self.assertIsNone(target.selected)

    def test_different_operating_points_block_within_and_across_targets(self):
        doc = self.read("[Magnetics]\nRMSCurrent=10\nDCBusVoltage=330\n[BPM_Rating_Test]\nIph_[1pu]=10\n")
        run = self.claim(doc, "params.I_rms", 2, operating_point="run", disambiguates=(5,))
        rated = self.claim(doc, "params.I_rms", 5, operating_point="rated")
        target = self.target(preview_mapping(doc, [run, rated]), "params.I_rms")
        self.assertEqual(target.status, "conflict")
        self.assertIn("operating_point_conflict", target.reason_codes)
        voltage = self.claim(doc, "params.U_bus", 3, operating_point="other")
        mixed = preview_mapping(doc, [run, voltage])
        for name in ("params.I_rms", "params.U_bus"):
            target = self.target(mixed, name)
            self.assertEqual(target.status, "conflict")
            self.assertIsNone(target.selected)
            self.assertIn("operating_point_conflict", target.reason_codes)
        same_point = preview_mapping(doc, [run, replace(voltage, operating_point="run")])
        self.assertEqual([t.target for t in same_point.targets if t.status == "confirmed"],
                         ["params.I_rms", "params.U_bus"])

    def test_conflicting_load_cases_at_same_point_keep_both_declarations(self):
        doc = self.read("[Magnetics]\nRMSCurrent=200\nDCBusVoltage=400\nPeakCurrent=282.8\n")
        rms = self.claim(doc, "params.I_rms", 2)
        peak = replace(rms, palette=(("load_case", "peak"),))
        voltage = self.claim(doc, "params.U_bus", 3, palette=(("load_case", "continuous"),))
        same_point = self.claim(doc, "params.I_peak", 4)
        preview = preview_mapping(doc, [rms, peak, voltage, same_point])
        for name in ("params.I_rms", "params.U_bus", "params.I_peak"):
            target = self.target(preview, name)
            self.assertEqual(target.status, "conflict")
            self.assertIn("load_case_conflict", target.reason_codes)
            self.assertIsNone(target.selected)
        for name, expected in (("params.I_rms", (2, "200", 2, "peak")),
                               ("params.U_bus", (3, "400", 3, "continuous"))):
            candidate = self.target(preview, name).candidates[0]
            proof = candidate.confirmations[-1]
            self.assertEqual((candidate.source.line_number, candidate.raw_value, proof.confirmation_index,
                              dict(proof.palette)["load_case"]), expected)
            self.assertTrue(proof.evidence_refs)
        compatible = preview_mapping(doc, [peak, replace(voltage, palette=(("load_case", "peak"),)), same_point])
        self.assertEqual([t.target for t in compatible.targets if t.selected],
                         ["params.I_rms", "params.I_peak", "params.U_bus"])

    def test_invalid_palette_is_pending_and_retains_safe_pointer(self):
        doc = self.read("[Magnetics]\nRMSCurrent=20\n")
        name = "params.I_rms"
        claim = self.claim(doc, name, 2)
        for declaration in (("current_basis", "peak_typo"), ("convergence", "not-converged"),
                            ("PRIVATE_ATTRIBUTE", "PRIVATE_VALUE")):
            with self.subTest(declaration=declaration):
                preview = preview_mapping(doc, [replace(claim, palette=(declaration,)), claim])
                target = self.target(preview, name)
                self.assertEqual(target.status, "pending")
                self.assertIn("invalid_palette", target.reason_codes)
                self.assertIsNone(target.selected)
                evidence = target.candidates[0].confirmations[0]
                self.assertEqual(evidence.palette, ())
                self.assertEqual(evidence.invalid_palette_refs, ("confirmation/1/palette/1",))
                self.assertNotIn(declaration[1], preview.to_json())
                self.assertNotIn("PRIVATE_ATTRIBUTE", preview.to_json())
        self.assertEqual(self.target(preview_mapping(doc, [claim]), name).status, "confirmed")
        declared_peak = replace(claim, palette=(("current_basis", "peak"), ("convergence", "not-converged")))
        conflict = self.target(preview_mapping(doc, [declared_peak]), name)
        self.assertEqual(conflict.status, "conflict")
        self.assertIn("source_conflict", conflict.reason_codes)
        self.assertIn("invalid_palette", conflict.reason_codes)

    def test_unknown_placeholders_cannot_complete_evidence(self):
        doc = self.read("[Magnetics]\nDCBusVoltage=400\n")
        name = "params.U_bus"
        claim = self.claim(doc, name, 2)
        for placeholder in ("unknown", " Unknown  ", "未确认", "需实机确认", "N/A", "ｎ／ａ"):
            for field, reason in (("operating_point", "unknown_operating_point"),
                                  ("physical_definition", "unknown_basis"), ("evidence_refs", "missing_evidence")):
                with self.subTest(placeholder=placeholder, field=field):
                    value = (placeholder,) if field == "evidence_refs" else placeholder
                    trial = replace(claim, **{field: value})
                    target = self.target(preview_mapping(doc, [trial]), name)
                    self.assertEqual(target.status, "pending")
                    self.assertIn(reason, target.reason_codes)
                    self.assertIsNone(target.selected)
        mixed = replace(claim, evidence_refs=("unknown", "explicit local reference"))
        selected = self.target(preview_mapping(doc, [mixed]), name).selected
        self.assertEqual(selected.evidence.evidence_refs, ("confirmation/1/evidence_refs/2",))

    def test_malformed_evidence_collections_do_not_confirm_or_interrupt_preview(self):
        doc = self.read("[Magnetics]\nDCBusVoltage=400\nRMSCurrent=20\n")
        name = "params.U_bus"
        claim = self.claim(doc, name, 2)
        independent = self.claim(doc, "params.I_rms", 3)
        cases = (("unknown", None), ("N/A", None), (None, None),
                 ({"PRIVATE_REF": 1}, None), (("valid", 42), 2), (("valid", {"PRIVATE_REF": 1}), 2))
        for bad, element in cases:
            with self.subTest(collection_type=type(bad).__name__, element=element):
                preview = preview_mapping(doc, [replace(claim, evidence_refs=bad), claim, independent])
                target = self.target(preview, name)
                self.assertEqual(target.status, "pending")
                self.assertIsNone(target.selected)
                self.assertIn("invalid_evidence_refs", target.reason_codes)
                issue = preview.confirmation_issues[0]
                self.assertEqual((issue.confirmation_index, issue.code, issue.field, issue.item_index),
                                 (1, "invalid_evidence_refs", "evidence_refs", element))
                self.assertIsNotNone(self.target(preview, "params.I_rms").selected)
                self.assertNotIn("PRIVATE_REF", preview.to_json())
        list_claim = replace(claim, evidence_refs=["reference"])
        self.assertEqual(self.target(preview_mapping(doc, [list_claim]), name).status, "confirmed")

    def test_malformed_disambiguation_and_palette_have_typed_issue_pointers(self):
        doc = self.read("[Magnetics]\nDCBusVoltage=400\n")
        name = "params.U_bus"
        claim = self.claim(doc, name, 2)
        cases = (("disambiguates", None, None), ("disambiguates", "", None),
                 ("disambiguates", (True,), 1), ("disambiguates", (0,), 1),
                 ("palette", None, None), ("palette", "PRIVATE_PALETTE", None),
                 ("palette", (("load_case",),), 1), ("palette", (("load_case", ["PRIVATE_PALETTE"]),), 1))
        for field, bad, element in cases:
            with self.subTest(field=field, collection_type=type(bad).__name__, element=element):
                preview = preview_mapping(doc, [replace(claim, **{field: bad}), claim])
                target = self.target(preview, name)
                self.assertEqual(target.status, "pending")
                self.assertIsNone(target.selected)
                issue = preview.confirmation_issues[0]
                self.assertEqual((issue.confirmation_index, issue.code, issue.field, issue.item_index),
                                 (1, f"invalid_{field}", field, element))
                self.assertNotIn("PRIVATE_PALETTE", preview.to_json())

    def test_compatible_confirmations_merge_all_evidence_in_both_orders(self):
        doc = self.read("[Magnetics]\nRMSCurrent=20\n")
        name = "params.I_rms"
        first = self.claim(doc, name, 2, evidence_refs=("current test sheet", "operator log"),
                           palette=(("method", "measured"),))
        second = replace(first, evidence_refs=("load table",),
                         palette=(("load_case", "peak"), ("current_basis", "rms")))
        for supplied in ([first, second], [second, first]):
            with self.subTest(first_evidence=supplied[0].evidence_refs):
                target = self.target(preview_mapping(doc, supplied), name)
                self.assertEqual(target.status, "confirmed")
                selected = target.selected
                self.assertEqual((selected.value, selected.unit, selected.source.line_number), (20, "A", 2))
                self.assertEqual(dict(selected.evidence.palette),
                                 {"current_basis": "rms", "load_case": "peak", "method": "measured"})
                expected_refs = tuple(f"confirmation/{i}/evidence_refs/{j}" for i, claim in enumerate(supplied, 1)
                                      for j in range(1, len(claim.evidence_refs) + 1))
                self.assertEqual(selected.evidence.evidence_refs, expected_refs)
                self.assertEqual(selected.evidence.confirmation_indices, (1, 2))
                self.assertEqual(selected.evidence.physical_definition_refs,
                                 ("confirmation/1/physical_definition", "confirmation/2/physical_definition"))
        contradictory = replace(second, palette=(("method", "fem"),))
        for supplied in ([first, contradictory], [contradictory, first]):
            self.assertEqual(self.target(preview_mapping(doc, supplied), name).status, "conflict")
        partial_a = replace(first, physical_definition="")
        partial_b = replace(second, evidence_refs=())
        for supplied in ([partial_a, partial_b], [partial_b, partial_a]):
            target = self.target(preview_mapping(doc, supplied), name)
            self.assertEqual(target.status, "pending")
            self.assertIsNone(target.selected)

    def test_zero_missing_and_invalid_values_are_distinct(self):
        name = "params.U_bus"
        for raw in ("", "  ", "true", "FALSE", "NaN", "Inf", "-Infinity", "1E999", "1E-999", "not numeric"):
            with self.subTest(raw=raw):
                doc = self.read(f"[Magnetics]\nDCBusVoltage={raw}\n")
                target = self.target(preview_mapping(doc, [self.claim(doc, name, 2)]), name)
                self.assertEqual(target.status, "pending")
                self.assertIn("invalid_value", target.reason_codes)
                self.assertIsNone(target.selected)
        doc = self.read("[Magnetics]\nDCBusVoltage=0E-12\n")
        preview = preview_mapping(doc, [self.claim(doc, name, 2)])
        self.assertEqual(self.target(preview, name).selected.value, 0)
        self.assertEqual(self.target(preview, name).selected.raw_value, "0E-12")
        self.assertEqual(self.target(preview, "params.I_peak").status, "missing")

    def test_exact_case_and_case_only_sources(self):
        doc = self.read("[Magnetics]\nRMSCurrent=20\nrmscurrent=99\npeakcurrent=100\n")
        preview = preview_mapping(doc, [self.claim(doc, "params.I_rms", 2)])
        rms = self.target(preview, "params.I_rms")
        self.assertEqual(rms.selected.value, 20)
        self.assertEqual([r.source.line_number for r in rms.references], [3])
        self.assertIn("case_collision", rms.reason_codes)
        peak = self.target(preview, "params.I_peak")
        self.assertEqual(peak.status, "missing")
        self.assertEqual(peak.references[0].source.key, "peakcurrent")
        self.assertIn("case_collision", peak.reason_codes)

    def test_duplicate_sections_and_keys_require_acknowledged_lines(self):
        doc = self.read("[Magnetics]\nDCBusVoltage=9\nDCBusVoltage=10\n[Magnetics]\nDCBusVoltage=11\n")
        name = "params.U_bus"
        claim = self.claim(doc, name, 5)
        pending = self.target(preview_mapping(doc, [replace(claim, disambiguates=(2, 3))]), name)
        self.assertIn("ambiguous_source", pending.reason_codes)
        self.assertIsNone(pending.selected)
        allowed = self.target(preview_mapping(doc, [replace(claim, disambiguates=(1, 2, 3))]), name)
        self.assertEqual(allowed.status, "confirmed")
        self.assertEqual(allowed.selected.source.section_line_number, 4)
        self.assertEqual(allowed.selected.source.line_number, 5)
        wrong = preview_mapping(doc, [replace(claim, disambiguates=(1, 2, 3, 101))])
        self.assertEqual(wrong.confirmation_issues[0].code, "invalid_confirmation")
        self.assertIsNone(self.target(wrong, name).selected)

    def test_isolated_candidate_keeps_provenance_but_cannot_be_selected(self):
        doc = self.read("[Other]\n[Broken=1\nDCBusVoltage=9\n")
        name = "params.U_bus"
        preview = preview_mapping(doc, [self.claim(doc, name, 3)])
        target = self.target(preview, name)
        self.assertEqual(target.status, "pending")
        self.assertEqual(target.candidates[0].raw_value, "9")
        self.assertIsNone(target.candidates[0].source.section)
        self.assertEqual(target.candidates[0].source.line_number, 3)
        self.assertIn("isolated_source", target.reason_codes)
        self.assertEqual(preview.confirmation_issues[0].code, "invalid_confirmation")
        self.assertEqual([(d.code, d.line_number) for d in preview.diagnostics],
                         [("malformed_section", 2), ("record_without_section", 3)])

    def test_stale_confirmation_wrong_line_key_and_target(self):
        doc = self.read("[Magnetics]\nDCBusVoltage=10\n")
        name = "params.U_bus"
        claim = self.claim(doc, name, 2)
        cases = ((replace(claim, file_sha256="0" * 64), "stale_confirmation"),
                 (replace(claim, mapping_version=0), "stale_confirmation"),
                 (replace(claim, mapping_version=True), "stale_confirmation"),
                 (replace(claim, line_number=1), "invalid_confirmation"),
                 (replace(claim, key="SupplyVoltage"), "invalid_confirmation"),
                 (replace(claim, target="params.I_peak"), "invalid_confirmation"))
        for supplied, code in cases:
            with self.subTest(supplied=supplied):
                preview = preview_mapping(doc, [supplied])
                self.assertEqual(preview.confirmation_issues[0].code, code)
                self.assertFalse(any(t.selected for t in preview.targets))
        newer = self.read("[Magnetics]\nDCBusVoltage=11\n")
        self.assertEqual(preview_mapping(newer, [claim]).confirmation_issues[0].code, "stale_confirmation")

    def test_evidence_unit_and_role_gate(self):
        doc = self.read("[Magnetics]\nStatorConductor_Temperature=150.0\n")
        name = "reported.Tw"
        claim = self.claim(doc, name, 2)
        options = (({"role": "input"}, "unusable_role"), ({"role": "cache"}, "unusable_role"),
                   ({"source_unit": "K"}, "unit_mismatch"), ({"evidence_refs": ()}, "missing_evidence"),
                   ({"physical_definition": ""}, "unknown_basis"), ({"operating_point": ""}, "unknown_operating_point"),
                   ({"palette": (("convergence", "not_converged"),)}, "not_converged"))
        for updates, code in options:
            with self.subTest(updates=updates):
                target = self.target(preview_mapping(doc, [replace(claim, **updates)]), name)
                self.assertEqual(target.status, "pending")
                self.assertIn(code, target.reason_codes)
                self.assertIsNone(target.selected)
        self.assertEqual(self.target(preview_mapping(doc, [claim]), name).selected.value, 150)
        bad = replace(claim, palette=(("convergence", "not_converged"),))
        self.assertIsNone(self.target(preview_mapping(doc, [claim, bad]), name).selected)
        repeated = self.read("[Magnetics]\nStatorConductor_Temperature=150\nStatorConductor_Temperature=140\n")
        result = self.claim(repeated, name, 2, disambiguates=(3,))
        setting = self.claim(repeated, name, 3, role="input")
        target = self.target(preview_mapping(repeated, [result, setting]), name)
        self.assertEqual(target.status, "confirmed")
        self.assertEqual(target.selected.value, 150)

    def test_iron_loss_components_remain_independent_and_no_sum(self):
        doc = self.read("[Losses_At_RPM_Ref]\nStator_Iron_Loss_@Ref_Speed_[Back_Iron]=571.48\n"
                        "Stator_Iron_Loss_@Ref_Speed_[Tooth]=647.75\n")
        name = "params.Pfe"
        target = self.target(preview_mapping(doc, [self.claim(doc, name, 2, disambiguates=(3,))]), name)
        self.assertEqual([c.raw_value for c in target.candidates], ["571.48", "647.75"])
        self.assertEqual(target.status, "pending")
        self.assertIn("component_only", target.reason_codes)
        self.assertIsNone(target.selected)

    def test_privacy_filters_source_raw_values_evidence_and_diagnostics(self):
        doc = self.read("[Header]\nUser=PRIVATE_PERSON\nLicense=C:\\PRIVATE_LIC\n"
                        "[Magnetics]\nDCBusVoltage=C:\\PRIVATE_VALUE\nRMSCurrent=20\n"
                        "unrecognized PRIVATE_NOTE\n")
        valid = self.claim(doc, "params.I_rms", 6, operating_point="PRIVATE_POINT",
                           physical_definition="PRIVATE_DEF", evidence_refs=("PRIVATE_EVIDENCE",),
                           palette=(("method", "fem"), ("load_case", "PRIVATE_LOAD"), ("SECRET_ATTR", "peak")))
        sensitive = self.claim(doc, "params.U_bus", 5, source_unit="PRIVATE_UNIT")
        preview = preview_mapping(doc, [valid, sensitive, replace(valid, target="PRIVATE_TARGET")])
        payload = preview.to_json()
        self.assertNotIn("PRIVATE", payload)
        self.assertNotIn(self.path.name, payload)
        self.assertEqual(json.loads(payload)["file_sha256"], sha256(self.path.read_bytes()).hexdigest())
        rms = self.target(preview, "params.I_rms")
        self.assertEqual(rms.status, "pending")
        self.assertIn("invalid_palette", rms.reason_codes)
        self.assertIsNone(rms.selected)
        self.assertEqual(rms.candidates[0].confirmations[0].palette, (("method", "fem"),))
        self.assertEqual(rms.candidates[0].confirmations[0].invalid_palette_refs,
                         ("confirmation/1/palette/2", "confirmation/1/palette/3"))
        self.assertEqual(rms.candidates[0].operating_point, "op-1")
        bus = self.target(preview, "params.U_bus").candidates[0]
        self.assertTrue(bus.value_restricted)
        self.assertIsNone(bus.raw_value)
        self.assertEqual(bus.source.line_number, 5)
        self.assertTrue(doc.records[2].raw_value.endswith("PRIVATE_VALUE"))
        self.assertEqual(preview.diagnostics[0].line_number, 7)
        self.assertIsNone(preview.confirmation_issues[0].target)


if __name__ == "__main__":
    unittest.main()

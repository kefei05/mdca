"""P3.3 合成归档、串行回放和差异验收。"""
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from mdca import replay
from mdca.audit_core import audit as kernel_audit
from mdca.motorcad import parse_mot
from mdca.motorcad_mapping import MAPPING_VERSION, MappingConfirmation
from mdca.replay import (AuditConfig, AuditInput, BuildIdentity, MappingInput, ReplayBinding, ReplayError,
                         archive_run, compare_runs, load_manifest, replay_run)


def thermal_case(case_id="test-thermal", tw=53.333333333333336):
    params = {key: {"value": value, "unit": unit, "palette": {"method": "analytic"}, "source": "synthetic"}
              for key, value, unit in (("Pcu", 10, "W"), ("Pfe", 1, "W"), ("Peddy", 1.5, "W"),
                                       ("Ta", 20, "C"), ("Tref", 20, "C"), ("alpha", .004, "1/K"),
                                       ("Rws", .5, "K/W"), ("Rsa", 2, "K/W"))}
    return {"schema": "1.0", "case_id": case_id, "params": params,
            "limits": {"Tw_max": 155, "temperature_type": "mean"}, "reported": {} if tw is None else {"Tw": tw}}


def helium_c2a_case(*, copper_loss=100.0, include_current_and_resistance=True):
    """复现 Helium 第二轮 ctrl_block/resolved/coverage_lost 的合成 JSON 内容。"""
    params = {"Pcu": {"value": copper_loss, "unit": "W", "palette": {"temp_basis": "20C"}, "verified": True},
              "Pfe": {"value": 40.0, "unit": "W", "verified": True},
              "Ta": {"value": 40.0, "unit": "C", "verified": True}}
    if include_current_and_resistance:
        params["I_rms"] = {"value": 10.0, "unit": "A", "verified": True}
        params["R_phase"] = {"value": 0.5, "unit": "Ohm", "palette": {"temp_basis": "20C"}, "verified": True}
    return {"schema": "1.0", "case_id": "SYN-CTRL-01", "source_type": "human", "params": params,
            "limits": {"Tw_max": 155.0, "temperature_type": "mean"}}


class ReplayTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.out = self.directory / "archive"

    def write(self, name, content):
        path = self.directory / name
        path.write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode("utf-8"))
        return path

    def reports(self, run, *, slot="report"):
        return [json.loads((run / row[slot]["file"]).read_bytes()) if slot in row else None
                for row in load_manifest(run)["entries"]]

    def fingerprints(self, run):
        return {p.name: sha256(p.read_bytes()).hexdigest() for p in run.iterdir()}

    def claim(self, mot):
        return MappingConfirmation(file_sha256=parse_mot(mot).file_sha256, mapping_version=MAPPING_VERSION,
                                   target="params.U_bus", line_number=2, key="DCBusVoltage", source_unit="V",
                                   role="saved_result", operating_point="synthetic-private-op", basis="dc_bus",
                                   physical_definition="synthetic-private-definition", evidence_refs=("PRIVATE_EVIDENCE_A",))

    def test_mixed_batch_keeps_input_order_and_duplicate_id(self):
        a = self.write("a.json", thermal_case("dup"))
        bad = self.write("identity-private.json", b"{invalid")
        b = self.write("b.json", thermal_case("other"))
        c = self.write("c.json", thermal_case("dup", 50))
        config = AuditConfig(purpose="thermal")
        inputs = [AuditInput(key, path, config, retain_input=True) for key, path in
                  (("first", a), ("bad", bad), ("good", b), ("last", c))]
        run = archive_run(inputs, self.out)
        manifest = load_manifest(run)
        entries = manifest["entries"]
        self.assertEqual([r["sequence"] for r in entries], [1, 2, 3, 4])
        self.assertEqual([r["archive_status"] for r in entries], ["archived", "failed", "archived", "archived"])
        self.assertEqual(entries[1]["failure"], {"stage": "parse", "code": "invalid_case_json"})
        self.assertEqual([r["engineering_status"] for r in entries], ["PASS", None, "PASS", "BLOCK"])
        self.assertEqual(entries[0]["audit_case_id_sha256"], entries[3]["audit_case_id_sha256"])
        self.assertNotEqual(entries[0]["report"]["file"], entries[3]["report"]["file"])
        self.assertNotEqual(entries[0]["input_sha256"], entries[0]["case_hash"])
        self.assertNotIn("identity-private", (run / "manifest.json").read_text("utf-8"))
        self.assertEqual(compare_runs(run, replay_run(run, self.out))["counts"],
                         {"duplicate_identity": 2, "unavailable": 1, "same_engineering": 1})

    def test_repeated_replay_preserves_original_and_history(self):
        mot = self.write("model-private-file.mot", b"[Magnetics]\nDCBusVoltage=400\n")
        case = self.write("case.json", thermal_case())
        source_inputs = [MappingInput("model", mot), AuditInput("case", case, AuditConfig(purpose="thermal"), retain_input=True)]
        a = archive_run(source_inputs, self.out)
        history = self.fingerprints(a)
        original = mot.read_bytes()
        self.assertNotIn("input", load_manifest(a)["entries"][0])
        binding = {1: ReplayBinding(path=mot)}
        b = replay_run(a, self.out, bindings=binding)
        c = replay_run(a, self.out, bindings=binding)
        self.assertEqual(mot.read_bytes(), original)
        self.assertEqual(self.fingerprints(a), history)
        self.assertEqual(len({a.name, b.name, c.name}), 3)
        self.assertEqual(compare_runs(b, c)["counts"], {"same_engineering": 2})
        self.assertEqual(compare_runs(a, b)["counts"], {"same_engineering": 2})
        self.assertIsNone(load_manifest(a)["build"]["commit"])
        self.assertIsNone(load_manifest(a)["entries"][0]["engineering_status"])
        self.assertIsNone(self.reports(a)[0].get("engineering_audit"))
        with self.assertRaisesRegex(ReplayError, "run_exists"):
            archive_run(source_inputs, self.out, run_id=a.name)
        self.assertEqual(self.fingerprints(a), history)

    def test_mapping_order_equivalence_revocation_staleness_and_binding(self):
        mot = self.write("model.mot", b"[Magnetics]\nDCBusVoltage=400\n")
        one = self.claim(mot)
        two = replace(one, evidence_refs=("PRIVATE_EVIDENCE_B",), palette=(("load_case", "peak"),))
        first = archive_run([MappingInput("model", mot, (one, two))], self.out)
        reverse = archive_run([MappingInput("model", mot, (two, one))], self.out)
        row = compare_runs(first, reverse)["entries"][0]
        self.assertTrue(row["confirmation_order_changed"])
        self.assertNotEqual(row["before"]["confirmations_sha256"], row["after"]["confirmations_sha256"])
        self.assertEqual(row["comparison"], "same_engineering")
        self.assertEqual(row["changes"], [])
        self.assertNotIn("PRIVATE_EVIDENCE", (first / "manifest.json").read_text("utf-8"))
        self.assertNotIn("confirmations", load_manifest(first)["entries"][0])
        missing = replay_run(first, self.out, bindings={1: ReplayBinding(path=mot)})
        self.assertEqual(load_manifest(missing)["entries"][0]["failure"]["code"], "missing_confirmation_binding")
        changed_order = replay_run(first, self.out, bindings={1: ReplayBinding(path=mot, confirmations=(two, one))})
        self.assertEqual(load_manifest(changed_order)["entries"][0]["failure"]["code"], "confirmation_digest_mismatch")
        same_order = replay_run(first, self.out, bindings={1: ReplayBinding(path=mot, confirmations=(one, two))})
        self.assertEqual(compare_runs(first, same_order)["counts"], {"same_engineering": 1})
        revoked = archive_run([MappingInput("model", mot)], self.out)
        stale = archive_run([MappingInput("model", mot, (replace(one, file_sha256="0" * 64),),
                                          retain_input=True, retain_confirmations=True)], self.out)
        for current in (revoked, stale):
            report = compare_runs(first, current)["entries"][0]
            self.assertEqual(report["comparison"], "confirmations_changed")
            self.assertTrue(any(delta["path"] == "/targets/params.U_bus/status" for delta in report["changes"]))
        stale_replay = replay_run(stale, self.out)
        self.assertEqual(compare_runs(stale, stale_replay)["counts"], {"same_engineering": 1})
        self.assertEqual(self.reports(stale_replay)[0]["confirmation_issues"][0]["code"], "stale_confirmation")

    def test_mapping_reads_single_verified_byte_snapshot(self):
        old = b"[Magnetics]\nDCBusVoltage=400\n"
        mot = self.write("model.mot", old)
        engine = replay.parse_mot

        def change_origin(path):
            mot.write_bytes(b"[Magnetics]\nDCBusVoltage=999\n")
            self.assertNotEqual(path, mot)
            return engine(path)

        with patch("mdca.replay.parse_mot", side_effect=change_origin):
            run = archive_run([MappingInput("model", mot)], self.out)
        row = load_manifest(run)["entries"][0]
        self.assertEqual(row["input_sha256"], sha256(old).hexdigest())
        self.assertEqual(self.reports(run)[0]["file_sha256"], row["input_sha256"])
        b = replay_run(run, self.out, bindings={1: ReplayBinding(path=mot)})
        self.assertEqual(load_manifest(b)["entries"][0]["failure"]["code"], "input_digest_mismatch")

    def test_audit_retains_dual_candidates_missing_and_partial_and_unit_gates(self):
        cases = [thermal_case("dual", 50), thermal_case("missing", None),
                 thermal_case("partial"), thermal_case("units")]
        del cases[2]["params"]["Rws"]
        cases[3]["params"]["Pcu"]["unit"] = "kW"
        run = archive_run([AuditInput(c["case_id"], self.write(c["case_id"] + ".json", c), AuditConfig(purpose="thermal"))
                           for c in cases], self.out)
        views = self.reports(run, slot="view")
        reports = self.reports(run)
        self.assertEqual([v["status"] for v in views], ["BLOCK", "INCOMPLETE", "INCOMPLETE", "BLOCK"])
        check = "I1_thermal_kcl"
        self.assertEqual(len(views[0]["checks"][check]["evidence"]["Tw_fingerprint_candidates"]), 2)
        self.assertIn("Tw", views[1]["checks"][check]["missing_fields"])
        self.assertEqual(views[2]["coverage"]["required_executed"], 1)
        self.assertIn("Pcu", views[3]["checks"][check]["invalid_units"])
        self.assertEqual(reports[3]["consistency"]["thermal_single"], {})

    def test_controlled_external_evidence_rebinds_and_never_uses_same_named_file(self):
        source = self.write("sensor.bin", b"evidence")
        doc = thermal_case()
        doc["sources"] = [{"path": "sensor.bin", "sha256": sha256(b"evidence").hexdigest()}]
        path = self.write("case.json", doc)
        bad = archive_run([AuditInput("sensor", path)], self.out)
        self.assertEqual(load_manifest(bad)["entries"][0]["failure"]["code"], "missing_source_binding")
        unverified = replay_run(bad, self.out, bindings={1: ReplayBinding(path=path, source_paths=(source,))})
        self.assertEqual(load_manifest(unverified)["entries"][0]["failure"]["code"], "source_digest_missing")
        run = archive_run([AuditInput("sensor", path, AuditConfig(purpose="thermal"), (source,), True)], self.out)
        self.assertEqual(self.reports(run)[0]["provenance"]["sources"][0]["actual"], sha256(b"evidence").hexdigest())
        self.assertNotIn("sensor.bin", (run / "manifest.json").read_text("utf-8"))
        history = self.fingerprints(run)
        rebound = replay_run(run, self.out, bindings={1: ReplayBinding(source_paths=(source,))})
        self.assertEqual(compare_runs(run, rebound)["counts"], {"same_engineering": 1})
        source.write_bytes(b"changed")
        changed = replay_run(run, self.out, bindings={1: ReplayBinding(source_paths=(source,))})
        self.assertEqual(load_manifest(changed)["entries"][0]["failure"]["code"], "source_digest_mismatch")
        self.assertEqual(self.fingerprints(run), history)

    def test_corrupt_or_escaping_archives_fail_per_case_and_are_never_repaired(self):
        mot = self.write("mot.mot", b"[Magnetics]\nDCBusVoltage=400\n")
        first = archive_run([MappingInput("one", mot, retain_input=True), MappingInput("two", mot, retain_input=True)], self.out)
        manifest = load_manifest(first)
        corrupt = first / manifest["entries"][0]["input"]["file"]
        corrupt.write_bytes(b"changed archived input")
        manifest["entries"][1]["report"]["file"] = "../outside.json"
        (first / "manifest.json").write_text(json.dumps(manifest), "utf-8")
        history = self.fingerprints(first)
        second = replay_run(first, self.out, bindings={1: ReplayBinding(path=mot)})
        self.assertEqual([r["failure"]["code"] for r in load_manifest(second)["entries"]],
                         ["archive_digest_mismatch", "archive_reference_invalid"])
        self.assertEqual(compare_runs(first, second)["counts"], {"unavailable": 2})
        self.assertEqual(self.fingerprints(first), history)

    def test_configuration_and_confirmation_archives_distinguish_missing_and_bad_digest(self):
        mot = self.write("mot.mot", b"[Magnetics]\nDCBusVoltage=400\n")
        conf = (self.claim(mot),)
        first = archive_run([MappingInput(key, mot, conf, True, True) for key in ("a", "b", "c", "d")], self.out)
        manifest = load_manifest(first)
        (first / manifest["entries"][0]["confirmations"]["file"]).unlink()
        manifest["entries"][1].pop("configuration")
        manifest["entries"][2]["configuration"]["mapping_version"] = 99
        manifest["entries"][3]["configuration"]["mapping_version"] = 99
        manifest["entries"][3]["configuration_sha256"] = replay._digest(manifest["entries"][3]["configuration"])
        (first / "manifest.json").write_text(json.dumps(manifest), "utf-8")
        second = replay_run(first, self.out, bindings={1: ReplayBinding(confirmations=conf)})
        self.assertEqual([r["failure"]["code"] for r in load_manifest(second)["entries"]],
                         ["missing_confirmations", "missing_configuration", "configuration_digest_mismatch",
                          "unsupported_configuration_version"])

    def test_interrupted_run_has_no_manifest_and_is_not_reusable(self):
        mot = self.write("mot.mot", b"[Magnetics]\nDCBusVoltage=400\n")
        run_id = "1" * 32

        def interrupted():
            yield MappingInput("mot", mot)
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            archive_run(interrupted(), self.out, run_id=run_id)
        history = self.fingerprints(self.out / run_id)
        self.assertTrue(history)
        self.assertNotIn("manifest.json", history)
        with self.assertRaisesRegex(ReplayError, "run_incomplete"):
            replay_run(self.out / run_id, self.out)
        with self.assertRaisesRegex(ReplayError, "run_exists"):
            archive_run([MappingInput("mot", mot)], self.out, run_id=run_id)
        self.assertEqual(self.fingerprints(self.out / run_id), history)

    def test_precise_difference_coverage_loss_and_multifactor(self):
        path = self.write("case.json", thermal_case(tw=50))
        cfg = AuditConfig(purpose="thermal")
        first = archive_run([AuditInput("case", path, cfg)], self.out, build=BuildIdentity("1" * 40, False))

        check_id = "I1_thermal_kcl"

        def changed(case, *args, coherent=False, **kwargs):
            report = kernel_audit(case, *args, **kwargs)
            engine = report["engineering_audit"]
            engine["status"] = "INCOMPLETE"
            for row in engine["checks"]:
                if row["check"] == check_id:
                    row.update(status="SKIPPED", executed=False, anomaly=False, reason="synthetic_gate", evidence=None)
                if row["check"] == "I2_implied_resistance":
                    row["evidence"]["synthetic_residual"] = 0.12345678901234567
            if coherent:
                consistency = report["consistency"]
                consistency["checks_run"].remove(check_id)
                legacy_coverage = consistency["coverage"]
                legacy_coverage["audited"].remove(check_id)
                legacy_coverage["skipped"].append({"check": check_id})
                legacy_coverage["audited_count"] -= 1
                legacy_coverage["skipped_count"] += 1
                coverage = engine["coverage"]
                coverage["executed"].remove(check_id)
                coverage["unreviewed"].append(check_id)
                coverage["required_executed"] -= 1
                coverage["required_unreviewed"].append(check_id)
                coverage["required_fully_executed"].remove(check_id)
                node_rows = next(row["nodes"] for row in engine["checks"] if row["check"] == check_id)
                for node, outcome in node_rows.items():
                    if outcome["status"] == "EXECUTED":
                        outcome.update(status="SKIPPED", executed=False)
                        if node in coverage["required_nodes_executed"]:
                            coverage["required_nodes_executed"].remove(node)
                            coverage["required_nodes_unreviewed"].append(node)
            return report

        with patch("mdca.replay.audit", side_effect=changed):
            contradictory = replay_run(first, self.out, bindings={1: ReplayBinding(path=path)},
                                       build=BuildIdentity("2" * 40, False))
        held = compare_runs(first, contradictory)["entries"][0]
        self.assertEqual(held["comparison"], "needs_review")
        self.assertEqual(held["after"]["engineering_status"], "INCOMPLETE")
        self.assertEqual(held["coverage_events"], [])
        self.assertIn({"side": "after", "code": "execution_receipt_conflict",
                       "path": "/consistency/checks_run", "check": check_id}, held["archive_warnings"])

        with patch("mdca.replay.audit", side_effect=lambda *args, **kwargs: changed(*args, coherent=True, **kwargs)):
            second = replay_run(first, self.out, bindings={1: ReplayBinding(path=path)},
                                build=BuildIdentity("2" * 40, False))
        entry = compare_runs(first, second)["entries"][0]
        self.assertEqual(entry["comparison"], "version_changed")
        self.assertEqual(entry["before"]["engineering_status"], "BLOCK")
        self.assertEqual(entry["after"]["engineering_status"], "INCOMPLETE")
        delta = next(change for change in entry["changes"] if change["path"].endswith("/synthetic_residual"))
        self.assertEqual(delta["after"], 0.12345678901234567)
        self.assertFalse(delta["before_present"])
        self.assertIn("coverage_lost", [item["code"] for item in entry["coverage_events"]])
        self.assertNotIn("anomaly_resolved", [item["code"] for item in entry["coverage_events"]])
        path.write_text(json.dumps(thermal_case(tw=53.333333333333336)), encoding="utf-8")
        other = archive_run([AuditInput("case", path, cfg)], self.out, build=BuildIdentity("2" * 40, False))
        mixed = compare_runs(first, other)["entries"][0]
        self.assertEqual(mixed["comparison"], "multifactor")
        self.assertEqual(mixed["factors"], ["input_changed", "version_changed"])
        self.assertEqual(mixed["engineering_comparability"], "version_changed")
        paths = [change["path"] for change in mixed["changes"]]
        self.assertIn("/input/input_sha256", paths)
        self.assertFalse(any("/evidence" in field or field.startswith("/input/fields") for field in paths))
        self.assertTrue(mixed["before"]["report"]["sha256"] and mixed["after"]["report"]["sha256"])

    def test_thermal_resolution_respects_declared_method_and_load_case(self):
        cfg = AuditConfig(purpose="thermal")
        build = BuildIdentity("1" * 40, False)

        def archive(name, tw, method, *, param_load="continuous", report_load="continuous",
                    unrelated_method="analytic"):
            case = thermal_case(tw=tw)
            case.update(design_id="synthetic-design", point_id="synthetic-point")
            case["params"]["Pcu"]["palette"]["load_case"] = param_load
            case["params"]["n_rpm"] = {"value": 1000, "unit": "rpm", "palette": {"method": unrelated_method}}
            if method:
                case["reported"]["Tw"] = {"value": tw, "unit": "C",
                                          "palette": {"method": method, "load_case": report_load}}
            return archive_run([AuditInput("case", self.write(name + ".json", case), cfg)], self.out, build=build)

        corrected = 53.333333333333336
        first = archive("observed", 50, "measured")
        second = archive("recalculated", corrected, "analytic")
        entry = compare_runs(first, second)["entries"][0]
        event, = entry["coverage_events"]
        self.assertEqual((event["code"], event["original_code"], event["reason"]),
                         ("anomaly_resolution_needs_review", "anomaly_resolved", "measurement_basis_changed"))
        self.assertEqual(event["path"], "/checks/I1_thermal_kcl")
        self.assertTrue(event["before"]["anomaly"])
        self.assertFalse(event["after"]["anomaly"])
        path = "/input/reported/Tw/palette/method"
        self.assertEqual(event["measurement_basis_changes"], [{
            "before": [{"path": path, "value": "measured"}],
            "after": [{"path": path, "value": "analytic"}],
        }])

        repair = archive("repaired", corrected, "measured", unrelated_method="analytic")
        unrelated = archive("different-speed-method", corrected, "measured", unrelated_method="measured")
        legacy = archive("legacy", 50, None)
        for old, new in ((first, repair), (first, unrelated), (legacy, repair)):
            entry = compare_runs(old, new)["entries"][0]
            self.assertIn("anomaly_resolved", {event["code"] for event in entry["coverage_events"]})

        conflict = archive("conflicting-load-case", corrected, "measured", report_load="peak")
        entry = compare_runs(first, conflict)["entries"][0]
        self.assertEqual(entry["engineering_comparability"], "operating_context_changed")
        self.assertEqual(entry["comparability_paths"],
                         ["/params/Pcu/palette/load_case", "/reported/Tw/palette/load_case"])
        self.assertEqual(entry["after"]["engineering_status"], "PASS")
        self.assertFalse(entry["coverage_events"])

    def test_helium_c2a_input_changes_keep_resolution_and_coverage_loss(self):
        prior = archive_run([AuditInput("helium-control", self.write("ctrl_block_c2a.json", helium_c2a_case()))], self.out)
        check = "/checks/C2a_copper_loss_ohm"
        for name, doc, code, status in (
            ("ctrl_resolved_c2a.json", helium_c2a_case(copper_loss=150.0), "anomaly_resolved", "EXECUTED"),
            ("ctrl_coverage_lost.json", helium_c2a_case(include_current_and_resistance=False), "coverage_lost", "SKIPPED"),
        ):
            with self.subTest(name=name):
                current = archive_run([AuditInput("helium-control", self.write(name, doc))], self.out)
                result, = compare_runs(prior, current)["entries"]
                self.assertEqual(result["comparison"], "input_changed")
                self.assertEqual(result["factors"], ["input_changed"])
                self.assertEqual(result["before"]["engineering_status"], "BLOCK")
                self.assertEqual(result["after"]["engineering_status"], "INCOMPLETE")
                events = [event for event in result["coverage_events"] if event["path"] == check]
                self.assertEqual([event["code"] for event in events], [code])
                self.assertEqual(events[0]["before"]["status"], "EXECUTED")
                self.assertEqual(events[0]["after"]["status"], status)
                changes = {item["path"]: (item["before"], item["after"]) for item in result["changes"]}
                if status == "EXECUTED":
                    self.assertEqual(changes["/input/fields/params/Pcu/value"], (100.0, 150.0))
                    self.assertEqual(changes[check + "/evidence/comparison/reported"], (100.0, 150.0))
                else:
                    self.assertEqual(changes[check + "/status"], ("EXECUTED", "SKIPPED"))

    def test_incomparable_operating_point_or_scope_retains_execution_only(self):
        original = helium_c2a_case()
        original["params"]["Pcu"]["palette"]["load_case"] = "peak"
        prior = archive_run([AuditInput("helium-control", self.write("peak.json", original))], self.out)
        check = "/checks/C2a_copper_loss_ohm"
        for purpose, include_current, expected in ((None, True, "input_changed"), ("thermal", False, "multifactor")):
            with self.subTest(purpose=purpose, include_current=include_current):
                doc = helium_c2a_case(copper_loss=150.0, include_current_and_resistance=include_current)
                doc["params"]["Pcu"]["palette"]["load_case"] = "continuous"
                path = self.write("continuous.json", doc)
                current = archive_run([AuditInput("helium-control", path, AuditConfig(purpose=purpose))], self.out)
                result, = compare_runs(prior, current)["entries"]
                self.assertEqual(result["comparison"], expected)
                changes = {item["path"]: (item["before"], item["after"]) for item in result["changes"]}
                self.assertFalse(any("/evidence" in path or path.startswith("/input/fields") for path in changes))
                events = [event for event in result["coverage_events"] if event["path"] == check]
                if include_current:
                    self.assertEqual(changes[check + "/anomaly"], (True, False))
                    self.assertEqual(events, [])
                else:
                    self.assertEqual(changes[check + "/status"], ("EXECUTED", "SKIPPED"))
                    self.assertEqual([event["code"] for event in events], ["coverage_lost"])
                    self.assertNotIn("evidence", events[0]["before"])
        scope_change = archive_run([AuditInput("helium-control", self.directory / "peak.json",
                                              AuditConfig(purpose="thermal"))], self.out)
        result, = compare_runs(prior, scope_change)["entries"]
        self.assertEqual(result["comparison"], "configuration_changed")
        self.assertEqual(result["engineering_comparability"], "configuration_changed")
        self.assertTrue(any(item["path"].endswith("/required") for item in result["changes"]))

    def test_comparability_paths_use_only_public_fields_for_winning_reason(self):
        from mdca.replay_compare import _audit_comparability

        case = {"audit_case_id_sha256": "same-id"}
        private = "synthetic/private~field"

        def compare(before, after, **changes):
            a, b = ({"_declared_input": document, "status": "BLOCK"} for document in (before, after))
            flags = {"scope_change": False, "version_change": False, **changes}
            return _audit_comparability(case, case, a, b, **flags)

        base = {"Pcu": {"unit": "W", "palette": {"end_winding": "included"}},
                "Ta": {"value": 20}, private: {"unit": "SYN-PRIVATE-A"}}
        changed = {private: {"unit": "SYN-PRIVATE-B"}, "Ta": {"value": 20},
                   "Pcu": {"unit": "kW", "palette": {"end_winding": "excluded"}}}
        self.assertEqual(compare({"params": base}, {"params": changed}),
                         ("measurement_basis_changed", ["/params/Pcu/palette/end_winding", "/params/Pcu/unit"]))
        self.assertEqual(compare({"params": {private: base[private]}}, {"params": {private: changed[private]}}),
                         ("measurement_basis_changed", []))
        self.assertEqual(compare({"params": base}, {"params": changed}, scope_change=True),
                         ("configuration_changed", []))
        self.assertEqual(compare({"params": base}, {"params": changed}, version_change=True),
                         ("version_changed", []))

        changed["Ta"] = {"value": 21}
        self.assertEqual(compare({"params": base, "limits": {"temperature_type": "mean"}},
                                 {"params": changed, "limits": {"temperature_type": "hotspot"},
                                  "meta": {private: "SYN-PRIVATE"}}),
                         ("operating_context_changed", ["/limits/temperature_type", "/meta", "/params/Ta/value"]))
        self.assertEqual(compare({"params": base}, {"params": {**changed, "Ta": {"value": None},
                                                             "n_rpm": {"value": 100}}}),
                         ("context_unavailable", ["/params/Ta/value", "/params/n_rpm/value"]))
        self.assertEqual(compare({"params": {}}, {"params": {"Ta": {"value": None}}}), ("comparable", []))
        self.assertEqual(compare(None, {"params": changed}), ("context_unavailable", []))

    def test_old_audit_state_is_unknown_and_preview_cannot_be_a_formal_case(self):
        path = self.write("preview.json", {"schema": "1.0", "preview_version": 1, "targets": []})
        report_path = self.write("report.json", {**thermal_case(), "audit": {"overall_status": "AUDIT_PASS"}})
        with patch("mdca.replay.audit") as engine:
            bad = archive_run([AuditInput("preview", path), AuditInput("report", report_path)], self.out)
            self.assertEqual([row["failure"]["code"] for row in load_manifest(bad)["entries"]], ["not_formal_case"] * 2)
            engine.assert_not_called()
        old = replay.audit_view({"audit": {"overall_status": "AUDIT_PASS"}})
        self.assertEqual(old["status"], "UNKNOWN")
        self.assertEqual(old["precision"], "precision_limited")


if __name__ == "__main__":
    unittest.main()

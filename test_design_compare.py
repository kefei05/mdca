"""P4.1 方案比较的归档入口与工程口径回归。"""

from copy import deepcopy
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mdca.audit_draft import compile_draft
from mdca.audit_loop import AuditLoopError, audit_loop
from mdca.replay import AuditConfig, _build
from test_audit_loop import _case
from test_replay import thermal_case


_CONTEXT = {"speed_rpm": 3000, "torque_Nm": 8, "cooling": "water", "steady": True, "evidence": "RUN-1#2"}
_SCORING = {"version": "SYN-v1", "rules": [
    {"metric": "margin_K", "direction": "higher", "low": 65, "high": 115, "weight": .6},
    {"metric": "abs_residual_K", "direction": "lower", "low": 0, "high": .5, "weight": .4},
]}


def _reasons(row):
    return {reason["code"] for reason in row["reasons"]}


def _events(row):
    return {event["code"] for event in row["events"]}


def _draft_thermal_case(case_id, *, method="measured", point_id="op"):
    case = thermal_case(case_id)
    values = {f"params.{key}": (record["value"], record["unit"]) for key, record in case["params"].items()}
    values.update({"reported.Tw": (case["reported"]["Tw"], "C"), "limits.Tw_max": (155, "C")})
    fields = {key: {"mode": "manual", "value": str(value), "unit": unit, "evidence": "SYN-BENCH-01",
                    "method": method if key == "reported.Tw" else "analytic"}
              for key, (value, unit) in values.items()}
    result = compile_draft({"case_id": case_id, "design_id": "synth", "version": "v1", "point_id": point_id,
                            "temperature_type": "mean", "fields": fields})
    if not result["ready"]:
        raise AssertionError(result["issues"])
    return json.loads(result["text"])


class DesignCompareTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "audit"

    def request(self, **payload):
        return audit_loop(self.root, json.dumps(payload).encode("utf-8"))

    def archive(self, *documents, **identity):
        labels = {"design_id": "synth", "version": "v1", "point_id": "op", **identity}
        return self.request(action="run", confirmed=True, cases=[_case(doc) for doc in documents], **labels)["run"]["ref"]

    def compare(self, *items, context=_CONTEXT, scoring=_SCORING):
        picks = [{"ref": ref, "sequence": sequence} for ref, sequence in items]
        return self.request(action="compare_designs", items=picks, context=context, scoring=scoring)["comparison"]

    def fingerprints(self):
        return {path.relative_to(self.root): sha256(path.read_bytes()).hexdigest()
                for path in self.root.rglob("*") if path.is_file()}

    def test_four_selected_cases_show_original_order_unrounded_values_and_scores(self):
        a, b, c, d = (thermal_case("SYN-" + name, tw) for name, tw in
                       (("A", 50.2), ("B", 55.05), ("C", 50), ("D", None)))
        a["params"]["Peddy"]["value"], b["params"]["Peddy"]["value"] = 0, 2.25
        run = self.archive(a, b, c, d)
        before = self.fingerprints()
        result = self.compare(*[(run, index) for index in range(1, 5)])
        rows = result["cases"]
        self.assertEqual([row["case_id"] for row in rows], ["SYN-A", "SYN-B", "SYN-C", "SYN-D"])
        self.assertEqual([row["engineering_status"] for row in rows], ["PASS", "PASS", "BLOCK", "INCOMPLETE"])
        self.assertEqual([row["score"]["status"] for row in rows], ["scored", "scored", "paused", "paused"])
        self.assertEqual(rows[0]["metrics"]["margin_K"]["value"], 105)
        self.assertEqual(rows[0]["metrics"]["limit_C"]["path"], "/input/limits/Tw_max")
        # A 的模型温度为 50 °C，申报十进制 50.2 °C 对应精确残差 1/5 K。
        residual = Fraction("50.2") - 50
        self.assertEqual(rows[0]["metrics"]["residual_K"]["value"], float(residual))
        self.assertAlmostEqual(rows[0]["score"]["total"], 72)
        for contribution, expected in zip(rows[0]["score"]["contributions"], (48, 24)):
            self.assertAlmostEqual(contribution["contribution"], expected)
        self.assertEqual(rows[1]["deltas"]["margin_K"], -5)
        self.assertEqual(rows[2]["metrics"]["model_C"]["value"], 53.333333333333336)
        self.assertEqual(rows[2]["metrics"]["margin_K"]["value"], 155 - 53.333333333333336)
        self.assertIn("anomaly_added", _events(rows[2]))
        self.assertIsNone(rows[3]["deltas"]["margin_K"])
        self.assertIn("coverage_lost", _events(rows[3]))
        self.assertEqual(self.fingerprints(), before)

    def test_different_design_and_version_are_explicitly_selected(self):
        one = self.archive(thermal_case())
        another = self.archive(thermal_case(tw=53.4), design_id="alt", version="v2")
        result = self.compare((one, 1), (another, 1))
        self.assertEqual([row["case_id"] for row in result["cases"]], ["test-thermal", "test-thermal"])
        self.assertEqual(result["cases"][1]["design_id"], "alt")
        self.assertEqual(result["cases"][1]["design_version"], "v2")
        self.assertEqual(result["cases"][1]["comparability"]["status"], "comparable")
        self.assertAlmostEqual(result["cases"][1]["deltas"]["tw_C"], 53.4 - 53.333333333333336)

    def test_no_context_or_bad_scoring_leaves_readable_results(self):
        one = self.archive(thermal_case("left"), thermal_case("right", 53.4))
        for context, code in ((None, "context_missing"), ({**_CONTEXT, "steady": 1}, "context_invalid"),
                              ({**_CONTEXT, "speed_rpm": True}, "context_invalid"),
                              ({**_CONTEXT, "evidence": "需实机确认"}, "context_invalid"),
                              ({**_CONTEXT, "evidence": "unknown"}, "context_invalid"),
                              ({**_CONTEXT, "evidence": "pending"}, "context_invalid"),
                              ({**_CONTEXT, "evidence": "Not sure ."}, "context_invalid"),
                              ({**_CONTEXT, "evidence": "C:/private/trace"}, "context_invalid"),
                              ({**_CONTEXT, "evidence": "https://example.org/run"}, "context_invalid"),
                              ({**_CONTEXT, "evidence": "a" * 129}, "context_invalid"),
                              ({**_CONTEXT, "cooling": "-"}, "context_invalid"),
                              ({**_CONTEXT, "cooling": "a=/home/secret/file"}, "context_invalid")):
            result = self.compare((one, 1), (one, 2), context=context)
            row = result["cases"][1]
            self.assertIn(code, _reasons(row["comparability"]))
            self.assertEqual(row["metrics"]["tw_C"]["value"], 53.4)
            self.assertTrue(all(value is None for value in row["deltas"].values()))
            self.assertIsNone(row["score"]["total"])
        invalid = [None, [], {"version": "", "rules": _SCORING["rules"]},
                   {**_SCORING, "version": "待确认"},
                   {**_SCORING, "version": "pending"},
                   {"version": "v1", "rules": [_SCORING["rules"][0]]},
                   {"version": "v1", "rules": [{**_SCORING["rules"][0], "weight": 1, "low": True}]},
                   {"version": "v1", "rules": [{**_SCORING["rules"][0], "weight": 1, "low": float("nan")}]},
                   {"version": "v1", "rules": [{**_SCORING["rules"][0], "weight": .5}] * 2}]
        for scoring in invalid:
            result = self.compare((one, 1), (one, 2), scoring=scoring)
            self.assertEqual(result["scoring"]["status"], "not_requested" if scoring is None else "invalid")
            row = result["cases"][1]
            self.assertEqual(row["comparability"]["status"], "comparable")
            self.assertIsNotNone(row["deltas"]["tw_C"])
            self.assertEqual(row["score"]["contributions"], [])
        result = self.compare((one, 1), (one, 2), context={**_CONTEXT, "cooling": "water at 3 L/min"})
        self.assertEqual(result["context"]["status"], "confirmed")

    def test_conflicting_context_inputs_block_all_deltas(self):
        base = thermal_case("left")
        base["params"]["Pcu"]["palette"]["load_case"] = "rated"
        one = self.archive(base)
        changes = [
            ("speed_conflict", {"meta": {"n_rpm": 2999}}),
            ("speed_conflict", {"meta": {"n_rpm": {"value": "2999", "unit": "rpm"}}}),
            ("torque_conflict", {"meta": {"T_out": {"value": 9, "unit": "N·m"}}}),
            ("cooling_conflict", {"meta": {"cooling": "air"}}),
            ("steady_conflict", {"meta": {"steady": False}}),
            ("point_id_conflict", {"meta": {"point_id": "op2"}}),
            ("node_conflict", {"limits": {"Tw_max": 155, "temperature_type": "hotspot"}}),
            ("node_conflict", {"reported": {"Tw": {"value": 53.4, "unit": "C",
                                                   "palette": {"temp_basis": "hotspot"}}}}),
            ("basis_unavailable", {"limits": {"Tw_max": 155}}),
            ("unit_conflict", {"limits": {"Tw_max": {"value": 155, "unit": "K"}, "temperature_type": "mean"}}),
            ("method_conflict", {"reported": {"Tw": 53.4, "Tw_unc": 6}}),
        ]
        for code, update in changes:
            with self.subTest(code=code, update=update):
                document = {**base, **update, "case_id": "right"}
                other = self.archive(document)
                row = self.compare((one, 1), (other, 1))["cases"][1]
                self.assertIn(code, _reasons(row["comparability"]))
                self.assertIsNone(row["deltas"]["Pcu_W"])
                self.assertNotIn("anomaly_resolved", _events(row))
                if code in ("node_conflict", "basis_unavailable") and (
                        document["limits"].get("temperature_type") != "hotspot"):
                    self.assertIsNone(row["metrics"]["margin_K"]["value"])
        for key, changes, code in (
            ("Pcu", {"palette": {"method": "analytic", "load_case": "peak"}}, "load_case_conflict"),
            ("Pcu", {"palette": {"method": "measured", "load_case": "rated"}}, "method_conflict"),
            ("Pcu", {"unit": "J"}, "unit_conflict"),
            ("Ta", {"value": 25}, "ambient_conflict"),
        ):
            other = deepcopy(base)
            other["params"][key].update(changes)
            run = self.archive(other)
            row = self.compare((one, 1), (run, 1))["cases"][1]
            self.assertIn(code, _reasons(row["comparability"]))
            self.assertIsNone(row["deltas"]["margin_K"])
            if code == "unit_conflict":
                self.assertIsNone(row["metrics"]["Pcu_W"]["value"])
                self.assertEqual(row["metrics"]["Pcu_W"]["basis"]["declared"]["unit"], "J")
                self.assertIsNone(row["metrics"]["model_C"]["value"])

    def test_scope_and_build_change_cannot_be_overridden(self):
        one = self.archive(thermal_case())
        alternate = self.archive(thermal_case(), point_id="other")
        with patch("mdca.replay._build", side_effect=lambda ident: {**_build(ident), "code_sha256": "b" * 64}):
            changed_build = self.archive(thermal_case())
        with patch("mdca.audit_loop.AuditConfig", side_effect=lambda purpose: AuditConfig(("thermal",), purpose)):
            changed_config = self.archive(thermal_case())
        rows = self.compare((one, 1), (alternate, 1), (changed_build, 1), (changed_config, 1))["cases"]
        for row, reason in zip(rows[1:], ("point_id_conflict", "audit_build_conflict", "audit_config_conflict")):
            self.assertIn(reason, _reasons(row["comparability"]))
            self.assertTrue(all(value is None for value in row["deltas"].values()))

    def test_nested_operating_points_and_domain_cannot_be_overridden(self):
        variants = [
            ({"operating_point": {"id": "op", "n_rpm": 3000}}, None),
            ({"operating_point": {"id": "op", "n_rpm": 500}}, "speed_conflict"),
            ({"meta": {"operating_point": {"id": "op", "speed_rpm": 1000}}}, "speed_conflict"),
            ({"meta": {"operating_point": {"id": "op", "unparsed_speed": 1000}}}, "basis_unavailable"),
            ({"operating_points": [{"id": "op", "n_rpm": 3000}, {"id": "other", "n_rpm": 500}]}, None),
            ({"operating_points": [{"id": "op", "n_rpm": 3000}, {"id": "op", "n_rpm": 500}]},
             "point_id_conflict"),
            ({"operating_points": [{"id": "other", "n_rpm": 3000}]}, "point_id_conflict"),
            ({"domain": {"n_rpm": {"interval": [4000, 5000]}}}, "speed_conflict"),
            ({"domain": {"T_out": [0, 10], "Ta": [10, 30]}}, None),
        ]
        run = self.archive(thermal_case("baseline"), *(
            {**thermal_case(f"variant-{index}"), **fields} for index, (fields, _) in enumerate(variants)))
        for sequence, (_, expected) in enumerate(variants, start=2):
            with self.subTest(sequence=sequence):
                row = self.compare((run, 1), (run, sequence))["cases"][1]
                if expected:
                    self.assertIn(expected, _reasons(row["comparability"]))
                    self.assertIsNone(row["deltas"]["Pcu_W"])
                    self.assertIsNone(row["score"]["total"])
                else:
                    self.assertEqual(row["comparability"]["status"], "comparable")
                    self.assertEqual(row["deltas"]["Pcu_W"], 0)

    def test_single_sided_copper_loss_definition_and_reference_temperature(self):
        baseline, missing, shifted, unknown = (thermal_case(name) for name in ("baseline", "missing", "shifted", "unknown"))
        for case in (baseline, shifted, unknown):
            case["params"]["Pcu"]["palette"]["end_winding"] = "included"
        shifted["params"]["Tref"]["value"] = 25
        unknown["reported"].clear()
        del unknown["params"]["Tref"]
        run = self.archive(baseline, missing, shifted, unknown)
        rows = self.compare((run, 1), (run, 2), (run, 3), (run, 4))["cases"]
        for row, code in zip(rows[1:], ("basis_unavailable", "method_conflict", "basis_unavailable")):
            self.assertIn(code, _reasons(row["comparability"]))
            self.assertIsNone(row["deltas"]["Pcu_W"])
            self.assertIsNone(row["score"]["total"])

    def test_operating_current_values_and_units_do_not_cross_contexts(self):
        baseline, changed, bad_unit = (thermal_case(name) for name in ("baseline", "changed", "bad-unit"))
        for case in (baseline, changed, bad_unit):
            case["params"]["I_rms"] = {"value": 10, "unit": "A", "palette": {"method": "analytic"}}
            case["params"]["I_peak"] = {"value": 14, "unit": "A", "palette": {"method": "analytic"}}
        changed["params"]["I_rms"]["value"] = 9
        bad_unit["params"]["I_peak"]["unit"] = "mA"
        run = self.archive(baseline, changed, bad_unit)
        rows = self.compare((run, 1), (run, 2), (run, 3))["cases"]
        for row, code in zip(rows[1:], ("current_conflict", "unit_conflict")):
            self.assertIn(code, _reasons(row["comparability"]))
            self.assertIsNone(row["deltas"]["tw_C"])

    def test_compiled_draft_winding_methods_and_points_are_bound_to_archives(self):
        measured = _draft_thermal_case("measured")
        same = _draft_thermal_case("same")
        transient = _draft_thermal_case("transient", method="fem_transient")
        target = _draft_thermal_case("target", method="design_target")
        different = _draft_thermal_case("different", point_id="P2")
        unmarked = thermal_case("unmarked")
        malformed = _draft_thermal_case("malformed")
        malformed["audit_draft"]["fields"]["reported.Tw"]["method"] = "private-free-text"
        stale = _draft_thermal_case("stale")
        stale["audit_draft"]["fields"]["reported.Tw"]["value"] = "21"
        run = self.archive(measured, same, transient, target, different, unmarked, malformed, stale)
        baseline, same_row, transient_row, target_row = self.compare((run, 1), (run, 2), (run, 3), (run, 4))["cases"]
        self.assertEqual(baseline["reported_method"], "measured")
        self.assertEqual(same_row["score"]["status"], "scored")
        for row, method in zip((transient_row, target_row), ("fem_transient", "design_target")):
            self.assertEqual(row["reported_method"], method)
            self.assertIn("method_conflict", _reasons(row["comparability"]))
            self.assertIsNone(row["deltas"]["tw_C"])
            self.assertIsNone(row["score"]["total"])
        for picks in (((5, "point_id_conflict"), (6, "basis_unavailable")),
                      ((7, "basis_unavailable"), (8, "basis_unavailable"))):
            rows = self.compare((run, 1), (run, picks[0][0]), (run, picks[1][0]))["cases"][1:]
            for row, (seq, code) in zip(rows, picks):
                self.assertEqual(row["reported_method"], "measured" if seq == 5 else None)
                self.assertIn(code, _reasons(row["comparability"]))
                self.assertIsNone(row["deltas"]["tw_C"])
                self.assertIsNone(row["score"]["total"])

    def test_conservative_unverified_and_unconverged_inputs_keep_audit_status_without_score(self):
        cases = [thermal_case(name) for name in ("baseline", "eligible", "unverified", "unconverged")]
        cases[2]["params"]["Pcu"].update(verified=False, conservatism="conservative")
        cases[3]["params"]["Pcu"]["palette"]["convergence"] = "not_converged"
        run = self.archive(*cases)
        rows = self.compare(*[(run, sequence) for sequence in range(1, 5)])["cases"]
        self.assertEqual([row["engineering_status"] for row in rows], ["PASS"] * 4)
        self.assertEqual([row["score"]["status"] for row in rows], ["scored", "scored", "paused", "paused"])
        for row, code in zip(rows[2:], ("unverified_input", "input_not_converged")):
            self.assertEqual(row["comparability"]["status"], "comparable")
            self.assertEqual(row["deltas"]["Pcu_W"], 0)
            self.assertIn(code, _reasons(row["score"]))
            self.assertIn(code, _reasons({"reasons": row["risks"]}))

    def test_anomaly_resolution_requires_retained_coverage_and_evidence(self):
        blocked = self.archive(thermal_case("before", 50))
        complete = self.archive(thermal_case("complete"))
        missing_winding = self.archive(thermal_case("missing", None))
        assumed = thermal_case("defaulted", 50)
        del assumed["params"]["Peddy"]
        defaulted = self.archive(assumed)
        targets = self.compare((blocked, 1), (complete, 1), (missing_winding, 1), (defaulted, 1))["cases"][1:]
        self.assertIn("anomaly_resolved", _events(targets[0]))
        self.assertIn("coverage_lost", _events(targets[1]))
        self.assertNotIn("basis_weakened", _events(targets[1]))
        self.assertNotIn("anomaly_resolved", _events(targets[1]))
        self.assertIn("basis_weakened", _events(targets[2]))
        self.assertNotIn("anomaly_resolved", _events(targets[2]))
        self.assertIn("default_assumption", _reasons(targets[2]["score"]))
        self.assertEqual(targets[2]["metrics"]["model_C"]["basis"]["defaults"][0]["field"], "Peddy")
        self.assertIsNone(targets[0]["score"]["total"])

    def test_apparent_resolution_with_unconfirmed_evidence_requires_review(self):
        blocked = thermal_case("blocked", tw=50)
        clean, unverified, unconverged = (thermal_case(name) for name in ("clean", "unverified", "unconverged"))
        unverified["params"]["Pcu"].update(verified=False, conservatism="conservative")
        unconverged["params"]["Pcu"]["palette"]["convergence"] = "not_converged"
        run = self.archive(blocked, clean, unverified, unconverged)
        rows = self.compare(*[(run, sequence) for sequence in range(1, 5)])["cases"]
        self.assertEqual([row["engineering_status"] for row in rows], ["BLOCK", "PASS", "PASS", "PASS"])
        self.assertIn("anomaly_resolved", _events(rows[1]))
        for row, risk in zip(rows[2:], ("unverified_input", "input_not_converged")):
            self.assertNotIn("anomaly_resolved", _events(row))
            self.assertTrue(any(event["code"] == "basis_weakened" and event["review_required"]
                                and event["after"] == risk and event["finding_code"] == "I1_kcl_violation"
                                for event in row["events"]))

    def test_uncertainty_only_change_is_not_anomaly_resolution(self):
        blocked = self.archive(thermal_case(tw=50))
        relaxed = thermal_case(tw=50)
        relaxed["reported"]["Tw_unc"] = 6
        alternate = self.archive(relaxed)
        row = self.compare((blocked, 1), (alternate, 1))["cases"][1]
        self.assertEqual(row["engineering_status"], "PASS")
        self.assertIn("method_conflict", _reasons(row["comparability"]))
        self.assertNotIn("anomaly_resolved", _events(row))

    def test_negative_margin_and_outside_scale_pause_without_reweighting(self):
        base = thermal_case("base")
        negative = thermal_case("negative")
        negative["limits"]["Tw_max"] = 50
        out_of_scale = thermal_case("outside")
        out_of_scale["limits"]["Tw_max"] = 173
        run = self.archive(base, negative, out_of_scale)
        result = self.compare((run, 1), (run, 2), (run, 3))
        self.assertIn("insufficient_eligible_cases", _reasons(result["scoring"]))
        base, negative, outside = result["cases"]
        self.assertEqual(negative["engineering_status"], "PASS")
        self.assertLess(negative["metrics"]["margin_K"]["value"], 0)
        self.assertIn("negative_margin", _reasons(negative["score"]))
        self.assertIn("metric_out_of_scale", _reasons(outside["score"]))
        for row in (base, negative, outside):
            self.assertIsNone(row["score"]["total"])
            self.assertEqual(row["score"]["contributions"], [])

    def test_failed_selection_is_reported_but_duplicate_identity_is_rejected(self):
        invalid = {"schema": "1.0", "case_id": "invalid"}
        ref = self.archive(invalid, thermal_case("available"))
        first, second = self.compare((ref, 2), (ref, 1))["cases"]
        self.assertEqual(first["engineering_status"], "PASS")
        self.assertEqual(second["archive_status"], "failed")
        self.assertEqual(second["failure"]["code"], "not_formal_case")
        self.assertIn("archive_unavailable", _reasons(second["comparability"]))
        self.assertIn("coverage_lost", _events(second))
        dupe = self.archive(thermal_case(), thermal_case())
        with self.assertRaisesRegex(AuditLoopError, "duplicate_design_selection"):
            self.compare((dupe, 1), (dupe, 2))

    def test_entry_must_bind_to_local_receipt_and_original_sequence(self):
        ref = self.archive(thermal_case("a"), thermal_case("b"))
        for items in (
            [{"ref": ref, "sequence": True}, {"ref": ref, "sequence": 2}],
            [{"ref": ref, "sequence": 3}, {"ref": ref, "sequence": 2}],
            [{"ref": ref, "sequence": 1, "engineering_status": "PASS"}, {"ref": ref, "sequence": 2}],
            [{"ref": {**ref, "run_id": "../outside"}, "sequence": 1}, {"ref": ref, "sequence": 2}],
        ):
            with self.assertRaisesRegex(AuditLoopError, "invalid_audit_request"):
                self.request(action="compare_designs", items=items, context=None, scoring=None)
        with self.assertRaisesRegex(AuditLoopError, "duplicate_design_selection"):
            self.compare((ref, 1), (ref, 1))
        with self.assertRaisesRegex(AuditLoopError, "audit_archive_mismatch"):
            self.compare((ref, 1), ({**ref, "sha256": "a" * 64}, 2))
        snapshot = self.root / ref["run_id"] / "000002.input.json"
        snapshot.write_bytes(snapshot.read_bytes() + b" ")
        with self.assertRaisesRegex(AuditLoopError, "audit_archive_mismatch"):
            self.compare((ref, 1), (ref, 2))


if __name__ == "__main__":
    unittest.main()

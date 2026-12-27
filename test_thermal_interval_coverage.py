"""核对热区间覆盖、温度证据与工程状态的联动。"""

from copy import deepcopy
from fractions import Fraction
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mdca import audit, grading
from mdca.audit_core import audit as audit_with_plugin, parse_case_doc
from mdca.engineering_display import engineering_state, external_review, thermal_interval_lines
from mdca.review import review_lines, review_one
from mdca.thermal_interval_coverage import _canonical_fraction

from test_engineering_display import cli, fixture


def _document():
    return fixture("G12")


def _audit(raw, plugins=("thermal",)):
    return audit(parse_case_doc(raw, "synthetic-interval.json"), plugins=plugins, purpose="thermal")


def _coverage(report):
    return report["engineering_audit"]["thermal_interval_coverage"]


def _scaling():
    geometry = {"Z": 48, "P_slot": 12, "L": 50, "D_gap": 70, "g": 0.6, "A_case": 0.017, "L_ins": 0.2}
    return {"reference_geometry": dict(geometry), "geometry": geometry, "relative_uncertainty": 0.05,
            "reference_R": {"Rws": 1, "Rsa": 2, "Rrs": 3}}


class ThermalIntervalCoverageTest(unittest.TestCase):
    def test_fixed_point_crossing_is_visible_beside_unchanged_iteration(self):
        raw = _document()
        for key, value in {"Pcu": 25, "Pfe": 5, "Peddy": 0, "Ta": 30}.items():
            raw["params"][key]["value"] = value
        raw["params"]["Ta"]["interval"] = [20, 50]
        raw["limits"]["Tw_max"] = 184.28570118948963
        raw["reported"]["Tw"] = float(Fraction(1090, 7))
        report = _audit(raw)
        self.assertEqual(report["verdict_box"]["status"], "MODEL_REVIEW")
        self.assertEqual(report["verdict_box"]["reasons"], ["temperature_bound_crosses_limit"])
        self.assertTrue(report["box_coupling"]["Tw_hi_raw"] < raw["limits"]["Tw_max"] < Fraction(1290, 7))
        winding = _coverage(report)["winding"]
        self.assertEqual(winding["compared_interval_C"][1], 184.28568809326498)
        self.assertEqual(winding["corrected_interval_C"], [141.429, 184.286])
        self.assertEqual(winding["comparison_basis"], "thermal_equilibrium_v1")
        self.assertEqual(winding["corrected_point_exact_C"], "1090/7")
        self.assertEqual(winding["corrected_interval_exact_C"], ["990/7", "1290/7"])
        self.assertFalse(any("margin" in key for key in winding))
        lines = " ".join(thermal_interval_lines(report["engineering_audit"]))
        self.assertIn("已算绕组区间 [141.429, 184.286] °C（迭代展示）", lines)
        self.assertIn("定点判定区间 [990/7, 1290/7] °C", lines)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "cases.jsonl"
            source.write_text(json.dumps(raw), encoding="utf-8")
            done = cli("mdca", "audit", str(source), "--plugins", "thermal", "--scope", "thermal",
                       "--out-dir", str(root / "audit"))
            self.assertIn("temperature_bound_crosses_limit", done.stdout)
            self.assertIn("定点判定区间 [990/7, 1290/7] °C", done.stdout)

    def test_pass_archives_check_exact_bounds_and_versioned_branches(self):
        raw = _document()
        raw["params"]["Ta"]["interval"] = [20, 22]
        raw["params"]["Peddy"]["value"] = 0
        raw["reported"]["Tw"] = 20 + 13 / (1 - 0.036)
        report = _audit(raw)
        original = report["engineering_audit"]
        original["original_input"]["limits"]["Tw_max"] = {"value": 46, "unit": "°C"}
        winding = _coverage(report)["winding"]
        keys = ("comparison_basis", "corrected_point_exact_C", "corrected_interval_exact_C")

        def state(result):
            return engineering_state(result, report["audit"]["overall_status"], case_id=raw["case_id"])[0]

        self.assertEqual(state(original), "PASS")
        self.assertEqual(list(winding["corrected_interval_exact_C"]),
                         report["verdict_box"]["winding_precision"]["equilibrium"]["corrected_exact_C"])
        tagged = deepcopy(original)
        self.assertEqual(tagged["thermal_equilibrium"], {"version": 1, "branches": ["point", "interval"]})
        missing_marker = deepcopy(tagged)
        del missing_marker["thermal_equilibrium"]
        saved = deepcopy(missing_marker)
        self.assertEqual(state(missing_marker), "UNKNOWN")
        self.assertEqual(list(thermal_interval_lines(missing_marker)), ["热区间覆盖未知（证据冲突）"])
        self.assertEqual(state(missing_marker), "UNKNOWN")
        self.assertEqual(missing_marker, saved)
        for invalid in ({"version": True, "branches": ["point", "interval"]},
                        {"version": 1, "branches": ["interval", "point"]},
                        {"version": 1, "branches": ["point", "interval"], "extra": True}):
            with self.subTest(marker=invalid):
                damaged = deepcopy(tagged)
                damaged["thermal_equilibrium"] = invalid
                self.assertEqual(state(damaged), "UNKNOWN")
        variants = (
            {},
            {keys[0]: "wrong_version"},
            {keys[1]: "0/7"},
            {keys[1]: "47"},
            {keys[2]: None},
            {keys[2]: ["44", "42"]},
            {keys[2]: ["44", "47"]},
        )
        for variant in variants:
            with self.subTest(variant=variant):
                damaged = deepcopy(tagged)
                stored = damaged["thermal_interval_coverage"]["winding"]
                if not variant:
                    for key in keys:
                        del stored[key]
                else:
                    stored.update(variant)
                self.assertEqual(state(damaged), "UNKNOWN")
                self.assertEqual(damaged["status"], "PASS")
                self.assertIn("证据冲突", " ".join(thermal_interval_lines(damaged)))
        for key in keys:
            with self.subTest(missing=key):
                damaged = deepcopy(original)
                del damaged["thermal_interval_coverage"]["winding"][key]
                self.assertEqual(state(damaged), "UNKNOWN")

        damaged = deepcopy(tagged)
        del damaged["thermal_interval_coverage"]
        self.assertEqual(state(damaged), "UNKNOWN")
        self.assertEqual(list(thermal_interval_lines(damaged)), ["热区间覆盖未知（证据冲突）"])

        legacy = deepcopy(original)
        del legacy["thermal_equilibrium"]
        for key in keys:
            del legacy["thermal_interval_coverage"]["winding"][key]
        self.assertEqual(state(legacy), "PASS")
        self.assertNotIn("定点", " ".join(thermal_interval_lines(legacy)))

    def test_exact_point_without_box_and_default_limit(self):
        raw = _document()
        raw["limits"]["Tw_max"] = 155
        report = _audit(raw)
        engine = report["engineering_audit"]
        del engine["original_input"]["limits"]["Tw_max"]
        state, reasons = engineering_state(engine, report["audit"]["overall_status"], case_id=raw["case_id"])
        self.assertEqual(state, "PASS", reasons)
        self.assertIsNone(_coverage(report)["winding"]["corrected_interval_exact_C"])
        self.assertIn("定点判定点值", " ".join(thermal_interval_lines(engine)))
        disabled = _audit(raw, ())
        self.assertNotIn("comparison_basis", _coverage(disabled)["winding"])
        self.assertIn("未启用热插件", " ".join(thermal_interval_lines(disabled["engineering_audit"])))

    def test_point_and_interval_can_have_different_equilibrium_eligibility(self):
        for nominal, interval, branches in (
                (0.004, [-0.002, 0.004], ["point"]), (-0.002, [0, 0.004], ["interval"])):
            with self.subTest(branches=branches):
                raw = _document()
                raw["params"]["Peddy"]["value"] = 0
                raw["params"]["alpha"].update(value=nominal, interval=interval)
                raw["reported"]["Tw"] = 20 + 13 / (1 - nominal * 9)
                report = _audit(raw)
                engine = report["engineering_audit"]
                winding = _coverage(report)["winding"]
                self.assertEqual(winding["corrected_point_exact_C"], "8070/241" if branches == ["point"] else None)
                self.assertEqual(winding["corrected_interval_exact_C"],
                                 ["33", "8070/241"] if branches == ["interval"] else None)
                self.assertEqual(winding["box_status"], "CONVERGED")
                self.assertEqual(engine["thermal_equilibrium"], {"version": 1, "branches": branches})
                state, reasons = engineering_state(
                    engine, report["audit"]["overall_status"], case_id=raw["case_id"])
                self.assertEqual(state, "PASS", reasons)
                text = " ".join(thermal_interval_lines(engine))
                label = "定点判定点值" if branches == ["point"] else "定点判定区间"
                self.assertIn(label, text)
                graded = grading.grade(report)
                expected = "invalid_thermal_equilibrium" if branches == ["point"] else "box_equilibrium"
                self.assertEqual(graded["features"]["margin_source"], expected)
                self.assertEqual(graded["tier"], "manual" if branches == ["point"] else "external")

    def test_canonical_fractions_validate_text_before_parsing(self):
        for text in ("0", "10", "-3", "2/3", "-401/31"):
            with self.subTest(text=text):
                self.assertEqual(_canonical_fraction(text), Fraction(text))
        self.assertIsNone(_canonical_fraction("14/6"))
        values = (" 1", "1\n", "1e999999999", "1.5", "+2", "-0", "01", "1/01", "1/0",
                  "1/1", "0/7", "1/-2", "１", "1_000", "1" * 4097)
        with patch("mdca.thermal_interval_coverage.Fraction", side_effect=AssertionError("不得解析")):
            for text in values:
                with self.subTest(text=text[:50]):
                    self.assertIsNone(_canonical_fraction(text))

    def test_p50_controls_preserve_legacy_and_expose_partial_or_missing_box(self):
        controls = (
            ("G01", True, 1, None, None, "INCOMPLETE", "BOX_PASS"),
            ("G02", True, 1, [0, 9], None, "INCOMPLETE", "BOX_PASS"),
            ("G03", False, 1, [0, 9], None, "INCOMPLETE", None),
            ("G04", True, 1, None, [2, 10], "INCOMPLETE", "MODEL_REVIEW"),
            ("G05", False, 9, None, None, "BLOCK", None),
            ("G06", True, 9, None, None, "BLOCK", "MODEL_FAIL"),
            ("G07", False, 1, None, None, "BLOCK", None),
            ("positive", True, 1, [1, 9], None, "INCOMPLETE", "BOX_PASS"),
        )
        for name, rws, peddy, peddy_range, pfe_range, state, box in controls:
            with self.subTest(name=name):
                raw = _document()
                p = raw["params"]
                if rws:
                    p["Rws"]["interval"] = [0.99, 1.01]
                p["Peddy"]["value"] = peddy
                if peddy_range is not None:
                    p["Peddy"]["interval"] = peddy_range
                if pfe_range:
                    p["Pfe"]["interval"] = pfe_range
                p["Pfe"]["value"] = 10 if name == "G07" else 2
                raw["reported"]["Tw"] = 20 + (9 + 2 * (p["Pfe"]["value"] + peddy)) / (1 - 0.036)
                report = _audit(raw)
                engine = report["engineering_audit"]
                scope = _coverage(report)
                self.assertEqual(engine["status"], state)
                self.assertEqual((report.get("verdict_box") or {}).get("status"), box)
                self.assertEqual(engine["original_input"], raw)
                self.assertEqual(engine["coverage"]["required_total"], 2)
                self.assertEqual(scope["rotor"]["status"], "POINT_ONLY")
                self.assertNotIn("interval_C", scope["rotor"])
                self.assertEqual(scope["node_coverage_version"], 1)
                uncovered = sorted(key for key, applies in (("Peddy", peddy_range), ("Rws", rws),
                                                             ("Pfe", pfe_range)) if applies)
                self.assertEqual(scope["uncovered_axes"], uncovered)
                if rws:
                    row = scope["axes"]["Rws"]
                    self.assertEqual((row["status"], row["temperatures"]), ("PARTIAL", ["Tw", "Tr"]))
                    self.assertEqual(row["covered_temperatures"], ["Tw"])
                    self.assertEqual(row["uncovered_temperatures"], ["Tr"])
                if name == "G01":
                    self.assertEqual(scope["winding"]["status"], "INTERVAL")
                    self.assertEqual(scope["winding"]["corrected_interval_C"], [35.527, 35.593])
                if peddy_range:
                    self.assertEqual(report["audit"]["overall_status"], "POINT_PASS")
                    self.assertEqual(engine["status_reasons"], ["thermal_interval_uncovered"])
                    self.assertEqual(scope["axes"]["Peddy"]["fixed_value"], 1)
                    self.assertEqual(scope["winding"]["status"], "PARTIAL_INTERVAL" if rws else "POINT_ONLY")
                    self.assertEqual(scope["winding"]["corrected_interval_C"], [35.527, 35.593] if rws else None)
                if box:
                    self.assertEqual(scope["winding"]["compared_interval_C"],
                                     report["verdict_box"]["winding_precision"]["corrected_C"])

    def test_zero_eddy_potential_positive_branch_and_rotor_only_axis(self):
        raw = _document()
        p = raw["params"]
        p["Rrs"]["interval"] = [1, 9]
        three = _audit(raw)
        self.assertEqual(three["engineering_audit"]["status"], "INCOMPLETE")
        self.assertEqual(_coverage(three)["axes"]["Rrs"]["temperatures"], ["Tr"])
        self.assertEqual(_coverage(three)["axes"]["Rrs"]["reason"], "rotor_point_only")
        p["Peddy"]["value"] = 0
        raw["reported"]["Tw"] = 20 + 13 / (1 - 0.036)
        two = _audit(raw)
        self.assertEqual(two["engineering_audit"]["status"], "PASS")
        self.assertEqual(_coverage(two)["axes"]["Rrs"]["reason"], "rotor_not_used")
        self.assertEqual(_coverage(two)["rotor"]["status"], "NOT_APPLICABLE")
        p["Peddy"]["interval"] = [0, 9]
        crossing = _audit(raw)
        self.assertEqual(crossing["engineering_audit"]["status"], "INCOMPLETE")
        self.assertEqual(_coverage(crossing)["axes"]["Peddy"]["reason"], "peddy_crosses_zero_branch")
        self.assertEqual(_coverage(crossing)["axes"]["Peddy"]["fixed_value"], 0)
        self.assertEqual(_coverage(crossing)["rotor"]["status"], "NOT_APPLICABLE")

    def test_temperature_feedback_is_required_for_tref_axis(self):
        raw = _document()
        raw["params"]["Tref"]["interval"] = [18, 22]
        raw["params"]["L_stack"] = {"value": 20, "interval": [15, 25], "unit": "mm", "verified": True}
        active = _audit(raw)
        self.assertEqual(_coverage(active)["uncovered_axes"], ["Tref"])
        self.assertEqual(_coverage(active)["axes"]["L_stack"]["reason"], "outside_temperature_model")
        alpha = raw["params"]["alpha"]
        alpha.update(value=0, interval=[0, 0])
        raw["reported"]["Tw"] = 35
        inactive = _audit(raw)
        self.assertEqual(inactive["engineering_audit"]["status"], "PASS")
        self.assertEqual(_coverage(inactive)["axes"]["Tref"]["reason"], "no_temperature_feedback")
        alpha["interval"] = [0, 0.004]
        bounded = _audit(raw)
        self.assertEqual(_coverage(bounded)["uncovered_axes"], ["Tref", "alpha"])
        self.assertEqual(_coverage(bounded)["axes"]["alpha"]["uncovered_temperatures"], ["Tr"])

    def test_degenerate_range_at_same_point_vs_different_point(self):
        raw = _document()
        raw["params"]["Peddy"]["interval"] = [1, 1]
        equivalent = _audit(raw)
        self.assertEqual(equivalent["engineering_audit"]["status"], "PASS")
        point_axis = _coverage(equivalent)["axes"]["Peddy"]
        self.assertEqual(point_axis["status"], "POINT")
        self.assertEqual(point_axis["covered_temperatures"], [])
        self.assertEqual(point_axis["uncovered_temperatures"], [])
        raw["params"]["Peddy"]["interval"] = [9, 9]
        raw["params"]["Rws"]["interval"] = [1.01, 1.01]
        different = _audit(raw)
        scope = _coverage(different)
        self.assertEqual(different["engineering_audit"]["status"], "INCOMPLETE")
        self.assertEqual(scope["axes"]["Peddy"]["reason"], "fixed_at_different_point")
        self.assertEqual(scope["axes"]["Peddy"]["fixed_value"], 1)
        self.assertEqual(scope["axes"]["Rws"]["status"], "PARTIAL")
        self.assertEqual(scope["axes"]["Rws"]["uncovered_temperatures"], ["Tr"])
        self.assertEqual(scope["axes"]["Rws"]["effective_interval"], [1.01, 1.01])

    def test_scaling_substitutes_interval_even_at_identical_nominal(self):
        raw = _document()
        raw["params"]["Rws"]["interval"] = [0.99, 1.01]
        raw["scaling"] = _scaling()
        scaled = _audit(raw, ("thermal", "scaling"))
        scope = _coverage(scaled)
        self.assertEqual(scaled["params_overwritten"], [])
        self.assertEqual(scope["axes"]["Rws"]["source"], "scaling")
        self.assertEqual(scope["axes"]["Rws"]["declared_interval"], [0.99, 1.01])
        self.assertEqual(scope["axes"]["Rws"]["effective_interval"], [0.95, 1.05])
        self.assertEqual(scope["uncovered_axes"], ["Rrs", "Rsa", "Rws"])
        self.assertEqual(scope["winding"]["status"], "INTERVAL")
        self.assertEqual(scope["rotor"]["status"], "POINT_ONLY")

        for plugins in ((), ("scaling",)):
            with self.subTest(plugins=plugins):
                report = _audit(raw, plugins)
                self.assertEqual(report["engineering_audit"]["status"], "PASS")
                self.assertEqual(_coverage(report)["status"], "NOT_ENABLED")

    def test_existing_block_takes_priority_and_keeps_valid_interval_gap(self):
        raw = _document()
        raw["reported"]["Tw"] += 2
        raw["params"]["Peddy"]["interval"] = [1, 9]
        report = _audit(raw)
        engine = report["engineering_audit"]
        self.assertEqual(engine["status"], "BLOCK")
        self.assertIn("I1_kcl_violation", engine["status_reasons"])
        self.assertIn("thermal_interval_uncovered", engine["evidence"]["unresolved"])

    def test_input_rejections_and_plugin_failure_have_no_temperature_bounds(self):
        base = _document()
        base["params"]["Rws"]["interval"] = [0.99, 1.01]
        unit = deepcopy(base)
        unit["params"]["Rws"]["unit"] = "Ohm"
        units = _audit(unit)
        self.assertEqual(units["engineering_audit"]["status"], "BLOCK")
        self.assertEqual(_coverage(units)["axes"]["Rws"]["rejections"], ["invalid_unit"])
        self.assertEqual(_coverage(units)["axes"]["Rws"]["effective_interval"], None)
        self.assertEqual(_coverage(units)["axes"]["Rws"]["declared_interval"], [0.99, 1.01])
        malformed = deepcopy(base)
        malformed["params"]["Rws"]["interval"] = [1]
        malformed_report = _audit(malformed)
        self.assertEqual(malformed_report["engineering_audit"]["status"], "BLOCK")
        self.assertEqual(_coverage(malformed_report)["axes"]["Rws"]["status"], "REJECTED")
        cal = _audit(dict(base, calibration={"source_type": "wrong"}))
        self.assertEqual(cal["engineering_audit"]["status"], "BLOCK")
        self.assertEqual(_coverage(cal)["axes"]["Rws"]["reason"], "calibration_rejected")
        failed = audit_with_plugin(parse_case_doc(base, ""), plugins=("thermal",), purpose="thermal",
                                   _invoke=lambda *_: {"ok": False, "reason": "synthetic failure"})
        self.assertEqual(failed["engineering_audit"]["status"], "INCOMPLETE")
        self.assertEqual(_coverage(failed)["axes"]["Rws"]["reason"], "plugin_failed")
        self.assertEqual(_coverage(failed)["winding"]["corrected_interval_C"], None)

    def test_unsolved_box_never_marks_axis_expanded(self):
        raw = _document()
        raw["params"]["Rws"]["interval"] = [0.99, 1.01]
        with patch("mdca.plugin_thermal.solve_box",
                   return_value={"status": "MODEL_REVIEW", "reason": "monotonicity_precondition_failed"}):
            report = _audit(raw)
        scope = _coverage(report)
        self.assertEqual(scope["axes"]["Rws"]["reason"], "box_solver_no_bounds")
        self.assertEqual(scope["winding"]["box_reason"], "monotonicity_precondition_failed")
        self.assertEqual(scope["uncovered_axes"], ["Rws"])
        self.assertFalse(scope["expanded_axes"])

    def test_review_rejects_conflicting_present_coverage_without_changing_archived_state(self):
        raw = _document()
        raw["params"]["Rws"]["interval"] = [0.99, 1.01]
        raw["params"]["alpha"]["value"] = 0
        raw["reported"]["Tw"] = 35
        report = _audit(raw)
        original = report["engineering_audit"]
        legacy = report["audit"]["overall_status"]
        tier = grading.grade(report)["tier"]
        raw["params"]["Peddy"]["interval"] = [1, 9]
        gap = _audit(raw)["engineering_audit"]

        def state(value):
            return engineering_state(value, legacy, case_id=report["case_id"])[0]

        historical = {key: value for key, value in original.items()
                      if key not in ("thermal_interval_coverage", "thermal_equilibrium")}
        self.assertEqual(state(original), "PASS")
        self.assertEqual(state(historical), "PASS")
        self.assertEqual(list(thermal_interval_lines(historical)), ["热区间覆盖未知"])
        historic_scope = deepcopy(original)
        del historic_scope["thermal_equilibrium"]
        v0 = historic_scope["thermal_interval_coverage"]
        del v0["node_coverage_version"]
        for key in ("comparison_basis", "corrected_point_exact_C", "corrected_interval_exact_C"):
            del v0["winding"][key]
        for row in v0["axes"].values():
            del row["covered_temperatures"], row["uncovered_temperatures"]
        self.assertEqual(state(historic_scope), "PASS")
        self.assertIn("节点覆盖未知", " ".join(thermal_interval_lines(historic_scope)))
        bad = {
            "null": lambda s: None,
            "bad_status": lambda s: dict(s, status="unknown"),
            "not_evaluated": lambda s: dict(s, status="NOT_EVALUATED"),
            "axis_missing": lambda s: dict(s, axes={}),
            "unlisted_gap": lambda s: dict(s, axes={**s["axes"], "Peddy": gap["thermal_interval_coverage"]["axes"]["Peddy"]}),
            "mismatched_lists": lambda s: dict(s, expanded_axes=[]),
            "duplicate_axis": lambda s: dict(s, expanded_axes=["Rws", "Rws"]),
            "listed_gap": lambda s: dict(s, uncovered_axes=["Peddy"]),
            "missing_node_version": lambda s: {key: val for key, val in s.items() if key != "node_coverage_version"},
            "mismatched_nodes": lambda s: dict(s, axes={"Rws": dict(s["axes"]["Rws"], covered_temperatures=["Tw", "Tr"])}),
            "bad_source": lambda s: dict(s, axes={"Rws": dict(s["axes"]["Rws"], source="scaling")}),
            "changed_effective": lambda s: dict(s, axes={"Rws": dict(s["axes"]["Rws"], effective_interval=[0.5, 1.5])}),
            "changed_declared": lambda s: dict(s, axes={"Rws": dict(s["axes"]["Rws"], declared_interval=[0.5, 1.5])}),
            "missing_bounds": lambda s: dict(s, winding=dict(s["winding"], compared_interval_C=None)),
            "mismatched_bounds": lambda s: dict(s, winding=dict(s["winding"], compared_interval_C=[35.5, 52])),
            "wrong_offset": lambda s: dict(s, winding=dict(s["winding"], raw_interval_C=[35.5, 35.59])),
            "partial_interval": lambda s: dict(s, winding=dict(s["winding"], status="PARTIAL_INTERVAL")),
        }
        for name, edit in bad.items():
            with self.subTest(name=name):
                candidate = deepcopy(original)
                candidate["thermal_interval_coverage"] = edit(candidate["thermal_interval_coverage"])
                self.assertEqual(state(candidate), "UNKNOWN")
                self.assertIn("暂缓送审", external_review(state(candidate), tier))
                self.assertTrue(all("已覆盖" not in line for line in thermal_interval_lines(candidate)))
                self.assertEqual(candidate["status"], "PASS")

        candidate = deepcopy(gap)
        candidate.update(status="PASS", evidence=deepcopy(original["evidence"]),
                         status_reasons=original["status_reasons"])
        candidate["thermal_interval_coverage"].update(status="COVERED", reason=None, uncovered_axes=[])
        candidate["thermal_interval_coverage"]["winding"]["status"] = "INTERVAL"
        self.assertEqual(state(candidate), "UNKNOWN")
        del candidate["thermal_interval_coverage"]["axes"]["Peddy"]
        self.assertEqual(state(candidate), "UNKNOWN")

    def test_review_accepts_point_only_same_point_box_scaling_and_disabled(self):
        point = _document()
        same_point = deepcopy(point)
        same_point["params"]["Rws"]["interval"] = [1, 1]
        calibrated = deepcopy(point)
        calibrated["params"]["Rws"]["interval"] = [0.99, 1.01]
        calibrated["params"]["alpha"]["value"] = 0
        calibrated["reported"]["Tw"] = 35
        calibrated["calibration"]["delta_cal_K"] = 0.25
        scaled = deepcopy(point)
        scaled["params"]["Peddy"]["value"] = 0
        scaled["params"]["Rws"]["interval"] = [0.99, 1.01]
        scaled["scaling"] = _scaling()
        scaled["reported"]["Tw"] = 20 + 13 / (1 - 0.036)
        cases = ((point, ("thermal",), "POINT_ONLY"), (same_point, ("thermal",), "COVERED"),
                 (calibrated, ("thermal",), "COVERED"), (scaled, ("thermal", "scaling"), "COVERED"),
                 (scaled, ("scaling",), "NOT_ENABLED"), (point, (), "NOT_ENABLED"))
        for raw, plugins, status in cases:
            with self.subTest(plugins=plugins, status=status):
                report = _audit(raw, plugins)
                result = report["engineering_audit"]
                self.assertEqual(result["status"], "PASS")
                self.assertEqual(_coverage(report)["status"], status)
                state, reasons = engineering_state(
                    result, report["audit"]["overall_status"], case_id=report["case_id"])
                self.assertEqual(state, "PASS", reasons)
                self.assertFalse(any("未知" in line for line in thermal_interval_lines(result)))

    def test_rotor_can_exceed_limit_inside_winding_pass_box(self):
        for field, bounds in (("Ta", [20, 32]), ("Pfe", [1, 8])):
            with self.subTest(axis=field):
                doc = _document()
                doc["params"][field]["interval"] = bounds
                doc["limits"].update(Tw_max=85, Tr_max=42)
                report = _audit(doc)
                result, scope = report["engineering_audit"], _coverage(report)
                self.assertEqual(result["status"], "INCOMPLETE")
                self.assertEqual(result["status_reasons"], ["thermal_interval_uncovered"])
                self.assertEqual(report["audit"]["overall_status"], "POINT_PASS")
                self.assertEqual(report["verdict_box"]["status"], "BOX_PASS")
                self.assertEqual(scope["winding"]["status"], "INTERVAL")
                self.assertEqual(scope["rotor"], {"status": "POINT_ONLY", "point_C": 35.373})
                self.assertEqual(scope["expanded_axes"], [field])
                self.assertEqual(scope["uncovered_axes"], [field])
                axis = scope["axes"][field]
                self.assertEqual(axis["status"], "PARTIAL")
                self.assertEqual(axis["reason"], "rotor_point_only")
                self.assertEqual(axis["temperatures"], ["Tw", "Tr"])
                self.assertEqual(axis["covered_temperatures"], ["Tw"])
                self.assertEqual(axis["uncovered_temperatures"], ["Tr"])
                self.assertIn(f"{field}（转子", " ".join(thermal_interval_lines(result)))

                # 端点独立消元。铜阻反馈项为 9/250，转子经 Rsa 排热。
                end = deepcopy(doc)
                end["params"][field]["value"] = bounds[1]
                del end["params"][field]["interval"]
                ta, pfe = end["params"]["Ta"]["value"], end["params"]["Pfe"]["value"]
                tw = 20 + Fraction((ta - 20) + 2 * (pfe + 1) + 9, 1) / Fraction(241, 250)
                hot_copper = 3 * (1 + (tw - 20) / 250)
                rotor = ta + 2 * (hot_copper + pfe + 1) + 3
                end["reported"]["Tw"] = float(tw)
                checked = _audit(end)
                self.assertGreater(rotor, end["limits"]["Tr_max"])
                self.assertEqual(round(float(rotor), 3), 47.672)
                self.assertEqual(checked["temperature"]["rotor_point_C"], 47.672)
                self.assertEqual(checked["engineering_audit"]["status"], "BLOCK")
                self.assertIn("rotor_over_magnet_limit", checked["verdict_point"]["reasons"])

                forged = deepcopy(result)
                forged.update(status="PASS", evidence={"complete": True, "unresolved": []},
                              status_reasons=["required_checks_executed_without_anomaly"])
                altered = forged["thermal_interval_coverage"]
                altered.update(status="COVERED", reason=None, uncovered_axes=[])
                altered["axes"][field].update(status="EXPANDED", reason="winding_box_axis",
                                              temperatures=["Tw"], uncovered_temperatures=[])
                state, _ = engineering_state(forged, report["audit"]["overall_status"], case_id=report["case_id"])
                self.assertEqual(state, "UNKNOWN")

    def test_zero_feedback_and_two_nodes_keep_winding_axis_covered(self):
        for peddy, alpha in ((1, 0), (0, 0.004)):
            with self.subTest(peddy=peddy, alpha=alpha):
                raw = _document()
                raw["params"]["Peddy"]["value"] = peddy
                raw["params"]["alpha"]["value"] = alpha
                raw["params"]["Rws"]["interval"] = [0.99, 1.01]
                raw["reported"]["Tw"] = 20 + (9 + 2 * (2 + peddy)) / (1 - 9 * alpha)
                report = _audit(raw)
                scope = _coverage(report)
                self.assertEqual(report["engineering_audit"]["status"], "PASS")
                self.assertEqual(scope["status"], "COVERED")
                self.assertEqual(scope["uncovered_axes"], [])
                self.assertEqual(scope["axes"]["Rws"]["temperatures"], ["Tw"])
                self.assertEqual(scope["axes"]["Rws"]["covered_temperatures"], ["Tw"])
                self.assertEqual(scope["rotor"]["status"], "POINT_ONLY" if peddy else "NOT_APPLICABLE")

        raw = _document()
        raw["params"]["Pcu"].update(value=0, interval=[0, 0])
        raw["params"]["Rws"]["interval"] = [0.99, 1.01]
        raw["params"]["alpha"]["interval"] = [0, 0.008]
        raw["reported"]["Tw"] = 26
        report = _audit(raw)
        scope = _coverage(report)
        self.assertEqual(scope["uncovered_axes"], [])
        for axis in ("Rws", "alpha"):
            self.assertEqual(scope["axes"][axis]["status"], "NOT_APPLICABLE")
            self.assertEqual(scope["axes"][axis]["reason"], "no_copper_loss")

    def test_independent_grading_cli_and_review_hold_external_legacy_tier(self):
        raw = _document()
        raw["params"]["Rws"]["interval"] = [0.99, 1.01]
        raw["params"]["Peddy"]["interval"] = [0, 9]
        report = _audit(raw)
        self.assertEqual(grading.grade(report)["tier"], "external")
        row = review_one("synthetic-interval.json", parse_case_doc(raw, ""), grading.load_config(),
                         plugins=("thermal",), purpose="thermal")
        lines = "\n".join(review_lines(row))
        self.assertIn("暂缓送审", lines)
        self.assertIn("绕组已算子区间", lines)
        self.assertIn("热区间未覆盖 Peddy", lines)
        self.assertNotIn("可评估送审", lines)
        self.assertIn("转子仅点值", lines)
        with TemporaryDirectory() as directory:
            archive = Path(directory) / "archive.json"
            archive.write_text(json.dumps(report), encoding="utf-8")
            graded = cli("mdca.grading", str(archive))
            self.assertEqual(graded.returncode, 0, graded.stderr)
            self.assertIn("工程状态 INCOMPLETE", graded.stdout)
            self.assertIn("暂缓送审", graded.stdout)
            self.assertIn("热区间未覆盖 Peddy", graded.stdout)
            self.assertNotIn("可评估送审", graded.stdout)
        historical = {key: value for key, value in report["engineering_audit"].items()
                      if key != "thermal_interval_coverage"}
        self.assertEqual(list(thermal_interval_lines(historical)), ["热区间覆盖未知"])


if __name__ == "__main__":
    unittest.main()

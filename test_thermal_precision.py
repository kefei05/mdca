"""热判定和分级在显示端点相同时仍使用计算精度。"""
from contextlib import redirect_stdout
from copy import deepcopy
from fractions import Fraction
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mdca import audit, parse_case_doc
from mdca.grading import grade, print_grades
from mdca.thermal import BoxCas, Cas, calibrate, judge_box, judge_point, solve_box, solve_point


def _report(limit, *, interval=False, delta=0):
    """独立构造 P5.2a 点值或区间链。"""
    if interval:
        rs = 0.3
        ambient = 19
        winding = 20 + Fraction("9.9") / Fraction(".9724")
    else:
        rs = 1
        ambient = 20
        winding = Fraction(8570, 241)
    inputs = dict(Pcu=(3, "W"), Pfe=(2, "W"), Ta=(ambient, "C"), Tref=(20, "C"),
                  alpha=(0.004, "1/K"), Rws=(rs, "K/W"), Rsa=(2, "K/W"))
    if not interval:
        inputs.update(Peddy=(1, "W"), Rrs=(3, "K/W"))
    params = {field: {"value": value, "unit": unit, "verified": True}
              for field, (value, unit) in inputs.items()}
    if interval:
        params["Rws"]["interval"] = [0.3, 1]
    doc = dict(schema="1.0", case_id="thermal-precision", source_type="human", params=params,
               limits=dict(Tw_max=limit, temperature_type="mean"), reported={"Tw": float(winding)},
               calibration={"source_type": "simulation_hifi", "delta_cal_K": delta})
    return audit(parse_case_doc(doc, "synthetic-precision"), plugins=("thermal",), purpose="thermal")


class ThermalPrecisionTest(unittest.TestCase):
    def test_existing_box_rule_uses_both_unrounded_endpoints(self):
        box = BoxCas(name="same-display", Rws=(11.44813, 11.44823), Rsa=(1, 1), P0=(1, 1),
                     Pfe=(0, 0), Ta=(20, 20), alpha=(0, 0), Tw_max=32.4481)
        result = solve_box(box)
        self.assertEqual((result["Tw_lo"], result["Tw_hi"]), (32.448, 32.448))
        self.assertAlmostEqual(result["Tw_lo_raw"], 32.44813)
        self.assertAlmostEqual(result["Tw_hi_raw"], 32.44823)
        low, high = result["Tw_lo_raw"], result["Tw_hi_raw"]
        for limit, expected in ((32.4481, "MODEL_FAIL"), (low, "MODEL_REVIEW"), (high, "BOX_PASS")):
            with self.subTest(limit=limit):
                box.Tw_max = limit
                verdict = judge_box(result, box)
                self.assertEqual(verdict["status"], expected)
                self.assertEqual(verdict["Tw_corrected"], [32.448, 32.448])
                expected_margin = Fraction(str(limit)) - Fraction("32.44823")
                self.assertEqual(verdict["winding_precision"]["equilibrium"]["margin_exact_K"], str(expected_margin))
                self.assertEqual(verdict["winding_precision"]["margin_K"], float(expected_margin))

    def test_old_solved_box_explicitly_preserves_rounded_fallback(self):
        box = BoxCas(name="legacy", Rws=(1, 1), Rsa=(1, 1), P0=(1, 1), Pfe=(0, 0),
                     Ta=(20, 20), alpha=(0, 0), Tw_max=32.4481)
        old = {"status": "CONVERGED", "Tw_lo": 32.448, "Tw_hi": 32.448}
        verdict = judge_box(old, box)
        self.assertEqual(verdict["status"], "BOX_PASS")
        self.assertEqual(verdict["winding_precision"]["source"], "legacy_rounded_box")

    def test_formal_box_crosses_limit_with_unchanged_display(self):
        upper = float(20 + Fraction(12) / Fraction(".964"))
        for limit, delta, expected in ((32.4481, 0, "INCOMPLETE"), (32.4482, 0, "PASS"),
                                       (32.4482, 0.00008, "INCOMPLETE")):
            with self.subTest(limit=limit, delta=delta):
                report = _report(limit, interval=True, delta=delta)
                self.assertEqual(report["engineering_audit"]["status"], expected)
                box = report["verdict_box"]
                self.assertEqual(box["status"], "BOX_PASS" if expected == "PASS" else "MODEL_REVIEW")
                self.assertEqual(report["temperature"]["winding_corrected_interval_C"], [30.181, 32.448])
                raw = report["temperature"]["winding_precision"]["interval"]
                self.assertAlmostEqual(raw["uncorrected_C"][1], upper, places=6)
                self.assertEqual(raw["corrected_C"][1], raw["uncorrected_C"][1] + delta)
                expected_margin = Fraction(str(limit)) - (Fraction(7820, 241) + Fraction(str(delta)))
                self.assertEqual(raw["equilibrium"]["margin_exact_K"], str(expected_margin))
                self.assertEqual(raw["margin_K"], float(expected_margin))
                self.assertEqual(raw, box["winding_precision"])

    def test_box_margin_uses_corrected_upper_and_preserves_old_display(self):
        for limit, rule in ((42.4481, "R1_small_margin"), (42.4482, "X1_eligible")):
            with self.subTest(limit=limit):
                report = _report(limit, interval=True)
                verdict = grade(report)
                raw = report["temperature"]["winding_precision"]
                self.assertEqual(verdict["rule"], rule)
                self.assertEqual(verdict["features"]["margin_K"], 10.0)
                self.assertEqual(verdict["features"]["margin_unrounded_K"], raw["interval"]["margin_K"])
                self.assertEqual(verdict["features"]["margin_source"], "box_equilibrium")
                self.assertGreater(raw["interval"]["corrected_C"][1], raw["point"]["corrected_C"])

    def test_point_margin_reproduces_g31_g32_g33(self):
        exact = Fraction(8570, 241)
        for limit, display, expected in (
                (45.559, 9.999, "R1_small_margin"),
                (45.56, 10.0, "R1_small_margin"),
                (60.56, 25.0, "X1_eligible")):
            with self.subTest(limit=limit):
                report = _report(limit)
                verdict = grade(report)
                raw = report["temperature"]["winding_precision"]["point"]
                self.assertEqual(report["temperature"]["winding_point_C"], 35.56)
                self.assertAlmostEqual(raw["uncorrected_C"], float(exact), places=6)
                self.assertEqual(verdict["rule"], expected)
                self.assertEqual(verdict["features"]["margin_K"], display)
                expected_margin = Fraction(str(limit)) - exact
                self.assertEqual(verdict["features"]["margin_unrounded_K"], float(expected_margin))
                self.assertEqual(verdict["features"]["margin_source"], "point_equilibrium")

    def test_legacy_report_keeps_old_rules_and_marks_raw_precision_absent(self):
        old = dict(case_id="ARCHIVE", audit={"overall_status": "POINT_PASS"},
                   temperature={"winding_corrected_C": 35.56}, limits={"Tw_max": 45.5599},
                   calibration={"present": True})
        original = deepcopy(old)
        verdict = grade(old)
        self.assertEqual(verdict["rule"], "X1_eligible")
        self.assertIsNone(verdict["features"]["margin_unrounded_K"])
        self.assertEqual(verdict["features"]["margin_source"], "legacy_rounded_point")
        self.assertEqual(old, original)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "audit.json"
            path.write_text(json.dumps(old), encoding="utf-8")
            with redirect_stdout(StringIO()) as output:
                self.assertEqual(print_grades(path), 0)
            self.assertIn("原始精度未记录", output.getvalue())

    def test_calibration_display_is_separate_from_positive_correction(self):
        c = Cas(name="cal", Rws=1, Rsa=1, P0=1, Pfe=0, Ta=20, alpha=0, Tw_max=22.00008)
        cal = calibrate([0.000043, -1], gamma=2)
        self.assertEqual(cal["delta_cal"], 0.0001)
        self.assertEqual(cal["delta_cal_raw_K"], 0.000086)
        raw = solve_point(c)
        self.assertEqual(judge_point(raw, c)["status"], "POINT_PASS")
        verdict = judge_point(raw, c, cal["delta_cal_raw_K"])
        self.assertEqual(verdict["status"], "MODEL_FAIL")
        self.assertEqual(verdict["Tw_corrected"], 22.0)
        self.assertEqual(verdict["winding_precision"]["delta_cal_K"], 0.000086)

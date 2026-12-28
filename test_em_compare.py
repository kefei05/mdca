"""电磁 A/B 对照的独立合成工况、判据门控和数值边界。"""
from contextlib import closing
from decimal import Context, DefaultContext, Inexact, Overflow, Rounded, localcontext
from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mdca import em_review, local_server
from mdca.em_compare import compare_em_request
from mdca.em_precision import compare_em_with_precision
from mdca.em_review import EMReviewError
from test_em_review import _CONFIRMED, _CSV


_COMMON = (
    _CSV.replace("驱动\r\n", "驱动\r\n直流母线电压;48.000;Volts;\r\n", 1)
    .replace("绕组\r\n", "绕组\r\n电枢导体温度;40;°C;\r\n", 1)
    .replace("电磁\r\n", "电磁\r\n转矩脉动(MsVw);0.25;Nm;\r\n"
             "转矩脉动(MsVw) [%];5;%;\r\n齿槽转矩脉动(Vw);0;Nm;\r\n", 1)
)
_OTHER = (
    _COMMON.replace("转矩脉动(MsVw);0.25;", "转矩脉动(MsVw);0.5;")
    .replace("转矩脉动(MsVw) [%];5;", "转矩脉动(MsVw) [%];8;")
    .replace("齿槽转矩脉动(Vw);0;", "齿槽转矩脉动(Vw);0.125;")
)
_CURRENT_CHANGED = _OTHER.replace("+2.0000000E+00", "2.5").replace("3.00000000000000e+0", "4.6875")
_TORQUE_CHANGED = _OTHER.replace("轴转矩;1;", "轴转矩;1.01;")


def _request(text, **options):
    raw = text.encode("utf-8-sig")
    return {"text": raw.decode("utf-8"), "sha256": sha256(raw).hexdigest(), **_CONFIRMED, **options}


def _compare(before=_COMMON, after=_OTHER, *, mode="same_current", confirmed=True, tolerance=None, **after_options):
    request = {"before": _request(before), "after": _request(after, **after_options),
               "mode": mode, "context_confirmed": confirmed}
    if tolerance is not None:
        request["tolerance"] = tolerance
    return compare_em_request(request)


def _tolerance(value, *, field="I_rms", kind="absolute"):
    return {"field": field, "kind": kind, "value": value, "evidence_ref": "TOL-SPEC-001", "approved": True}


def _metric(result, key):
    return next(row for row in result["metrics"] if row["field"] == key)


class EMCompareTests(unittest.TestCase):
    def test_same_current_keeps_checks_and_raw_evidence_and_distinguishes_percentage_points(self):
        result = _compare()
        self.assertEqual(result["comparability"]["status"], "comparable")
        self.assertEqual(result["comparability"]["qualification"], "EXACT")
        self.assertIsNone(result["comparability"]["tolerance"])
        self.assertEqual(result["comparability"]["absolute_difference"], "0")
        self.assertEqual(result["comparability"]["allowed_difference"], "0")
        self.assertEqual([row["field"] for row in result["comparability"]["conditions"]],
                         ["n_rpm", "U_bus", "T_conductor", "I_rms"])
        ripple = _metric(result, "torque_ripple_pct")
        self.assertEqual((ripple["before"], ripple["after"], ripple["delta"], ripple["relative_pct"], ripple["delta_unit"]),
                         (5.0, 8.0, 3.0, 60.0, "percentage_point"))
        cogging = _metric(result, "cogging_torque_ripple")
        self.assertEqual((cogging["delta"], cogging["relative_pct"]), (0.125, None))
        for side in ("before", "after"):
            self.assertTrue(all(check["status"] == "EXECUTED" for check in result[side]["checks"]))
            voltage = next(field for field in result[side]["fields"] if field["key"] == "U_bus")
            self.assertEqual(voltage["records"], [{"line": 2, "raw_value": "48.000", "unit": "Volts"}])

    def test_either_side_rejects_inconsistent_engine_findings_before_metrics(self):
        engine = em_review.audit_electromagnetic_chain
        cases = (
            (3.01, SimpleNamespace(code="C:/SYN-PRIVATE.csv", severity="BLOCK", message="SYN-PRIVATE")),
            (2.9, SimpleNamespace(code="C2_copper_loss_mismatch", severity="REVIEW")),
        )
        for power, injected in cases:
            for side in ("before", "after"):
                with self.subTest(power=power, side=side):
                    def modified(params):
                        report, findings = engine(params)
                        copper_loss = params.get("Pcu")
                        if copper_loss is not None and float(copper_loss["value"]) == power:
                            findings = [injected]
                        return report, findings

                    before, after = _COMMON, _OTHER
                    if side == "before":
                        before = before.replace("3.00000000000000e+0", str(power))
                    else:
                        after = after.replace("3.00000000000000e+0", str(power))
                    with patch.object(em_review, "audit_electromagnetic_chain", side_effect=modified):
                        with patch("mdca.em_compare._metric") as project_metric:
                            with self.assertRaises(EMReviewError) as caught:
                                _compare(before=before, after=after)
                    project_metric.assert_not_called()
                    self.assertEqual(caught.exception.status, 500)
                    self.assertEqual(str(caught.exception), "invalid_em_engine_result")

    def test_invalid_comparisons_on_either_side_cannot_emit_deltas(self):
        engine = em_review.audit_electromagnetic_chain
        for engine_id, error in (("C2a_copper_loss_ohm", "relative_error"),
                                 ("C3a_mech_power", "relative_error"),
                                 ("C3b_efficiency_closure", "difference")):
            for side in ("before", "after"):
                for field, value in ((error, -1), ("reported", 17), ("threshold", 2)):
                    with self.subTest(engine_id=engine_id, side=side, field=field):
                        calls = 0

                        def modified(params):
                            nonlocal calls
                            report, findings = engine(params)
                            if engine_id in report["checks_run"]:
                                calls += 1
                                if calls == (1 if side == "before" else 2):
                                    report["details"][engine_id]["comparison"][field] = value
                            return report, findings

                        with patch.object(em_review, "audit_electromagnetic_chain", side_effect=modified):
                            with patch("mdca.em_compare._metric") as project_metric:
                                with self.assertRaisesRegex(EMReviewError, "^invalid_em_engine_result$"):
                                    _compare()
                        project_metric.assert_not_called()

    def test_same_torque_allows_different_current_but_other_mode_does_not(self):
        after = _CURRENT_CHANGED
        same_torque = _compare(after=after, mode="same_torque")
        self.assertEqual(same_torque["comparability"]["status"], "comparable")
        self.assertEqual(_metric(same_torque, "I_rms")["delta"], 0.5)
        same_current = _compare(after=after)
        self.assertEqual(same_current["comparability"]["status"], "needs_review")
        self.assertEqual(same_current["comparability"]["qualification"], "NOT_COMPARABLE")
        self.assertEqual(same_current["comparability"]["absolute_difference"], "0.5")
        self.assertEqual(same_current["comparability"]["allowed_difference"], "0")
        self.assertIn({"code": "condition_mismatch", "side": None, "field": "I_rms", "check_id": None},
                      same_current["comparability"]["reasons"])

    def test_exact_decimals_check_context_in_both_modes(self):
        cases = (
            ("直流母线电压;48.000;", "直流母线电压;48.00000000000000000001;", "U_bus"),
            ("电枢导体温度;40;", "电枢导体温度;40.00000000000000000001;", "T_conductor"),
            ("转速[RPM];60;", "转速[RPM];60.00000000000000000001;", "n_rpm"),
            ("相电流有效值;+2.0000000E+00;", "相电流有效值;2.00000000000000000001;", "I_rms"),
            ("轴转矩;1;", "轴转矩;1.00000000000000000001;", "T_out"),
        )
        for old, changed, field in cases:
            modes = {"I_rms": ("same_current",), "T_out": ("same_torque",)}.get(field, ("same_current", "same_torque"))
            for mode in modes:
                with self.subTest(field=field, mode=mode):
                    result = _compare(after=_OTHER.replace(old, changed), mode=mode)
                    condition = next(item for item in result["comparability"]["conditions"] if item["field"] == field)
                    self.assertEqual(condition["status"], "different")
                    self.assertNotEqual(condition["before"], condition["after"])
                    self.assertTrue(all(row["delta"] is None and row["relative_pct"] is None
                                        for row in result["metrics"]))
        equal = _compare(after=_OTHER.replace("48.000", "4.8E1").replace("40;°C", "040.0;°C"))
        self.assertEqual(equal["comparability"]["status"], "comparable")

    def test_unsupported_origin_context_same_input_and_findings_withhold_deltas(self):
        cases = (
            (_compare(after=_COMMON), "same_input", "same_input"),
            (_compare(confirmed=False), "needs_review", "context_confirmation_required"),
            (_compare(result_origin="unknown"), "needs_review", "source_unconfirmed"),
            (_compare(result_origin="export_recalculation"), "needs_review", "source_unconfirmed"),
            (_compare(same_solution=False), "needs_review", "source_unconfirmed"),
            (_compare(basis_confirmed=False), "needs_review", "source_unconfirmed"),
            (_compare(after=_OTHER.replace("系统效率;50;", "系统效率;0;")), "needs_review", "check_has_findings"),
            (_compare(after=_OTHER.replace("系统效率;50;%;\r\n", "")), "needs_review", "check_not_executed"),
            (_compare(after=_OTHER.replace("直流母线电压;48.000;Volts;\r\n", "")),
             "needs_review", "condition_unavailable"),
        )
        for result, status, reason in cases:
            self.assertEqual(result["comparability"]["status"], status)
            self.assertIn(reason, {item["code"] for item in result["comparability"]["reasons"]})
            self.assertTrue(all(row["status"] == "withheld" and row["delta"] is None
                                and row["relative_pct"] is None for row in result["metrics"]))
        findings = cases[6][0]["after"]["checks"][2]["findings"]
        self.assertEqual(findings, [{"code": "C3_efficiency_denom_bug", "severity": "REVIEW"}])

    def test_optional_rows_and_unrepresentable_deltas_are_independent(self):
        text = _OTHER.replace("转矩脉动(MsVw);0.5;Nm;",
                              "转矩脉动(MsVw);0.5;Nm;\r\n转矩脉动(MsVw);0.5;Nm;")
        text = text.replace("转矩脉动(MsVw) [%];8;%;\r\n", "")
        result = _compare(after=text)
        self.assertEqual(result["comparability"]["status"], "comparable")
        self.assertEqual(_metric(result, "torque_ripple")["reasons"], ["field_unavailable"])
        self.assertEqual(_metric(result, "torque_ripple_pct")["reasons"], ["field_unavailable"])
        self.assertEqual(_metric(result, "cogging_torque_ripple")["delta"], 0.125)
        before = _COMMON.replace("转矩脉动(MsVw);0.25;", "转矩脉动(MsVw);5e-324;")
        after = _OTHER.replace("转矩脉动(MsVw);0.5;", "转矩脉动(MsVw);5.0000000001e-324;")
        result = _compare(before=before, after=after)
        self.assertEqual(_metric(result, "torque_ripple")["reasons"], ["derived_number_unavailable"])
        self.assertEqual(_metric(result, "torque_ripple_pct")["delta"], 3.0)
        overflow = _compare(before=before, after=after.replace("5.0000000001e-324", "1e308"))
        self.assertEqual(_metric(overflow, "torque_ripple")["reasons"], ["derived_number_unavailable"])
        self.assertEqual(_metric(overflow, "cogging_torque_ripple")["delta"], 0.125)
        json.dumps(overflow, allow_nan=False)

    def test_unsafe_text_wrong_section_tampered_hash_and_injected_result(self):
        text = _OTHER.replace("转矩脉动(MsVw);0.5;Nm;", "转矩脉动(MsVw);SYN-PRIVATE/PATH;SYN-PRIVATE-UNIT;")
        text = text.replace("矢量图\r\n", "矢量图\r\n转矩脉动(MsVw);4;Nm;\r\n")
        result = _compare(after=text)
        self.assertNotIn("SYN-PRIVATE", json.dumps(result))
        self.assertEqual(_metric(result, "torque_ripple")["reasons"], ["field_unavailable"])
        request = {"before": _request(_COMMON), "after": _request(_OTHER),
                   "mode": "same_current", "context_confirmed": True}
        with self.assertRaisesRegex(EMReviewError, "result_hash_mismatch"):
            compare_em_request({**request, "after": {**request["after"], "sha256": "0" * 64}})
        with self.assertRaisesRegex(EMReviewError, "invalid_em_review_request"):
            compare_em_request({**request, "after": {**request["after"], "checks": []}})
        with self.assertRaisesRegex(EMReviewError, "invalid_em_compare_request"):
            compare_em_request({**request, "context_confirmed": 1})

    def test_negative_temperatures_and_largest_finite_values(self):
        before = _COMMON.replace("电枢导体温度;40;", "电枢导体温度;-40.000;")
        before = before.replace("转矩脉动(MsVw);0.25;", "转矩脉动(MsVw);1.7976931348623157e308;")
        after = _OTHER.replace("电枢导体温度;40;", "电枢导体温度;-4E1;")
        after = after.replace("转矩脉动(MsVw);0.5;", "转矩脉动(MsVw);17976931348623157e292;")
        result = _compare(before, after)
        self.assertEqual(result["comparability"]["status"], "comparable")
        temperature = _metric(result, "T_conductor")
        self.assertEqual((temperature["before"], temperature["after"], temperature["delta"]), (-40, -40, 0))
        ripple = _metric(result, "torque_ripple")
        self.assertEqual((ripple["before"], ripple["after"], ripple["delta"], ripple["relative_pct"]),
                         (sys.float_info.max, sys.float_info.max, 0, 0))
        json.dumps(result, allow_nan=False)
        colder = _compare(before, after.replace("-4E1", "-273.16"))
        self.assertEqual(colder["comparability"]["status"], "needs_review")
        self.assertIn("condition_unavailable", {row["code"] for row in colder["comparability"]["reasons"]})


class EMCompareToleranceTests(unittest.TestCase):
    def test_both_kinds_include_boundary_and_preserve_declared_tolerance(self):
        cases = (
            ("same_current", _CURRENT_CHANGED, _tolerance("00.5000"), "0.5", 0.5),
            ("same_current", _CURRENT_CHANGED, _tolerance("25.0", kind="relative_pct"), "0.5", 0.5),
            ("same_torque", _TORQUE_CHANGED, _tolerance("0.0100", field="T_out"), "0.01", 0.01),
            ("same_torque", _TORQUE_CHANGED, _tolerance("01.000", field="T_out", kind="relative_pct"), "0.01", 0.01),
        )
        for mode, after, tolerance, difference, delta in cases:
            with self.subTest(mode=mode, kind=tolerance["kind"]):
                result = _compare(after=after, mode=mode, tolerance=tolerance)
                comparison = result["comparability"]
                self.assertEqual(comparison["status"], "comparable")
                self.assertEqual(comparison["qualification"], "EQUIVALENT")
                self.assertEqual(comparison["tolerance"], tolerance)
                self.assertEqual(comparison["absolute_difference"], difference)
                self.assertEqual(comparison["allowed_difference"], difference)
                self.assertEqual(comparison["conditions"][-1]["status"], "equivalent")
                self.assertEqual(comparison["reasons"], [])
                self.assertEqual(_metric(result, tolerance["field"])["delta"], delta)
        exact = _compare(tolerance=_tolerance("0.500"))["comparability"]
        self.assertEqual(exact["qualification"], "EXACT")
        self.assertEqual(exact["conditions"][-1]["status"], "equal")
        self.assertEqual(exact["allowed_difference"], "0.5")

    def test_relative_baseline_and_over_limit_keep_mismatches(self):
        cases = (
            (_COMMON, _CURRENT_CHANGED, _tolerance("0.499999999999999999999999999999"), "0.499999999999999999999999999999"),
            (_COMMON, _CURRENT_CHANGED, _tolerance("20", kind="relative_pct"), "0.4"),
            (_CURRENT_CHANGED, _COMMON, _tolerance("20", kind="relative_pct"), "0.5"),
            (_COMMON, _CURRENT_CHANGED, _tolerance("000.00", kind="relative_pct"), "0"),
        )
        for before, after, tolerance, limit in cases:
            with self.subTest(tolerance=tolerance["value"], limit=limit):
                result = _compare(before=before, after=after, tolerance=tolerance)
                comparison = result["comparability"]
                admitted = before == _CURRENT_CHANGED
                self.assertEqual(comparison["qualification"], "EQUIVALENT" if admitted else "NOT_COMPARABLE")
                self.assertEqual(comparison["absolute_difference"], "0.5")
                self.assertEqual(comparison["allowed_difference"], limit)
                self.assertEqual(comparison["conditions"][-1]["status"], "equivalent" if admitted else "different")
                if admitted:
                    self.assertEqual(_metric(result, "I_rms")["delta"], -0.5)
                else:
                    self.assertEqual([row["code"] for row in comparison["reasons"]], ["condition_mismatch"])
                    self.assertTrue(all(row["status"] == "withheld" for row in result["metrics"]))

    def test_other_context_and_existing_gates_still_withhold_metrics(self):
        tolerant = _tolerance("0.5")
        contexts = (
            ("转速[RPM];60;", "转速[RPM];60.00000000000000000001;", "n_rpm"),
            ("直流母线电压;48.000;", "直流母线电压;48.00000000000000000001;", "U_bus"),
            ("电枢导体温度;40;", "电枢导体温度;40.00000000000000000001;", "T_conductor"),
        )
        for old, new, field in contexts:
            with self.subTest(field=field):
                result = _compare(after=_CURRENT_CHANGED.replace(old, new), tolerance=tolerant)
                comparison = result["comparability"]
                self.assertEqual(comparison["qualification"], "NOT_COMPARABLE")
                self.assertEqual(comparison["conditions"][-1]["status"], "equivalent")
                self.assertEqual([(row["code"], row["field"]) for row in comparison["reasons"]],
                                 [("condition_mismatch", field)])
                self.assertTrue(all(row["status"] == "withheld" for row in result["metrics"]))
        cases = (
            ({"confirmed": False}, "context_confirmation_required"),
            ({"result_origin": "unknown"}, "source_unconfirmed"),
            ({"result_origin": "export_recalculation"}, "source_unconfirmed"),
            ({"same_solution": False}, "source_unconfirmed"),
            ({"basis_confirmed": False}, "source_unconfirmed"),
            ({"after": _CURRENT_CHANGED.replace("系统效率;50;%;\r\n", "")}, "check_not_executed"),
            ({"after": _CURRENT_CHANGED.replace("系统效率;50;", "系统效率;0;")}, "check_has_findings"),
            ({"after": _COMMON}, "same_input"),
        )
        for options, reason in cases:
            with self.subTest(reason=reason, options=tuple(options)):
                result = _compare(tolerance=tolerant, **{"after": _CURRENT_CHANGED, **options})
                comparison = result["comparability"]
                self.assertEqual(comparison["status"], "same_input" if reason == "same_input" else "needs_review")
                self.assertEqual(comparison["qualification"], "NOT_COMPARABLE")
                self.assertIn(reason, {row["code"] for row in comparison["reasons"]})
                self.assertTrue(all(row["status"] == "withheld" and row["delta"] is None and row["relative_pct"] is None
                                    for row in result["metrics"]))

    def test_unavailable_main_values_do_not_become_equivalent(self):
        missing = _OTHER.replace("相电流有效值;+2.0000000E+00;Amps;\r\n", "")
        invalid = _OTHER.replace("相电流有效值;+2.0000000E+00;Amps;", "相电流有效值;5e-325;Amps;")
        cases = (
            ({"after": missing}, None, "0"),
            ({"after": missing}, _tolerance("0.5"), "0.5"),
            ({"after": invalid}, _tolerance("25", kind="relative_pct"), "0.5"),
            ({"before": missing}, _tolerance("25", kind="relative_pct"), None),
        )
        for options, tolerance, expected in cases:
            with self.subTest(options=tuple(options), tolerance=tolerance):
                comparison = _compare(tolerance=tolerance, **options)["comparability"]
                self.assertEqual(comparison["qualification"], "NOT_COMPARABLE")
                self.assertEqual(comparison["conditions"][-1]["status"], "unavailable")
                self.assertIn("condition_unavailable", {row["code"] for row in comparison["reasons"]})
                self.assertIsNone(comparison["absolute_difference"])
                self.assertEqual(comparison["allowed_difference"], expected)

    def test_relative_zero_baseline_allows_only_equal_values(self):
        zero = _COMMON.replace("+2.0000000E+00", "0").replace("3.00000000000000e+0", "0")
        other_zero = _OTHER.replace("+2.0000000E+00", "-0e-999999").replace("3.00000000000000e+0", "0")
        tolerance = _tolerance("10000", kind="relative_pct")
        exact = _compare(before=zero, after=other_zero, tolerance=tolerance)["comparability"]
        self.assertEqual((exact["qualification"], exact["absolute_difference"], exact["allowed_difference"]),
                         ("EXACT", "0", "0"))
        different = _compare(before=zero, tolerance=tolerance)["comparability"]
        self.assertEqual((different["qualification"], different["absolute_difference"], different["allowed_difference"]),
                         ("NOT_COMPARABLE", "2", "0"))

    def test_precise_values_and_extreme_exponents_never_round_into_equivalence(self):
        before = _COMMON.replace("轴转矩;1;", "轴转矩;1.000000000000000000000000000000000001;")
        after = _OTHER.replace("轴转矩;1;", "轴转矩;1.000000000000000000000000000000000003;")
        too_small = _tolerance("0." + "0" * 33 + "1" + "9" * 28, field="T_out", kind="relative_pct")
        boundary = _tolerance("0." + "0" * 35 + "2", field="T_out")
        with localcontext() as context:
            context.prec = 4
            rejected = _compare(before=before, after=after, mode="same_torque", tolerance=too_small)["comparability"]
            admitted = _compare(before=before, after=after, mode="same_torque", tolerance=boundary)["comparability"]
        difference = "0." + "0" * 35 + "2"
        self.assertEqual(rejected["qualification"], "NOT_COMPARABLE")
        self.assertEqual(rejected["absolute_difference"], difference)
        self.assertEqual(admitted["qualification"], "EQUIVALENT")
        self.assertEqual(admitted["allowed_difference"], difference)

        before = _COMMON.replace("+2.0000000E+00", "5e-324")
        after = _OTHER.replace("+2.0000000E+00", "1e308")
        max_length = _tolerance("0." + "0" * 61 + "1", kind="relative_pct")
        result = _compare(before=before, after=after, tolerance=max_length)
        comparison = result["comparability"]
        self.assertEqual(comparison["qualification"], "NOT_COMPARABLE")
        self.assertEqual(comparison["absolute_difference"], "9" * 308 + "." + "9" * 323 + "5")
        self.assertEqual(comparison["allowed_difference"], "0." + "0" * 387 + "5")
        json.dumps(result, allow_nan=False)

    def test_comparison_and_precision_ignore_process_decimal_defaults(self):
        request = {"before": _request(_COMMON), "after": _request(_CURRENT_CHANGED),
                   "mode": "same_current", "context_confirmed": True}
        evidence = {side: {
            "csv_sha256": request[side]["sha256"],
            "source_sha256": sha256(side.encode()).hexdigest(),
            "evidence_ref": f"LAB-{side.upper()}-01", "field": "I_rms", "unit": "A",
            "value": value, "same_operating_point": True, "basis_confirmed": True,
        } for side, value in (("before", "2.00000001"), ("after", "2.50000002"))}
        with localcontext() as context:
            context.flags[Inexact] = True
            saved_context = repr(context)
            exponent_limit, overflow_trap = DefaultContext.Emax, DefaultContext.traps[Overflow]
            try:
                DefaultContext.Emax = 0
                DefaultContext.traps[Overflow] = False
                saved_defaults = repr(DefaultContext)
                for limit, allowed, qualification, csv_delta, precision_delta in (
                    ("20", "0.4", "NOT_COMPARABLE", None, None),
                    ("25", "0.5", "EQUIVALENT", 0.5, "0.50000001"),
                ):
                    with self.subTest(limit=limit):
                        request["tolerance"] = _tolerance(limit, kind="relative_pct")
                        result = compare_em_request(request)
                        wrapped = compare_em_with_precision(request, evidence)
                        precision = wrapped.pop("precision_evidence")
                        self.assertEqual(wrapped, result)
                        comparison = result["comparability"]
                        self.assertEqual((comparison["qualification"], comparison["absolute_difference"],
                                          comparison["allowed_difference"]), (qualification, "0.5", allowed))
                        self.assertEqual(_metric(result, "I_rms")["delta"], csv_delta)
                        self.assertEqual(precision["delta"], precision_delta)
                self.assertEqual(repr(DefaultContext), saved_defaults)
                self.assertEqual(repr(context), saved_context)
            finally:
                DefaultContext.Emax = exponent_limit
                DefaultContext.traps[Overflow] = overflow_trap

    def test_csv_metric_projection_ignores_thread_decimal_exponents_and_traps(self):
        before = _COMMON.replace("转矩脉动(MsVw);0.25;", "转矩脉动(MsVw);0.03;")
        after = _OTHER.replace("转矩脉动(MsVw);0.5;", "转矩脉动(MsVw);0.04;")
        expected = _compare(before=before, after=after)
        self.assertEqual(expected["comparability"]["qualification"], "EXACT")
        ripple = _metric(expected, "torque_ripple")
        self.assertEqual((ripple["delta"], ripple["relative_pct"], ripple["status"]),
                         (0.01, 100 / 3, "compared"))
        for settings in (Context(traps=[Inexact, Rounded]), Context(prec=16, Emax=0, traps=[])):
            with self.subTest(settings=settings), localcontext(settings) as active:
                active.flags[Rounded] = True
                original = repr(active)
                self.assertEqual(_compare(before=before, after=after), expected)
                self.assertEqual(repr(active), original)

    def test_tolerance_request_rejects_wrong_types_fields_and_private_refs(self):
        request = {"before": _request(_COMMON), "after": _request(_OTHER),
                   "mode": "same_current", "context_confirmed": True}
        valid = _tolerance("0.5")
        invalid = [None, [], "0.5", {}, {**valid, "unit": "A"}]
        invalid.extend({key: value for key, value in valid.items() if key != field} for field in valid)
        candidates = {
            "field": ["T_out", "n_rpm", [], None],
            "kind": ["relative", "ABSOLUTE", [], None],
            "value": [0, 0.5, True, None, "", " 0.2", "0.2\n", "+0.2", "-0", "0e2", "１", ".5", "5.",
                      "NaN", "Infinity", "1" * 65],
            "evidence_ref": [None, "N-A", "T-B-D", "NOT-AVAILABLE", "待确认", " SYN-PRIVATE-001", "SYN-private-001",
                             "SYN-PRIVATE/PATH", "C:\\SYN-PRIVATE", "https://example.invalid/SYN-PRIVATE"],
            "approved": [False, 1, "true", None],
        }
        invalid.extend({**valid, field: value} for field, values in candidates.items() for value in values)
        for index, tolerance in enumerate(invalid):
            with self.subTest(case=index):
                with self.assertRaises(EMReviewError) as caught:
                    compare_em_request({**request, "tolerance": tolerance})
                self.assertEqual(str(caught.exception), "invalid_em_compare_request")
                self.assertEqual(caught.exception.status, 400)


    def test_tolerance_rejects_complete_placeholders_and_preserves_public_ids(self):
        for placeholder in ("NO-SOURCE", "NOT-VERIFIED", "NO-RECORD", "NOT-YET-CONFIRMED",
                            "TO-BE-VERIFIED", "NOS-OURCE", "NOTVERI-FIED"):
            with self.subTest(placeholder=placeholder):
                tolerance = {**_tolerance("0.5"), "evidence_ref": placeholder}
                with self.assertRaises(EMReviewError) as caught:
                    _compare(after=_CURRENT_CHANGED, tolerance=tolerance)
                self.assertEqual(caught.exception.code, "invalid_em_compare_request")
                self.assertEqual(caught.exception.status, 400)

        for reference in ("TOL-SPEC-001", "LAB-NO-SOURCE", "NO-SOURCE-27", "RUN-NOT-VERIFIED-27"):
            with self.subTest(reference=reference):
                tolerance = {**_tolerance("0.5"), "evidence_ref": reference}
                result = _compare(after=_CURRENT_CHANGED, tolerance=tolerance)["comparability"]
                self.assertEqual(result["qualification"], "EQUIVALENT")
                self.assertEqual(result["tolerance"], tolerance)
        strict = _compare(after=_CURRENT_CHANGED)["comparability"]
        self.assertEqual(strict["qualification"], "NOT_COMPARABLE")
        self.assertEqual(strict["allowed_difference"], "0")
        self.assertIsNone(strict["tolerance"])

    def test_placeholder_tolerance_fails_before_precision_evidence_is_read(self):
        request = {"before": _request(_COMMON), "after": _request(_CURRENT_CHANGED),
                   "mode": "same_current", "context_confirmed": True,
                   "tolerance": {**_tolerance("0.5"), "evidence_ref": "NOT-VERIFIED"}}
        with patch("mdca.em_precision._side_evidence", return_value=(None, None, "unexpected_precision_read")) as project:
            with self.assertRaises(EMReviewError) as caught:
                compare_em_with_precision(request)
            self.assertEqual(caught.exception.code, "invalid_em_compare_request")
            self.assertEqual(caught.exception.status, 400)
            project.assert_not_called()


class EMCompareEntryTests(unittest.TestCase):
    def test_loopback_repeated_submissions_validation_and_shutdown(self):
        request = {"before": _request(_COMMON), "after": _request(_OTHER),
                   "mode": "same_current", "context_confirmed": True}
        body = json.dumps(request).encode()
        with TemporaryDirectory() as folder:
            workspace = Path(folder)
            with local_server.create_server(audit_root=workspace / "audit") as server:
                port = server.server_port
                worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
                worker.start()

                def post(payload=body, **overrides):
                    headers = {"Host": server.host, "Origin": server.origin, "X-MDCA-Request": "preview-v1",
                               "Content-Type": "application/json", **overrides}
                    with closing(HTTPConnection("127.0.0.1", port, timeout=4)) as connection:
                        connection.request("POST", local_server.EM_COMPARE_ROUTE, payload, headers)
                        response = connection.getresponse()
                        return response.status, dict(response.getheaders()), response.read()

                try:
                    status, headers, comparison = post()
                    self.assertEqual(status, 200)
                    self.assertEqual(headers["Cache-Control"], "no-store")
                    self.assertEqual(headers["Connection"], "close")
                    self.assertNotIn("Access-Control-Allow-Origin", headers)
                    self.assertEqual(comparison, post()[2])
                    self.assertEqual(json.loads(comparison)["comparability"]["status"], "comparable")
                    tolerance = _tolerance("0.500")
                    payload = {**request, "after": _request(_CURRENT_CHANGED), "tolerance": tolerance}
                    http_status, _, comparison = post(json.dumps(payload).encode())
                    self.assertEqual(http_status, 200)
                    qualified = json.loads(comparison)["comparability"]
                    self.assertEqual(qualified["qualification"], "EQUIVALENT")
                    self.assertEqual(qualified["tolerance"], tolerance)
                    same = {**request, "after": request["before"]}
                    self.assertEqual(json.loads(post(json.dumps(same).encode())[2])["comparability"]["status"],
                                     "same_input")
                    for headers in ({"Host": "example.invalid"}, {"Origin": "null"}, {"X-MDCA-Request": "bad"}):
                        self.assertEqual(post(**headers)[0], 403)
                    self.assertEqual(post(**{"Content-Type": "text/plain"})[0], 415)

                    invalid = (
                        ({**request, "context_confirmed": 1}, 400, "invalid_em_compare_request"),
                        ({**request, "tolerance": {**tolerance, "evidence_ref": "SYN-PRIVATE/PATH"}},
                         400, "invalid_em_compare_request"),
                        ({**request, "before": []}, 400, "invalid_em_review_request"),
                        ({**request, "after": {**request["after"], "checks": []}}, 400, "invalid_em_review_request"),
                        ({**request, "after": {**request["after"], "sha256": "0" * 64}}, 422, "result_hash_mismatch"),
                    )
                    for value, expected_status, error in invalid:
                        actual, _, error_json = post(json.dumps(value).encode())
                        self.assertEqual(actual, expected_status)
                        self.assertEqual(json.loads(error_json), {"error": error})
                    ambiguous = body[:-1] + b', "mode": "same_torque"}'
                    self.assertEqual(json.loads(post(ambiguous)[2]), {"error": "invalid_em_compare_request"})
                    for side in ("before", "after"):
                        oversized = {**request, side: _request(_COMMON + "x" * 1000)}
                        with patch("mdca.em_review.MAX_RESULT_BYTES", 1000):
                            actual, _, error_json = post(json.dumps(oversized).encode())
                        self.assertEqual(actual, 413)
                        self.assertEqual(json.loads(error_json), {"error": "result_upload_too_large"})
                    self.assertEqual(list(workspace.iterdir()), [])
                finally:
                    server.shutdown()
                    worker.join(timeout=5)
                    self.assertFalse(worker.is_alive())
            with self.assertRaises(OSError):
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
            self.assertEqual(list(workspace.iterdir()), [])

    def test_cli_uses_original_hash_and_defaults_to_preview(self):
        with TemporaryDirectory() as folder:
            base = Path(folder)
            before, after = base / "SYN-PRIVATE-A.csv", base / "SYN-PRIVATE-B.csv"
            data = tuple(text.encode("utf-8-sig") for text in (_COMMON, _OTHER))
            for path, raw in zip((before, after), data):
                path.write_bytes(raw)
            command = [sys.executable, "-B", "-m", "mdca.em_compare", str(before), str(after),
                       "--mode", "same_torque", "--before-sha256", sha256(data[0]).hexdigest(),
                       "--after-sha256", sha256(data[1]).hexdigest()]
            preview = subprocess.run(command, capture_output=True, timeout=20)
            self.assertEqual(preview.returncode, 0)
            self.assertNotIn(b"SYN-PRIVATE", preview.stdout)
            default = json.loads(preview.stdout)
            self.assertEqual(default["comparability"]["status"], "needs_review")
            self.assertEqual(default["comparability"]["qualification"], "NOT_COMPARABLE")
            self.assertIsNone(default["comparability"]["tolerance"])
            self.assertTrue(all(item["delta"] is None for item in default["metrics"]))
            flags = ["--context-confirmed"]
            for side in ("before", "after"):
                flags.extend((f"--{side}-result-origin", "existing_solution",
                              f"--{side}-same-solution", f"--{side}-basis-confirmed"))
            confirmed = subprocess.run(command + flags, capture_output=True, timeout=20)
            self.assertEqual(confirmed.returncode, 0)
            result = json.loads(confirmed.stdout)
            self.assertEqual(result["comparability"]["status"], "comparable")
            self.assertEqual(result["comparability"]["qualification"], "EXACT")
            self.assertEqual(_metric(result, "torque_ripple_pct")["delta"], 3.0)
            rejected = subprocess.run(command[:-1] + ["0" * 64], capture_output=True, timeout=20)
            self.assertEqual(rejected.returncode, 2)
            self.assertEqual(rejected.stdout, b"")
            self.assertEqual(rejected.stderr.strip(), b"result_hash_mismatch")
            self.assertEqual(tuple(path.read_bytes() for path in (before, after)), data)

    def test_cli_tolerance_requires_all_flags_and_an_independent_context_confirmation(self):
        with TemporaryDirectory() as folder:
            command = [sys.executable, "-B", "-m", "mdca.em_compare"]
            flags = ["--mode", "same_torque"]
            for side, text in (("before", _COMMON), ("after", _TORQUE_CHANGED)):
                path = Path(folder) / f"{side}.csv"
                raw = text.encode("utf-8-sig")
                path.write_bytes(raw)
                command.append(str(path))
                flags.extend((f"--{side}-sha256", sha256(raw).hexdigest(), f"--{side}-result-origin", "existing_solution",
                              f"--{side}-same-solution", f"--{side}-basis-confirmed"))
            command.extend(flags)
            tolerance = ["--tolerance-kind", "relative_pct", "--tolerance-value", "01.000",
                         "--tolerance-evidence-ref", "TOL-SPEC-001", "--tolerance-approved"]
            preview = subprocess.run(command + tolerance, capture_output=True, timeout=20)
            self.assertEqual(preview.returncode, 0)
            comparison = json.loads(preview.stdout)["comparability"]
            self.assertEqual(comparison["qualification"], "NOT_COMPARABLE")
            self.assertEqual([row["code"] for row in comparison["reasons"]], ["context_confirmation_required"])
            confirmed = subprocess.run(command + tolerance + ["--context-confirmed"], capture_output=True, timeout=20)
            self.assertEqual(confirmed.returncode, 0)
            comparison = json.loads(confirmed.stdout)["comparability"]
            self.assertEqual(comparison["qualification"], "EQUIVALENT")
            self.assertEqual(comparison["tolerance"], _tolerance("01.000", field="T_out", kind="relative_pct"))
            for flags in (["--tolerance-approved"], tolerance[:-1], tolerance[:5] + ["SYN-PRIVATE/PATH", tolerance[-1]]):
                rejected = subprocess.run(command + flags, capture_output=True, timeout=20)
                self.assertEqual(rejected.returncode, 2)
                self.assertEqual(rejected.stdout, b"")
                self.assertEqual(rejected.stderr.strip(), b"invalid_em_compare_request")

            command.append("--context-confirmed")
            absolute = ["--tolerance-kind=absolute", "--tolerance-evidence-ref=TOL-SPEC-001", "--tolerance-approved"]
            for value, expected in (("0.001", "NOT_COMPARABLE"), ("0.05", "EQUIVALENT")):
                single = subprocess.run(command + absolute + [f"--tolerance-value={value}"],
                                        capture_output=True, timeout=20)
                self.assertEqual(single.returncode, 0)
                self.assertEqual(json.loads(single.stdout)["comparability"]["qualification"], expected)
            invalid_options = (
                absolute + ["--tolerance-value", "0.001", "--tolerance-value=0.05"],
                absolute + ["--tolerance-value=0.05", "--tolerance-value", "0.001"],
                tolerance + ["--tolerance-kind=absolute"],
                tolerance + ["--tolerance-evidence-ref=SYN-PRIVATE/PATH"],
                tolerance + ["--tolerance-approved"],
                tolerance + ["--mode=same_current"],
                tolerance[:-1] + ["--tolerance-appro"],
                tolerance[:-1] + ["--tolerance-approved=SYN-PRIVATE/PATH"],
                tolerance[:4] + ["--tolerance-evidence=SYN-PRIVATE/PATH", "--tolerance-approved"],
            )
            for index, flags in enumerate(invalid_options):
                with self.subTest(case=index):
                    rejected = subprocess.run(command + flags, capture_output=True, timeout=20)
                    self.assertEqual(rejected.returncode, 2)
                    self.assertEqual(rejected.stdout, b"")
                    self.assertEqual(rejected.stderr.strip(), b"invalid_em_compare_request")

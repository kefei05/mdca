"""电磁 CSV 可比范围与独立申报的精度旁证。"""
from copy import deepcopy
from decimal import Context, Inexact, ROUND_FLOOR, Rounded, localcontext
from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from mdca.em_compare import compare_em_request
from mdca.em_precision import compare_em_with_precision
from mdca.em_review import EMReviewError
from mdca.em_verification import run_em_verification
from test_em_compare import _COMMON, _CURRENT_CHANGED, _OTHER, _request, _tolerance


def _torque_point(csv):
    return (csv.replace("轴转矩;1;", "轴转矩;1.25;")
            .replace("输出功率;6.283185307179586;", "输出功率;7.85;")
            .replace("总损耗(额定);6.283185307179586;", "总损耗(额定);7.85;"))


def _pair(mode="same_torque"):
    if mode == "same_torque":
        before, after = _torque_point(_COMMON), _torque_point(_OTHER)
    else:
        before, after = _COMMON, _OTHER
    return {"before": _request(before), "after": _request(after), "mode": mode, "context_confirmed": True}


def _evidence(request, before="1.24999990000001", after="1.25000020000003"):
    current = request["mode"] == "same_current"
    return {side: {
        "csv_sha256": request[side]["sha256"],
        "source_sha256": sha256(f"independent-record-{side}".encode()).hexdigest(),
        "evidence_ref": f"LAB-{side.upper()}-01", "field": "I_rms" if current else "T_out",
        "unit": "A" if current else "N·m", "value": value,
        "same_operating_point": True, "basis_confirmed": True,
    } for side, value in (("before", before), ("after", after))}


def _metric(result, field):
    return next(row for row in result["metrics"] if row["field"] == field)


class EMPrecisionTests(unittest.TestCase):
    def test_scope_lists_only_csv_conditions_in_the_existing_order(self):
        for mode, field in (("same_current", "I_rms"), ("same_torque", "T_out")):
            with self.subTest(mode=mode):
                request = _pair(mode)
                result = compare_em_request(request)
                self.assertNotIn("precision_evidence", result)
                comparison = result["comparability"]
                self.assertEqual(comparison["qualification"], "EXACT")
                self.assertEqual(comparison["scope"], {
                    "basis": "exported_csv_decimal", "fields": ["n_rpm", "U_bus", "T_conductor", field],
                    "higher_precision_checked": False, "other_conditions": "declared_only",
                })

    def test_exact_csv_same_torque_can_have_distinct_precision_evidence(self):
        request = _pair()
        evidence = _evidence(request)
        baseline = compare_em_request(request)
        with patch("builtins.open", side_effect=AssertionError("不得读取旁证文件")):
            result = compare_em_with_precision(request, evidence)
        evidence_result = result.pop("precision_evidence")
        self.assertEqual(result, baseline)
        self.assertEqual(result["comparability"]["qualification"], "EXACT")
        self.assertEqual(_metric(result, "T_out")["delta"], 0.0)
        self.assertEqual(result["comparability"]["conditions"][-1]["before"], "1.25")
        self.assertEqual(result["comparability"]["conditions"][-1]["after"], "1.25")
        self.assertTrue(evidence_result["csv_equal_but_evidence_differs"])
        self.assertEqual(evidence_result["delta"], "0.00000030000002")
        self.assertEqual(evidence_result["status"], "compared")
        self.assertEqual(evidence_result["reasons"], [])
        for side in ("before", "after"):
            self.assertEqual(evidence_result[side], {key: evidence[side][key] for key in
                             ("value", "evidence_ref", "source_sha256", "csv_sha256")})

    def test_current_mode_and_exact_decimal_sign_and_zero(self):
        request = _pair("same_current")
        for before, after, delta, distinguished in (("2.00000000000000001", "2", "-0.00000000000000001", True),
                                                     ("2.0e0", "+2.00", "0", False)):
            with self.subTest(before=before, after=after):
                evidence = _evidence(request, before, after)
                evidence["before"]["csv_sha256"] = evidence["before"]["csv_sha256"].upper()
                evidence["before"]["source_sha256"] = evidence["before"]["source_sha256"].upper()
                result = compare_em_with_precision(request, evidence)["precision_evidence"]
                self.assertEqual((result["field"], result["unit"], result["delta"]), ("I_rms", "A", delta))
                self.assertIs(result["csv_equal_but_evidence_differs"], distinguished)
                self.assertEqual(result["before"]["value"], before)
                self.assertEqual(result["after"]["value"], after)

    def test_approved_csv_tolerance_is_retained_without_applying_it_to_precision_delta(self):
        request = _pair("same_current")
        request["after"] = _request(_CURRENT_CHANGED)
        request["tolerance"] = _tolerance("0.5")
        evidence = _evidence(request, "2.00000000000000001", "2.50000000000000002")
        result = compare_em_with_precision(request, evidence)
        precision = result.pop("precision_evidence")
        self.assertEqual(result, compare_em_request(request))
        self.assertEqual(result["comparability"]["qualification"], "EQUIVALENT")
        self.assertEqual(result["comparability"]["allowed_difference"], "0.5")
        self.assertEqual(precision["delta"], "0.50000000000000001")
        self.assertIs(precision["csv_equal_but_evidence_differs"], False)

    def test_ineligible_csv_keeps_legitimate_locations_without_cross_case_delta(self):
        request = _pair()
        request["context_confirmed"] = False
        evidence = _evidence(request)
        result = compare_em_with_precision(request, evidence)
        precision = result.pop("precision_evidence")
        self.assertEqual(result, compare_em_request(request))
        self.assertEqual(result["comparability"]["qualification"], "NOT_COMPARABLE")
        self.assertEqual(precision["reasons"], [{"code": "csv_comparison_unavailable", "side": None}])
        self.assertEqual(precision["before"]["value"], evidence["before"]["value"])
        self.assertEqual(precision["after"]["value"], evidence["after"]["value"])
        self.assertIsNone(precision["delta"])
        self.assertIsNone(precision["csv_equal_but_evidence_differs"])

    def test_local_failures_keep_csv_and_valid_other_side_and_do_not_echo_bad_text(self):
        request = _pair()
        baseline = compare_em_request(request)
        cases = (
            ("csv_sha256", request["after"]["sha256"], "precision_csv_binding_mismatch"),
            ("field", "I_rms", "precision_field_mismatch"),
            ("unit", "Nm", "precision_unit_mismatch"),
            ("source_sha256", "0" * 64, "invalid_precision_source_sha256"),
            ("source_sha256", request["before"]["sha256"], "precision_source_is_csv"),
            ("same_operating_point", False, "precision_context_unconfirmed"),
            ("basis_confirmed", 1, "precision_context_unconfirmed"),
            ("value", True, "invalid_precision_value"),
            ("value", "NaN", "invalid_precision_value"),
            ("value", "1e999999999", "invalid_precision_value"),
            ("value", "-1.25", "invalid_precision_value"),
            ("value", "SYN-PRIVATE", "invalid_precision_value"),
            ("evidence_ref", "NOT-AVAILABLE", "invalid_precision_evidence_ref"),
            ("evidence_ref", "C:/SYN-PRIVATE.csv", "invalid_precision_evidence_ref"),
        )
        for name, bad, code in cases:
            with self.subTest(name=name, bad=bad):
                evidence = _evidence(request)
                evidence["before"][name] = bad
                result = compare_em_with_precision(request, evidence)
                precision = result.pop("precision_evidence")
                self.assertEqual(result, baseline)
                self.assertEqual(precision["status"], "unavailable")
                self.assertEqual(precision["reasons"], [{"code": code, "side": "before"}])
                self.assertIsNone(precision["before"])
                self.assertEqual(precision["after"]["value"], evidence["after"]["value"])
                self.assertIsNone(precision["delta"])
                self.assertIsNone(precision["csv_equal_but_evidence_differs"])
                self.assertNotIn("SYN-PRIVATE", json.dumps(precision))

    def test_missing_and_overlapping_evidence_never_look_like_agreement(self):
        request = _pair()
        absent = compare_em_with_precision(request)["precision_evidence"]
        self.assertEqual([reason["side"] for reason in absent["reasons"]], ["before", "after"])
        self.assertIsNone(absent["csv_equal_but_evidence_differs"])
        for field in ("source_sha256", "evidence_ref"):
            with self.subTest(field=field):
                pair = _evidence(request)
                pair["after"][field] = pair["before"][field]
                result = compare_em_with_precision(request, pair)["precision_evidence"]
                self.assertEqual(result["reasons"],
                                 [{"code": "precision_evidence_not_independently_located", "side": None}])
                self.assertIsNone(result["delta"])
                self.assertIsNone(result["csv_equal_but_evidence_differs"])
        pair = _evidence(request)
        del pair["before"]
        partial = compare_em_with_precision(request, pair)["precision_evidence"]
        self.assertEqual(partial["reasons"], [{"code": "precision_evidence_missing", "side": "before"}])
        self.assertIsNone(partial["before"])
        self.assertIsNotNone(partial["after"])
        malformed = compare_em_with_precision(request, {"text": "SYN-PRIVATE"})["precision_evidence"]
        self.assertEqual(malformed["reasons"], [{"code": "invalid_precision_evidence", "side": None}])
        self.assertNotIn("SYN-PRIVATE", json.dumps(malformed))

    def test_precision_reference_placeholders_are_rejected_as_complete_ids(self):
        request = _pair()
        for side in ("before", "after"):
            for placeholder in (
                "NO-DATA", "NOT-CONFIRMED", "TO-BE-CONFIRMED",
                "NO-SOURCE", "NO-RECORD", "NOT-YET-CONFIRMED", "NOT-VERIFIED", "TO-BE-VERIFIED",
                "NOS-OURCE", "NORE-CORD", "NOT-YETCONFIRMED", "NOTVERI-FIED", "TOBE-VERIFIED",
            ):
                with self.subTest(side=side, placeholder=placeholder):
                    evidence = _evidence(request)
                    evidence[side]["evidence_ref"] = placeholder
                    result = compare_em_with_precision(request, evidence)
                    precision = result["precision_evidence"]
                    self.assertEqual(result["comparability"]["qualification"], "EXACT")
                    self.assertEqual(precision["reasons"], [{"code": "invalid_precision_evidence_ref", "side": side}])
                    self.assertIsNone(precision[side])
                    self.assertIsNone(precision["delta"])
                    self.assertNotIn(placeholder, json.dumps(precision))
        for reference in ("LAB-TO-BE-CONFIRMED-01", "LAB-NO-RECORD-01", "RUN-NOT-VERIFIED-27"):
            with self.subTest(reference=reference):
                evidence = _evidence(request)
                evidence["before"]["evidence_ref"] = reference
                self.assertEqual(compare_em_with_precision(request, evidence)["precision_evidence"]["status"], "compared")

    def test_existing_csv_input_errors_are_unchanged_and_precision_is_not_cli_input(self):
        original = _pair()
        wrong = deepcopy(original)
        wrong["before"]["sha256"] = "0" * 64
        with self.assertRaisesRegex(EMReviewError, "result_hash_mismatch"):
            compare_em_with_precision(wrong, _evidence(original))
        with self.assertRaisesRegex(EMReviewError, "invalid_em_compare_request"):
            compare_em_request(dict(original, precision_evidence=_evidence(original)))

    def test_precision_and_base_projection_do_not_inherit_callers_decimal_context(self):
        request = _pair()
        evidence = _evidence(request, "5e-320", "1.25000020000003")
        expected = compare_em_with_precision(request, evidence)
        with localcontext(Context(prec=5, rounding=ROUND_FLOOR, Emin=-4, Emax=3, traps=[Inexact, Rounded])):
            self.assertEqual(compare_em_with_precision(request, evidence), expected)
        self.assertEqual(expected["precision_evidence"]["status"], "compared")
        self.assertGreater(len(expected["precision_evidence"]["delta"]), 310)

    def test_existing_fixed_em_inventory_still_passes(self):
        cases = run_em_verification()
        self.assertEqual(len(cases), 26)
        self.assertTrue(all(row["status"] == "passed" for row in cases),
                        [row for row in cases if row["status"] != "passed"])

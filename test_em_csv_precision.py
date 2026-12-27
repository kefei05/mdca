"""合成原生电磁 CSV 的十进制取值和边界回归。"""
from decimal import Context, Decimal, Inexact, ROUND_UP, Rounded, localcontext
from fractions import Fraction
import json
from math import copysign
import unittest

from mdca import audit, parse_case_doc
from mdca.em_compare import compare_em_request
from mdca.em_review import EMReviewError, review_em_request
from mdca.inverter import audit_electromagnetic_chain
from test_cross_formula import motor
from test_em_section_boundary import FIELDS, _csv, _entries, _pair, _request


def _with_values(**values):
    text = _csv()
    for key, value in values.items():
        _, row = FIELDS[key]
        label, _, unit, _ = row.split(";")
        text = text.replace(row, f"{label};{value};{unit};")
    return text


class EMCSVPrecisionTests(unittest.TestCase):
    def _assert_check(self, text, check, finding=None):
        before = _request(_csv())
        after = _request(text)
        report = review_em_request(after)
        pair = compare_em_request(_pair(before, after))
        self.assertEqual(pair["after"]["checks"], report["checks"])
        result = _entries(report, "checks", "id")[check]
        self.assertEqual(result["status"], "EXECUTED")
        self.assertEqual(result["findings"], [] if finding is None else [dict(code=finding[0], severity=finding[1])])
        if finding is not None:
            self.assertEqual(pair["comparability"]["qualification"], "NOT_COMPARABLE")
            self.assertTrue(all(metric["delta"] is None for metric in pair["metrics"]))
        json.dumps(pair, allow_nan=False)
        return result

    def test_c2a_preserves_every_operand_and_the_inclusive_error_limit(self):
        block = ("C2_copper_loss_mismatch", "BLOCK")
        for updates, expected in (
            ({"Pcu": "3.08999999999999999"}, None),
            ({"Pcu": "3.09"}, None),
            ({"Pcu": "3.09000000000000001"}, block),
            ({"Pcu": "2.90999999999999999"}, block),
            ({"Pcu": "2.91"}, None),
            ({"Pcu": "3.09", "I_rms": "1.99999999999999999"}, block),
            ({"Pcu": "3.09", "R_phase": "0.249999999999999999"}, block),
        ):
            with self.subTest(updates=updates):
                text = _with_values(**updates)
                result = self._assert_check(text, "C2a", expected)
                self.assertEqual(result["comparison"]["reported"], float(updates["Pcu"]))
                reference = 3 * Fraction(updates.get("I_rms", "2")) ** 2 * Fraction(updates.get("R_phase", "0.25"))
                error = abs(Fraction(updates["Pcu"]) - reference) / reference
                self.assertEqual(result["comparison"]["metric"]["value"], float(error))

    def test_c3a_preserves_power_torque_and_rpm_at_the_pi_boundary(self):
        pi = Fraction("3.141592653589793238462643383279502884197169399375105820974944")
        block = ("C3_mech_power_mismatch", "BLOCK")
        for power, torque, rpm in (
            ("6.3774330867872802", "1", "60"),
            ("6.3774330867872803", "1", "60"),
            ("6.37743308678728028", "0.99999999999999999", "60"),
            ("6.37743308678728028", "1.00000000000000001", "60"),
            ("6.37743308678728028", "1", "59.999999999999999"),
            ("6.37743308678728028", "1", "60.000000000000001"),
            ("63.7743308678728027", "5", "120"),
        ):
            with self.subTest(power=power, torque=torque, rpm=rpm):
                reference = 2 * pi * Fraction(torque) * Fraction(rpm) / 60
                exceeds = abs(Fraction(power) - reference) / reference > Fraction("0.015")
                text = _with_values(P_out=power, P_loss=power, T_out=torque, n_rpm=rpm)
                result = self._assert_check(text, "C3a", block if exceeds else None)
                self.assertEqual(result["comparison"]["reported"], float(power))

    def test_c3b_preserves_every_operand_and_wrong_denominator_fingerprint(self):
        block = ("C3_efficiency_mismatch", "BLOCK")
        review = ("C3_efficiency_denom_bug", "REVIEW")
        for updates, expected in (
            ({"eta": "50.079999999999999"}, None),
            ({"eta": "50.08"}, None),
            ({"eta": "50.080000000000001"}, block),
            ({"eta": "50.08", "P_out": "6.283185307179585999"}, block),
            ({"eta": "50.08", "P_loss": "6.283185307179586001"}, block),
            ({"eta": "90.08", "P_out": "100", "P_loss": "10", "T_out": "16"}, review),
            ({"eta": "90.080000000000001", "P_out": "100", "P_loss": "10", "T_out": "16"}, block),
        ):
            with self.subTest(updates=updates):
                self._assert_check(_with_values(**updates), "C3b", expected)

    def test_subnormal_originals_and_existing_finite_range_guards(self):
        self._assert_check(_with_values(P_out="5e-324", P_loss="6e-324"), "C3b",
                           ("C3_efficiency_mismatch", "BLOCK"))
        self._assert_check(_with_values(P_out="5e-324", P_loss="5e-324"), "C3b")
        self._assert_check(_with_values(P_out="1e308", P_loss="5e307", eta="66.6666666666666667",
                                        n_rpm="60", T_out="1.591549430918953e307"), "C3b")
        for updates, reason in (
            ({"P_out": "1e308", "P_loss": "1e308"}, "numeric_comparison_unavailable"),
            ({"P_out": "1e309"}, "invalid_value"),
            ({"P_out": "1e-350"}, "invalid_value"),
            ({"P_out": "0e999999999"}, "precondition_unmet"),
        ):
            with self.subTest(updates=updates):
                report = review_em_request(_request(_with_values(**updates)))
                row = _entries(report, "checks", "id")["C3b"]
                self.assertEqual((row["status"], row["reasons"], row["comparison"]), ("SKIPPED", [reason], None))

    def test_wrong_unit_duplicate_and_non_native_input_keep_existing_behavior(self):
        high = _with_values(Pcu="3.09000000000000001")
        label, _, unit, _ = FIELDS["Pcu"][1].split(";")
        row = f"{label};3.09000000000000001;{unit};"
        for text, reason in (
            (high.replace(row, f"{label};3.09000000000000001;kW;"), "invalid_unit"),
            (high.replace(row, row + "\n" + row), "duplicate_field"),
        ):
            with self.subTest(reason=reason):
                report = review_em_request(_request(text))
                checks = _entries(report, "checks", "id")
                self.assertEqual((checks["C2a"]["status"], checks["C2a"]["reasons"]), ("SKIPPED", [reason]))
                self.assertEqual([checks[name]["status"] for name in ("C3a", "C3b")], ["EXECUTED", "EXECUTED"])
        with self.assertRaisesRegex(EMReviewError, "^invalid_em_review_request$"):
            review_em_request({**_request(high), "Pcu": "3.09"})
        for value in (3.09, Decimal("3.09000000000000001")):
            _, findings = audit_electromagnetic_chain({
                "Pcu": {"value": value}, "R_phase": {"value": 0.25, "unit": "Ohm"}, "I_rms": {"value": 2},
            })
            self.assertEqual(findings, [])

    def test_signed_zero_and_rejected_negative_native_fields_keep_existing_gates(self):
        zero = review_em_request(_request(_with_values(P_out="-0.00", T_out="-0")))
        checks = _entries(zero, "checks", "id")
        self.assertEqual(checks["C2a"]["status"], "EXECUTED")
        self.assertEqual(checks["C3a"]["status"], "EXECUTED")
        self.assertEqual(copysign(1, checks["C3a"]["comparison"]["reported"]), -1)
        self.assertEqual((checks["C3b"]["status"], checks["C3b"]["reasons"]), ("SKIPPED", ["precondition_unmet"]))
        for key, dependent in (
            ("Pcu", {"C2a"}), ("I_rms", {"C2a"}), ("R_phase", {"C2a"}), ("P_out", {"C3a", "C3b"}),
            ("T_out", {"C3a"}), ("n_rpm", {"C3a"}), ("P_loss", {"C3b"}), ("eta", {"C3b"}),
        ):
            with self.subTest(key=key):
                rowset = review_em_request(_request(_with_values(**{key: "-0.01"})))
                self.assertEqual(_entries(rowset, "fields")[key]["reasons"], ["invalid_value"])
                blocked = {row["id"] for row in rowset["checks"] if row["status"] == "SKIPPED"}
                self.assertEqual(blocked, dependent)

    def test_long_scientific_notation_keeps_raw_boundary_and_tolerance(self):
        below, above = "+" + "308" + "9" * 119 + "E-121", "+" + "309" + "0" * 118 + "1E-121"
        for value, finding in ((below, None), (above, ("C2_copper_loss_mismatch", "BLOCK"))):
            with self.subTest(value=value):
                self.assertEqual(len(value), 128)
                self._assert_check(_with_values(Pcu=value), "C2a", finding)

        below, above = "+" + "24" + "9" * 120 + "E-121", "+" + "25" + "0" * 119 + "1E-121"
        tolerance = {"field": "I_rms", "kind": "absolute", "value": "0.5",
                     "evidence_ref": "SYN-LIMIT-01", "approved": True}
        for value, expected in ((below, "EQUIVALENT"), (above, "NOT_COMPARABLE")):
            with self.subTest(qualification=expected):
                self.assertEqual(len(value), 128)
                request = _pair(_request(_csv()), _request(_with_values(I_rms=value, Pcu="4.6875")))
                result = compare_em_request({**request, "tolerance": tolerance})
                condition = result["comparability"]["conditions"][-1]
                self.assertEqual(condition["after"], value)
                self.assertEqual(result["comparability"]["qualification"], expected)

    def test_manual_json_and_direct_float_keep_same_three_comparisons(self):
        doc = motor()
        inputs = doc["params"]
        exact_strings = {"Pcu": "3.09000000000000001", "P_out": "6.3774330867872803",
                         "P_loss": "6.3774330867872803", "eta": "50.080000000000001"}
        for key, value in exact_strings.items():
            inputs[key]["value"] = float(value)
        json_text = json.dumps(doc)
        for key, value in exact_strings.items():
            old = f'"{key}": {{"value": {inputs[key]["value"]}'
            self.assertEqual(json_text.count(old), 1)
            json_text = json_text.replace(old, f'"{key}": {{"value": {value}')
        formal_doc = json.loads(json_text)
        self.assertEqual(formal_doc, doc)
        direct, findings = audit_electromagnetic_chain(inputs)
        self.assertEqual(findings, [])
        formal = audit(parse_case_doc(formal_doc, "synthetic"), plugins=(), purpose="thermal")
        checks = _entries(formal["engineering_audit"], "checks", "check")
        for key in ("C2a_copper_loss_ohm", "C3a_mech_power", "C3b_efficiency_closure"):
            self.assertEqual(checks[key]["evidence"]["comparison"], direct["details"][key]["comparison"])

    def test_valid_native_values_ignore_external_decimal_context(self):
        request = _request(_with_values(Pcu="3.09000000000000001", P_out="6.3774330867872803",
                                        P_loss="6.3774330867872803", eta="50.080000000000001"))
        baseline = review_em_request(request)
        self.assertTrue(all(len(row["findings"]) == 1 for row in baseline["checks"]))
        with localcontext(Context(prec=3, Emin=-5, Emax=5, rounding=ROUND_UP, traps=[Inexact, Rounded])) as context:
            context.flags[Rounded] = True
            saved = repr(context)
            self.assertEqual(review_em_request(request), baseline)
            self.assertEqual(repr(context), saved)


if __name__ == "__main__":
    unittest.main()

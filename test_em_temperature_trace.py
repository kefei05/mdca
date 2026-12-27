"""热侧温度原值、来源门控和同分区精确温差。"""
from decimal import Context, Decimal, Inexact, ROUND_FLOOR, localcontext
import unittest

from mdca.em_heat_trace import trace_em_heat
from test_em_heat_trace import EM, _binding, _request


THERMAL = """温度
T[绕组最高];90.00000017;°C;
T[绕组平均];84.00000005;°C;
T[绕组最低];79.5000;°C;
T [Magnet Maximum];61.12500020;°C;
T [Magnet Average];59.12500001;°C;
T[环境];18.37500003;°C;
T[法兰安装板];2.337500008E+1;°C;
损耗
损耗[全部];5.125;Watts;
环境总散热;5.12;Watts;
Node Temperatures
1;Room;19;°C
Node to Node Thermal Resistances
1;Stator;2;Housing;1;K/W
Node to Node Heat Flow
1;Stator;2;Housing;4.5;W
"""
WINDING = "winding_max_minus_mean"
MAGNET = "magnet_max_minus_mean"
WINDING_TO_PLATE = "winding_max_minus_mounting_plate"
PLATE_TO_AMBIENT = "mounting_plate_minus_ambient"
EXPECTED = {WINDING: "6.00000012", MAGNET: "2.00000019",
            WINDING_TO_PLATE: "66.62500009", PLATE_TO_AMBIENT: "5.00000005"}


def _trace(text=THERMAL, **thermal_options):
    return trace_em_heat(_request(EM), _request(text, **thermal_options))


def _deltas(report):
    return {name: row["value_K"] for name, row in report["temperature_differences"].items()}


class EMTemperatureTraceTests(unittest.TestCase):
    def test_separate_raw_fields_and_precise_differences_retain_origin_paths(self):
        report = _trace()
        fields = report["thermal"]["fields"]
        for key, label, line, raw in (
            ("winding_min", "T[绕组最低]", 4, "79.5000"),
            ("magnet_max", "T [Magnet Maximum]", 5, "61.12500020"),
            ("ambient", "T[环境]", 7, "18.37500003"),
            ("mounting_plate", "T[法兰安装板]", 8, "2.337500008E+1"),
        ):
            with self.subTest(key=key):
                self.assertEqual(fields[key], {
                    "section": "温度", "field": label, "unit": "°C", "status": "valid", "reasons": [],
                    "records": [{"line": line, "section_line": 1, "unit": "°C", "raw_value": raw}],
                })
        virtual_target = Decimal("87")
        self.assertLess(Decimal(fields["winding_mean"]["records"][0]["raw_value"]), virtual_target)
        self.assertGreater(Decimal(fields["winding_max"]["records"][0]["raw_value"]), virtual_target)
        self.assertEqual(_deltas(report), EXPECTED)
        for diff, operands in (
            (WINDING, ("winding_max", "winding_mean")),
            (MAGNET, ("magnet_max", "magnet_mean")),
            (WINDING_TO_PLATE, ("winding_max", "mounting_plate")),
            (PLATE_TO_AMBIENT, ("mounting_plate", "ambient")),
        ):
            with self.subTest(diff=diff):
                row = report["temperature_differences"][diff]
                self.assertEqual(row, {
                    "status": "computed", "unit": "K", "value_K": EXPECTED[diff],
                    "source_status": "declared_only", "reasons": [],
                    "minuend_path": "thermal.fields." + operands[0],
                    "subtrahend_path": "thermal.fields." + operands[1],
                })
        self.assertNotIn("engineering_audit", report)

    def test_existing_balances_and_original_temperature_records_stay_compatible(self):
        old_thermal = "\n".join(line for line in THERMAL.splitlines() if not line.startswith(
            ("T[绕组最低]", "T [Magnet Maximum]", "T[环境]", "T[法兰安装板]"))) + "\n"
        previous_shape = _trace(old_thermal)
        report = _trace()
        self.assertEqual(report["balances"], previous_shape["balances"])
        self.assertEqual(report["balances"]["thermal_heat_minus_rejection"]["value_W"], "0.005")
        self.assertEqual(_deltas(previous_shape), {WINDING: EXPECTED[WINDING], MAGNET: None,
                                                 WINDING_TO_PLATE: None, PLATE_TO_AMBIENT: None})
        for key in ("winding_max", "winding_mean", "magnet_mean"):
            previous = previous_shape["thermal"]["fields"][key]
            current = report["thermal"]["fields"][key]
            self.assertEqual(current["field"], previous["field"])
            self.assertEqual(current["records"][0]["raw_value"], previous["records"][0]["raw_value"])

    def test_temperature_restart_cannot_supply_even_a_complete_new_temperature_pair(self):
        records = "T[环境];18.37500003;°C;\nT[法兰安装板];2.337500008E+1;°C;\n"
        data = THERMAL.replace(records, "") + "温度\n" + records
        result = _trace(data)
        self.assertEqual(_deltas(result), {**EXPECTED, WINDING_TO_PLATE: None, PLATE_TO_AMBIENT: None})
        for name in (WINDING_TO_PLATE, PLATE_TO_AMBIENT):
            self.assertIn("ambiguous_result_table_restart", result["temperature_differences"][name]["reasons"])
        self.assertEqual(result["thermal"]["fields"]["ambient"]["records"][0]["raw_value"], "18.37500003")
        self.assertEqual(result["balances"], _trace()["balances"])

    def test_an_unlisted_section_cannot_supply_a_temperature_operand(self):
        record = "T[法兰安装板];2.337500008E+1;°C;"
        moved = THERMAL.replace(record + "\n", "").replace("损耗\n", "损耗\n" + record + "\n", 1)
        report = _trace(moved)
        self.assertEqual(report["thermal"]["fields"]["mounting_plate"]["status"], "missing")
        self.assertEqual(_deltas(report), {**EXPECTED, WINDING_TO_PLATE: None, PLATE_TO_AMBIENT: None})
        self.assertEqual(report["temperature_differences"][WINDING_TO_PLATE]["reasons"],
                         ["temperature_dependency_unavailable"])
        self.assertEqual(report["balances"], _trace()["balances"])

    def test_different_instances_of_temperature_section_do_not_form_a_pair(self):
        start = THERMAL.replace("T[环境];", "其他\n合成;0;Watts;\n温度\nT[环境];")
        report = _trace(start)
        self.assertEqual(_deltas(report), {**EXPECTED, WINDING_TO_PLATE: None, PLATE_TO_AMBIENT: None})
        row = report["temperature_differences"][WINDING_TO_PLATE]
        self.assertEqual(row["reasons"], ["temperature_dependency_unavailable",
                                         "temperature_section_instance_mismatch", "ambiguous_result_table_restart"])
        self.assertIn("ambiguous_result_table_restart",
                      report["temperature_differences"][PLATE_TO_AMBIENT]["reasons"])
        fields = report["thermal"]["fields"]
        self.assertNotEqual(fields["winding_max"]["records"][0]["section_line"],
                            fields["mounting_plate"]["records"][0]["section_line"])
        self.assertEqual(fields["mounting_plate"]["records"][0]["section_line"],
                         fields["ambient"]["records"][0]["section_line"])
        self.assertIn("ambiguous_result_table_restart", report["balances"]["thermal_heat_minus_rejection"]["reasons"])
        self.assertIsNone(report["balances"]["thermal_heat_minus_rejection"]["value_W"])

    def test_single_table_keeps_plate_to_ambient_difference_and_heat_balance(self):
        report = _trace()
        self.assertEqual(report["temperature_differences"][PLATE_TO_AMBIENT]["value_K"], "5.00000005")
        self.assertEqual(report["balances"]["thermal_heat_minus_rejection"]["value_W"], "0.005")

    def test_duplicate_and_malformed_values_disable_only_dependent_pairs(self):
        original = "T[绕组最高];90.00000017;°C;"
        for bad, reason in ((original + "\n" + original, "duplicate_field"),
                            (original.replace("°C", "K"), "invalid_unit"),
                            (original.replace("90.00000017", "SYN-PRIVATE"), "invalid_value"),
                            (original.replace("90.00000017", ""), "invalid_value")):
            with self.subTest(reason=reason, bad=bad):
                report = _trace(THERMAL.replace(original, bad, 1))
                field = report["thermal"]["fields"]["winding_max"]
                self.assertEqual(field["status"], "rejected")
                self.assertIn(reason, field["reasons"])
                self.assertNotIn("SYN-PRIVATE", str(field))
                self.assertEqual(_deltas(report), {**EXPECTED, WINDING: None, WINDING_TO_PLATE: None})
                self.assertEqual(report["balances"], _trace()["balances"])

    def test_thermal_confirmation_required_but_em_side_and_binding_are_independent(self):
        for options in ({"result_origin": "unknown"}, {"basis_confirmed": False}, {"same_solution": False},
                        {"sha256": "0" * 64}):
            with self.subTest(options=options):
                report = _trace(**options)
                for row in report["temperature_differences"].values():
                    self.assertEqual(row["status"], "unavailable")
                    self.assertIsNone(row["value_K"])
                    self.assertIn("thermal_source_unconfirmed", row["reasons"])
        em, thermal = _request(EM), _request(THERMAL)
        with_screening = trace_em_heat(em, thermal, _binding(em, thermal, mode="screening"))
        rejected_em = trace_em_heat(dict(em, sha256="0" * 64), thermal)
        self.assertEqual(_deltas(with_screening), EXPECTED)
        self.assertEqual(_deltas(rejected_em), EXPECTED)
        self.assertIsNone(with_screening["balances"]["thermal_heat_minus_em_total"]["value_W"])
        self.assertEqual(rejected_em["em"]["status"], "rejected")

    def test_signed_difference_keeps_decimal_precision_in_an_external_context(self):
        changed = THERMAL.replace("2.337500008E+1", "1.050000001E+1")
        with localcontext(Context(prec=3, rounding=ROUND_FLOOR, Emin=-2, Emax=3, traps=[Inexact])):
            report = _trace(changed)
        self.assertEqual(_deltas(report), {
            **EXPECTED, WINDING_TO_PLATE: "79.50000016", PLATE_TO_AMBIENT: "-7.87500002",
        })
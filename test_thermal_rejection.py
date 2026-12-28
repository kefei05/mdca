"""仅用合成 SteadyState 导出核对明列散热项及证据隔离。"""
from decimal import Inexact, ROUND_UP, localcontext
from hashlib import sha256
import json
import unittest

from mdca.thermal_rejection import trace_thermal_rejection


THERMAL = """温度
T[环境];24;°C;
损耗
环境总散热;12.000000000000003;Watts;
耗散 - 定子叠片 [对流];1.25;Watts;
耗散 - 定子叠片 [辐射];0.5;Watts;
耗散 - 前端盖悬垂 [对流];-0.25;Watts;
耗散 - 前端盖悬垂 [辐射];0;Watts;
耗散 - 后端盖悬垂 [对流];2;Watts;
耗散 - 后端盖悬垂 [辐射];1.25E-1;Watts;
耗散 - 前端盖 [对流];4.5;Watts;
耗散 - 前端盖 [辐射];-0.5;Watts;
耗散 - 后端盖 [对流];0.25;Watts;
耗散 - 后端盖 [辐射];0.125;Watts;
Dissipation - Flange Plate [Con];3.125;Watts;
Dissipation - Flange Plate [Rad];-0.125;Watts;
未列入的场分量;99;Watts;
Node Temperatures
1;Lab;24;°C
Node to Node Thermal Resistances
1;Lab;2;Flange;-4;K/W
Node to Node Heat Flow
1;Lab;2;Flange;55;Watts
端部
轴[前]->环境;1.25;Watts;
轴[后]->环境;-0.25;Watts;
轴[前]->轴承;2.25;Watts;
"""

FLANGE = "flange_two_terms"
SURFACE = "surface_twelve_terms"
SHAFT = "shaft_two_terms"
ALL = "fourteen_terms"
GAP = "fourteen_terms_minus_environment_total"
FRONT = "轴[前]->环境;1.25;Watts;\n"
REAR = "轴[后]->环境;-0.25;Watts;\n"
TOTAL = "环境总散热;12.000000000000003;Watts;\n"
PLATE = "Dissipation - Flange Plate [Rad];-0.125;Watts;\n"


def _request(text=THERMAL, **changes):
    text = "\ufeff" + text
    return {"text": text, "sha256": sha256(text.encode("utf-8")).hexdigest(),
            "result_origin": "existing_solution", "same_solution": True, "basis_confirmed": True, **changes}


def _trace(text=THERMAL, **changes):
    return trace_thermal_rejection(_request(text, **changes))


class ThermalRejectionTest(unittest.TestCase):
    def assert_unavailable(self, result, *balances):
        for key in balances:
            with self.subTest(balance=key):
                self.assertEqual(result["balances"][key]["status"], "unavailable")
                self.assertIsNone(result["balances"][key]["value_W"])

    def test_all_five_accounts_and_source_records(self):
        request = _request()
        result = trace_thermal_rejection(request)
        thermal = result["thermal"]
        self.assertEqual(thermal["status"], "parsed")
        self.assertEqual(thermal["sha256"], request["sha256"])
        self.assertEqual(thermal["origin"], "existing_solution_declared")
        self.assertTrue(thermal["ready"])
        self.assertEqual(len(thermal["fields"]), 15)
        settled = result["balances"]
        self.assertEqual({name: entry["value_W"] for name, entry in settled.items()},
                         {FLANGE: "3", SURFACE: "11", SHAFT: "1", ALL: "12",
                          GAP: "-0.000000000000003"})
        for entry in settled.values():
            self.assertEqual(entry["source_status"], "declared_only")
            self.assertEqual(entry["unit"], "W")
            self.assertEqual(entry["reasons"], [])
        self.assertEqual(len(settled[SURFACE]["addends"]), 12)
        self.assertEqual(len(settled[SHAFT]["addends"]), 2)
        self.assertEqual(settled[ALL]["addends"], settled[SURFACE]["addends"] + settled[SHAFT]["addends"])
        self.assertEqual(len(set(settled[ALL]["addends"])), 14)
        self.assertEqual(settled[GAP]["subtrahends"], ["thermal.fields.environment_total"])
        self.assertTrue(set(settled[FLANGE]["addends"]) <= set(settled[SURFACE]["addends"]))
        self.assertEqual(thermal["fields"]["shaft_rear"]["records"],
                         [{"line": 26, "section_line": 24, "unit": "Watts", "raw_value": "-0.25"}])
        self.assertEqual(thermal["fields"]["front_overhang_radiation"]["records"][0]["raw_value"], "0")
        self.assertFalse(result["scope"]["all_rejection_paths_established"])
        self.assertFalse(result["scope"]["convergence_assessed"])
        self.assertFalse(result["scope"]["cross_domain_binding_checked"])

    def test_negative_totals_and_exact_difference_with_changed_decimal_context(self):
        finite_precision = (THERMAL.replace("1.25E-1", "1.25000000000000000052E-1")
                            .replace("12.000000000000003", "1.200000000000000000006E+1"))
        with localcontext() as context:
            context.prec = 2
            context.rounding = ROUND_UP
            context.traps[Inexact] = True
            result = _trace(finite_precision)
        self.assertEqual(result["balances"][SURFACE]["value_W"], "11.000000000000000000052")
        self.assertEqual(result["balances"][GAP]["value_W"], "-0.000000000000000000008")
        self.assertEqual(result["thermal"]["fields"]["rear_overhang_radiation"]["records"][0]["raw_value"],
                         "1.25000000000000000052E-1")
        negative = _trace(THERMAL.replace(FRONT, FRONT.replace("1.25", "-1.25")))
        self.assertEqual(negative["balances"][SHAFT]["value_W"], "-1.5")

    def test_exact_zero_is_computed_and_signed_residual_can_be_positive(self):
        balanced = _trace(THERMAL.replace(TOTAL, TOTAL.replace("12.000000000000003", "12")))
        self.assertEqual(balanced["balances"][GAP]["status"], "computed")
        self.assertEqual(balanced["balances"][GAP]["value_W"], "0")
        shaft_cancels = THERMAL.replace(REAR, REAR.replace("-0.25", "-1.25"))
        positive_gap = _trace(shaft_cancels.replace(TOTAL, TOTAL.replace("12.000000000000003", "10.75")))
        self.assertEqual(positive_gap["balances"][SHAFT]["status"], "computed")
        self.assertEqual(positive_gap["balances"][SHAFT]["value_W"], "0")
        self.assertEqual(positive_gap["balances"][GAP]["value_W"], "0.25")

    def test_missing_shaft_and_wrong_section_do_not_touch_surface(self):
        data = THERMAL.replace(REAR, "").replace("未列入的场分量", "轴[后]->环境")
        result = _trace(data)
        self.assertEqual(result["balances"][FLANGE]["value_W"], "3")
        self.assertEqual(result["balances"][SURFACE]["value_W"], "11")
        self.assert_unavailable(result, SHAFT, ALL, GAP)
        row = result["thermal"]["fields"]["shaft_rear"]
        self.assertEqual(row["status"], "missing")
        self.assertEqual(row["records"], [])
        self.assertEqual(result["balances"][SHAFT]["unavailable_fields"], ["thermal.fields.shaft_rear"])

    def test_missing_environment_only_disables_residual(self):
        result = _trace(THERMAL.replace(TOTAL, ""))
        self.assert_unavailable(result, GAP)
        self.assertEqual(result["balances"][ALL]["value_W"], "12")

    def test_split_loss_block_detected_from_rows_even_with_rejected_operand(self):
        data = THERMAL.replace(PLATE, PLATE + "损耗\n").replace("1.25E-1;Watts", "1.25E-1;kW")
        # 将一个损耗分项移到第二个同名分区，再让它的单位不合格。
        fragment = "耗散 - 后端盖悬垂 [辐射];1.25E-1;kW;\n"
        data = data.replace(fragment, "").replace("损耗\n未列入", "损耗\n" + fragment + "未列入")
        result = _trace(data)
        self.assert_unavailable(result, SURFACE, ALL, GAP)
        balances = result["balances"]
        self.assertEqual(balances[FLANGE]["value_W"], "3")
        self.assertEqual(balances[SHAFT]["value_W"], "1")
        self.assertEqual(balances[SURFACE]["conflicting_sections"], ["损耗"])
        self.assertIn("thermal_section_instance_mismatch", balances[SURFACE]["reasons"])
        self.assertIn("invalid_unit", result["thermal"]["fields"]["rear_overhang_radiation"]["reasons"])
        self.assertIsNone(result["thermal"]["fields"]["rear_overhang_radiation"]["records"][0]["unit"])

    def test_shaft_rows_in_separate_end_sections_cannot_be_combined(self):
        result = _trace(THERMAL.replace(REAR, "端部\n" + REAR))
        self.assert_unavailable(result, SHAFT, ALL, GAP)
        self.assertEqual(result["balances"][SURFACE]["value_W"], "11")
        self.assertEqual(result["balances"][SHAFT]["conflicting_sections"], ["端部"])
        for name in ("shaft_front", "shaft_rear"):
            self.assertEqual(result["thermal"]["fields"][name]["status"], "valid")

    def test_environment_split_only_blocks_residual_and_unrelated_sections_are_ignored(self):
        data = THERMAL.replace(TOTAL, "").replace("Node Temperatures", "损耗\n" + TOTAL + "Node Temperatures")
        result = _trace(data)
        self.assert_unavailable(result, GAP)
        self.assertEqual(result["balances"][GAP]["conflicting_sections"], ["损耗"])
        self.assertEqual(result["balances"][ALL]["value_W"], "12")
        unrelated = _trace(THERMAL + "端部\n另一路;999;Watts;\n损耗\n别的分项;999;Watts;\n")
        self.assertEqual(unrelated["balances"], _trace()["balances"])

    def test_duplicates_within_or_across_sections_never_count_twice(self):
        for replacement, reason in ((PLATE + PLATE, "duplicate_field"),
                                    (PLATE + "损耗\n" + PLATE, "duplicate_across_section_instances")):
            with self.subTest(replacement=replacement):
                result = _trace(THERMAL.replace(PLATE, replacement))
                self.assert_unavailable(result, FLANGE, SURFACE, ALL, GAP)
                self.assertEqual(result["balances"][SHAFT]["value_W"], "1")
                field = result["thermal"]["fields"]["flange_radiation"]
                self.assertEqual(field["reasons"], [reason])
                self.assertEqual(len(field["records"]), 2)
                self.assertNotEqual(field["records"][0]["line"], field["records"][1]["line"])

    def test_incomplete_restart_cannot_supply_the_missing_shaft_terms(self):
        prefix = THERMAL.split("端部\n")[0]
        appended = "温度\nT[环境];72;°C;\n端部\n轴[前]->环境;10;Watts;\n轴[后]->环境;10;Watts;\n"
        result = _trace(prefix + appended)
        self.assert_unavailable(result, SHAFT, ALL, GAP)
        self.assertEqual(result["balances"][SURFACE]["value_W"], "11")
        self.assertEqual(result["balances"][FLANGE]["value_W"], "3")
        self.assertEqual(result["thermal"]["table_restart_line"], len(prefix.splitlines()) + 1)
        for name in ("shaft_front", "shaft_rear"):
            field = result["thermal"]["fields"][name]
            self.assertEqual(field["status"], "rejected")
            self.assertEqual(field["records"][0]["raw_value"], "10")
            self.assertIn("ambiguous_result_table_restart", field["reasons"])
        for key in (SHAFT, ALL, GAP):
            self.assertIn("ambiguous_result_table_restart", result["balances"][key]["reasons"])

    def test_whitespace_in_restart_header_does_not_supply_missing_shafts(self):
        prefix = THERMAL.split("端部\n")[0]
        tail = "温度 \nT[环境];72;°C;\n端部\n轴[前]->环境;10;Watts;\n轴[后]->环境;10;Watts;\n"
        result = _trace(prefix + tail)
        self.assert_unavailable(result, SHAFT, ALL, GAP)
        self.assertEqual(result["thermal"]["table_restart_line"], len(prefix.splitlines()) + 1)
        self.assertEqual(result["balances"][SURFACE]["value_W"], "11")
        self.assertIn("ambiguous_result_table_restart", result["balances"][ALL]["reasons"])
        self.assertEqual(result["thermal"]["fields"]["shaft_front"]["records"][0]["raw_value"], "10")

    def test_incomplete_primary_signature_keeps_independent_surface_terms_only(self):
        first, rest = THERMAL.split("Node Temperatures\n", 1)
        tail = "温度\nT[环境];72;°C;\nNode Temperatures\n" + rest
        report = _trace(first + tail)
        self.assertEqual(report["thermal"]["table_restart_line"], len(first.splitlines()) + 1)
        self.assertEqual(report["balances"][FLANGE]["value_W"], "3")
        self.assertEqual(report["balances"][SURFACE]["value_W"], "11")
        self.assert_unavailable(report, SHAFT, ALL, GAP)
        self.assertIn("ambiguous_result_table_restart", report["balances"][ALL]["reasons"])
        self.assertEqual(report["thermal"]["fields"]["shaft_front"]["records"][0]["raw_value"], "1.25")

    def test_unlisted_restart_records_do_not_disable_complete_primary_terms(self):
        original = _trace()
        appended = _trace(THERMAL + "温度\nT[环境];72;°C;\n端部\n合成其他;99;Watts;\n")
        self.assertEqual(appended["balances"], original["balances"])
        self.assertEqual(appended["thermal"]["fields"], original["thermal"]["fields"])

    def test_source_not_confirmed_retains_records_without_usable_values(self):
        for changes in ({"result_origin": "unknown"}, {"basis_confirmed": False}, {"same_solution": False},
                        {"result_origin": "export_recalculation", "recalculation_run_id": "SYN-RUN-02",
                         "recalculation_evidence_ref": "SYN-REPORT-02"}):
            with self.subTest(changes=changes):
                result = _trace(**changes)
                self.assert_unavailable(result, FLANGE, SURFACE, SHAFT, ALL, GAP)
                self.assertEqual(result["thermal"]["fields"]["shaft_rear"]["records"][0]["raw_value"], "-0.25")
                self.assertFalse(result["thermal"]["ready"])
                for balance in result["balances"].values():
                    self.assertEqual(balance["source_status"], "unconfirmed")
                    self.assertIn("thermal_source_unconfirmed", balance["reasons"])

    def test_rejections_use_short_codes_and_do_not_echo_private_text(self):
        for request, code in ((_request(sha256="0"*64), "result_hash_mismatch"),
                              (_request(sha256="C:/PRIVATE.txt"), "invalid_result_sha256"),
                              (_request(same_solution=1), "invalid_em_review_request"),
                              (_request("C:/PRIVATE.txt"), "invalid_result_csv"),
                              ({"path": "C:/PRIVATE.txt"}, "invalid_thermal_request")):
            with self.subTest(code=code):
                result = trace_thermal_rejection(request)
                self.assertEqual(result["thermal"]["reasons"], [code])
                self.assert_unavailable(result, FLANGE, SURFACE, SHAFT, ALL, GAP)
                self.assertNotIn("PRIVATE", json.dumps(result, ensure_ascii=False))
        invalid = _trace(THERMAL.replace("-0.125;Watts", "C:/PRIVATE.txt;PRIVATE-UNIT"))
        field = invalid["thermal"]["fields"]["flange_radiation"]
        self.assertEqual(field["reasons"], ["invalid_unit", "invalid_value"])
        self.assertIsNone(field["records"][0]["raw_value"])
        self.assertNotIn("PRIVATE", json.dumps(invalid, ensure_ascii=False))
        self.assertEqual(invalid["balances"][SHAFT]["value_W"], "1")


if __name__ == "__main__":
    unittest.main()

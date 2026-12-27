"""用合成原生电热导出核对账面差额与证据隔离。"""
from decimal import Context, Decimal, Inexact, ROUND_FLOOR, localcontext
from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from mdca.em_heat_trace import trace_em_heat


EM = """驱动
相电流有效值;2;Amps;
转速[RPM];60;rpm;
电磁
输出功率;6.283185307179586;Watts;
轴转矩;1;Nm;
系统效率;20;%;
总损耗(额定);12.565;Watts;
矢量图
总损耗(额定);900;Watts;
等效电路
相电阻;2;Ohms;
损耗
总损耗(额定);12.56;Watts;
电枢直流铜耗 （带载）;12.5;Watts;
AC Loss (Total) (Hybrid);2.5E-003;Watts;
永磁体损耗(额定);0.0012;Watts;
定子铁损[总损耗](额定);0.0625;Watts;
转子铁损[总损耗](额定);0.0038;Watts;
AC Loss (Total) (Hybrid);0.00250000;Watts;
永磁体损耗(额定);0.00120;Watts;
定子铁损[总损耗](额定);0.06250;Watts;
转子铁损[总损耗](额定);0.00380;Watts;
SYN-PRIVATE-FIELD;C:/SYN-PRIVATE.mot;SYN-PRIVATE-UNIT;
绕组
相电阻;0.25;Ohms;
"""

THERMAL = """温度
T[绕组最高];71.25;°C;
T[绕组平均];68.5;°C;
T [Magnet Average];42.125;°C;
损耗
损耗[全部];12.575;Watts;
环境总散热;12.568;Watts;
Node Temperatures
1;Room;30;°C
Node to Node Thermal Resistances
1;Stator;2;Housing;1;K/W
Node to Node Heat Flow
1;Stator;2;Housing;8.5;W
"""

HEAT = "thermal_heat_minus_rejection"
FIVE = "em_five_terms"
LOSS = "em_five_terms_minus_total"
CROSS_HEAT = "thermal_heat_minus_em_total"
CROSS_REJECTED = "thermal_rejection_minus_em_five_terms"


def _request(text, **overrides):
    text = "\ufeff" + text
    return {"text": text, "sha256": sha256(text.encode("utf-8")).hexdigest(), "result_origin": "existing_solution",
            "same_solution": True, "basis_confirmed": True, **overrides}


def _binding(em, thermal, **overrides):
    return {"em_sha256": em["sha256"], "thermal_sha256": thermal["sha256"], "evidence_ref": "LAB-HEAT-01",
            "same_operating_point": True, "same_loss_basis": True, "mode": "hot_em_check", **overrides}


def _trace(em=EM, thermal=THERMAL):
    requests = _request(em), _request(thermal)
    return trace_em_heat(*requests, _binding(*requests))


class EMHeatTraceTests(unittest.TestCase):
    def test_exact_synthetic_balances_and_whitelisted_independent_temperature_records(self):
        with patch("builtins.open", side_effect=AssertionError("不得读取原件")):
            report = _trace()
        self.assertEqual(report["binding"]["status"], "bound")
        self.assertEqual({key: item["value_W"] for key, item in report["balances"].items()},
                         {HEAT: "0.007", FIVE: "12.57", LOSS: "0.005",
                          CROSS_HEAT: "0.01", CROSS_REJECTED: "-0.002"})
        self.assertTrue(all(item["source_status"] == "declared_only" for item in report["balances"].values()))
        self.assertEqual(report["balances"][LOSS]["addends"],
                         ["em.dc_copper", "em.ac_hybrid", "em.magnet", "em.stator_iron", "em.rotor_iron"])
        self.assertEqual(report["balances"][LOSS]["subtrahends"], ["em.total"])
        for key, line, text in (("winding_max", 2, "71.25"), ("winding_mean", 3, "68.5"),
                                ("magnet_mean", 4, "42.125")):
            self.assertEqual(report["thermal"]["fields"][key]["records"],
                             [{"line": line, "section_line": 1, "unit": "°C", "raw_value": text}])
        self.assertEqual(report["em"]["fields"]["total"]["records"],
                         [{"line": 8, "section_line": 4, "unit": "Watts", "raw_value": "12.565"}])
        self.assertEqual(report["em"]["fields"]["loss_section_total"]["records"],
                         [{"line": 14, "section_line": 13, "unit": "Watts", "raw_value": "12.56"}])
        for key, first in (("ac_hybrid", 16), ("magnet", 17), ("stator_iron", 18), ("rotor_iron", 19)):
            field = report["em"]["fields"][key]
            self.assertEqual(field["status"], "valid")
            self.assertEqual(field["reasons"], ["duplicate_records_same_value"])
            self.assertEqual([row["line"] for row in field["records"]], [first, first + 4])
        self.assertNotIn("SYN-PRIVATE", json.dumps(report, ensure_ascii=False, allow_nan=False))

    def test_fine_synthetic_loss_deltas_keep_decimal_places_and_balance_identity(self):
        em = (EM.replace("2.5E-003;Watts;", "2.50017E-003;Watts;", 1)
              .replace("0.00250000;Watts;", "0.00250017;Watts;", 1)
              .replace("总损耗(额定);12.565;Watts;", "总损耗(额定);12.56500003;Watts;", 1))
        thermal = (THERMAL.replace("损耗[全部];12.575;Watts;", "损耗[全部];12.57500019;Watts;")
                   .replace("环境总散热;12.568;Watts;", "环境总散热;12.56800007;Watts;"))
        report = _trace(em, thermal)
        ac_hybrid = report["em"]["fields"]["ac_hybrid"]
        self.assertEqual(ac_hybrid["reasons"], ["duplicate_records_same_value"])
        self.assertEqual([row["raw_value"] for row in ac_hybrid["records"]], ["2.50017E-003", "0.00250017"])
        balances = {key: item["value_W"] for key, item in report["balances"].items()}
        self.assertEqual(balances, {HEAT: "0.00700012", FIVE: "12.57000017", LOSS: "0.00500014",
                                    CROSS_HEAT: "0.01000016", CROSS_REJECTED: "-0.0020001"})
        self.assertEqual(Decimal(balances[CROSS_HEAT]) - Decimal(balances[CROSS_REJECTED]),
                         Decimal(balances[HEAT]) + Decimal(balances[LOSS]))

    def test_default_and_screening_preserve_local_balances_only(self):
        em, thermal = _request(EM), _request(THERMAL)
        for binding, reason in ((None, "cross_binding_missing"),
                                (_binding(em, thermal, mode="screening"), "cross_screening_only")):
            with self.subTest(reason=reason):
                report = trace_em_heat(em, thermal, binding)
                self.assertIn(reason, report["binding"]["reasons"])
                self.assertEqual(report["balances"][HEAT]["value_W"], "0.007")
                self.assertEqual(report["balances"][LOSS]["value_W"], "0.005")
                self.assertIsNone(report["balances"][CROSS_HEAT]["value_W"])
                self.assertIsNone(report["balances"][CROSS_REJECTED]["value_W"])

    def test_source_unconfirmed_remains_visible_and_blocks_only_cross_domain_use(self):
        for overrides in ({"result_origin": "unknown"}, {"basis_confirmed": False},
                          {"same_solution": False}, {"result_origin": "export_recalculation",
                                                     "recalculation_run_id": "PRIVATE-RUN"}):
            for side in ("em", "thermal"):
                with self.subTest(side=side, overrides=overrides):
                    em = _request(EM, **(overrides if side == "em" else {}))
                    thermal = _request(THERMAL, **(overrides if side == "thermal" else {}))
                    report = trace_em_heat(em, thermal, _binding(em, thermal))
                    self.assertFalse(report[side]["ready"])
                    self.assertIn("cross_source_unconfirmed", report["binding"]["reasons"])
                    self.assertIsNone(report["balances"][CROSS_HEAT]["value_W"])
                    local = report["balances"][LOSS if side == "em" else HEAT]
                    self.assertEqual(local["source_status"], "unconfirmed")
                    self.assertIsNotNone(local["value_W"])
                    self.assertNotIn("PRIVATE-RUN", json.dumps(report))

    def test_bad_hash_keeps_other_side_and_invalid_binding_never_emits_a_difference(self):
        em, thermal = _request(EM), _request(THERMAL)
        for invalid_em, invalid_thermal, key in ((dict(em, sha256="0" * 64), thermal, "em"),
                                                 (em, dict(thermal, sha256="0" * 64), "thermal")):
            with self.subTest(key=key):
                report = trace_em_heat(invalid_em, invalid_thermal, _binding(em, thermal))
                self.assertEqual(report[key]["reasons"], ["result_hash_mismatch"])
                self.assertEqual(report[key]["fields"], {})
                local = HEAT if key == "em" else LOSS
                self.assertIsNotNone(report["balances"][local]["value_W"])
                self.assertIsNone(report["balances"][CROSS_HEAT]["value_W"])
        for overrides, code in (
            ({"em_sha256": thermal["sha256"]}, "cross_csv_binding_mismatch"),
            ({"same_operating_point": 1}, "cross_context_unconfirmed"),
            ({"same_loss_basis": False}, "cross_context_unconfirmed"),
            ({"evidence_ref": "NOT-AVAILABLE"}, "invalid_cross_evidence_ref"),
            ({"evidence_ref": "C:/SYN-PRIVATE.mot"}, "invalid_cross_evidence_ref"),
            ({"mode": "SYN-PRIVATE"}, "invalid_cross_binding"),
        ):
            with self.subTest(overrides=overrides):
                report = trace_em_heat(em, thermal, _binding(em, thermal, **overrides))
                self.assertEqual(report["binding"]["reasons"], [code])
                self.assertIsNone(report["balances"][CROSS_REJECTED]["value_W"])
                self.assertNotIn("SYN-PRIVATE", json.dumps(report))

    def test_missing_fields_suppress_only_operations_using_them(self):
        em = EM.replace("总损耗(额定);12.565;Watts;\n", "")
        report = _trace(em)
        self.assertEqual(report["em"]["fields"]["loss_section_total"]["status"], "valid")
        self.assertEqual(report["em"]["fields"]["total"]["status"], "missing")
        self.assertIsNone(report["balances"][LOSS]["value_W"])
        self.assertIsNone(report["balances"][CROSS_HEAT]["value_W"])
        self.assertEqual(report["balances"][FIVE]["value_W"], "12.57")
        self.assertEqual(report["balances"][CROSS_REJECTED]["value_W"], "-0.002")
        report = _trace(thermal=THERMAL.replace("损耗[全部];12.575;Watts;\n", ""))
        self.assertIsNone(report["balances"][HEAT]["value_W"])
        self.assertIsNone(report["balances"][CROSS_HEAT]["value_W"])
        self.assertEqual(report["balances"][CROSS_REJECTED]["value_W"], "-0.002")

    def test_allowed_duplicate_must_have_all_valid_values_and_units(self):
        line = "AC Loss (Total) (Hybrid);0.00250000;Watts;"
        for after, reason in (("0.00250001;Watts;", "conflicting_duplicate_values"),
                              ("0.00250000;SYN-PRIVATE;", "invalid_unit"),
                              (";Watts;", "invalid_value"),
                              ("NaN;Watts;", "invalid_value")):
            with self.subTest(after=after):
                report = _trace(EM.replace(line, f"AC Loss (Total) (Hybrid);{after}"))
                field = report["em"]["fields"]["ac_hybrid"]
                self.assertEqual(field["status"], "rejected")
                self.assertIn(reason, field["reasons"])
                self.assertEqual([row["line"] for row in field["records"]], [16, 20])
                self.assertIsNone(report["balances"][FIVE]["value_W"])
                self.assertIsNone(report["balances"][CROSS_REJECTED]["value_W"])
                self.assertEqual(report["balances"][CROSS_HEAT]["value_W"], "0.01")
                self.assertNotIn("SYN-PRIVATE", json.dumps(report))

    def test_other_duplicates_never_allow_selecting_the_first_record(self):
        em = EM.replace("总损耗(额定);12.565;Watts;", "总损耗(额定);12.565;Watts;\n总损耗(额定);12.565;Watts;")
        thermal = THERMAL.replace("T[绕组最高];71.25;°C;", "T[绕组最高];71.25;°C;\nT[绕组最高];71.25;°C;")
        report = _trace(em, thermal)
        self.assertEqual(report["em"]["fields"]["total"]["reasons"], ["duplicate_field"])
        self.assertEqual(report["thermal"]["fields"]["winding_max"]["reasons"], ["duplicate_field"])
        self.assertIsNone(report["balances"][LOSS]["value_W"])
        self.assertIsNone(report["balances"][CROSS_HEAT]["value_W"])
        self.assertEqual(report["balances"][CROSS_REJECTED]["value_W"], "-0.002")

    def test_records_follow_physical_line_movement_without_using_unlisted_columns(self):
        before = _trace()
        # 引号包住的额外单元格占两物理行，不应成为证据。
        moved = EM.replace("损耗\n", '损耗\n"任意";"SYN-PRIVATE\nOTHER";Watts;\n', 1)
        after = _trace(moved)
        self.assertEqual(before["balances"], after["balances"])
        before_rows = before["em"]["fields"]["ac_hybrid"]["records"]
        after_rows = after["em"]["fields"]["ac_hybrid"]["records"]
        self.assertEqual([item["line"] + 2 for item in before_rows], [item["line"] for item in after_rows])
        self.assertEqual([item["section_line"] for item in before_rows],
                         [item["section_line"] for item in after_rows])
        self.assertNotIn("SYN-PRIVATE", json.dumps(after))

    def test_five_em_terms_from_separate_loss_sections_do_not_form_a_total(self):
        split = EM.replace("AC Loss (Total) (Hybrid);0.00250000;Watts;\n", "").replace(
            "永磁体损耗(额定);0.0012;",
            "其他\n合成;1;Watts;\n损耗\n永磁体损耗(额定);0.0012;",
        )
        report = _trace(split)
        fields = report["em"]["fields"]
        for key in ("dc_copper", "ac_hybrid", "magnet", "stator_iron", "rotor_iron"):
            self.assertEqual(fields[key]["status"], "valid")
            self.assertEqual(fields[key]["section"], "损耗")
        self.assertEqual(fields["dc_copper"]["records"][0]["section_line"], 13)
        self.assertEqual(fields["magnet"]["records"][0]["section_line"], 19)
        for key in (FIVE, LOSS, CROSS_REJECTED):
            self.assertIsNone(report["balances"][key]["value_W"])
            self.assertEqual(report["balances"][key]["reasons"], ["loss_section_instance_mismatch"])
        self.assertEqual(report["balances"][CROSS_HEAT]["value_W"], "0.01")
        self.assertEqual(report["balances"][HEAT]["value_W"], "0.007")

    def test_thermal_input_and_rejection_in_different_loss_sections_are_not_combined(self):
        split = THERMAL.replace("环境总散热;12.568;", "其他\n合成;1;Watts;\n损耗\n环境总散热;12.568;")
        report = _trace(thermal=split)
        fields = report["thermal"]["fields"]
        for field, header_line in (("heat_generated", 5), ("heat_rejected", 9)):
            self.assertEqual(fields[field]["section"], "损耗")
            self.assertEqual(fields[field]["status"], "valid")
            self.assertEqual(fields[field]["records"][0]["section_line"], header_line)
        for key in (HEAT, CROSS_HEAT, CROSS_REJECTED):
            self.assertIsNone(report["balances"][key]["value_W"])
            self.assertEqual(report["balances"][key]["reasons"], ["loss_section_instance_mismatch"])
        self.assertEqual(report["balances"][LOSS]["value_W"], "0.005")

    def test_rejected_thermal_rows_still_bind_their_physical_loss_section(self):
        generated = "损耗[全部];12.575;Watts;"
        rejected = "环境总散热;12.568;Watts;"
        split = THERMAL.replace(rejected, f"其他\n合成;1;Watts;\n损耗\n{rejected}")
        three = split.replace(rejected, f"无关项;2;Watts;\n其他\n合成;3;Watts;\n损耗\n{rejected}")
        cases = (
            (split.replace(generated, f"{generated}\n{generated}"), "heat_generated", "duplicate_field"),
            (split.replace(rejected, f"{rejected}\n{rejected}"), "heat_rejected", "duplicate_field"),
            (split.replace(generated, generated.replace("Watts", "kW")), "heat_generated", "invalid_unit"),
            (split.replace(rejected, rejected.replace("Watts", "kW")), "heat_rejected", "invalid_unit"),
            (three.replace(generated, generated.replace("12.575", "")), "heat_generated", "invalid_value"),
        )
        for thermal, rejected_field, reason in cases:
            with self.subTest(field=rejected_field, reason=reason):
                report = _trace(thermal=thermal)
                fields = report["thermal"]["fields"]
                self.assertEqual(fields[rejected_field]["status"], "rejected")
                self.assertIn(reason, fields[rejected_field]["reasons"])
                self.assertNotEqual(fields["heat_generated"]["records"][0]["section_line"],
                                    fields["heat_rejected"]["records"][0]["section_line"])
                affected = (HEAT, CROSS_HEAT, CROSS_REJECTED)
                self.assertEqual({key: report["balances"][key]["value_W"] for key in affected},
                                 dict.fromkeys(affected))
                for key in affected:
                    self.assertIn("loss_section_instance_mismatch", report["balances"][key]["reasons"], key)
                self.assertEqual(report["balances"][LOSS]["value_W"], "0.005")

    def test_rejected_em_components_retain_split_evidence_without_masking_independent_totals(self):
        em = EM.replace("AC Loss (Total) (Hybrid);0.00250000;Watts;\n", "").replace(
            "AC Loss (Total) (Hybrid);2.5E-003;Watts;", "AC Loss (Total) (Hybrid);;Watts;",
        ).replace("电枢直流铜耗 （带载）;12.5;Watts;", "电枢直流铜耗 （带载）;12.5;kW;").replace(
            "永磁体损耗(额定);0.0012;", "其他\n合成;1;Watts;\n损耗\n永磁体损耗(额定);0.0012;",
        )
        report = _trace(em)
        for key in ("dc_copper", "ac_hybrid"):
            self.assertEqual(report["em"]["fields"][key]["status"], "rejected")
        for key in (FIVE, LOSS, CROSS_REJECTED):
            self.assertIsNone(report["balances"][key]["value_W"])
            self.assertIn("loss_section_instance_mismatch", report["balances"][key]["reasons"])
        self.assertEqual(report["balances"][CROSS_HEAT]["value_W"], "0.01")
        self.assertEqual(report["balances"][HEAT]["value_W"], "0.007")

    def test_missing_or_invalid_thermal_operand_without_a_split_keeps_the_other_cross_difference(self):
        for generated in ("", "损耗[全部];12.575;kW;\n"):
            with self.subTest(generated=generated):
                thermal = THERMAL.replace("损耗[全部];12.575;Watts;\n", generated).replace(
                    "Node Temperatures\n", "其他\n合成;1;Watts;\n损耗\n无关项;1;Watts;\nNode Temperatures\n",
                )
                report = _trace(thermal=thermal)
                self.assertIsNone(report["balances"][HEAT]["value_W"])
                self.assertIsNone(report["balances"][CROSS_HEAT]["value_W"])
                self.assertEqual(report["balances"][CROSS_REJECTED]["value_W"], "-0.002")
                for key in (HEAT, CROSS_HEAT, CROSS_REJECTED):
                    self.assertNotIn("loss_section_instance_mismatch", report["balances"][key]["reasons"])

    def test_two_equal_duplicate_fields_in_a_later_same_named_section_are_not_merged(self):
        split = EM.replace("永磁体损耗(额定);0.00120;Watts;\n", "", 1).replace(
            "AC Loss (Total) (Hybrid);0.00250000;Watts;\n", "", 1,
        ).replace("绕组\n", "其他\n合成;1;Watts;\n损耗\nAC Loss (Total) (Hybrid);0.00250000;Watts;\n"
                           "永磁体损耗(额定);0.00120;Watts;\n绕组\n", 1)
        report = _trace(split)
        for key in ("ac_hybrid", "magnet"):
            field = report["em"]["fields"][key]
            self.assertEqual(field["status"], "rejected")
            self.assertEqual(field["reasons"], ["duplicate_across_section_instances"])
            self.assertEqual(len(field["records"]), 2)
            self.assertEqual(len({row["section_line"] for row in field["records"]}), 2)
        self.assertIsNone(report["balances"][FIVE]["value_W"])
        self.assertEqual(report["balances"][FIVE]["reasons"], ["loss_section_instance_mismatch"])
        self.assertEqual(report["balances"][FIVE]["missing_fields"], [])
        self.assertEqual(report["balances"][FIVE]["conflicting_fields"], ["em.ac_hybrid", "em.magnet"])
        self.assertEqual(report["balances"][CROSS_HEAT]["value_W"], "0.01")

    def test_thermal_restart_only_blocks_balances_using_the_ambiguous_row(self):
        environment = "环境总散热;12.568;Watts;\n"
        data = THERMAL.replace(environment, "") + "温度\n T[合成];72;°C;\n损耗\n" + environment
        original = _trace()
        result = _trace(thermal=data)
        for name in (HEAT, CROSS_REJECTED):
            row = result["balances"][name]
            self.assertEqual(row["status"], "unavailable")
            self.assertIn("ambiguous_result_table_restart", row["reasons"])
        for name in (FIVE, LOSS, CROSS_HEAT):
            self.assertEqual(result["balances"][name], original["balances"][name])
        field = result["thermal"]["fields"]["heat_rejected"]
        self.assertEqual(field["status"], "rejected")
        self.assertEqual(field["records"][0]["raw_value"], "12.568")
        self.assertIn("ambiguous_result_table_restart", field["reasons"])

    def test_em_restart_does_not_supply_a_loss_component_or_disable_independent_total(self):
        copper = "电枢直流铜耗 （带载）;12.5;Watts;\n"
        data = EM.replace(copper, "") + "驱动\n合成;9;Volts;\n损耗\n" + copper
        original = _trace()
        result = _trace(em=data)
        for name in (FIVE, LOSS, CROSS_REJECTED):
            row = result["balances"][name]
            self.assertEqual(row["status"], "unavailable")
            self.assertIn("ambiguous_result_table_restart", row["reasons"])
        for name in (HEAT, CROSS_HEAT):
            self.assertEqual(result["balances"][name], original["balances"][name])
        field = result["em"]["fields"]["dc_copper"]
        self.assertEqual(field["status"], "rejected")
        self.assertIn("ambiguous_result_table_restart", field["reasons"])

    def test_incomplete_foreign_result_start_also_makes_tail_records_ambiguous(self):
        environment = "环境总散热;12.568;Watts;\n"
        copper = "电枢直流铜耗 （带载）;12.5;Watts;\n"
        for side, prefix, tail, field, affected, retained in (
            ("thermal", THERMAL.replace(environment, ""),
             "驱动\n合成;8;Volts;\n损耗\n" + environment, "heat_rejected", (HEAT, CROSS_REJECTED), (FIVE, CROSS_HEAT)),
            ("em", EM.replace(copper, ""),
             "温度\nT[环境];24;°C;\n损耗\n" + copper, "dc_copper", (FIVE, LOSS, CROSS_REJECTED), (HEAT, CROSS_HEAT)),
        ):
            with self.subTest(side=side):
                result = _trace(**{side: prefix + tail})
                self.assertEqual(result[side]["table_restart_line"], len(prefix.splitlines()) + 1)
                self.assertIn("ambiguous_result_table_restart", result[side]["fields"][field]["reasons"])
                for key in affected:
                    self.assertIsNone(result["balances"][key]["value_W"])
                    self.assertIn("ambiguous_result_table_restart", result["balances"][key]["reasons"])
                original = _trace()["balances"]
                for key in retained:
                    self.assertEqual(result["balances"][key], original[key])


    def test_unrelated_second_loss_section_does_not_poison_the_complete_first_group(self):
        extra = EM.replace("绕组\n", "其他\n合成;1;Watts;\n损耗\n无关项;3;Watts;\n绕组\n")
        report = _trace(extra)
        self.assertEqual(report["balances"][FIVE]["value_W"], "12.57")
        self.assertEqual(report["balances"][CROSS_REJECTED]["value_W"], "-0.002")

    def test_public_binding_rejects_placeholder_ids_without_substring_matching(self):
        em, thermal = _request(EM), _request(THERMAL)
        for reference in (
            "NO-DATA", "NOT-CONFIRMED", "TO-BE-CONFIRMED",
            "NO-SOURCE", "NO-RECORD", "NOT-YET-CONFIRMED", "NOT-VERIFIED", "TO-BE-VERIFIED",
            "NOS-OURCE", "NORE-CORD", "NOT-YETCONFIRMED", "NOTVERI-FIED", "TOBE-VERIFIED",
        ):
            with self.subTest(reference=reference):
                report = trace_em_heat(em, thermal, _binding(em, thermal, evidence_ref=reference))
                self.assertEqual(report["binding"]["reasons"], ["invalid_cross_evidence_ref"])
                self.assertIsNone(report["binding"]["evidence_ref"])
                self.assertIsNone(report["balances"][CROSS_HEAT]["value_W"])
                self.assertEqual(report["balances"][HEAT]["value_W"], "0.007")
        for reference in ("LAB-NO-DATA-01", "LAB-NO-SOURCE-01", "LAB-TO-BE-VERIFIED-01"):
            with self.subTest(reference=reference):
                report = trace_em_heat(em, thermal, _binding(em, thermal, evidence_ref=reference))
                self.assertEqual(report["binding"]["evidence_ref"], reference)
                self.assertEqual(report["balances"][CROSS_HEAT]["value_W"], "0.01")

    def test_zero_and_signed_losses_are_kept_without_inferring_operating_direction(self):
        em = EM
        for text in ("12.5", "2.5E-003", "0.00250000", "0.0012", "0.00120",
                     "0.0625", "0.06250", "0.0038", "0.00380", "12.565"):
            em = em.replace(f";{text};", ";0;")
        thermal = THERMAL.replace(";12.575;", ";0;").replace(";12.568;", ";0;")
        report = _trace(em, thermal)
        self.assertTrue(all(item["status"] == "computed" and item["value_W"] == "0"
                            for item in report["balances"].values()))
        signed = _trace(em.replace("电枢直流铜耗 （带载）;0;", "电枢直流铜耗 （带载）;-0.02;"), thermal)
        self.assertEqual(signed["balances"][FIVE]["value_W"], "-0.02")
        self.assertEqual(signed["em"]["fields"]["dc_copper"]["records"][0]["raw_value"], "-0.02")

    def test_decimal_context_does_not_change_audit_arithmetic(self):
        expected = _trace()
        with localcontext(Context(prec=2, rounding=ROUND_FLOOR, Emin=-3, Emax=3, traps=[Inexact])):
            self.assertEqual(_trace(), expected)
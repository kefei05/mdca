"""核对截断续表的字段隔离及原始预览兼容性。"""
from hashlib import sha256
import json
import unittest

from mdca.em_compare import compare_em_request
from mdca.em_precision import compare_em_with_precision
from mdca.em_review import review_em_request
from mdca.motorcad_native import preview_native_csv_bytes

RESTART = "ambiguous_result_table_restart"
CHECKS = {"C2a", "C3a", "C3b"}
FIELDS = {
    "I_rms": ("驱动", "相电流有效值;2;Amps;"),
    "n_rpm": ("驱动", "转速[RPM];60;rpm;"),
    "U_bus": ("驱动", "直流母线电压;48;Volts;"),
    "P_out": ("电磁", "输出功率;6.283185307179586;Watts;"),
    "T_out": ("电磁", "轴转矩;1;Nm;"),
    "P_loss": ("电磁", "总损耗(额定);6.283185307179586;Watts;"),
    "eta": ("电磁", "系统效率;50;%;"),
    "torque_ripple": ("电磁", "转矩脉动(MsVw);0.25;Nm;"),
    "torque_ripple_pct": ("电磁", "转矩脉动(MsVw) [%];25;%;"),
    "cogging_torque_ripple": ("电磁", "齿槽转矩脉动(Vw);0.01;Nm;"),
    "Pcu": ("损耗", "电枢直流铜耗 （带载）;3;Watts;"),
    "R_phase": ("绕组", "相电阻;0.25;Ohms;"),
    "T_conductor": ("绕组", "电枢导体温度;40;°C;"),
}


def _csv(*omit):
    lines = []
    for section in ("驱动", "电磁", "矢量图", "等效电路", "损耗", "绕组"):
        lines.append(section)
        lines.extend(row for key, (owner, row) in FIELDS.items() if owner == section and key not in omit)
    return "\n".join(lines) + "\n"


def _moved(field, marker="驱动"):
    section, row = FIELDS[field]
    tail = [marker] + ([section] if section != marker else []) + [row]
    return _csv(field) + "\n".join(tail) + "\n"


def _request(text, **overrides):
    return {"text": text, "sha256": sha256(text.encode("utf-8")).hexdigest(),
            "result_origin": "existing_solution", "same_solution": True,
            "basis_confirmed": True, **overrides}


def _entries(report, key, index="key"):
    return {entry[index]: entry for entry in report[key]}


def _pair(before, after):
    return {"before": before, "after": after, "mode": "same_current", "context_confirmed": True}


def _precision(request):
    evidence = {}
    for side, digit, value in (("before", "1", "2.0001"), ("after", "2", "2.0002")):
        evidence[side] = {"csv_sha256": request[side]["sha256"], "source_sha256": digit * 64,
                          "evidence_ref": "SYN-PRECISION-" + digit, "field": "I_rms", "value": value,
                          "unit": "A", "same_operating_point": True, "basis_confirmed": True}
    return compare_em_with_precision(request, evidence)


class EMSectionBoundaryTests(unittest.TestCase):
    def test_native_preview_keeps_repeated_headers_raw_records_and_physical_lines(self):
        text = _moved("I_rms")
        preview = preview_native_csv_bytes(text.encode("utf-8"), expected_sha256=_request(text)["sha256"],
                                           result_type="EMagnetic")
        marker, value = preview["rows"][-2:]
        self.assertEqual((marker["kind"], marker["line"], marker["cells"]),
                         ("section", len(_csv("I_rms").splitlines()) + 1, ["驱动"]))
        self.assertEqual((value["section_line"], value["line"], value["cells"]),
                         (marker["line"], marker["line"] + 1, ["相电流有效值", "2", "Amps", ""]))
        self.assertEqual(sum(row["kind"] == "section" and row["section"] == "驱动" for row in preview["rows"]), 2)

    def test_each_base_field_stops_only_its_dependent_checks_for_either_marker(self):
        for marker in ("驱动", "温度"):
            for field, blocked in (
                    ("I_rms", {"C2a"}), ("Pcu", {"C2a"}), ("R_phase", {"C2a"}),
                    ("n_rpm", {"C3a"}), ("T_out", {"C3a"}), ("P_out", {"C3a", "C3b"}),
                    ("P_loss", {"C3b"}), ("eta", {"C3b"})):
                with self.subTest(marker=marker, field=field):
                    text = _moved(field, marker)
                    report = review_em_request(_request(text))
                    self.assertTrue(report["ready"])
                    self.assertEqual(report["origin"]["status"], "existing_solution_declared")
                    row = _entries(report, "fields")[field]
                    self.assertEqual((row["state"], row["reasons"]), ("REJECTED", [RESTART]))
                    value, unit = FIELDS[field][1].split(";")[1:3]
                    self.assertEqual(row["records"], [{"line": len(text.splitlines()), "raw_value": value, "unit": unit}])
                    checks = _entries(report, "checks", "id")
                    self.assertEqual({key for key, item in checks.items() if item["status"] == "EXECUTED"},
                                     CHECKS - blocked)
                    for key in blocked:
                        self.assertEqual(checks[key]["reasons"], [RESTART])
                        self.assertEqual(checks[key]["findings"], [])
                        self.assertIsNone(checks[key]["comparison"])
                    json.dumps(report, allow_nan=False)

    def test_padded_restart_gates_review_comparison_and_precision(self):
        variants = (("Pcu", " 驱动"), ("Pcu", "驱动;;;"),
                    ("T_conductor", "\u00a0温度\u3000"), ("T_conductor", '"\n驱动\n";;;'))
        for field, marker in variants:
            with self.subTest(field=field, marker=marker):
                report = _precision(_pair(_request(_csv()), _request(_moved(field, marker))))
                record = _entries(report["after"], "fields")[field]
                self.assertEqual((record["state"], record["reasons"]), ("REJECTED", [RESTART]))
                self.assertEqual(record["records"][0]["raw_value"], FIELDS[field][1].split(";")[1])
                checks = _entries(report["after"], "checks", "id")
                self.assertEqual(checks["C2a"]["status"], "SKIPPED" if field == "Pcu" else "EXECUTED")
                self.assertEqual([checks[key]["status"] for key in ("C3a", "C3b")], ["EXECUTED", "EXECUTED"])
                self.assertEqual(report["comparability"]["qualification"], "NOT_COMPARABLE")
                self.assertTrue(all(metric["delta"] is None for metric in report["metrics"]))
                self.assertIsNone(report["precision_evidence"]["delta"])

    def test_ambiguous_rows_keep_duplicate_unit_and_value_reasons_and_redaction(self):
        private = "SYN-/private/raw"
        text = _csv() + f"驱动\n相电流有效值;{private};Unknown;\n直流母线电压;+048.00;Volts;\n"
        report = compare_em_request(_pair(_request(_csv()), _request(text)))
        fields = _entries(report["after"], "fields")
        self.assertEqual(fields["I_rms"]["reasons"], [RESTART, "duplicate_field", "invalid_unit", "invalid_value"])
        self.assertEqual(fields["I_rms"]["records"][-1],
                         {"line": len(text.splitlines()) - 1, "raw_value": None, "unit": None})
        self.assertEqual(fields["U_bus"]["reasons"], [RESTART, "duplicate_field"])
        self.assertEqual(fields["U_bus"]["records"][-1],
                         {"line": len(text.splitlines()), "raw_value": "+048.00", "unit": "Volts"})
        self.assertNotIn(private, json.dumps(report, allow_nan=False))

    def test_ambiguous_conditions_withhold_metrics_and_precision_in_both_directions(self):
        for field in ("I_rms", "U_bus", "T_conductor"):
            for side in ("before", "after"):
                with self.subTest(field=field, side=side):
                    req = _pair(_request(_csv()), _request(_csv()))
                    req[side] = _request(_moved(field, "温度"))
                    report = _precision(req)
                    self.assertEqual(report["comparability"]["qualification"], "NOT_COMPARABLE")
                    self.assertIn({"code": "condition_unavailable", "side": side, "field": field, "check_id": None},
                                  report["comparability"]["reasons"])
                    self.assertEqual(_entries(report[side], "fields")[field]["reasons"], [RESTART])
                    self.assertTrue(all(item["status"] == "withheld" for item in report["metrics"]))
                    self.assertEqual(report["precision_evidence"]["status"], "unavailable")
                    self.assertIsNone(report["precision_evidence"]["delta"])
                    self.assertIn({"code": "csv_comparison_unavailable", "side": None},
                                  report["precision_evidence"]["reasons"])

    def test_only_ambiguous_optional_metrics_are_unavailable(self):
        for field in ("torque_ripple", "torque_ripple_pct", "cogging_torque_ripple"):
            with self.subTest(field=field):
                report = _precision(_pair(_request(_csv()), _request(_moved(field, "温度"))))
                self.assertEqual(report["comparability"]["qualification"], "EXACT")
                self.assertEqual(_entries(report["after"], "fields")[field]["reasons"], [RESTART])
                metrics = _entries(report, "metrics", "field")
                self.assertEqual(metrics[field]["status"], "unavailable")
                self.assertIsNone(metrics[field]["delta"])
                self.assertEqual(metrics["T_out"]["status"], "compared")
                self.assertEqual(report["precision_evidence"]["status"], "compared")
                self.assertEqual(report["precision_evidence"]["delta"], "0.0001")

    def test_repeat_before_complete_signature_and_unrelated_tail_leave_first_table_usable(self):
        first = _csv().replace("驱动\n", "驱动\n驱动\n", 1)
        text = first + "温度\n相电流有效值;99;Amps;\n"
        report = review_em_request(_request(text))
        self.assertTrue(all(check["status"] == "EXECUTED" for check in report["checks"]))
        current = _entries(report, "fields")["I_rms"]
        self.assertEqual((current["state"], current["reasons"]), ("VALID", []))
        self.assertEqual(current["records"], [{"line": 3, "raw_value": "2", "unit": "Amps"}])

    def test_early_restart_after_data_cannot_supply_qualified_second_side(self):
        first = "驱动\n" + FIELDS["I_rms"][1] + "\n"
        second = _csv("I_rms")
        for marker in ("", "温度 \n", "驱动;;;\n"):
            with self.subTest(marker=marker):
                text = first + marker + second
                report = _precision(_pair(_request(_csv()), _request(text)))
                fields = _entries(report["after"], "fields")
                self.assertEqual((fields["I_rms"]["state"], fields["I_rms"]["reasons"]), ("VALID", []))
                self.assertEqual(fields["Pcu"]["reasons"], [RESTART])
                self.assertEqual(fields["T_conductor"]["reasons"], [RESTART])
                for check in report["after"]["checks"]:
                    self.assertEqual(check["status"], "SKIPPED")
                    self.assertEqual(check["reasons"], [RESTART])
                    self.assertIsNone(check["comparison"])
                self.assertEqual(report["comparability"]["qualification"], "NOT_COMPARABLE")
                self.assertTrue(all(metric["delta"] is None for metric in report["metrics"]))
                self.assertIsNone(report["precision_evidence"]["delta"])

    def test_source_gate_and_normal_single_table_comparison_keep_existing_behavior(self):
        left = _request(_csv())
        changed = _csv().replace("转矩脉动(MsVw);0.25;", "转矩脉动(MsVw);0.75;")
        reviewed = _precision(_pair(left, _request(changed)))
        self.assertEqual(reviewed["comparability"]["qualification"], "EXACT")
        self.assertEqual(_entries(reviewed, "metrics", "field")["torque_ripple"]["delta"], 0.5)
        self.assertEqual(reviewed["precision_evidence"]["status"], "compared")
        joined = _moved("P_loss", "温度")
        for revoked, reason in (({"same_solution": False}, "same_solution_confirmation_required"),
                                ({"basis_confirmed": False}, "basis_confirmation_required"),
                                ({"result_origin": "unknown"}, "result_origin_unknown")):
            with self.subTest(revoked=revoked):
                right = _request(joined, **revoked)
                report = compare_em_request(_pair(left, right))
                check = _entries(report["after"], "checks", "id")
                self.assertFalse(report["after"]["ready"])
                self.assertEqual(check["C3b"]["reasons"], sorted((RESTART, reason)))
                self.assertEqual(check["C2a"]["reasons"], [reason])
                self.assertEqual(report["comparability"]["qualification"], "NOT_COMPARABLE")


if __name__ == "__main__":
    unittest.main()

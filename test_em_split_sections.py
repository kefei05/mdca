"""确保后段同名电磁分区不能补齐首表的审计或旁证。"""
import unittest

from mdca.em_compare import compare_em_request
from mdca.em_review import review_em_request
from mdca.em_ripple import trace_em_ripple
from mdca.motorcad_native import preview_native_csv_bytes
from test_em_heat_trace import CROSS_HEAT, CROSS_REJECTED, EM, FIVE, HEAT, LOSS, _trace
from test_em_ripple import _binding, _loaded
from test_em_section_boundary import CHECKS, FIELDS, RESTART, _csv, _entries, _pair, _request


def _append(text, title, *rows):
    return text + "\n".join((title, *rows)) + "\n"


class EMSplitSectionTests(unittest.TestCase):
    def test_populated_nonstandard_loss_header_blocks_later_standard_section(self):
        for heading in ("损耗;;;", " 损耗 "):
            with self.subTest(heading=heading):
                text = _csv().replace("损耗\n", heading + "\n总损耗(额定);33;Watts;\n损耗\n", 1)
                source = _request(text)
                comparison = compare_em_request(_pair(_request(_csv()), source))
                field = _entries(comparison["after"], "fields")["Pcu"]
                self.assertEqual((field["state"], field["reasons"]), ("REJECTED", [RESTART]))
                self.assertEqual(field["records"][0]["raw_value"], "3")
                checks = _entries(comparison["after"], "checks", "id")
                self.assertEqual({key for key, row in checks.items() if row["status"] == "EXECUTED"},
                                 CHECKS - {"C2a"})
                self.assertEqual(comparison["comparability"]["qualification"], "NOT_COMPARABLE")
                self.assertEqual(comparison["comparability"]["reasons"],
                                 [{"code": "check_not_executed", "side": "after", "field": None, "check_id": "C2a"}])
                self.assertIsNone(_entries(comparison, "metrics", "field")["Pcu"]["delta"])
                preview = preview_native_csv_bytes(text.encode("utf-8"), expected_sha256=source["sha256"],
                                                   result_type="EMagnetic")
                self.assertIn(["总损耗(额定)", "33", "Watts", ""], [row["cells"] for row in preview["rows"]])

    def test_empty_nonstandard_loss_header_leaves_standard_section_usable(self):
        for heading in ("损耗;;;", " 损耗 "):
            with self.subTest(heading=heading):
                text = _csv().replace("损耗\n", heading + "\n;;;\n损耗\n", 1)
                report = review_em_request(_request(text))
                self.assertEqual(_entries(report, "fields")["Pcu"]["state"], "VALID")

    def test_populated_nonstandard_loss_header_blocks_later_heat_terms(self):
        hint = "总损耗(额定);12.56;Watts;"
        for heading in ("损耗;;;", " 损耗 "):
            with self.subTest(heading=heading):
                source = EM.replace("损耗\n" + hint, heading + "\n" + hint + "\n损耗", 1)
                result = _trace(source)
                self.assertEqual(result["em"]["fields"]["loss_section_total"]["records"][0]["raw_value"],
                                 "12.56")
                for calculation in (FIVE, LOSS, CROSS_REJECTED):
                    self.assertIsNone(result["balances"][calculation]["value_W"])
                    self.assertIn(RESTART, result["balances"][calculation]["reasons"])
                self.assertEqual(result["balances"][CROSS_HEAT]["value_W"], "0.01")
                self.assertEqual(result["balances"][HEAT]["value_W"], "0.007")

    def test_empty_initial_drive_headings_leave_the_first_data_usable(self):
        for head, settled in (("驱动;;;", True), ("驱动; ; ;", True), ("\u3000驱动\u00a0", True),
                              ('"\n驱动\n";;;', True), ("驱动;;;", False)):
            with self.subTest(header=head, exact_last_heading=settled):
                prefix = "驱动\n" + head + "\n" + ("驱动\n" if settled else "")
                text = _csv().replace("驱动\n", prefix, 1)
                report = review_em_request(_request(text))
                checks = _entries(report, "checks", "id")
                self.assertEqual({key for key, row in checks.items() if row["status"] == "EXECUTED"}, CHECKS)
                current = _entries(report, "fields")["I_rms"]
                self.assertEqual((current["state"], current["reasons"]), ("VALID", []))
                self.assertEqual(current["records"], [{"line": len(prefix.splitlines()) + 1,
                                                        "raw_value": "2", "unit": "Amps"}])

    def test_later_empty_restarts_cannot_clear_a_preceding_ambiguous_drive(self):
        first = FIELDS["I_rms"][1] + "\n"
        for head in ("驱动;;;", "\u3000驱动\u00a0", '"\n驱动\n";;;'):
            with self.subTest(header=head):
                text = _csv().replace(first, first + head + "\n驱动\n驱动\n", 1)
                report = review_em_request(_request(text))
                fields = _entries(report, "fields")
                self.assertEqual(fields["I_rms"]["state"], "VALID")
                self.assertEqual(fields["I_rms"]["records"][0]["line"], 2)
                self.assertEqual(fields["n_rpm"]["reasons"], [RESTART])
                self.assertTrue(all(row["status"] == "SKIPPED" for row in report["checks"]))

    def test_noninitial_section_ambiguity_survives_more_empty_headings(self):
        text = _append(_csv("torque_ripple_pct"), "电磁;;;\n电磁\n电磁",
                       "转矩脉动(MsVw) [%];11;%;")
        comparison = compare_em_request(_pair(_request(_csv()), _request(text)))
        field = _entries(comparison["after"], "fields")["torque_ripple_pct"]
        self.assertEqual((field["state"], field["reasons"]), ("REJECTED", [RESTART]))
        self.assertIsNone(_entries(comparison, "metrics", "field")["torque_ripple_pct"]["delta"])

    def test_base_checks_use_only_their_unambiguous_operands(self):
        for name, dependent in (("P_out", {"C3a", "C3b"}), ("P_loss", {"C3b"}), ("eta", {"C3b"}),
                               ("Pcu", {"C2a"}), ("R_phase", {"C2a"})):
            with self.subTest(field=name):
                section, data = FIELDS[name]
                text = _append(_csv(name), section, data)
                reviewed = review_em_request(_request(text))
                fields = _entries(reviewed, "fields")
                checks = _entries(reviewed, "checks", "id")
                self.assertEqual(fields[name]["state"], "REJECTED")
                self.assertEqual(fields[name]["reasons"], [RESTART])
                self.assertEqual(fields[name]["records"][0]["line"], len(text.splitlines()))
                self.assertEqual({key for key, check in checks.items() if check["status"] == "EXECUTED"},
                                 CHECKS - dependent)
                for check_id in dependent:
                    self.assertIsNone(checks[check_id]["comparison"])
                    self.assertEqual(checks[check_id]["reasons"], [RESTART])

    def test_ripple_split_holds_only_the_optional_metric_in_csv_comparison(self):
        curve = _loaded()
        first = _request(_csv())
        for head in ("电磁", "电磁;;;", "\u00a0电磁\u3000", '"\n电磁\n";;;'):
            with self.subTest(header=head):
                text = _append(_csv("torque_ripple_pct"), head, "转矩脉动(MsVw) [%];11;%;")
                source = _request(text)
                result = compare_em_request(dict(_pair(first, source), mode="same_torque"))
                field = _entries(result["after"], "fields")["torque_ripple_pct"]
                self.assertEqual(field["records"], [{"line": len(text.splitlines()), "raw_value": "11", "unit": "%"}])
                self.assertEqual((field["state"], field["reasons"]), ("REJECTED", [RESTART]))
                self.assertEqual(result["comparability"]["qualification"], "EXACT")
                metrics = _entries(result, "metrics", "field")
                self.assertIsNone(metrics["torque_ripple_pct"]["delta"])
                self.assertEqual(metrics["torque_ripple"]["delta"], 0)
                paired = trace_em_ripple(source, curve, _binding(source, curve))
                self.assertIsNone(paired["comparison"])
                self.assertIn("ripple_csv_selected_field_unavailable", paired["binding"]["reasons"])
                native = preview_native_csv_bytes(text.encode("utf-8"), expected_sha256=source["sha256"],
                                                  result_type="EMagnetic")
                self.assertEqual(native["rows"][-1]["cells"], ["转矩脉动(MsVw) [%]", "11", "%", ""])

    def test_duplicate_field_and_unrelated_header_keep_their_original_meanings(self):
        label, data = FIELDS["P_loss"]
        normal = _csv()
        variants = (
            (_append(normal, label, data), [RESTART, "duplicate_field"]),
            (normal.replace(data, data + "\n" + data), ["duplicate_field"]),
            (_append(normal, "矢量图", data), []),
            (_append(normal, label, "合成无关量;9;Watts;"), []),
            (normal.replace(label + "\n", label + "\n" + label + ";12;Watts;\n", 1), []),
        )
        for text, reasons in variants:
            with self.subTest(reasons=reasons, tail=text.splitlines()[-1]):
                reviewed = review_em_request(_request(text))
                field = _entries(reviewed, "fields")["P_loss"]
                self.assertEqual(field["reasons"], reasons)
                self.assertEqual(field["state"], "REJECTED" if reasons else "VALID")
                self.assertEqual(len(field["records"]), 2 if reasons else 1)
                checks = _entries(reviewed, "checks", "id")
                self.assertEqual(checks["C2a"]["status"], "EXECUTED")
                self.assertEqual(checks["C3a"]["status"], "EXECUTED")

    def test_complete_loss_terms_in_a_repeated_section_cannot_fill_the_first_table(self):
        head, remaining = EM.split("\n损耗\n", 1)
        loss_rows, winding_rows = remaining.split("\n绕组\n", 1)
        total_hint, five_terms = loss_rows.split("\n", 1)
        initial = head + "\n损耗\n" + total_hint + "\n绕组\n" + winding_rows
        for title in ("损耗", "损耗;;;"):
            with self.subTest(title=title):
                source = _append(initial, title, five_terms)
                result = _trace(source)
                for calculation in (FIVE, LOSS, CROSS_REJECTED):
                    self.assertIsNone(result["balances"][calculation]["value_W"])
                    self.assertIn(RESTART, result["balances"][calculation]["reasons"])
                self.assertEqual(result["balances"][CROSS_HEAT]["value_W"], "0.01")
                self.assertEqual(result["balances"][HEAT]["value_W"], "0.007")

    def test_em_total_in_later_section_cannot_supply_a_heat_balance(self):
        row = "总损耗(额定);12.565;Watts;"
        source = _append(EM.replace(row + "\n", ""), "电磁", row)
        result = _trace(source)
        total = result["em"]["fields"]["total"]
        self.assertEqual(total["status"], "rejected")
        self.assertIn(RESTART, total["reasons"])
        self.assertEqual(total["records"][0]["line"], len(source.splitlines()))
        for calculation in (LOSS, CROSS_HEAT):
            self.assertIsNone(result["balances"][calculation]["value_W"])
            self.assertIn(RESTART, result["balances"][calculation]["reasons"])
        self.assertEqual(result["balances"][FIVE]["value_W"], "12.57")
        self.assertEqual(result["balances"][HEAT]["value_W"], "0.007")


if __name__ == "__main__":
    unittest.main()

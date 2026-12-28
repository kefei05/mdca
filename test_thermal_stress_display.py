"""压力测试人读摘要区分数值超限、求解失败和未知状态。"""
from collections import Counter
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import unittest

from mdca.audit_core import audit, parse_case_doc
from mdca.cli import print_report
from mdca.plugin_thermal import to_cas
from mdca.thermal import print_case, run_case


def _document(limit_type="mean"):
    values = {"Rws": (1, "K/W"), "Rsa": (1, "K/W"), "Pcu": (60, "W"),
              "Pfe": (1, "W"), "Ta": (20, "C"), "Tref": (20, "C"), "alpha": (.008, "1/K")}
    return {
        "schema": "1.0", "case_id": "synthetic-stress-display",
        "params": {name: {"value": value, "unit": unit, "verified": True}
                   for name, (value, unit) in values.items()},
        "reported": {"Tw": {"value": 3045, "unit": "C", "palette": {"temp_basis": "mean"}}},
        "limits": {"Tw_max": 10000, "temperature_type": limit_type},
        "calibration": {"source_type": "simulation_hifi", "delta_cal_K": 0},
    }


def _reports():
    case = parse_case_doc(_document(), "synthetic")
    return ((print_report, audit(case, ("thermal",), purpose="thermal")),
            (print_case, run_case("synthetic", to_cas(case), None)))


def _pressure_line(printer, report):
    buffer = StringIO()
    with redirect_stdout(buffer):
        printer(report)
    return next(line for line in buffer.getvalue().splitlines() if "压力测试" in line)


class ThermalStressDisplayTests(unittest.TestCase):
    def test_preserves_all_failure_labels_and_does_not_count_them_as_over_limit(self):
        summaries = []
        for printer, report in _reports():
            with self.subTest(printer=printer.__name__):
                states = report["stress_tests"]["results"]
                self.assertEqual(Counter(states.values()), {"COUPLING_FAILED": 6, "ok": 4})
                before = json.dumps(report, allow_nan=False)
                line = _pressure_line(printer, report)
                summaries.append(line)
                self.assertIn("压力测试：10 项，超限 0 项，耦合失败 6 项", line)
                for label, state in states.items():
                    if state == "COUPLING_FAILED":
                        self.assertIn(label, line)
                    else:
                        self.assertNotIn(label, line)
                self.assertEqual(json.dumps(report, allow_nan=False), before)
        self.assertEqual(len(set(summaries)), 1)

    def test_archived_over_limit_and_unknown_states_are_distinct(self):
        archived = {
            "results": {"hot-corner": "over_limit", "legacy-failure": "over_limit",
                        "solver-failure": "COUPLING_FAILED", "future-state": {"pending": True},
                        "checked": "ok"},
            "flipped_by": {"legacy-failure": "COUPLING_FAILED"},
        }
        for printer, report in _reports():
            with self.subTest(printer=printer.__name__):
                report["stress_tests"] = deepcopy(archived)
                line = _pressure_line(printer, report)
                self.assertIn("压力测试：5 项，超限 1 项 → hot-corner", line)
                self.assertIn("耦合失败 2 项 → legacy-failure、solver-failure", line)
                self.assertIn("状态未知 1 项", line)
                self.assertNotIn("pending", line)
                self.assertNotIn("checked", line)

    def test_unavailable_winding_limit_keeps_compatibility_display(self):
        case = parse_case_doc(_document("hotspot"), "synthetic")
        report = audit(case, ("thermal",), purpose="thermal")
        self.assertEqual(report["engineering_audit"]["thermal_limit_comparison"]["status"], "UNAVAILABLE")
        self.assertEqual(_pressure_line(print_report, report).strip(), "旧版压力测试记录：10 项")


if __name__ == "__main__":
    unittest.main()

"""验证缩放只作用于当前审计的工作副本。"""
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from mdca import audit, load_case


SOURCE = Path(__file__).resolve().parent / "cases/joint_C_stretched_45mm.json"
ROAD_A = ()
ROAD_B = ("thermal", "scaling")


class ScalingIsolationTest(unittest.TestCase):
    def test_repeated_audits_match_fresh_input(self):
        for sequence in ((ROAD_B, ROAD_A), (ROAD_A, ROAD_B), (ROAD_B, ROAD_B)):
            with self.subTest(sequence=sequence):
                case = load_case(SOURCE)
                original = deepcopy(case)
                params = case.params
                for plugins in sequence:
                    actual = audit(case, plugins=plugins)
                    expected = audit(load_case(SOURCE), plugins=plugins)
                    for key in ("params", "params_overwritten", "scaling", "audit", "validation", "temperature"):
                        self.assertEqual(actual.get(key), expected.get(key), key)
                    self.assertEqual(actual["provenance"]["case_hash"], expected["provenance"]["case_hash"])
                    self.assertEqual(actual["params"]["Rws"]["value"], 0.7733 if plugins else 1.16)
                    self.assertIs(case.params, params)
                    self.assertEqual(case, original)

    def test_failed_scaling_keeps_declared_data(self):
        case = load_case(SOURCE)
        original = deepcopy(case)

        def broken(name, working):
            working.params["Rws"].value = 99
            working.scaling.clear()
            raise RuntimeError("scaling interrupted")

        with patch("mdca.cli.run_plugin", broken), self.assertRaises(RuntimeError):
            audit(case, plugins=ROAD_B)
        self.assertEqual(case, original)

    def test_bad_derived_parameter(self):
        case = load_case(SOURCE)
        original = deepcopy(case)
        result = {"ok": True, "answer": {"derived": {"Rws": {"value": 2, "unit": "K/W"}, "Rsa": {}}}}
        with patch("mdca.cli.run_plugin", return_value=result):
            report = audit(case, plugins=("scaling",))
        self.assertIn("B0_plugin_bad_param", {issue["code"] for issue in report["validation"]["issues"]})
        self.assertEqual(case, original)

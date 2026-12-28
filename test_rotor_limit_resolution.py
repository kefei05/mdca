"""转子可选限值在正式入口、压力比较及档案分级中的取值对照。"""
import json
import unittest

from mdca.audit_core import audit, parse_case_doc
from mdca.grading import grade
from mdca.plugin_thermal import to_cas3
from mdca.plugins import run as run_plugin
from mdca.schema import validate_document


def _parameter(value, unit):
    return {"value": value, "unit": unit, "verified": True}


def _document():
    values = {"Rws": (1, "K/W"), "Rsa": (1, "K/W"), "Rrs": (3, "K/W"),
              "Pcu": (10, "W"), "Pfe": (2, "W"), "Peddy": (3, "W"),
              "Ta": (20, "C"), "Tref": (20, "C"), "alpha": (0, "1/K")}
    return {
        "schema": "1.0", "case_id": "synthetic-rotor-limit",
        "params": {key: _parameter(value, unit) for key, (value, unit) in values.items()},
        "reported": {"Tw": 45, "Tr": 44},
        "limits": {"Tw_max": 100, "temperature_type": "mean"},
        "calibration": {"source_type": "simulation_hifi", "delta_cal_K": 0},
    }


def _audit(document, plugins=("thermal",)):
    return audit(parse_case_doc(document, "synthetic"), plugins, purpose="thermal")


class RotorLimitResolutionTest(unittest.TestCase):
    def test_null_top_level_limit_matches_omission_with_parameters_and_default(self):
        for parameter, chosen, source, verdict, engineering in (
            (None, 150, "default", "POINT_PASS", "PASS"),
            (43, 43, "params.Tr_max", "MODEL_FAIL", "BLOCK"),
            (44, 44, "params.Tr_max", "POINT_PASS", "INCOMPLETE"),
        ):
            with self.subTest(parameter=parameter):
                document = _document()
                if parameter is not None:
                    document["params"]["Tr_max"] = _parameter(parameter, "C")
                omitted = _audit(document)
                document["limits"]["Tr_max"] = None
                self.assertEqual(validate_document(document), [])
                report = _audit(document)
                self.assertEqual(report["audit"], omitted["audit"])
                self.assertEqual(report["engineering_audit"]["status"], engineering)
                self.assertEqual(report["verdict_point"]["status"], verdict)
                self.assertEqual(report["temperature"]["rotor_point_C"], 44)
                self.assertEqual(report["model"]["Tr_max_C"], chosen)
                self.assertEqual(report["model"]["Tr_max_source"], source)
                self.assertEqual(report["verdict_point"]["rotor_equilibrium"]["limit_exact_C"], str(chosen))
                self.assertEqual(report["stress_tests"], omitted["stress_tests"])
                self.assertIsNone(report["limits"]["Tr_max"])
                self.assertEqual(report["engineering_audit"]["original_input"], document)
                restored = json.loads(json.dumps(report, allow_nan=False))
                self.assertEqual(grade(restored), grade(omitted))
                self.assertEqual(grade(restored)["features"]["margin_source"], "point_equilibrium")
                if chosen == 44:
                    self.assertEqual(report["stress_tests"]["results"]["C-gamma×2"], "ok")
                    self.assertEqual(report["stress_tests"]["results"]["A-Rsa+10%"], "over_limit")

    def test_numeric_top_level_limit_retains_priority_at_and_below_rotor_temperature(self):
        for limit, parameter, point, engineering in (
            (44, 43, "POINT_PASS", "INCOMPLETE"),
            (43, 44, "MODEL_FAIL", "BLOCK"),
        ):
            with self.subTest(limit=limit):
                document = _document()
                document["limits"]["Tr_max"] = limit
                document["params"]["Tr_max"] = _parameter(parameter, "C")
                case = parse_case_doc(document, "synthetic")
                self.assertEqual(to_cas3(case).Tr_max, limit)
                plugin = run_plugin("thermal", case)
                self.assertTrue(plugin["ok"], plugin.get("reason"))
                self.assertEqual(plugin["answer"]["model"]["Tr_max_C"], limit)
                self.assertEqual(plugin["answer"]["model"]["Tr_max_source"], "limits.Tr_max")

                # 正式入口仍拒收彼此冲突的两份有效限值申报。
                conflict = _audit(document)
                self.assertEqual(conflict["audit"]["overall_status"], "AUDIT_BLOCKED")
                self.assertIn("V3_palette_mix", conflict["engineering_audit"]["anomalies"])
                document["params"]["Tr_max"]["value"] = limit
                report = _audit(document)
                self.assertEqual(report["model"], plugin["answer"]["model"])
                self.assertEqual(report["model"]["Tr_max_source"], "limits.Tr_max")
                self.assertEqual(report["model"]["Tr_max_C"], limit)
                self.assertEqual(report["verdict_point"]["status"], point)
                self.assertEqual(report["engineering_audit"]["status"], engineering)

    def test_contract_and_unit_errors_remain_blocked_without_running_plugin(self):
        for value in (0, False, "44", {"value": 44, "unit": "C"}):
            with self.subTest(limit=value):
                document = _document()
                document["limits"]["Tr_max"] = value
                document["params"]["Tr_max"] = _parameter(44, "C")
                report = _audit(document)
                self.assertEqual(report["audit"]["overall_status"], "AUDIT_BLOCKED")
                self.assertIn("P0_contract", report["engineering_audit"]["anomalies"])
                self.assertEqual(report["coupling"]["reason"], "blocked_by_validation")
                self.assertIsNone(report["temperature"])
        for key, value, unit, code in (("Tr_max", 44, "K", "V1_unit"),
                                        ("Tr_max", "44", "C", "P0_contract"),
                                        ("Rrs", 3, "", "V1_unit")):
            with self.subTest(key=key, value=value, unit=unit):
                document = _document()
                document["limits"]["Tr_max"] = None
                document["params"][key] = _parameter(value, unit)
                report = _audit(document)
                self.assertEqual(report["audit"]["overall_status"], "AUDIT_BLOCKED")
                self.assertIn(code, report["engineering_audit"]["anomalies"])
                self.assertEqual(report["coupling"]["reason"], "blocked_by_validation")
                self.assertIsNone(report["temperature"])

    def test_two_node_and_disabled_paths_do_not_resolve_rotor_limit(self):
        two_node = _document()
        two_node["params"]["Peddy"]["value"] = 0
        two_node["reported"] = {"Tw": 42, "Tr": 32}
        original = _audit(two_node)
        two_node["limits"]["Tr_max"] = None
        with_null = _audit(two_node)
        self.assertEqual(with_null["model"], {"nodes": 2})
        self.assertEqual(with_null["temperature"], original["temperature"])
        self.assertEqual(with_null["audit"], original["audit"])
        three_node = _document()
        original = _audit(three_node, plugins=())
        three_node["limits"]["Tr_max"] = None
        disabled = _audit(three_node, plugins=())
        self.assertEqual(disabled["audit"], original["audit"])
        self.assertEqual(disabled["coupling"]["status"], "DISABLED")
        self.assertNotIn("model", disabled)

    def test_existing_saved_reports_can_be_graded_without_new_model_source_field(self):
        document = _document()
        document["params"]["Tr_max"] = _parameter(43, "C")
        original = _audit(document)
        archived = json.loads(json.dumps(original, allow_nan=False))
        archived["model"].pop("Tr_max_source", None)
        self.assertEqual(grade(archived), grade(original))
        stored_input = archived["engineering_audit"]["original_input"]
        recomputed = _audit(stored_input)
        self.assertEqual(recomputed["verdict_point"], archived["verdict_point"])
        self.assertEqual(stored_input, document)


if __name__ == "__main__":
    unittest.main()

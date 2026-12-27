"""核对 C2b 的参考电阻取值、单位与温标来自同一记录。"""

from copy import deepcopy
import unittest

from mdca.inverter import audit_electromagnetic_chain

from test_c2b_reference_basis import _audit, _case, _record, _resistance


_C2B = "C2b_turn_scaling_R"
_C2A = "C2a_copper_loss_ohm"
_C1D = "C1d_bus_voltage_margin"


def _direct_params():
    return {"R_phase": _resistance(0.018, "20C", winding_constraint="fixed_total_copper"),
            "N_coil": 6, "I_rms": 2, "Pcu": 0.216}


def _direct(params, reference):
    return audit_electromagnetic_chain(params, meta={"N_ref": 8, "R_ref": reference})


class C2bResistanceSourceTest(unittest.TestCase):
    def test_selected_meta_units_use_the_same_scale_as_selected_params(self):
        params = _direct_params()
        expected, issues = _direct(params, _resistance(0.032, "20C"))
        self.assertEqual(expected["checks_run"], [_C2A, _C2B])
        self.assertEqual(issues, [])
        comparison = expected["details"][_C2B]["comparison"]
        self.assertEqual((comparison["reference_linear"], comparison["reference_quadratic"]), (0.024, 0.018))
        for value, unit in ((0.032, "Ω"), (32, "mOhm"), (32, "mΩ")):
            with self.subTest(unit=unit):
                reference = _resistance(value, "20℃", unit=unit)
                self.assertEqual(_direct(params, reference), (expected, issues))
                report, findings = _direct({**params, "R_ref": reference}, _resistance(0.2, "100C", "W"))
                self.assertEqual(report["details"][_C2B]["comparison"], comparison)
                self.assertEqual(report["details"][_C2B]["reference_basis"], {
                    "R_phase_path": "params.R_phase", "R_ref_path": "params.R_ref",
                    "temperature_bases_match": True,
                })
                self.assertEqual(report["details"][_C2A], expected["details"][_C2A])
                self.assertEqual(findings, [])

    def test_unselected_metadata_cannot_set_unit_or_temperature_of_selected_reference(self):
        params = _direct_params()
        other = {"unit": "mOhm", "palette": {"temp_basis": "100C"}}
        reference = _resistance(0.032, "20C")
        expected = _direct(params, reference)
        self.assertEqual(_direct({**params, "R_ref": other}, reference), expected)

        other["unit"] = "W"
        other["palette"]["temp_basis"] = "20C"
        report, findings = _direct({**params, "R_ref": other}, _resistance(32, "100C", unit="mOhm"))
        self.assertEqual(report["checks_run"], [_C2A])
        self.assertEqual([item.code for item in findings], ["C2_turn_scaling_mismatch"])
        detail = report["details"][_C2B]
        self.assertEqual(detail["comparison"]["reference_quadratic"], 0.018)
        self.assertIsNone(detail["selected_model"])
        self.assertEqual(detail["reference_basis"], {
            "R_phase_path": "params.R_phase", "R_ref_path": "meta.R_ref",
            "temperature_bases_match": False, "R_phase_temp_basis": "20C", "R_ref_temp_basis": "100C",
        })

    def test_unsupported_selected_unit_and_explicit_zero_stop_only_c2b(self):
        params = _direct_params()
        valid = _resistance(0.032, "20C")
        expected, _ = _direct(params, valid)
        invalid = _resistance(0.032, "20C", unit="W")
        for selected, fallback in ((params, invalid), ({**params, "R_ref": invalid}, valid),
                                   (params, 0), ({**params, "R_ref": 0}, valid)):
            with self.subTest(selected=selected.get("R_ref"), fallback=fallback):
                report, findings = _direct(selected, fallback)
                self.assertEqual(report["checks_run"], [_C2A])
                self.assertEqual(report["details"], {_C2A: expected["details"][_C2A]})
                self.assertEqual(findings, [])

    def test_bare_number_without_unit_remains_in_ohms(self):
        params = _direct_params()
        legacy, findings = _direct(params, 0.032)
        self.assertEqual(findings, [])
        self.assertEqual(legacy["checks_run"], [_C2A, _C2B])
        self.assertEqual(legacy["details"][_C2B]["comparison"]["reference_quadratic"], 0.018)
        self.assertIsNone(legacy["details"][_C2B]["reference_basis"]["temperature_bases_match"])
        for record in ({"value": 0.032}, {"value": 0.032, "unit": ""}):
            with self.subTest(record=record):
                self.assertEqual(_direct(params, record), (legacy, []))
        text_only, _ = _direct(params, "0.032")
        self.assertEqual(text_only["checks_run"], [_C2A])

    def test_formal_a_and_b_routes_keep_existing_unit_gate_and_unrelated_check(self):
        for source in ("params", "meta"):
            for plugins in ((), ("thermal",)):
                base = _case("20C")
                base["params"].update(E_line_pk={"value": 10, "unit": "V"}, U_bus={"value": 50, "unit": "V"})
                reference = base["meta"].pop("R_ref")
                base[source]["R_ref"] = reference
                control = _audit(base, plugins)
                unrelated, = (row for row in control["engineering_audit"]["checks"] if row["check"] == _C1D)
                self.assertEqual(unrelated["status"], "EXECUTED")
                expected = _record(control)["evidence"]
                self.assertEqual(expected["reference_basis"]["R_ref_path"], f"{source}.R_ref")
                self.assertEqual(expected["comparison"]["reference_quadratic"], 0.018)

                for unit in ("Ω", "mOhm", "W"):
                    with self.subTest(source=source, plugins=plugins, unit=unit):
                        raw = deepcopy(base)
                        raw[source]["R_ref"]["unit"] = unit
                        if unit == "mOhm":
                            raw[source]["R_ref"]["value"] = 32
                        report = _audit(raw, plugins)
                        self.assertEqual(report["engineering_audit"]["original_input"], raw)
                        other, = (row for row in report["engineering_audit"]["checks"] if row["check"] == _C1D)
                        self.assertEqual(other, unrelated)
                        row = _record(report)
                        if unit == "Ω":
                            self.assertEqual(row["status"], "EXECUTED")
                            self.assertEqual(row["evidence"], expected)
                        else:
                            issue, = (item for item in report["validation"]["issues"] if item["code"] == "V1_unit")
                            self.assertEqual(issue["detail"]["path"], f"{source}.R_ref")
                            self.assertEqual((row["status"], row["reason"]), ("SKIPPED", "dependency_rejected"))
                            self.assertEqual(row["rejected_fields"], {"R_ref": ["invalid_unit"]})
                            self.assertIsNone(row["evidence"])


if __name__ == "__main__":
    unittest.main()

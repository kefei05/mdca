"""用真实审计入口核对匝数、电流口径及空载电压筛查的边界。"""
import math
import unittest

from formula_chain_review import param
from mdca import audit
from mdca.cli import parse_case_doc


class ElectromagneticAssumptionsTest(unittest.TestCase):
    def run_case(self, **params):
        inputs = {"Pcu": param(13.6, "W"), "Pfe": param(5.33, "W"), "Ta": param(25, "C")}
        inputs.update(params)
        raw = {"schema": "1.0", "case_id": "em-model-check", "source_type": "human",
               "params": inputs, "limits": {"Tw_max": 155, "temperature_type": "mean"}}
        case = parse_case_doc(raw, "synthetic-em-check")
        self.assertEqual(case.contract_errors, [])
        return audit(case, plugins=())

    def test_flux_requires_series_turns_even_with_coil_count(self):
        params = {"lambda_pm": param(10.52424, "mWb"), "kw": param(0.933, "1"),
                  "Phi_pole": param(0.47, "mWb"), "N_coil": param(6, "turns"),
                  "coils_per_phase": param(4, "1")}
        for turns, status in ((None, "AUDIT_PASS"), (24, "AUDIT_PASS"), (6, "AUDIT_BLOCKED")):
            with self.subTest(series_turns=turns):
                declared = {} if turns is None else {"N_series": param(turns, "turns")}
                result = self.run_case(**params, **declared)
                self.assertEqual(result["audit"]["overall_status"], status)
                audited = result["consistency"]["coverage"]["audited"]
                self.assertEqual("C1a_flux_linkage" in audited, turns is not None)
                if turns == 6:
                    self.assertIn("input_blocked: C1_flux_mismatch", result["audit"]["reasons"])

    def test_incomplete_winding_can_still_have_a_geometry_warning(self):
        result = self.run_case(lambda_pm=param(13.9465, "mWb"), N_coil=param(8, "turns"),
                               kw=param(0.933, "1"), Phi_pole=param(1.8685, "mWb"),
                               B_delta=param(0.85, "T"), alpha_p=param(0.82, "1"),
                               tau_p=param(22.18, "mm"), L_stack=param(30, "mm"))
        self.assertEqual(result["audit"]["overall_status"], "AUDIT_REVIEW")
        self.assertNotIn("C1a_flux_linkage", result["consistency"]["coverage"]["audited"])
        hints = [issue for issue in result["validation"]["issues"] if issue["code"] == "C1_flux_turns_trap"]
        self.assertEqual(len(hints), 1)
        self.assertEqual(hints[0]["severity"], "REVIEW")
        self.assertEqual(hints[0]["detail"]["turns_basis"], "N_coil_hypothesis")

    def test_torque_per_peak_and_per_rms_ampere(self):
        for basis, value, status in ((None, 75.0, "AUDIT_PASS"), (None, 106.066, "AUDIT_PASS"),
                                     ("peak", 75.0, "AUDIT_PASS"), ("rms", 106.066, "AUDIT_PASS"),
                                     ("peak", 106.066, "AUDIT_BLOCKED")):
            with self.subTest(basis=basis, value=value):
                palette = {"current_basis": basis} if basis else {}
                result = self.run_case(p=param(5, "1"), lambda_pm=param(10, "mWb"),
                                       Kt=param(value, "mN.m/A", **palette))
                self.assertEqual(result["audit"]["overall_status"], status)
                self.assertEqual("C1b_kt_flux" in result["consistency"]["checks_run"], bool(basis))
                if status == "AUDIT_BLOCKED":
                    self.assertIn("input_blocked: C1_kt_basis_mismatch", result["audit"]["reasons"])

    def test_same_open_circuit_emf_with_different_loaded_constraints(self):
        result = self.run_case(p=param(5, "1"), n_rpm=param(1800, "rpm"),
                               lambda_pm=param(14.8, "mWb"), E_line_pk=param(24.160, "V"),
                               U_bus=param(24, "V"), R_phase=param(0.032, "Ohm"))
        self.assertEqual(result["audit"]["overall_status"], "AUDIT_REVIEW")
        self.assertEqual(result["audit"]["reasons"], ["C1_bus_voltage_tight"])
        emf = result["consistency"]["electromagnetic"]["C1c_back_emf"]
        self.assertEqual(emf["E_line_pk_calc_V"], 24.160)
        margin = result["consistency"]["electromagnetic"]["C1d_bus_voltage_margin"]
        self.assertEqual(margin["voltage_utilization"], 1.0067)
        self.assertEqual(margin["voltage_basis"], "open_circuit_line_peak_over_dc_bus")
        self.assertIs(margin["loaded_feasibility_checked"], False)

        # 独立稳态 dq 算例。下列电流、调制和电感只有测试人员知道。
        omega_e = 2 * math.pi * 150
        current_q = 15.90
        for current_d, pwm, limit, voltage_ok, current_ok, line_peak in (
                (-18, "SVPWM", 25, True, True, 23.2956),
                (0, "SVPWM", 25, False, True, 25.0972),
                (-18, "SVPWM", 24, True, False, 23.2956),
                (-18, "SPWM", 25, False, True, 23.2956)):
            with self.subTest(current_d=current_d, pwm=pwm, current_limit=limit):
                voltage_d = 0.032 * current_d - omega_e * 64.65e-6 * current_q
                voltage_q = 0.032 * current_q + omega_e * (0.0148 + 64.65e-6 * current_d)
                voltage_phase = math.hypot(voltage_d, voltage_q)
                voltage_limit = 24 / math.sqrt(3) if pwm == "SVPWM" else 24 / 2
                self.assertAlmostEqual(1.5 * 5 * 0.0148 * current_q, 1.7649, places=6)
                self.assertAlmostEqual(math.sqrt(3) * voltage_phase, line_peak, places=4)
                self.assertEqual(voltage_phase <= voltage_limit, voltage_ok)
                self.assertEqual(math.hypot(current_d, current_q) <= limit, current_ok)


if __name__ == "__main__":
    unittest.main()

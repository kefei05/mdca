"""既有电磁与四轴外推判据的独立十进制边界回归。"""
from dataclasses import replace
from decimal import Decimal, Inexact, ROUND_UP, localcontext
from math import inf, nextafter
import json
import unittest

from mdca import audit, parse_case_doc
from mdca.inverter import audit_electromagnetic_chain
from mdca.scaling import Geometry, scale


def _parameter(value, unit, **palette):
    return dict(value=value, unit=unit, verified=True, palette=palette)


def _read(params, check):
    report, findings = audit_electromagnetic_chain(params)
    detail = report["details"][check]
    json.dumps(detail, allow_nan=False)
    return detail, {finding.code: finding for finding in findings}


def _neighbors(value):
    return ((-1, nextafter(value, -inf)), (0, value), (1, nextafter(value, inf)))


class ElectromagneticPrecisionTest(unittest.TestCase):
    def test_flux_relative_and_strict_trap_fingerprint(self):
        for boundary, outward in ((0.975, -1), (1.025, 1)):
            for side, value in _neighbors(boundary):
                with self.subTest(boundary=boundary, side=side):
                    p = dict(N_series=1, kw=1, Phi_pole=_parameter(1, "mWb"), lambda_pm=_parameter(value, "mWb"))
                    detail, issues = _read(p, "C1a_flux_linkage")
                    self.assertEqual("C1_flux_mismatch" in issues, side == outward)
                    self.assertEqual(detail["comparison"]["exceeds_threshold"], side == outward)
        for side, value in _neighbors(.103):
            with self.subTest(side=side):
                p = dict(N_series=1, kw=1, Phi_pole=_parameter(.1, "mWb"), lambda_pm=_parameter(value, "mWb"),
                         B_delta=.5, alpha_p=.5, tau_p=10, L_stack=10)
                detail, issues = _read(p, "C1a_flux_linkage")
                self.assertEqual("C1_flux_turns_trap" in issues, side < 0)
                self.assertEqual(detail["phi_ratio_to_single_pole"], 4)

    def test_torque_peak_both_sides_and_rms_alternate_fingerprint(self):
        for center, outward in ((.8775, -1), (.9225, 1)):
            for side, value in _neighbors(center):
                with self.subTest(center=center, side=side):
                    p = dict(p=2, lambda_pm=_parameter(.3, "mWb"), Kt=_parameter(value, "mN·m/A", current_basis="peak"))
                    _, issues = _read(p, "C1b_kt_flux")
                    self.assertEqual("C1_kt_mismatch" in issues, side == outward)
        for side, value in _neighbors(.9225):
            p = dict(p=2, lambda_pm=_parameter(.3, "mWb"), Kt=_parameter(value, "mN·m/A", current_basis="rms"))
            report, issues = _read(p, "C1b_kt_flux")
            self.assertEqual("C1_kt_basis_mismatch" in issues, side <= 0)
            self.assertEqual(report["comparison"]["alternate_within_threshold"], side <= 0)
        with localcontext() as context:
            context.prec = 60
            boundary = Decimal(".9") * Decimal(2).sqrt() * Decimal("1.025")
            for _, value in _neighbors(float(boundary)):
                p = dict(p=2, lambda_pm=.3, Kt=_parameter(value, "mN·m/A", current_basis="rms"))
                _, issues = _read(p, "C1b_kt_flux")
                self.assertEqual("C1_kt_mismatch" in issues, Decimal(str(value)) > boundary)

    def test_rms_projection_does_not_inherit_or_change_caller_decimal_context(self):
        params = dict(p=2, lambda_pm=_parameter(.3, "mWb"),
                      Kt=_parameter(.9, "mN·m/A", current_basis="peak"))
        expected, _ = _read(params, "C1b_kt_flux")
        with localcontext() as context:
            context.prec = 2
            context.Emin, context.Emax = -2, 2
            context.rounding = ROUND_UP
            context.traps[Inexact] = True
            context.clear_flags()
            actual, issues = _read(params, "C1b_kt_flux")
            self.assertEqual(actual, expected)
            self.assertFalse(issues)
            self.assertEqual((context.prec, context.Emin, context.Emax, context.rounding), (2, -2, 2, ROUND_UP))
            self.assertTrue(context.traps[Inexact])
            self.assertFalse(any(context.flags.values()))

    def test_bus_inclusive_and_copper_both_sides_with_unit_normalization(self):
        for side, voltage in _neighbors(9.064):
            _, issues = _read(dict(U_bus=10.3, E_line_pk=voltage), "C1d_bus_voltage_margin")
            self.assertEqual("C1_bus_voltage_tight" in issues, side >= 0)
        for limit, outward in ((.291, -1), (.309, 1)):
            for side, value in _neighbors(limit):
                with self.subTest(limit=limit, side=side):
                    p = dict(R_phase=_parameter(100, "mΩ"), I_rms=1, Pcu=value)
                    detail, issues = _read(p, "C2a_copper_loss_ohm")
                    self.assertEqual("C2_copper_loss_mismatch" in issues, side == outward)
                    self.assertEqual(detail["comparison"]["reference"], .3)
        detail, issues = _read(dict(R_phase=_parameter(.1, "Ω"), I_peak=2, Pcu=.582), "C2a_copper_loss_ohm")
        self.assertFalse(issues)
        self.assertEqual(detail["comparison"]["relative_error"], .03)

    def test_copper_fingerprint_matches_exact_secondary_windows(self):
        for boundary, label in ((.618, "copper_loss_used_peak_current_squared"),
                                (.103, "copper_loss_single_phase_not_three_phase")):
            for side, value in _neighbors(boundary):
                with self.subTest(boundary=boundary, side=side):
                    detail, issues = _read(dict(R_phase=.1, I_rms=1, Pcu=value), "C2a_copper_loss_ohm")
                    self.assertIn("C2_copper_loss_mismatch", issues)
                    self.assertEqual(detail.get("fingerprint") == label, side <= 0)
        for side, value in _neighbors(.225):
            detail, _ = _read(dict(R_phase=.1, I_rms=1, Pcu=value), "C2a_copper_loss_ohm")
            self.assertEqual(detail.get("fingerprint") == "copper_loss_2d_excluding_end_winding", side < 0)

    def test_rewind_strict_four_percent_and_inclusive_linear_candidate(self):
        for center, outward in ((.96, -1), (1.04, 1)):
            for side, value in _neighbors(center):
                p = dict(N_coil=10, N_ref=10, R_ref=1,
                         R_phase=_parameter(value, "Ω", winding_constraint="fixed_wire"))
                _, issues = _read(p, "C2b_turn_scaling_R")
                self.assertEqual("C2_turn_scaling_mismatch" in issues, side == outward)
        for side, value in _neighbors(1.03):
            p = dict(N_coil=20, N_ref=10, R_ref=_parameter(500, "mΩ"),
                     R_phase=_parameter(value, "Ω", winding_constraint="fixed_total_copper"))
            detail, issues = _read(p, "C2b_turn_scaling_R")
            self.assertEqual("C2_turn_scaling_linear_bug" in issues, side <= 0)
            self.assertEqual(detail.get("fingerprint") == "winding_resistance_linear_turn_scaling", side <= 0)

    def test_slot_fill_and_efficiency_inclusive_candidates_and_strict_failures(self):
        for center, outward in ((.485, -1), (.515, 1)):
            for side, value in _neighbors(center):
                p = dict(A_cu_net=_parameter(1, "cm²"), A_slot=_parameter(200, "mm^2"),
                         K_f=_parameter(value, "1", slot_fill_basis="net_cu_over_slot"))
                detail, issues = _read(p, "C2c_slot_fill_factor")
                self.assertEqual("C2_slot_fill_unmatched" in issues, side == outward)
                self.assertEqual(detail["comparison"]["references"]["net_cu_over_slot"], .5)
        for center, outward in ((93.82, -1), (93.98, 1)):
            for side, eta in _neighbors(center):
                detail, issues = _read(dict(P_out=939, P_loss=61, eta=eta), "C3b_efficiency_closure")
                self.assertEqual("C3_efficiency_mismatch" in issues, side == outward)
                self.assertEqual(detail["comparison"]["reference"], 93.9)
        for center, outward in ((89.92, -1), (90.08, 1)):
            for side, eta in _neighbors(center):
                detail, issues = _read(dict(P_out=100, P_loss=10, eta=eta), "C3b_efficiency_closure")
                self.assertEqual("C3_efficiency_denom_bug" in issues, side != outward)
                self.assertEqual(detail["comparison"]["alternate_within_threshold"], side != outward)

    def test_formal_input_keeps_unit_alias_and_finite_gate(self):
        params = {name: _parameter(value, unit) for name, (value, unit) in
                  dict(Pcu=(.291, "W"), Pfe=(1, "W"), Ta=(20, "℃"), R_phase=(.1, "Ω"), I_rms=(1, "A")).items()}
        inputs = dict(schema="1.0", case_id="strict-em", source_type="human",
                      params=params, limits=dict(Tw_max=100))
        report = audit(parse_case_doc(inputs, "synthetic-em"), plugins=())
        detail = report["consistency"]["electromagnetic"]["C2a_copper_loss_ohm"]["comparison"]
        self.assertEqual(detail["relative_error"], .03)
        self.assertFalse(detail["exceeds_threshold"])
        with self.assertRaises(OverflowError):
            audit_electromagnetic_chain(dict(Pcu=1, I_rms=1e200, R_phase=1))


class ScalingPrecisionTest(unittest.TestCase):
    def test_four_axes_at_and_around_both_thirty_percent_edges(self):
        source = Geometry(Z=12, P_slot=30, L=20, D_gap=20, g=20, A_case=20, L_ins=1)
        for field in ("L", "g", "D_gap", "A_case"):
            for center, outward in ((14, -1), (26, 1)):
                for side, value in _neighbors(center):
                    with self.subTest(field=field, center=center, side=side):
                        target = replace(source, **{field: value})
                        result = scale(source, dict(Rws=1, Rsa=2, Rrs=3), target)
                        self.assertEqual(result.within_reference, side != outward)
                        ratio = target.ratios(source)
                        self.assertEqual(result.Rws, (1.0 / ratio["A_slot"]) * ratio["L_ins"])
                        self.assertEqual(result.Rsa, 2.0 / ratio["A_case"])
                        self.assertEqual(result.Rrs, 3 * ratio["g"] * (1.0 / ratio["A_gap"]))

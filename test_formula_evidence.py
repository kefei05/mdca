"""逐情景核对工程参照与 MDCA A 路运行证据。"""
import json
import math
import unittest
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from formula_chain_review import groups, param, run_scenario
from mdca import audit, load_case
from mdca.cli import parse_case_doc


ROOT = Path(__file__).resolve().parent

# 字符串保留报告小数位。参照来自手算、情景前提或已登记差异。
KT = {"Kt_reported_mNm_per_A": "106.066", "Kt_peak_theory_mNm_per_A": "75.000",
      "Kt_rms_theory_mNm_per_A": "106.066"}
TURNS = {"R_quadratic_theory_Ohm": "0.01800", "R_fixed_wire_Ohm": "0.02400",
         "turns_ratio": "0.7500"}


@dataclass(frozen=True)
class Observation:
    status: str
    block: str = ""
    numbers: dict = field(default_factory=dict)
    fields: dict = field(default_factory=dict)
    review: str = ""
    skipped: tuple = ()
    extra_checks: tuple = ()
    ran: bool = True
    info: str = ""


# 当前版本记录与 groups() 中的独立工程预期分别存放。
CURRENT = {
    "只给线圈匝数": Observation("AUDIT_PASS", ran=False, skipped=(("N_series",),)),
    "给相串联匝数": Observation(
        "AUDIT_PASS", numbers={"lambda_reported_mWb": "10.5242",
                               "lambda_calc_mWb": "10.5242", "rel_error": "0.00000"}),
    "两种匝数都缺": Observation("AUDIT_PASS", ran=False, skipped=(("N_series",),)),
    "未声明电流基准": Observation("AUDIT_PASS", ran=False, skipped=(("Kt.palette.current_basis",),)),
    "声明 rms": Observation(
        "AUDIT_PASS", numbers=dict(KT, rel_error="0.00000"), fields={"declared_current_basis": "rms"}),
    "误声明 peak": Observation(
        "AUDIT_BLOCKED", "C1_kt_basis_mismatch", dict(KT, rel_error="0.41421"),
        {"declared_current_basis": "peak"}),
    "固定线规": Observation(
        "AUDIT_REVIEW", numbers=dict(TURNS, R_reported_Ohm="0.02400", rel_error_quadratic="0.33333"),
        fields={"selected_model": None}, ran=False, review="C2_turn_scaling_mismatch",
        skipped=(("R_phase.palette.winding_constraint",),)),
    "固定总净铜面积": Observation(
        "AUDIT_PASS", numbers=dict(TURNS, R_reported_Ohm="0.01800", rel_error_quadratic="0.00000"),
        fields={"selected_model": "fixed_total_copper"}),
    "省略总损耗": Observation("AUDIT_PASS", ran=False, skipped=(("P_loss",),)),
    "声明总损耗": Observation(
        "AUDIT_PASS", numbers={"P_out_W": "300.000", "P_loss_W": "30.000",
                               "eta_reported_pct": "90.909", "eta_input_denom_pct": "90.909",
                               "diff_from_true_pp": "0.0000"}),
    "允许弱磁": Observation(
        "AUDIT_REVIEW", review="C1_bus_voltage_tight",
        numbers={"E_line_pk_V": "24.160", "U_bus_V": "24.000", "voltage_utilization": "1.0067"},
        extra_checks=("C1c_back_emf",)),
    "两个分母": Observation(
        "AUDIT_PASS", numbers={"K_f_reported": "0.4000"},
        fields={"matched_definition": None},
        info="C2_slot_fill_basis_note"),
    "没有分母": Observation("AUDIT_PASS", ran=False, skipped=(("A_env | A_slot",),)),
}


class FormulaEvidenceTest(unittest.TestCase):
    def assert_report_number(self, actual, expected):
        """允许末位的半个单位，覆盖报告四舍五入。"""
        expected = Decimal(expected)
        delta = Decimal(1).scaleb(expected.as_tuple().exponent) / 2
        self.assertAlmostEqual(Decimal(str(actual)), expected, delta=delta)

    def assert_execution(self, consistency, expected):
        self.assertCountEqual(consistency["checks_run"], expected)
        coverage = consistency["coverage"]
        self.assertCountEqual(coverage["audited"], expected)
        self.assertEqual(coverage["audited_count"], len(expected))

    def test_formula_scenarios(self):
        seen = []
        for title, check, examples in groups():
            for example in examples:
                seen.append(example.name)
                with self.subTest(group=title, scenario=example.name, basis=example.basis,
                                  engineering=example.expected):
                    expected = CURRENT[example.name]
                    params = {"Pcu": param(13.6, "W"), "Pfe": param(5.33, "W"), "Ta": param(25, "C")}
                    params.update(example.params)
                    raw = {"schema": "1.0", "case_id": f"formula-review-{len(seen)}",
                           "source_type": "human", "params": params,
                           "limits": {"Tw_max": 155, "temperature_type": "mean"}}
                    case = parse_case_doc(raw, "synthetic-formula-review")
                    self.assertEqual(case.contract_errors, [])
                    result = audit(case, plugins=())
                    self.assert_scenario(check, example, expected, result)
        self.assertCountEqual(seen, CURRENT.keys())

    def assert_scenario(self, check, example, expected, result):
        audit_result = result["audit"]
        consistency = result["consistency"]
        ran = check in consistency["checks_run"]
        skipped = tuple(tuple(row["missing"]) for row in consistency["coverage"]["skipped"]
                        if row["check"] == check)
        detail = consistency["electromagnetic"].get(check, {})
        issues = {(issue["severity"], issue["code"]) for issue in result["validation"]["issues"]}
        self.assertEqual(ran, example.should_run)
        self.assertEqual(expected.block, example.expected_block)
        self.assertEqual(expected.review, example.review)
        self.assertEqual(consistency["coverage"]["skipped_count"] + len(consistency["checks_run"]), 11)
        self.assert_execution(consistency, expected.extra_checks + ((check,) if expected.ran else ()))
        self.assertEqual(skipped, expected.skipped)
        self.assertEqual(audit_result["overall_status"], expected.status)
        self.assertEqual(audit_result["reasons"], [f"input_blocked: {expected.block}"] if expected.block else ([expected.review] if expected.review else []))
        expected_issues = {("WARN", "V4_untagged")}
        if expected.block:
            expected_issues.add(("BLOCK", expected.block))
        if expected.review:
            expected_issues.add(("REVIEW", expected.review))
        if expected.info:
            expected_issues.add(("INFO", expected.info))
        self.assertEqual(issues, expected_issues)
        if not expected.ran and not expected.fields:
            self.assertNotIn(check, consistency["electromagnetic"])
        for name, value in expected.fields.items():
            self.assertEqual(detail[name], value, name)
        for name, value in expected.numbers.items():
            with self.subTest(field=name):
                self.assert_report_number(detail[name], value)

        if check == "C2b_turn_scaling_R":
            # 同温、同材料、同平均匝长和同并联方式时，R∝N/A。
            # 固定线规 A 不变，固定总净铜面积时每根截面随 N 反比。
            self.assertEqual(set(example.params), {"N_coil", "N_ref", "R_ref", "R_phase"})
            for name, value in {"N_coil": 6, "N_ref": 8, "R_ref": 0.032}.items():
                self.assertEqual(example.params[name]["value"], value, name)
            self.assertEqual(example.params["R_phase"]["palette"].get("winding_constraint"), detail["selected_model"])
            r_fixed_wire = 0.032 * 6 / 8
            r_fixed_copper = r_fixed_wire * 6 / 8
            independent = r_fixed_wire if example.name == "固定线规" else r_fixed_copper
            self.assertAlmostEqual(example.params["R_phase"]["value"], independent, places=12)
            self.assert_report_number(detail["R_fixed_wire_Ohm"], f"{r_fixed_wire:.5f}")
            self.assert_report_number(detail["R_quadratic_theory_Ohm"], f"{r_fixed_copper:.5f}")
        if check == "C1d_bus_voltage_margin":
            # 理想 SVPWM、允许该电流时，稳态 dq 合成线峰值约 23.296 V。
            omega = 2 * math.pi * 150
            vd = 0.032 * -18 - omega * 64.65e-6 * 15.9
            vq = 0.032 * 15.9 + omega * (0.0148 - 64.65e-6 * 18)
            loaded = math.sqrt(3) * math.hypot(vd, vq)
            self.assert_report_number(loaded, "23.296")
            self.assertLess(loaded, 24.0)
            emf = consistency["electromagnetic"]["C1c_back_emf"]
            self.assert_report_number(emf["E_line_pk_calc_V"], "24.160")
            self.assert_report_number(emf["rel_error"], "0.00000")
        if example.name == "两个分母":
            self.assertCountEqual(detail["matched_definitions"], ["net_cu_over_envelope", "net_cu_over_slot"])
            self.assertEqual(set(detail["computed_definitions"]), {"net_cu_over_envelope", "net_cu_over_slot"})
            self.assert_report_number(detail["computed_definitions"]["net_cu_over_envelope"], "0.4040")
            self.assert_report_number(detail["computed_definitions"]["net_cu_over_slot"], "0.4000")

    def test_winding_constraints(self):
        for model, resistance, status, code in (
            (None, 0.018, "AUDIT_REVIEW", "C2_turn_scaling_mismatch"),
            (None, 0.024, "AUDIT_REVIEW", "C2_turn_scaling_mismatch"),
            ("fixed_wire", 0.024, "AUDIT_PASS", None),
            ("fixed_wire", 0.018, "AUDIT_REVIEW", "C2_turn_scaling_mismatch"),
            ("fixed_total_copper", 0.024, "AUDIT_BLOCKED", "C2_turn_scaling_linear_bug"),
        ):
            with self.subTest(model=model, resistance=resistance):
                palette = {"winding_constraint": model} if model else {}
                result = run_scenario("turns", {
                    "N_coil": param(6, "turns"), "N_ref": param(8, "turns"),
                    "R_ref": param(0.032, "Ohm"), "R_phase": param(resistance, "Ohm", **palette),
                    "K_f": param(0.4, "1", slot_fill_basis="net_cu_over_slot"),
                    "A_cu_net": param(40, "mm2"), "A_slot": param(100, "mm2")})
                self.assertEqual(result["audit"]["overall_status"], status)
                self.assertEqual([item["code"] for item in result["validation"]["issues"]
                                  if item["severity"] in ("BLOCK", "REVIEW")], [code] if code else [])
                detail = result["consistency"]["electromagnetic"]["C2b_turn_scaling_R"]
                self.assertEqual(detail["selected_model"], model)
                self.assertEqual(detail["R_fixed_wire_Ohm"], 0.024)
                self.assertEqual(detail["R_fixed_total_copper_Ohm"], 0.018)

    def test_slot_declared_basis(self):
        for basis, status in ((None, "AUDIT_REVIEW"), ("net_cu_over_slot", "AUDIT_BLOCKED"),
                              ("enamel_cu_over_slot", "AUDIT_PASS")):
            with self.subTest(basis=basis):
                palette = {"slot_fill_basis": basis} if basis else {}
                params = {"K_f": param(0.5, "1", **palette), "A_cu_net": param(40, "mm2"),
                          "A_slot": param(100, "mm2")}
                if basis:
                    params["A_cu_enamel"] = param(50, "mm2")
                self.assertEqual(run_scenario("slot", params)["audit"]["overall_status"], status)

    def test_declared_slot_requires_slot_area(self):
        result = run_scenario("slot-missing", {
            "K_f": param(0.4, "1", slot_fill_basis="net_cu_over_slot"),
            "A_cu_net": param(40, "mm2"), "A_env": param(100, "mm2")})
        skipped = result["consistency"]["coverage"]["skipped"]
        self.assertEqual([row["missing"] for row in skipped if row["check"] == "C2c_slot_fill_factor"],
                         [["A_slot"]])
        self.assertEqual(result["audit"]["overall_status"], "AUDIT_REVIEW")

    def test_efficiency_total_required(self):
        params = {"eta": param(90, "%"), "P_out": param(300, "W"), "Peddy": param(2, "W")}
        result = run_scenario("partial", params)
        self.assertNotIn("C3b_efficiency_closure", result["consistency"]["checks_run"])
        result = run_scenario("total", dict(params, P_loss=param(20, "W")))
        self.assertEqual(result["audit"]["reasons"], ["input_blocked: C3_efficiency_mismatch"])

    def test_e5_domain_review_without_consistency_checks(self):
        path = ROOT / "cases_edge/E5_aligned_temp_basis_out_of_domain.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(raw["params"]["Pcu"]["palette"]["temp_basis"], "20C")
        self.assertEqual(raw["domain"]["Pcu"], {"interval": [5, 12], "temp_basis": "20C"})
        self.assertEqual(raw["params"]["Pcu"]["interval"], [13.6, 13.8])
        result = audit(load_case(path), plugins=())
        self.assertEqual(result["audit"]["overall_status"], "AUDIT_REVIEW")
        self.assertEqual(result["audit"]["reasons"], ["D1_out_of_domain"])
        issues = [issue for issue in result["validation"]["issues"]
                  if issue["severity"] in ("BLOCK", "REVIEW")]
        self.assertEqual([(i["severity"], i["code"]) for i in issues], [("REVIEW", "D1_out_of_domain")])
        self.assertEqual(issues[0]["params"], ("Pcu",))
        self.assertEqual(issues[0]["detail"], {"domain": [5, 12], "target": [13.6, 13.8]})
        self.assert_execution(result["consistency"], ())
        coverage = result["audit"]["coverage"]
        self.assertEqual((coverage["audited_count"], coverage["total"], coverage["skipped_count"]),
                         (0, 11, 11))
        self.assertTrue(all(row["missing"] for row in coverage["skipped"]))

    def test_ai01_heat_balance_and_coexisting_blocks(self):
        case = load_case(ROOT / "cases_ai/AI01.json")
        # 结点热平衡独立解：Ts = Ta + Rsa*(Pcu+Pfe+Peddy)，Tw = Ts + Rws*Pcu。
        # Pcu = Pcu0*(1+alpha*(Tw-Tref))。代入并移项，再按三位小数核对。
        constants = {"Ta": "40", "Rsa": "2.03", "Rws": "1.16", "Pcu": "13.6",
                     "Pfe": "5.33", "Peddy": "15.24", "alpha": "0.00393", "Tref": "20"}
        for name, value in constants.items():
            self.assertEqual(Decimal(str(case.params[name].value)), Decimal(value), name)
        k = {name: Decimal(value) for name, value in constants.items()}
        heat_factor = (k["Rsa"] + k["Rws"]) * k["Pcu"]
        tw = (k["Ta"] + k["Rsa"] * (k["Pfe"] + k["Peddy"])
              + heat_factor * (1 - k["alpha"] * k["Tref"])) / (1 - heat_factor * k["alpha"])
        self.assert_report_number(tw, "146.752")
        self.assert_report_number(Decimal("102.66") - tw, "-44.092")

        result = audit(case, plugins=())
        self.assertEqual(result["audit"]["overall_status"], "AUDIT_BLOCKED")
        blocks = {"I1_kcl_violation", "I2_negative_implied_Rws", "V2_optimistic"}
        self.assertEqual(result["audit"]["reasons"], ["input_blocked: " + ", ".join(sorted(blocks))])
        self.assertEqual({issue["code"] for issue in result["validation"]["issues"] if issue["severity"] == "BLOCK"},
                         blocks)
        consistency = result["consistency"]
        self.assert_execution(consistency, ("I1_thermal_kcl", "I2_implied_resistance"))
        self.assertEqual(consistency["coverage"]["skipped_count"], 9)
        i1 = consistency["thermal_single"]["I1_kcl"]
        for key, value in {"Tw_kcl_true_C": "146.752", "Tw_reported_C": "102.66",
                           "Tw_residual_K": "-44.092"}.items():
            self.assert_report_number(i1[key], value)
        self.assert_report_number(consistency["thermal_single"]["I2_implied"]["Rws_implied_given_Rsa_KpW"],
                                  "-0.86989")
        self.assertEqual(result["provenance"]["constraint_version"], "mdca-constraints-1.1")


if __name__ == "__main__":
    unittest.main()

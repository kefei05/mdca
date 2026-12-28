"""用合成输入只读复现 MDCA 的六组计算链对照。"""
import json
import math
import sys
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import dataclass
from decimal import Context, Decimal, localcontext
from io import StringIO

sys.dont_write_bytecode = True

from formula_chain_report import Check, Expectation, Number, build_report, compare_extended_report
from mdca import audit
from mdca.cli import parse_case_doc


@dataclass(frozen=True)
class Example:
    name: str
    params: dict
    basis: str
    expected: str
    should_run: bool
    expected_block: str = ""
    review: str = ""
    missing: tuple = ()


def param(value, unit, **palette):
    return {"value": value, "unit": unit, "verified": True, "palette": palette}


def groups():
    """独立预期来自申报口径和手算，未调用产品公式。"""
    flux = {"lambda_pm": param(24 * 0.933 * 0.47, "mWb"),
            "kw": param(0.933, "1"), "Phi_pole": param(0.47, "mWb")}
    yield "磁链及覆盖", "C1a_flux_linkage", [
        Example("只给线圈匝数", dict(flux, N_coil=param(6, "turns")),
                "相串联应为24匝，6匝为单线圈。λ=10.52424 mWb", "证据不足，跳过", False, missing=("N_series",)),
        Example("给相串联匝数", dict(flux, N_series=param(24, "turns")),
                "24×0.933×0.47=10.52424 mWb", "闭合", True),
        Example("两种匝数都缺", flux, "λ、kw、Φ齐全，N_series缺失", "证据不足，跳过", False,
                missing=("N_series",)),
    ]

    kt = {"p": param(5, "1"), "lambda_pm": param(10.0, "mWb")}
    rms_kt = 1.5 * 5 * 10 * math.sqrt(2)
    yield "转矩常数", "C1b_kt_flux", [
        Example("未声明电流基准", dict(kt, Kt=param(rms_kt, "mN.m/A")),
                "106.066 mN·m/A 来自 RMS 计算，但申报未注明基准", "证据不足，跳过", False,
                missing=("Kt.palette.current_basis",)),
        Example("声明 rms", dict(kt, Kt=param(rms_kt, "mN.m/A", current_basis="rms")),
                "峰值 75.000，RMS 106.066 mN·m/A", "闭合", True),
        Example("误声明 peak", dict(kt, Kt=param(rms_kt, "mN.m/A", current_basis="peak")),
                "申报为每峰值安培，应为 75.000 mN·m/A", "明确矛盾", True, "C1_kt_basis_mismatch"),
    ]

    turns = {"N_coil": param(6, "turns"), "N_ref": param(8, "turns"),
             "R_ref": param(0.032, "Ohm")}
    yield "改匝", "C2b_turn_scaling_R", [
        Example("固定线规", dict(turns, R_phase=param(0.032 * 6 / 8, "Ohm")),
                "测试前提为固定线规，R₂=24 mΩ，输入未申报约束", "缺约束，列出两项参照并复核", False,
                review="C2_turn_scaling_mismatch", missing=("R_phase.palette.winding_constraint",)),
        Example("固定总净铜面积", dict(turns, R_phase=param(0.032 * (6 / 8)**2, "Ohm", winding_constraint="fixed_total_copper")),
                "净铜面积相同且单根截面随匝数反比，R₂=18 mΩ", "闭合", True),
    ]

    efficiency = {"P_out": param(300, "W"), "eta": param(100 * 300 / 330, "%")}
    yield "效率", "C3b_efficiency_closure", [
        Example("省略总损耗", efficiency,
                "Pcu+Pfe=18.93 W，只列分项，η=90.909% 可与总损耗30 W共存",
                "证据不足，跳过", False, missing=("P_loss",)),
        Example("声明总损耗", dict(efficiency, P_loss=param(30, "W")),
                "同一边界，300/(300+30)=90.909%", "闭合", True),
    ]

    omega = 2 * math.pi * 1800 / 60 * 5
    flux_wb, resistance, inductance = 0.0148, 0.032, 64.65e-6
    i_d, i_q = -18.0, 15.90
    no_load = math.sqrt(3) * omega * flux_wb
    v_d = resistance * i_d - omega * inductance * i_q
    v_q = resistance * i_q + omega * (inductance * i_d + flux_wb)
    loaded = math.sqrt(3) * math.hypot(v_d, v_q)
    bus = {"p": param(5, "1"), "n_rpm": param(1800, "rpm"),
           "lambda_pm": param(14.8, "mWb"), "E_line_pk": param(no_load, "V"),
           "R_phase": param(resistance, "Ohm"), "U_bus": param(24, "V")}
    # 两轴电感和电流用于独立验算，当前产品没有对应的带载检查入口。
    yield "母线", "C1d_bus_voltage_margin", [
        Example("允许弱磁", bus,
                f"Ld=Lq=64.65 µH，id={i_d:g} A、iq={i_q:g} A（峰值），"
                f"|i|={math.hypot(i_d, i_q):.3f} A；若允许该电流，理想SVPWM下"
                f"空载线峰值={no_load:.3f} V、带载线峰值={loaded:.3f} V、母线24 V",
                "给定假设下带载点可行，空载比值触发复核", True, review="C1_bus_voltage_tight"),
    ]

    fill = {"K_f": param(0.400, "1"), "A_cu_net": param(40.0, "mm2")}
    yield "槽满率", "C2c_slot_fill_factor", [
        Example("两个分母", dict(fill, A_env=param(99.0, "mm2"), A_slot=param(100.0, "mm2")),
                f"净铜/包络={40/99:.5f}，净铜/槽={40/100:.5f}，按现有容差两者均符合",
                "数值兼容，分母歧义", True),
        Example("没有分母", fill, "仅给净铜面积40 mm²和槽满率0.400",
                "证据不足，跳过", False, missing=("A_env | A_slot",)),
    ]


def _scenario_document(case_id, parameters):
    params = {"Pcu": param(13.6, "W"), "Pfe": param(5.33, "W"), "Ta": param(25, "C")}
    params.update(parameters)
    return {"schema": "1.0", "case_id": case_id, "source_type": "human",
            "params": params, "limits": {"Tw_max": 155, "temperature_type": "mean"}}


def run_scenario(case_id, parameters):
    case = parse_case_doc(_scenario_document(case_id, parameters), "synthetic-formula-review")
    if case.contract_errors:
        raise ValueError("；".join(case.contract_errors))
    return audit(case, plugins=())


def evaluate(index, check, example):
    result = run_scenario(f"formula-review-{index}", example.params)
    audit_result = result["audit"]
    consistency = result["consistency"]
    coverage = consistency["coverage"]
    ran = consistency["checks_run"]
    issues = result["validation"]["issues"]
    blocking = {(issue["severity"], issue["code"]) for issue in issues if issue["severity"] in ("BLOCK", "REVIEW")}
    skipped = {row["check"]: row["missing"] for row in coverage["skipped"]}
    details = consistency["electromagnetic"].get(check, {})
    differences = []
    if (check in ran) != example.should_run:
        differences.append("该项执行条件与独立预期不一致")
    if skipped.get(check) != (list(example.missing) if example.missing else None):
        differences.append(f"未审记录应为 {list(example.missing)}，实际 {skipped.get(check)}")
    expected_issues = set()
    expected_status = "AUDIT_PASS"
    if example.expected_block:
        expected_issues.add(("BLOCK", example.expected_block))
        expected_status = "AUDIT_BLOCKED"
    if example.review:
        expected_issues.add(("REVIEW", example.review))
        expected_status = "AUDIT_REVIEW"
    if blocking != expected_issues or audit_result["overall_status"] != expected_status:
        differences.append(f"独立预期为 {expected_status}，原因 {sorted(expected_issues)}")
    if check == "C1b_kt_flux" and not example.params["Kt"]["palette"] and details.get("declared_current_basis"):
        differences.append(f"默认 {details['declared_current_basis']} 被记作用户声明")
    if check == "C2c_slot_fill_factor" and example.should_run:
        if (set(details.get("matched_definitions", [])) != {"net_cu_over_slot", "net_cu_over_envelope"}
                or details.get("matched_definition") is not None):
            differences.append("净铜/包络与净铜/槽应同时列为可能解释")
    print(f"  {example.name}｜输入口径：{example.basis}")
    print(f"    独立预期：{example.expected}")
    codes = [f"{issue['severity']}:{issue['code']}" for issue in issues]
    print(f"    实际：{audit_result['overall_status']}，原因={audit_result['reasons']}，问题={codes}")
    print(f"    覆盖：已执行={coverage['audited']}；未审缺项={skipped}；"
          f"本项={'已审' if check in ran else skipped.get(check, '未列出')}")
    print(f"    对照：{'；'.join(differences) if differences else '一致'}")
    return bool(differences)


_LEGACY_CASE_ORDER = (
    ("磁链及覆盖", "C1a_flux_linkage", ("只给线圈匝数", "给相串联匝数", "两种匝数都缺")),
    ("转矩常数", "C1b_kt_flux", ("未声明电流基准", "声明 rms", "误声明 peak")),
    ("改匝", "C2b_turn_scaling_R", ("固定线规", "固定总净铜面积")),
    ("效率", "C3b_efficiency_closure", ("省略总损耗", "声明总损耗")),
    ("母线", "C1d_bus_voltage_margin", ("允许弱磁",)),
    ("槽满率", "C2c_slot_fill_factor", ("两个分母", "没有分母")),
)
_EXTENDED_CASE_ORDER = tuple(
    (group, tuple(f"SYN-X523-{index:02d}" for index in range(start, start + 4)))
    for group, start in (("reference-copper-thermal", 1), ("shaft-system-loss", 5), ("multipoint-topology", 9))
)


# 每案的数值对照数独立留在入口清单中，避免案例或展示误删核对项。
_EXTENDED_VALUE_COUNTS = (28, 28, 20, 8, 39, 24, 16, 15, 22, 22, 23, 16)
_CRITICAL_VALUE_PATHS = {
    "I1_thermal_kcl": (("comparison", "Tw_model_C"), ("comparison", "Tw_exact", "model_C")),
    "I3_multipoint_consistency": (("points", 1, "loss_basis", "Rsa", "denominator_exact_W"),),
    "C1c_back_emf": (("comparison", "reference"), ("comparison", "threshold"),
                    ("comparison", "high_precision_approximation", "reference")),
    "C3a_mech_power": (("comparison", "reference"), ("comparison", "threshold"),
                       ("comparison", "high_precision_approximation", "reference")),
}


def _complete_extended_observations(cases, observation_contract):
    if tuple(len(case["expected"]["values"]) for case in cases) != _EXTENDED_VALUE_COUNTS:
        return False
    for case in cases:
        expected = case["expected"]
        paths = [path for path, _, _, _ in observation_contract(case)]
        if len(paths) != len(set(paths)):
            return False
        numbers = {(value["check"], tuple(value["path"])) for value in expected["values"]}
        for check, paths in _CRITICAL_VALUE_PATHS.items():
            if expected["checks"].get(check, {}).get("executed") is True:
                if any((check, path) not in numbers for path in paths):
                    return False
    return True


def _legacy_scenarios():
    try:
        scenarios = [(title, check, tuple(examples)) for title, check, examples in groups()]
        order = tuple((title, check, tuple(example.name for example in examples))
                      for title, check, examples in scenarios)
    except (TypeError, ValueError, AttributeError):
        return None
    return scenarios if order == _LEGACY_CASE_ORDER else None


def main():
    cases = _legacy_scenarios()
    if cases is None:
        print("算例清单不符 · legacy_inventory_mismatch")
        return 1
    completed = scenarios = different = errors = 0
    for title, check, examples in cases:
        print(f"\n[{title}] {check}")
        before = errors
        for example in examples:
            scenarios += 1
            try:
                different += evaluate(scenarios, check, example)
            except Exception:
                print(f"  执行错误：{example.name}")
                errors += 1
        completed += errors == before
    print(f"\n汇总：{completed}/6 组完成；{scenarios} 个情景，{different} 个存在差异，{errors} 个执行错误")
    return int(bool(errors or different))


def _flux_numbers():
    # 24 × 0.933 × 0.47 mWb = 10.52424 mWb，比较记录按 Wb。
    return {
        "comparison.reported": Number("0.01052424", "Wb"),
        "comparison.reference": Number("0.01052424", "Wb"),
        "comparison.relative_error": Number("0", "1"),
        "comparison.threshold": Number("0.025", "1", "0"),
        "rel_error": Number("0", "1", "0.000005"),
        "lambda_calc_mWb": Number("10.5242", "mWb", "0.00005"),
        "lambda_reported_mWb": Number("10.5242", "mWb", "0.00005"),
    }


def _kt_numbers(peak):
    # 峰值 1.5 × 5 × 0.010，RMS 再乘 √2；误标时相对峰值偏离 √2−1。
    return {
        "comparison.reported": Number("0.10606601717798213", "N·m/A"),
        "comparison.reference": Number("0.075" if peak else "0.10606601717798213", "N·m/A"),
        "comparison.alternate": Number("0.10606601717798213" if peak else "0.075", "N·m/A"),
        "comparison.relative_error": Number("0.41421356237309505" if peak else "0", "1"),
        "comparison.alternate_relative_error": Number("0" if peak else "0.41421356237309505", "1"),
        "comparison.threshold": Number("0.025", "1", "0"),
        "Kt_peak_theory_mNm_per_A": Number("75.000", "mN·m/A", "0.0005"),
        "Kt_rms_theory_mNm_per_A": Number("106.066", "mN·m/A", "0.0005"),
        "Kt_reported_mNm_per_A": Number("106.066", "mN·m/A", "0.0005"),
        "rel_error": Number("0.41421" if peak else "0", "1", "0.000005"),
    }


def _turn_numbers(selected):
    # 32 mΩ × 6/8，或再乘 6/8；两个参考值均保留。
    return {
        "comparison.reported": Number("0.018" if selected else "0.024", "Ω"),
        "comparison.reference_linear": Number("0.024", "Ω"),
        "comparison.reference_quadratic": Number("0.018", "Ω"),
        "comparison.relative_error_linear": Number("0.25" if selected else "0", "1"),
        "comparison.relative_error_quadratic": Number("0" if selected else "0.33333333333333333", "1"),
        "comparison.threshold": Number("0.04", "1", "0"),
        "R_fixed_wire_Ohm": Number("0.024", "Ω", "0.000005"),
        "R_fixed_total_copper_Ohm": Number("0.018", "Ω", "0.000005"),
        "R_quadratic_theory_Ohm": Number("0.018", "Ω", "0.000005"),
        "R_reported_Ohm": Number("0.018" if selected else "0.024", "Ω", "0.000005"),
        "rel_error_linear": Number("0.25" if selected else "0", "1", "0.000005"),
        "rel_error_quadratic": Number("0" if selected else "0.33333", "1", "0.000005"),
        "turns_ratio": Number("0.75", "1"),
    }


def _efficiency_numbers():
    # 300/330 × 100%，误用出力作分母的参照为 (300−30)/300 × 100%。
    return {
        "comparison.reported": Number("90.909090909090909", "%"),
        "comparison.reference": Number("90.909090909090909", "%"),
        "comparison.alternate": Number("90", "%"),
        "comparison.difference": Number("0", "百分点"),
        "comparison.alternate_difference": Number("0.909090909090909", "百分点"),
        "comparison.threshold": Number("0.08", "百分点", "0"),
        "eta_input_denom_pct": Number("90.909", "%", "0.0005"),
        "eta_output_denom_pct": Number("90.000", "%", "0.0005"),
        "eta_reported_pct": Number("90.909", "%", "0.0005"),
        "diff_from_true_pp": Number("0", "百分点", "0.00005"),
        "P_out_W": Number("300", "W", "0"),
        "P_loss_W": Number("30", "W", "0"),
    }


def _bus_checks(example):
    # 空载 √3 × (2π × 150) × 0.0148 V；比母线 24 V。
    with localcontext(Context(prec=70)):
        pi = Decimal("3.141592653589793238462643383279502884197169399375105820974944592307816406286")
        reference = Decimal(3).sqrt() * 2 * pi * 150 * Decimal("0.0148")
        reported = Decimal(str(example.params["E_line_pk"]["value"]))
        residual = abs(reported - reference) / reference
    return (
        Check("C1d_bus_voltage_margin", True, findings=("C1_bus_voltage_tight",), anomaly=False,
              numbers={"comparison.reported": Number("24.15980753159978", "V"),
                       "comparison.reference": Number("24", "V"),
                       "comparison.utilization": Number("1.006658647149991", "1"),
                       "comparison.threshold": Number("0.88", "1", "0"),
                       "E_line_pk_V": Number("24.160", "V", "0.0005"),
                       "U_bus_V": Number("24", "V", "0"),
                       "voltage_utilization": Number("1.0067", "1", "0.00005")},
              fields={"voltage_basis": "open_circuit_line_peak_over_dc_bus",
                      "loaded_feasibility_checked": False,
                      "comparison.operator": ">=", "comparison.at_or_above_threshold": True}),
        Check("C1c_back_emf", True, anomaly=False,
              numbers={"comparison.reported": Number("24.15980753159978", "V"),
                       "comparison.reference": Number("24.15980753159978", "V"),
                       "comparison.relative_error": Number("0", "1"),
                       "comparison.threshold": Number("0.05", "1", "0"),
                       "comparison.high_precision_approximation.reference":
                           Number(str(reference), "V", "1e-47", projects_to="comparison.reference"),
                       "comparison.high_precision_approximation.relative_error":
                           Number(str(residual), "1", "1e-64", projects_to="comparison.relative_error"),
                       "E_line_pk_calc_V": Number("24.160", "V", "0.0005"),
                       "E_line_pk_reported_V": Number("24.160", "V", "0.0005"),
                       "n_rpm": Number("1800", "rpm", "0"),
                       "rel_error": Number("0", "1", "0.000005")},
              fields={"comparison.operator": ">", "comparison.exceeds_threshold": False}),
    )


def _slot_numbers():
    # 40/99 与 40/100 分别计算，再各自与申报的 0.4 作差。
    return {
        "comparison.reported": Number("0.4", "1"),
        "comparison.references.net_cu_over_envelope": Number("0.40404040404040404", "1"),
        "comparison.references.net_cu_over_slot": Number("0.4", "1"),
        "comparison.differences.net_cu_over_envelope": Number("0.00404040404040404", "1"),
        "comparison.differences.net_cu_over_slot": Number("0", "1"),
        "comparison.threshold": Number("0.015", "1", "0"),
        "K_f_reported": Number("0.4000", "1", "0.00005"),
        "computed_definitions.net_cu_over_envelope": Number("0.4040", "1", "0.00005"),
        "computed_definitions.net_cu_over_slot": Number("0.4000", "1", "0.00005"),
    }


def _independent_expectation(check, example):
    # 验证数值的绝对误差只覆盖算例手算及原回执的显示精度。
    block, review = example.expected_block, example.review
    issues = [("WARN", "V4_untagged", (name,)) for name in ("Pcu", "Pfe", "Ta")]
    issues.extend(("WARN", "V4_untagged", (name,)) for name, data in example.params.items()
                  if not data["palette"])
    hand_only = {}
    if example.should_run and check == "C1a_flux_linkage":
        checks = (Check(check, True, anomaly=False, numbers=_flux_numbers(),
                        fields={"comparison.operator": ">", "comparison.exceeds_threshold": False,
                                "turns_basis": "N_series"}),)
    elif example.should_run and check == "C1b_kt_flux":
        peak = bool(block)
        if peak:
            issues.append(("BLOCK", block, ("Kt", "lambda_pm")))
        checks = (Check(check, True, findings=(block,) if peak else (), anomaly=peak, numbers=_kt_numbers(peak),
                        fields={"declared_current_basis": "peak" if peak else "rms",
                                "comparison.operator": ">", "comparison.exceeds_threshold": peak,
                                "comparison.alternate_within_threshold": peak}),)
    elif check == "C2b_turn_scaling_R":
        selected = example.should_run
        if review:
            issues.append(("REVIEW", review, ("R_phase", "R_ref")))
        model = "fixed_total_copper" if selected else None
        checks = (Check(check, selected, missing=example.missing, findings=(review,) if review else (),
                        anomaly=False if selected else None, numbers=_turn_numbers(selected),
                        fields={"selected_model": model, "declared_model": model, "comparison.operator": ">",
                                "reference_basis.R_phase_path": "params.R_phase",
                                "reference_basis.R_ref_path": "params.R_ref",
                                "reference_basis.temperature_bases_match": None}),)
    elif example.should_run and check == "C3b_efficiency_closure":
        checks = (Check(check, True, anomaly=False, numbers=_efficiency_numbers(),
                        fields={"comparison.operator": ">", "comparison.exceeds_threshold": False,
                                "comparison.alternate_within_threshold": False}),)
    elif check == "C1d_bus_voltage_margin":
        issues.append(("REVIEW", review, ("E_line_pk", "U_bus")))
        checks = _bus_checks(example)
        hand_only = {"loaded_line_peak_V": {
            "expected": "23.2956", "expected_unit": "V", "actual": None, "actual_unit": None,
            "method": "以稳态 dq 方程求 vd、vq，线峰值为 √3·hypot(vd,vq)",
            "scope": "测试的电流、电感和理想 SVPWM 假设，产品未执行带载可行性核对",
        }}
    elif example.should_run and check == "C2c_slot_fill_factor":
        note = "C2_slot_fill_basis_note"
        issues.append(("INFO", note, ("K_f",)))
        checks = (Check(check, True, findings=(note,), anomaly=False, numbers=_slot_numbers(),
                        fields={"comparison.match_operator": "<=", "declared_definition": None,
                                "matched_definition": None,
                                "matched_definitions": ["net_cu_over_envelope", "net_cu_over_slot"]}),)
    else:
        # 对未审情景保留有意义的空测量位，缺证不会借手算补填。
        reference, unit, residual, residual_unit = {
            "C1a_flux_linkage": ("reference", "Wb", "relative_error", "1"),
            "C1b_kt_flux": ("reference", "N·m/A", "relative_error", "1"),
            "C3b_efficiency_closure": ("reference", "%", "difference", "百分点"),
            "C2c_slot_fill_factor": ("references.net_cu_over_slot", "1", "differences.net_cu_over_slot", "1"),
        }[check]
        checks = (Check(check, False, missing=example.missing, has_receipt=False,
                        numbers={f"comparison.{reference}": Number(None, unit),
                                 f"comparison.{residual}": Number(None, residual_unit),
                                 "comparison.threshold": Number(None, residual_unit)}),)
    if block:
        return Expectation("AUDIT_BLOCKED", (f"input_blocked: {block}",), "BLOCK", (block,), checks, tuple(issues))
    if review:
        return Expectation("AUDIT_REVIEW", (review,), "INCOMPLETE", (review, "purpose_unspecified"),
                           checks, tuple(issues), hand_only)
    return Expectation("AUDIT_PASS", (), "INCOMPLETE", ("purpose_unspecified",), checks, tuple(issues))


def _legacy_report():
    scenarios = _legacy_scenarios()
    if scenarios is None:
        return _inventory_error("legacy_inventory_mismatch")
    return build_report(scenarios, run_scenario, _independent_expectation, input_document=_scenario_document)


def main_json():
    document = _legacy_report()
    print(json.dumps(document, ensure_ascii=False, allow_nan=False, indent=2))
    return _report_exit(document)


def _report_exit(document):
    summary = document["summary"]
    return int(bool(summary["errors"] or summary["differences"]))


def _inventory_error(code):
    return {"schema_version": 1, "cases": [], "suite_errors": [code],
            "summary": {"groups": 0, "completed_groups": 0, "scenarios": 0, "differences": 0, "errors": 1}}


def run_extended_case(case):
    """只用本案声明输入和插件配置运行正式审计。"""
    candidate = parse_case_doc(case["document"], "synthetic-extended-formula")
    if candidate.contract_errors:
        raise ValueError("扩展算例输入无效")
    # 与归档读回的 JSON 容器类型一致，避免把元组/List 差异误看成回执冲突。
    report = audit(candidate, plugins=case["plugins"], purpose=case["purpose"])
    return json.loads(json.dumps(report, allow_nan=False))


def _extended_report():
    try:
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            from formula_chain_cases import extended_groups, observation_contract, observe_case

            suite = [{**group, "cases": tuple(group["cases"])} for group in extended_groups()]
        inventory = tuple((group["id"], tuple(case["id"] for case in group["cases"])) for group in suite)
        planned = [case for group in suite for case in group["cases"]]
        if (inventory != _EXTENDED_CASE_ORDER or any(
                case["document"]["case_id"] != case["id"] for case in planned)
                or not _complete_extended_observations(planned, observation_contract)):
            return _inventory_error("extended_inventory_mismatch")
    except Exception:
        return _inventory_error("extended_inventory_mismatch")

    rows = []
    errors = differences = completed = 0
    for group in suite:
        errors_before = errors
        for case in group["cases"]:
            row = {"id": case["id"], "group": group["title"], "group_id": group["id"],
                   "case": case.get("title", case["id"]), "target_checks": [], "parameters": None, "hand_check": []}
            try:
                row.update(target_checks=list(case["expected"]["checks"]),
                           parameters=deepcopy(case["document"]["params"]), hand_check=list(case["calculation"]))
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    actual = run_extended_case(deepcopy(case))
                    observed = observe_case(case, actual)
                    result = compare_extended_report(case, actual, group["id"], observed)
                json.dumps(result, allow_nan=False)
            except Exception:
                row.update(verification="execution_error", error="scenario_execution_error",
                           differences=[], checks=None, observations=None, legacy=None, engineering=None,
                           coverage=None, input_records=None)
                errors += 1
            else:
                row.update(result)
                differences += bool(result["differences"])
            rows.append(row)
        completed += errors_before == errors
    if [row["id"] for row in rows] != [case["id"] for case in planned]:
        return _inventory_error("extended_inventory_mismatch")
    return {"schema_version": 1, "cases": rows,
            "summary": {"groups": len(suite), "completed_groups": completed, "scenarios": len(rows),
                        "differences": differences, "errors": errors}}


def _extended_text(document):
    previous_group = None
    for case in document["cases"]:
        if case["group"] != previous_group:
            yield f"\n[{case['group']}]"
            previous_group = case["group"]
        yield f"  {case['id']} · {case['case']}"
        notes = case["hand_check"] if isinstance(case["hand_check"], list) else [case["input_basis"], case["hand_check"]]
        yield "    手算与口径 · " + "；".join(notes)
        if case["verification"] == "execution_error":
            yield "    执行错误 · 未取得可核对回执"
            continue
        old, engineering = case["legacy"]["actual"], case["engineering"]["actual"]
        yield f"    旧状态 {old['status']} · 工程状态 {engineering['status']}"
        for check in case["checks"]:
            if "numbers" in check:
                values = [(path, value["expected"], value["actual"], value["expected_unit"])
                          for path, value in check["numbers"].items() if value["expected"] is not None]
                status = check["status"]["actual"]
            else:
                values = [(".".join(map(str, value["path"][4:])), value["expected"], value["actual"], value["unit"])
                          for value in case["observations"] if value["unit"] is not None and
                          value["path"][:3] == ["engineering_audit", "checks", check["check"]]]
                status = check["actual"]["status"]
            yield f"    {check['check']} · {status}"
            if values:
                yield "      " + "；".join(f"{path} 手算 {want} / 回执 {actual}（预期口径 {unit}）"
                                          for path, want, actual, unit in values)
        yield "    对照 · " + ("；".join(case["differences"]) if case["differences"] else "符合预期")
    for error in document.get("suite_errors", []):
        yield f"算例清单不符 · {error}"
    summary = document["summary"]
    yield (f"\n汇总：{summary['completed_groups']}/{summary['groups']} 组完成；{summary['scenarios']} 个情景，"
           f"{summary['differences']} 个存在差异，{summary['errors']} 个执行错误")


def main_extended(*, json_output=False):
    legacy, extended = _legacy_report(), _extended_report()
    partitions = {"legacy": legacy["summary"], "extended": extended["summary"]}
    summary = {key: partitions["legacy"][key] + partitions["extended"][key] for key in legacy["summary"]}
    summary["partitions"] = partitions
    document = {"schema_version": 1, "cases": [*legacy["cases"], *extended["cases"]], "summary": summary}
    suite_errors = legacy.get("suite_errors", []) + extended.get("suite_errors", [])
    if suite_errors:
        document["suite_errors"] = suite_errors
    print(json.dumps(document, ensure_ascii=False, allow_nan=False, indent=2) if json_output
          else "\n".join(_extended_text(document)))
    return _report_exit(document)


if __name__ == "__main__":
    from argparse import ArgumentParser

    parser = ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--json", action="store_true", help="输出包含数值对照的 JSON 验证报告")
    parser.add_argument("--extended", action="store_true", help="核对原六组与新增三组复合算例")
    options = parser.parse_args()
    if options.extended:
        raise SystemExit(main_extended(json_output=options.json))
    raise SystemExit(main_json() if options.json else main())

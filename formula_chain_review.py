"""用合成输入只读复现 MDCA 的六组计算链对照。"""
import math
import sys
from dataclasses import dataclass

sys.dont_write_bytecode = True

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


def run_scenario(case_id, parameters):
    params = {"Pcu": param(13.6, "W"), "Pfe": param(5.33, "W"), "Ta": param(25, "C")}
    params.update(parameters)
    raw = {"schema": "1.0", "case_id": case_id, "source_type": "human",
           "params": params, "limits": {"Tw_max": 155, "temperature_type": "mean"}}
    case = parse_case_doc(raw, "synthetic-formula-review")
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


def main():
    completed = scenarios = different = errors = 0
    for title, check, examples in groups():
        print(f"\n[{title}] {check}")
        before = errors
        for example in examples:
            scenarios += 1
            try:
                different += evaluate(scenarios, check, example)
            except Exception as exc:
                print(f"  执行错误：{example.name}：{type(exc).__name__}: {exc}")
                errors += 1
        completed += errors == before
    print(f"\n汇总：{completed}/6 组完成；{scenarios} 个情景，{different} 个存在差异，{errors} 个执行错误")
    return int(bool(errors or different))


if __name__ == "__main__":
    raise SystemExit(main())

"""扩展公式链的合成输入、独立手算和只读对照，仅使用 Python 标准库。"""

from copy import deepcopy
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
from fractions import Fraction
from math import isclose, sqrt, tau
import re


_C1C = "C1c_back_emf"
_C2A = "C2a_copper_loss_ohm"
_C3A = "C3a_mech_power"
_C3B = "C3b_efficiency_closure"
_I1 = "I1_thermal_kcl"
_I2 = "I2_implied_resistance"
_I3 = "I3_multipoint_consistency"
_I4 = "I4_topology_reduction"
_PASS = "required_checks_executed_without_anomaly"
_ALPHA = Fraction(1, 250)
_AMBIENT = Fraction(311, 10)
_WINDING = 45
_STATOR = Fraction(417, 10)


def _param(value, unit, **palette):
    return {"value": value, "unit": unit, "verified": True, "palette": palette}


def _thermal_input(*, reference=3, stator=True):
    params = {
        "I_rms": _param(2, "A", current_basis="rms"),
        "R_phase": _param(0.25, "Ohm", temp_basis="20C"),
        "Pcu": _param(reference, "W", temp_basis="20C"),
        "Pfe": _param(2, "W"), "Ta": _param(float(_AMBIENT), "C"),
        "Tref": _param(20, "C"), "alpha": _param(float(_ALPHA), "1/K"),
        "Rws": _param(1, "K/W"), "Rsa": _param(2, "K/W"),
    }
    reported = {"Tw": _param(_WINDING, "C", temp_basis="mean")}
    if stator:
        reported["Ts"] = float(_STATOR)
    return {"schema": "1.0", "source_type": "human", "params": params, "reported": reported,
            "limits": {"Tw_max": 100, "temperature_type": "mean"},
            "calibration": {"source_type": "simulation_hifi", "delta_cal_K": 0}}


def _execution(status="EXECUTED", reason=None, *, missing=(), rejected=None, findings=(), nodes=None, anomaly=False):
    executed = status in ("EXECUTED", "PARTIAL")
    fields = {"status": status, "executed": executed, "reason": reason, "anomaly": anomaly if executed else None,
              "missing_fields": sorted(missing), "rejected_fields": rejected or {},
              "finding_codes": sorted(findings)}
    if status == "SKIPPED":
        fields["evidence"] = None
    if nodes:
        fields["nodes"] = nodes
    return fields


def _value(check, path, expected, unit=None, *, abs_tol=None):
    return {"check": check, "path": list(path), "expected": expected, "unit": unit, "abs_tol": abs_tol}


def _case(case_id, title, document, calculation, engineering, legacy, reasons, checks, values,
          *, plugins=(), legacy_reasons=()):
    return {"id": case_id, "title": title, "document": {"case_id": case_id, **document},
            "purpose": "thermal", "plugins": list(plugins), "calculation": list(calculation),
            "expected": {"engineering_status": engineering, "legacy_status": legacy,
                         "status_reasons": sorted(reasons), "legacy_reasons": sorted(legacy_reasons),
                         "checks": deepcopy(checks), "values": deepcopy(list(values))}}


def _copper_values(loss):
    reference = 3 * 2**2 * Fraction(1, 4)
    return [
        _value(_C2A, ("current_input", "path"), "params.I_rms"),
        _value(_C2A, ("current_input", "rms_squared_exact_A2"), str(2**2), "A²"),
        _value(_C2A, ("comparison", "reference"), float(reference), "W"),
        _value(_C2A, ("comparison", "relative_error"), float(abs(loss - reference) / reference), "1"),
        _value(_C2A, ("comparison", "reported"), float(loss), "W"),
        _value(_C2A, ("comparison", "threshold"), 0.03, "1"),
        _value(_C2A, ("comparison", "operator"), ">"),
        _value(_C2A, ("comparison", "exceeds_threshold"), abs(loss - reference) / reference > Fraction(3, 100)),
    ]


def _thermal_values(reference_loss, *, stator=True):
    gain = 3 * _ALPHA * reference_loss
    # 由两个热阻两端的温差消元。I2 另按申报 Tw 计算铜耗。
    model = 20 + (_AMBIENT - 20 + 2 * 2 + 3 * reference_loss) / (1 - gain)
    hot = reference_loss * (1 + _ALPHA * (_WINDING - 20))
    total = hot + 2
    values = [
        _value(_I1, ("comparison", "gain_exact"), str(gain), "1"),
        _value(_I1, ("comparison", "Tw_model_C"), float(model), "°C"),
        _value(_I1, ("comparison", "Tw_residual_K"), float(_WINDING - model), "K"),
        _value(_I1, ("comparison", "Tw_limit_K"), 0.5, "K"),
        _value(_I1, ("comparison", "Tw_exceeded"), abs(_WINDING - model) > Fraction(1, 2)),
        _value(_I1, ("comparison", "Tw_exact", "model_C"), str(model), "°C"),
        _value(_I1, ("comparison", "Tw_exact", "residual_K"), str(_WINDING - model), "K"),
        _value(_I2, ("comparison", "exact", "Pcu_W"), str(hot), "W"),
        _value(_I2, ("comparison", "exact", "total_loss_W"), str(total), "W"),
        _value(_I2, ("comparison", "Pcu_W"), float(hot), "W"),
        _value(_I2, ("comparison", "total_loss_W"), float(total), "W"),
        # 零阈值分别用于温升与两项功率；各量保留自己的单位。
        _value(_I2, ("comparison", "threshold"), 0.0),
        _value(_I2, ("comparison", "operator"), "<="),
        _value(_I2, ("comparison", "nonpositive", "rise_K"), _WINDING - _AMBIENT <= 0),
        _value(_I2, ("comparison", "nonpositive", "Pcu_W"), hot <= 0),
        _value(_I2, ("comparison", "nonpositive", "total_loss_W"), total <= 0),
    ]
    if stator:
        values.extend((
            _value(_I2, ("comparison", "exact", "Rws"), str((_WINDING - _STATOR) / hot), "K/W"),
            _value(_I2, ("comparison", "exact", "Rsa"), str((_STATOR - _AMBIENT) / total), "K/W"),
            _value(_I2, ("comparison", "Rws"), float((_WINDING - _STATOR) / hot), "K/W"),
            _value(_I2, ("comparison", "Rsa"), float((_STATOR - _AMBIENT) / total), "K/W"),
        ))
    return values


def _thermal_cases():
    node_gap = "required_nodes_not_executed"
    tw_done = {"status": "EXECUTED", "reason": None, "source_paths": ["reported.Tw"]}
    ts_unchecked = {"status": "SKIPPED", "reason": "stator_comparison_tolerance_not_approved",
                    "source_paths": ["reported.Ts"]}
    partial = {"reason": "thermal_nodes_unreviewed", "nodes": {"Tw": tw_done, "Ts": ts_unchecked}}
    good_notes = (
        "20 °C 参考铜耗为 3×2²×0.25=3 W。45 °C 时为 3×[1+0.004×(45−20)]=3.3 W。",
        "Ta+2×(3.3+2)=41.7 °C。再加 1×3.3 得 45 °C。I2 用声明的 Ts 分拆，I1 的 Ts 残差仍未审。",
    )
    yield _case("SYN-X523-01", "参考铜耗与热网络闭合", _thermal_input(), good_notes,
                "INCOMPLETE", "POINT_PASS", (node_gap,),
                {_C2A: _execution(), _I1: _execution("PARTIAL", **partial), _I2: _execution()},
                _copper_values(3) + _thermal_values(3), plugins=("thermal",))

    hot_as_cold = Fraction(33, 10)
    yield _case("SYN-X523-02", "热铜耗误填参考铜耗", _thermal_input(reference=float(hot_as_cold)),
                ("合成申报温度和电阻沿用第一案的数值。把 3.3 W 标为参考铜耗，比 3 W 的电阻参照高 10%。",
                 "以 3.3 W 消元得 Tw=20+25/(1−0.0396)=110520/2401 °C。以申报的 45 °C 反推时铜耗为 3.63 W。"),
                "BLOCK", "POINT_PASS", ("C2_copper_loss_mismatch", "I1_kcl_violation"),
                {_C2A: _execution(findings=("C2_copper_loss_mismatch",), anomaly=True),
                 _I1: _execution("PARTIAL", findings=("I1_kcl_violation",), anomaly=True, **partial), _I2: _execution()},
                _copper_values(hot_as_cold) + _thermal_values(hot_as_cold), plugins=("thermal",))

    wrong_unit = _thermal_input()
    wrong_unit["params"]["I_rms"]["unit"] = "V"
    yield _case("SYN-X523-03", "电流单位错误，独立热反推仍执行", wrong_unit,
                ("电流不能按 A 代入 3I²R。I1 与 I2 仍读取独立声明的 3 W 参考铜耗，手算同第一案。",
                 "旧热插件判定因输入拒收停下。已执行的独立核对仍保留。"),
                "BLOCK", "AUDIT_BLOCKED", ("V1_unit",),
                {_C2A: _execution("SKIPPED", "dependency_rejected", rejected={"I_rms": ["invalid_unit"]}),
                 _I1: _execution("PARTIAL", **partial), _I2: _execution()},
                _thermal_values(3), plugins=("thermal",), legacy_reasons=("input_blocked: V1_unit",))

    no_winding = _thermal_input()
    del no_winding["reported"]["Tw"]
    yield _case("SYN-X523-04", "缺绕组申报温度", no_winding,
                ("3×2²×0.25=3 W 仍可核对。缺独立 Tw，I1 无绕组残差，I2 缺温升和热态铜耗计算所需的温度。",
                 "插件点值通过仅说明其自身模型，两个必审核对仍缺证据。"),
                "INCOMPLETE", "POINT_PASS", ("required_checks_not_executed", node_gap),
                {_C2A: _execution(),
                 _C1C: _execution("SKIPPED", "missing_fields", missing=("lambda_pm", "n_rpm", "p", "E_line_pk")),
                 _I1: _execution("SKIPPED", "missing_fields", missing=("Tw",), nodes={"Ts": ts_unchecked}),
                 _I2: _execution("SKIPPED", "missing_fields", missing=("Tw",))},
                _copper_values(3), plugins=("thermal",))


def _relative_values(check, reference, reported, accurate_reference, unit, threshold):
    with localcontext(Context(prec=70, rounding=ROUND_HALF_EVEN)):
        residual = abs(Decimal(str(reported)) - accurate_reference) / accurate_reference
    return [
        _value(check, ("comparison", "reference"), reference, unit, abs_tol=1e-12),
        _value(check, ("comparison", "reported"), reported, unit, abs_tol=1e-12),
        _value(check, ("comparison", "relative_error"), float(residual), "1", abs_tol=1e-28),
        _value(check, ("comparison", "threshold"), threshold, "1"),
        _value(check, ("comparison", "operator"), ">"),
        _value(check, ("comparison", "exceeds_threshold"), False),
        _value(check, ("comparison", "high_precision_approximation", "reference"),
               str(accurate_reference), unit, abs_tol="1e-47"),
        _value(check, ("comparison", "high_precision_approximation", "relative_error"),
               str(residual), "1", abs_tol="1e-62"),
    ]


def _shaft_cases():
    torque, rpm, system_loss = 1, 60, 6
    omega = tau * (rpm / 60)
    power = torque * omega
    pole_pairs, phase_flux_mwb = 2, 125
    emf = sqrt(3) * pole_pairs * omega * (phase_flux_mwb / 1000)
    with localcontext(Context(prec=70, rounding=ROUND_HALF_EVEN)):
        pi = Decimal("3.141592653589793238462643383279502884197169399375105820974944592307816406286")
        exact_omega = 2 * pi * rpm / 60
        power_high = torque * exact_omega
        emf_high = Decimal(3).sqrt() * pole_pairs * exact_omega * Decimal(phase_flux_mwb) / 1000
    correct_efficiency = 100 * power / (power + system_loss)
    wrong_efficiency = 100 * (power - system_loss) / power
    volts = _relative_values(_C1C, emf, emf, emf_high, "V", 0.05)
    watts = _relative_values(_C3A, power, power, power_high, "W", 0.015)
    efficiency = [
        _value(_C3B, ("comparison", "reference"), correct_efficiency, "%", abs_tol=1e-12),
        _value(_C3B, ("comparison", "alternate"), wrong_efficiency, "%", abs_tol=1e-12),
        _value(_C3B, ("comparison", "threshold"), 0.08, "百分点"),
        _value(_C3B, ("comparison", "operator"), ">"),
    ]

    def efficiency_outcome(wrong):
        return [
            _value(_C3B, ("comparison", "reported"), wrong_efficiency if wrong else correct_efficiency, "%",
                   abs_tol=1e-12),
            _value(_C3B, ("comparison", "exceeds_threshold"), wrong),
            _value(_C3B, ("comparison", "alternate_within_threshold"), wrong),
        ]
    emf_notes = (
        "合成磁链 125 mWb、2 极对、60 rpm 对应的空载线峰值为 √3×2×2π×0.125≈2.7207 V。",
        "纯 q 轴、忽略磁阻转矩的理想关系给出 2 A RMS 下约 1.06066 N·m，手算为 1.5×2×0.125×2√2。",
        "这些口径用于同组软件分项对照。电磁转矩能力、机械损耗和整机可实现性均未核对。",
    )
    notes = ("1 N·m×2π×60/60=2π W。系统总损耗独立声明为 6 W，效率分母为 2π+6 W。", *emf_notes)
    def with_shaft():
        doc = _thermal_input(stator=False)
        doc["params"].update(T_out=_param(torque, "N.m"), n_rpm=_param(rpm, "rpm"), P_out=_param(power, "W"),
                             P_loss=_param(system_loss, "W"), eta=_param(correct_efficiency, "%"),
                             p=_param(pole_pairs, "1"), lambda_pm=_param(phase_flux_mwb, "mWb"),
                             E_line_pk=_param(emf, "V"))
        return doc

    yield _case("SYN-X523-05", "轴功率与系统总损耗闭合", with_shaft(), notes, "PASS", "AUDIT_PASS", (_PASS,),
                {_C1C: _execution(), _C3A: _execution(), _C3B: _execution(), _I1: _execution()},
                volts + watts + efficiency + efficiency_outcome(False) + _thermal_values(3, stator=False))

    wrong = with_shaft()
    wrong["params"]["eta"]["value"] = wrong_efficiency
    yield _case("SYN-X523-06", "效率误用输出功率作分母", wrong,
                (*notes, "误式 100×(2π−6)/(2π)≈4.507%，真式约 51.153%，相差约 46.646 个百分点。"),
                "BLOCK", "POINT_PASS", ("C3_efficiency_denom_bug",),
                {_C1C: _execution(), _C3A: _execution(),
                 _C3B: _execution(findings=("C3_efficiency_denom_bug",), anomaly=True)},
                volts + watts + efficiency + efficiency_outcome(True) + [
                    _value(_C3B, ("comparison", "difference"), correct_efficiency - wrong_efficiency, "百分点",
                           abs_tol=1e-12)], plugins=("thermal",))

    no_total = with_shaft()
    del no_total["params"]["P_loss"]
    yield _case("SYN-X523-07", "缺系统总损耗，效率未审", no_total,
                ("轴端功率仍为 2π W。缺系统总损耗时，铜损和铁损仍只作为独立分项。", *emf_notes),
                "PASS", "AUDIT_PASS", (_PASS,),
                {_C1C: _execution(), _C3A: _execution(), _C3B: _execution("SKIPPED", "missing_fields", missing=("P_loss",))},
                volts + watts)

    wrong_torque = with_shaft()
    wrong_torque["params"]["T_out"]["unit"] = "W"
    yield _case("SYN-X523-08", "转矩单位错误只停轴功率复核", wrong_torque,
                ("W 不能代入 T·ω。C3b 仍可读取申报的 P_out=2π W 和系统总损耗 6 W。", *emf_notes),
                "BLOCK", "AUDIT_BLOCKED", ("V1_unit",),
                {_C1C: _execution(), _C3A: _execution("SKIPPED", "dependency_rejected", rejected={"T_out": ["invalid_unit"]}),
                 _C3B: _execution()}, volts + efficiency + efficiency_outcome(False), legacy_reasons=("input_blocked: V1_unit",))


def _network_cases():
    def network():
        doc = _thermal_input(stator=False)
        doc["operating_points"] = [{"Ta": 20, "Ts": 30, "Tw": 33, "Pcu": 3, "Ptot": 5},
                                   {"Ta": 21, "Ts": 37, "Tw": 41, "Pcu": 4, "Pfe": 4, "Ptot": None}]
        doc["topology_spec"] = {"Req_w": 1, "Req_sr": 3, "Rfc": 6, "claimed_Rsa": 2, "Rew_a": 3}
        return doc

    def node_values(second_rise):
        # 沿用两个独立测温的 ±1 K 和功率 ±2%，用相反端点给出热阻范围。
        intervals = [(Fraction(rise - 2) / (power * Fraction(102, 100)),
                      Fraction(rise + 2) / (power * Fraction(98, 100)))
                     for rise, power in ((10, 5), (second_rise, 8))]
        low = max(pair[0] for pair in intervals)
        high = min(pair[1] for pair in intervals)
        return [
            _value(_I3, ("checks_run",), ["nodes"]),
            _value(_I3, ("bounds_assumed", "delta_T_K"), 1, "K"),
            _value(_I3, ("bounds_assumed", "rel_P_unc"), 0.02, "1"),
            _value(_I3, ("points", 0, "Rws_KpW"), 3 / 3, "K/W"),
            _value(_I3, ("points", 0, "Rsa_KpW"), 10 / 5, "K/W"),
            _value(_I3, ("points", 0, "loss_basis", "Rsa", "denominator_exact_W"), "5", "W"),
            _value(_I3, ("points", 0, "loss_basis", "Rsa", "inputs", 0, "path"), "operating_points[0].Ptot"),
            _value(_I3, ("points", 1, "Rws_KpW"), 4 / 4, "K/W"),
            _value(_I3, ("points", 1, "Rsa_KpW"), second_rise / 8, "K/W"),
            _value(_I3, ("points", 1, "loss_basis", "Rsa", "source"), "components"),
            _value(_I3, ("points", 1, "loss_basis", "Rsa", "denominator_exact_W"), str(4 + 4), "W"),
            _value(_I3, ("Rws_summary", "set_intersection_non_empty"), True),
            _value(_I3, ("Rsa_summary", "intersection_bounds_exact"), [str(low), str(high)], "K/W"),
            _value(_I3, ("Rsa_summary", "set_intersection_non_empty"), low <= high),
            _value(_I3, ("Rsa_summary", "spearman_comparison", "unavailable_reason"), "insufficient_points"),
        ]

    rsa = 1 / (Fraction(1, 3) + Fraction(1, 6))
    moving = 1 + rsa
    topology_values = [
        _value(_I4, ("comparison", "Rsa_parallel_exact_KpW"), str(rsa), "K/W"),
        _value(_I4, ("comparison", "Rsa_KpW", "threshold"), 0.005, "K/W"),
        _value(_I4, ("comparison", "Rsa_KpW", "operator"), ">"),
        _value(_I4, ("Req_dc_standstill_KpW",), 1 + 3, "K/W"),
        _value(_I4, ("Req_ac_rotating_KpW",), float(moving), "K/W"),
        _value(_I4, ("Req_total_with_endwinding_parallel_KpW",), float(1 / (1 / moving + Fraction(1, 3))), "K/W"),
    ]
    notes = ("逐点热阻为 (Tw−Ts)/Pcu、(Ts−Ta)/Ptot。第一点总耗 5 W，第二点以 4+4=8 W 回退。",
             "定子到环境的 3∥6=2 K/W，串联绕组为 3 K/W，附加 3 K/W 端部并联后为 1.5 K/W。")
    yield _case("SYN-X523-09", "逐点反推与拓扑合成闭合", network(),
                (*notes, "两点 Rws 均为 1 K/W，Rsa 均为 2 K/W，按既有误差界有共同可行区间。"),
                "PASS", "AUDIT_PASS", (_PASS,), {_I3: _execution(), _I4: _execution()},
                node_values(16) + topology_values + [_value(_I4, ("comparison", "Rsa_KpW", "exceeds_threshold"), False)])

    drift = network()
    drift["operating_points"][1].update(Ts=53, Tw=57)
    yield _case("SYN-X523-10", "多工况 Rsa 的常值交集为空", drift,
                ("第二点 (53−21)/8=4 K/W，Rws=(57−53)/4=1 K/W。",
                 "第一点 Rsa 上界 12/4.9 小于第二点下界 30/8.16。两点不足以做秩相关，不能据此归因。"),
                "INCOMPLETE", "AUDIT_REVIEW", ("I3_rsa_non_constant",),
                {_I3: _execution(findings=("I3_rsa_non_constant",)), _I4: _execution()},
                node_values(32) + topology_values + [_value(_I4, ("comparison", "Rsa_KpW", "exceeds_threshold"), False)],
                legacy_reasons=("I3_rsa_non_constant",))

    series = network()
    series["topology_spec"]["claimed_Rsa"] = 9
    yield _case("SYN-X523-11", "并联支路误申报为串联之和", series,
                (*notes, "串联误报 3+6=9 K/W，比定子并联折合值 2 K/W 大 7 K/W。"),
                "BLOCK", "AUDIT_BLOCKED", ("I4_topology_reduction_mismatch",),
                {_I3: _execution(), _I4: _execution(findings=("I4_topology_reduction_mismatch",), anomaly=True)},
                node_values(16) + topology_values + [
                    _value(_I4, ("comparison", "Rsa_KpW", "difference_exact"), str(9 - rsa), "K/W"),
                    _value(_I4, ("comparison", "Rsa_KpW", "exceeds_threshold"), True)],
                legacy_reasons=("input_blocked: I4_topology_reduction_mismatch",))

    incomplete = network()
    incomplete["operating_points"].pop()
    del incomplete["topology_spec"]["Rfc"]
    yield _case("SYN-X523-12", "单工况且缺并联支路", incomplete,
                ("一个工况无法构造跨点交集，缺 Rfc 无法合成并联热阻。名义工况的必审仍可完成。",),
                "PASS", "AUDIT_PASS", (_PASS,),
                {_I1: _execution(),
                 _I3: _execution("SKIPPED", "insufficient_operating_points", missing=("至少两个具有同一组字段的工况点",)),
                 _I4: _execution("SKIPPED", "missing_fields", missing=("Rfc",))}, _thermal_values(3, stator=False))


def extended_groups():
    """每次构造三组独立案例，结果可转换成严格 JSON。"""
    return [
        {"id": name, "title": title, "cases": list(cases())}
        for name, title, cases in (
            ("reference-copper-thermal", "参考铜耗与热反推", _thermal_cases),
            ("shaft-system-loss", "轴功率、系统总耗与效率", _shaft_cases),
            ("multipoint-topology", "多工况热阻与拓扑", _network_cases),
        )
    ]


_MISSING = object()
_DECIMAL_TEXT = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?(?:[Ee][+-]?[0-9]{1,2})?\Z")
_CHECKS_PATH = ("engineering_audit", "checks")


def _at(root, path):
    for part in path:
        if isinstance(root, dict):
            root = root.get(part, _MISSING)
        elif isinstance(part, int) and isinstance(root, (list, tuple)) and 0 <= part < len(root):
            root = root[part]
        else:
            return _MISSING
    return root


def _observation(path, expected, actual, *, unit=None, abs_tol=None):
    present = actual is not _MISSING
    matches = present and type(expected) is type(actual) and actual == expected
    if type(expected) in (float, int) and type(actual) in (float, int):
        try:
            matches = actual == expected if abs_tol is None else isclose(actual, expected, rel_tol=0.0, abs_tol=abs_tol)
        except OverflowError:
            matches = False
    elif isinstance(abs_tol, str):
        valid = type(actual) is str and len(actual) <= 96 and _DECIMAL_TEXT.fullmatch(actual) is not None
        matches = valid and abs(Fraction(actual) - Fraction(expected)) <= Fraction(abs_tol)
    return {"path": list(path), "expected": expected, "actual": actual if present else None,
            "present": present, "matches": matches, "unit": unit, "abs_tol": abs_tol}


def observation_contract(case):
    """列出本案的观察路径和独立预期。"""
    expected = case["expected"]
    outcomes = [
        (("engineering_audit", "purpose"), case["purpose"]),
        (("plugins", "active"), case["plugins"]),
        (("engineering_audit", "status"), expected["engineering_status"]),
        (("audit", "overall_status"), expected["legacy_status"]),
        (("engineering_audit", "status_reasons"), expected["status_reasons"]),
        (("audit", "reasons"), expected["legacy_reasons"]),
    ]
    for path, value in outcomes:
        yield path, value, None, None
    for check, fields in expected["checks"].items():
        for field, value in fields.items():
            if field == "nodes":
                for node, details in value.items():
                    for key, wanted in details.items():
                        yield (*_CHECKS_PATH, check, "nodes", node, key), wanted, None, None
            else:
                yield (*_CHECKS_PATH, check, field), value, None, None
    for item in expected["values"]:
        yield (*_CHECKS_PATH, item["check"], "evidence", *item["path"]), item["expected"], item["unit"], item["abs_tol"]


def observe_case(case, report):
    """返回可序列化的逐项 expected/actual。checks 路径中的项以判据 ID 定位。"""
    raw_checks = _at(report, _CHECKS_PATH)
    checks = {}
    if isinstance(raw_checks, list):
        for raw in raw_checks:
            if isinstance(raw, dict) and isinstance(raw.get("check"), str):
                check = raw["check"]
                checks[check] = raw if check not in checks else _MISSING
    observations = []
    for path, expected, unit, abs_tol in observation_contract(case):
        actual = _at(checks.get(path[2]), path[3:]) if path[:2] == _CHECKS_PATH else _at(report, path)
        observations.append(_observation(path, expected, actual, unit=unit, abs_tol=abs_tol))
    return observations


def compare_case(case, report):
    """复用逐项读数，为行文或测试返回差异说明。"""
    return [f"{'.'.join(map(str, row['path']))} 期望 {row['expected']!r}，"
            + (f"实际 {row['actual']!r}" if row["present"] else "实际缺失")
            for row in observe_case(case, report) if not row["matches"]]

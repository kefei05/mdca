"""P4.0 合成热审基准。只使用标准库和给定的物理假设，不导入被测内核或读取历史输出。"""
from fractions import Fraction


# 所有预期针对 schema 1.0、thermal、无插件。使用十进制原值的有理数表示。
_PARAMETERS = {
    "Ta": (20, "C"), "Tref": (20, "C"), "Pcu": (10, "W"), "Pfe": (1, "W"),
    "Peddy": (1.5, "W"), "Rws": (0.5, "K/W"), "Rsa": (2, "K/W"), "alpha": (0.004, "1/K"),
}
_DEFAULTS = {"Peddy": 0, "Tref": 20, "alpha": 0.00393}
_PAIR = ("kcl_missing_peddy", "unconverged_cold")
_KCL = "I1_kcl_violation"
_RWS = "I2_negative_implied_Rws"
_UNSTABLE = "I1_feedback_unstable"


def _q(value):
    return Fraction(str(value))


def _thermal_reference(params, reported):
    """先解稳态铜损，再由两段温升恢复 Tw。转子损耗经定子散出，不单独求转子温度。"""
    values = {**_DEFAULTS, **{k: p["value"] for k, p in params.items()}}
    ta, tref, cu, fe, eddy, rws, rsa, alpha = (
        _q(values[name]) for name in ("Ta", "Tref", "Pcu", "Pfe", "Peddy", "Rws", "Rsa", "alpha")
    )
    gain = cu * alpha * (rws + rsa)
    if gain >= 1:
        return None, None, None, float(gain)
    base = ta + rsa * (fe + eddy)
    copper = cu * (1 + alpha * (base - tref)) / (1 - gain)
    stator = base + rsa * copper
    winding = stator + rws * copper
    limit = _q("0.5") + _q(reported.get("Tw_unc", 0))
    return float(winding), float(_q(reported["Tw"]) - winding), float(limit), float(gain)


def _implied_winding_resistance(params, reported):
    """给定 Rsa，以申报温度下的铜损独立反推 Rws，不能借用 I1 复算的温度。"""
    p = {name: _q(value) for name, value in _DEFAULTS.items()}
    p.update({name: _q(record["value"]) for name, record in params.items()})
    tw = _q(reported["Tw"])
    heat = p["Pcu"] * (1 + p["alpha"] * (tw - p["Tref"]))
    delta = tw - p["Ta"] - p["Rsa"] * (p["Pfe"] + p["Peddy"])
    return float(delta / heat - p["Rsa"])


def _case(key, group, note, tw, *, codes=(), candidates=(), changes=None, unc=None,
          omit=None, bad_unit=False, no_unit=False):
    """故障标签和候选集合由案例指定，禁止用实测结果生成期望。"""
    params = {
        k: {"value": (changes or {}).get(k, v), "unit": unit, "palette": {"method": "analytic"},
            "source": "P40-synthetic"}
        for k, (v, unit) in _PARAMETERS.items() if k != omit
    }
    if bad_unit:
        params["Pcu"]["unit"] = "kW"
    if no_unit:
        del params["Pcu"]["unit"]
    reported = {} if tw is None else {"Tw": tw}
    if unc is not None:
        reported["Tw_unc"] = unc
    doc = {"schema": "1.0", "case_id": key, "params": params, "reported": reported,
           "limits": {"Tw_max": 155, "temperature_type": "mean"}}
    stopped = tw is None or bad_unit or no_unit or omit == 'Pcu'
    model, residual, threshold, gain = ((None,) * 4 if stopped else _thermal_reference(params, reported))
    status = "BLOCK" if codes else ("INCOMPLETE" if stopped else "PASS")
    # 失稳时 I1 只用 alpha 检查反馈，I2 仍按申报温度独立反推。
    basis = []
    for check in ("I1", "I2"):
        for field in _DEFAULTS:
            used = not stopped and (check != "I1" or _UNSTABLE not in codes or field == "alpha")
            source = ("default" if field == omit else "explicit") if used else "not_used"
            basis.append(f"{check}.{field}={source}")
    expected = {
        "status": status, "i1": "SKIPPED" if stopped else ("PARTIAL" if _UNSTABLE in codes else "EXECUTED"),
        "i2": "SKIPPED" if stopped else "EXECUTED", "codes": sorted(codes), "candidates": sorted(candidates),
        "model_C": model, "residual_K": residual, "threshold_K": threshold, "gain": gain,
        "rws_KpW": None if stopped else _implied_winding_resistance(params, reported),
        "defaults": [omit] if omit in _DEFAULTS else [], "basis": sorted(basis),
    }
    return {"id": key, "group": group, "note": note, "input": doc, "expected": expected}


def cases():
    """返回全新的、有序的合成输入。前 12 案复刻早期试用条件，后续各组只改变一个因素。"""
    fixed = "热审基准"
    rows = [
        _case("T01", fixed, "申报值保留三位小数，核对未舍入残差", 53.333),
        _case("T02", fixed, "偏低申报同时反推出负热阻", 40, codes=(_KCL, _RWS)),
        _case("T03", fixed, "偏高申报，无已知候选", 70, codes=(_KCL,)),
        _case("T04", fixed, "冷态铜损与漏计涡流均得到 50 °C", 50, codes=(_KCL,), candidates=_PAIR),
        _case("T05", fixed, "约 +0.49 K，阈内", 53.823333333),
        _case("T06", fixed, "约 +0.51 K，阈外", 53.843333333, codes=(_KCL,)),
        _case("T07", fixed, "申报不确定度 3 K，比较阈值为 3.5 K", 50, unc=3),
        _case("T08", fixed, "候选窗口上界包含等号", 50.35, codes=(_KCL,), candidates=_PAIR),
        _case("T09", fixed, "窗口外 0.00001 K，不能按显示值命中", 50.35001, codes=(_KCL,)),
        _case("T10", fixed, "缺少绕组申报温度，两项均未审", None),
        _case("T11", fixed, "反馈增益为 1，温差未比较，反推热阻仍执行", 80,
              codes=(_UNSTABLE, _RWS), changes={"Pcu": 100}),
        _case("T12", fixed, "保留 10 kW 原值，单位错误阻断依赖计算", 53.333,
              codes=("V1_unit",), bad_unit=True),
    ]
    # 显式 Peddy=0 时 Tw 精确为 50，避免循环小数干扰等号。
    # 直接代入冷态得 47，更新一次得 49.7，下界外仅该候选落在 0.35 K 内。
    # 上界外，铁损额外流经 Rws 会再升温 0.5/0.9 K，候选为 50 + 5/9 °C。
    for sign, side, label in ((-1, "L", "负"), (1, "H", "正")):
        for index, delta in enumerate(("0.49999", "0.5", "0.50001")):
            outside = index == 2
            rows.append(_case("R" + side + str(index), "残差门限", label + "向偏差 " + delta + " K",
                              float(50 + sign * _q(delta)), changes={"Peddy": 0},
                              codes=(_KCL,) if outside else (),
                              candidates=(("unconverged_1step",) if sign < 0 else ("kcl_pfe_through_rws",))
                              if outside else ()))
    # 与 T04 相同。固定申报不确定度 1 K，候选窗口仍为 ±0.35 K。
    for sign, side in ((-1, "L"), (1, "H")):
        for index, delta in enumerate(("0.34999", "0.35", "0.35001")):
            rows.append(_case("W" + side + str(index), "候选窗口",
                              "申报不确定度 1 K，距候选 " + delta + " K",
                              float(50 + sign * _q(delta)), unc=1, codes=(_KCL,),
                              candidates=_PAIR if index < 2 else ()))
    for watts in (99, 101):
        rows.append(_case("G" + str(watts), "反馈稳定性", "反馈增益 " + str(watts / 100),
                          80, changes={"Pcu": watts}, codes=(_KCL if watts < 100 else _UNSTABLE, _RWS)))
    # Rsa 小时可单独隔离 I1 失稳。80 改为 53，定子温度小于申报值，I2 不再异常。
    rows.append(_case("G100", "反馈稳定性", "增益恰为 1，隔离单独的 I1 失稳", 53,
                      changes={"Pcu": 100, "Rsa": 0.125, "Rws": 2.375}, codes=(_UNSTABLE,)))
    # 关闭温度反馈，Ts = 20 + 2 × (10 + 1 + 1.5) = 45 °C。
    # 隐含绕组热阻 (Tw - 45) / 10 在正负 1e-8 K/W 间变化，I1 始终在阈内。
    for index, tw in enumerate((44.9999999, 45, 45.0000001)):
        rows.append(_case("Z" + str(index), "热阻反推", "核对隐含热阻符号和零值边界",
                          tw, changes={"alpha": 0, "Rws": 0.01}, codes=(_RWS,) if tw <= 45 else ()))
    # 依据变化可能使异常消失。用独立字段 defaults 约束取值来源，禁止把默认值当成申报值。
    for key, field, tw in (("D1", "Peddy", 50), ("D2", "Tref", 53.333), ("D3", "alpha", 52.8)):
        rows.append(_case(key, "默认取值", "省略 " + field + "，保留默认取值依据", tw, omit=field))
    # 精确二进制输入使 1-g = 2⁻²⁰。仅作数值压力测试，温度量级没有设计意义。
    rows.append(_case("Gnear", "反馈稳定性", "增益显示为 1.00000，未舍入时小于 1", 80,
                      changes={"Pcu": 128 - 1 / 8192, "Rws": 1.875, "Rsa": 0.125, "alpha": 1 / 256},
                      codes=(_KCL,)))
    rows.append(_case("U1", "输入门控", "铜耗保留数值，省略单位", 50, no_unit=True,
                      codes=("P0_contract", "V1_unit")))
    rows.append(_case("U2", "输入门控", "缺少铜耗，申报温度仍在", 50, omit="Pcu"))
    return rows

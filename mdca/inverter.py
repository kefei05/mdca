#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
MDCA A 路核心引擎：反推器 + 电磁-热全链路自洽性判据集 + 矛盾定位
================================================================

定位：

    A 路审计器不产生数据，只用「对方的数检验对方的数」。
    本模块把两类物理恒等式与文献有界误差方法写成纯审计判据：

    引擎 A · 电磁与功率链闭合审计（EM & Power Chain Closure）
      C1_em_triangle         磁链 λpm ↔ N_series·kw·Φ_pole（抓 4 倍抵消陷阱）
                             转矩常数 Kt ↔ 1.5·p·λpm（抓 RMS/Peak √2 倍混用）
                             线反电势 E_line_pk ↔ √3·ωe·λpm 与母线电压余量 E/U_bus
      C2_winding_copper      三相铜损 Pcu ↔ 3·I_rms²·R_phase
                             同温改匝数按固定线规或固定总净铜面积核对一次或二次律
                             2D/3D 铜损比 vs Energies 2021 §4 端部形状因子 α
                             槽满率四口径对照（净铜或含漆导线面积除以包络或整槽面积）
      C3_power_efficiency    机械功率 P_out ↔ T_out·ωm
                             效率分母闭合 η ↔ 1 - P_loss/P_in（抓误用 P_out 作分母）

    引擎 B · 热网络反推与多工况有界误差自洽性审计（Thermal Inversion & Set-Membership）
      I1_thermal_kcl         当同时给出 (R, P, T) 时，检验节点 KCL 与热反馈方程残差；
                             匹配 6 种典型错法的候选指纹，不能单凭温度确定原因：
                               · kcl_missing_pcu_in_rsa   铜损漏乘 Rsa（违反节点 KCL）
                               · topo_rotor_on_winding    转子热阻 Rrs 误挂在绕组 Tw 上
                               · unconverged_cold         冷态铜损直代，未做温度修正
                               · unconverged_1step        热反馈只代一次未迭代到不动点
                               · kcl_pfe_through_rws      铁损错误流经绕组热阻 Rws
                               · kcl_missing_peddy        三节点参数齐全但定子漏计 Peddy
      I2_implied_resistance  从 (P, T) 反推隐含热阻 R_imp（有 Ts 解耦反推，无 Ts 给严格上下界）
                             检验 R > 0、热反馈增益 g < 1；
                             用 Boglietti 2008 Eq.(2) R0 = 0.167/A_case 标出隐含散热倍数
      I3_multipoint_set      多工况有界误差集合成员反推（Ragot & Maquin 2005 / Raïssi 2005）：
                             求各工况可行热阻区间 [R_lo, R_hi] 的交集 ∩ S_k；
                             交集为空即严格证伪常系数假设，计算最小一致残差 ΔT_min
                             与单调漂移相关系数（区分温度/频率非线性 vs 局部模型失效）
      I4_topology_reduction  串并联支路合成与 Energies 2021 端部二阶拓扑自洽性检验

文献依据：
  [1] A. Boglietti et al., "Determination of Critical Parameters in Electrical
      Machine Thermal Models," IEEE Trans. Ind. Appl., 44(4):1150-1159, 2008.
  [2] G.ier et al., "Stator Winding Second-Order Thermal Model including
      End-Winding Thermal Effects," Energies, 14(20):6578, 2021.
  [3] O. Wallscheid & J. Böcker, "Global Identification of a Low-Order LPTN
      for PMSMs," IEEE Trans. Energy Convers., 31(1):354-365, 2016.
  [4] J. Ragot & D. Maquin, "Data validation and diagnosis using interval
      analysis," J. Process Control / ACD, 2005.
  [5] T. Raïssi, N. Ramdani, Y. Candau, "Interval analysis for guaranteed
      non-linear parameter and state estimation," MCMDS, 11(1):75-92, 2005.

用法：
    python -m mdca.inverter selftest
"""

from __future__ import annotations

import math
import re
import sys
from dataclasses import dataclass, field
from fractions import Fraction
from decimal import Context, Decimal, DivisionByZero, InvalidOperation, Overflow, ROUND_HALF_EVEN, localcontext
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

if __package__ in (None, ""):
    from check_catalog import (CHECK_DESC, CHECK_REQUIREMENTS, FINDING_OWNERS, OPTIONAL_CHECK_REQUIREMENTS,
                               REVIEW_ANOMALY_CODES, finding_check as _finding_check, finding_is_anomaly)
    from precision import (FLOAT_PROJECTION_UNAVAILABLE, PI_APPROX, SQRT_THREE_APPROX, angular_speed_approx,
                           decimal_approximation, finite_float_projection, shortest_fraction,
                           thermal_feedback_gain, thermal_winding_numerator)
else:
    from .check_catalog import (CHECK_DESC, CHECK_REQUIREMENTS, FINDING_OWNERS, OPTIONAL_CHECK_REQUIREMENTS,
                                REVIEW_ANOMALY_CODES, finding_check as _finding_check, finding_is_anomaly)
    from .precision import (FLOAT_PROJECTION_UNAVAILABLE, PI_APPROX, SQRT_THREE_APPROX, angular_speed_approx,
                            decimal_approximation, finite_float_projection, shortest_fraction,
                            thermal_feedback_gain, thermal_winding_numerator)

# 库调用沿用宿主配置的标准输出。
# 直接运行或通过 -m 启动时，由文件末尾的入口配置中文输出。




# --------------------------------------------------------------------------
# 物理常数与文献参考先验（Boglietti 2008 / Energies 2021）
# 注：量级表仅作 INFO/REVIEW 参考，不作无几何硬拦截（复盘 §8 第三条）
# --------------------------------------------------------------------------

ALPHA_CU_DEFAULT = 0.00393          # 铜电阻温度系数 1/K (@20℃)
TREF_DEFAULT = 20.0                 # 默认参考温度 ℃
# KCL 残差的判定门槛（K）。真实台架的申报温度常带 ±1~2 K 读数误差，
# 所以门槛 = 这个基础值 + reported 里申报的 Tw_unc / Tr_unc。
# 指纹窗口独立于 KCL 超差门槛，不随读数不确定度放宽。
KCL_TOL_K = 0.5
TW_FINGERPRINT_TOL_K = 0.35

# Boglietti 2008 Eq.(2): R0 = 0.167 / A_housing (m²), 等效 h0 = 5.95 W/(m²·K)
BOGLIETTI_R0_COEFF = 0.167          # K·m²/W
BOGLIETTI_H0 = 5.95                 # W/(m²·K)

# 冷却方式对应的等效换热系数相对自然对流 h0 的典型倍数范围（参考量级，非硬判据）
COOLING_MULTIPLIER_REF: Dict[str, Tuple[float, float]] = {
    "natural": (0.5, 2.2),          # 裸机壳自然对流+辐射
    "body_conduction": (2.0, 12.0), # 关节/法兰安装面金属导热
    "forced_air": (2.5, 15.0),      # 强迫风冷 TEFC
    "water_jacket": (12.0, 200.0),  # 机壳水套 / 液冷
}

# Boglietti 2008 §III-E: 定子-机壳过盈配合等效气隙 [0.01, 0.10] mm
BOGLIETTI_GAP_MM_RANGE = (0.01, 0.10)
# 绕组-铁芯等效导热系数参考范围 W/(m·K)：普通浸漆 [0.06, 0.35]，高性能灌封可达 1.8
LAMBDA_EFF_REF_RANGE = (0.055, 1.80)


@dataclass
class AuditFinding:
    """一条自洽性审计发现，可直接转为 mdca.Issue。"""
    code: str
    severity: str          # BLOCK / REVIEW / WARN / INFO
    message: str
    params: Tuple[str, ...] = ()
    detail: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "params": self.params,
            "detail": self.detail,
        }


# --------------------------------------------------------------------------
# 辅助：从 Case 或原始 dict 提取数值与口径
# --------------------------------------------------------------------------


def _extract_val(params: Mapping[str, Any], key: str) -> Optional[float]:
    if key not in params or params[key] is None:
        return None
    obj = params[key]
    if isinstance(obj, (int, float)) and not isinstance(obj, bool):
        return float(obj)
    if hasattr(obj, "value"):
        return float(obj.value)
    if isinstance(obj, Mapping) and "value" in obj:
        return float(obj["value"])
    return None


def _first_value(*values):
    """沿用备选来源顺序，只有缺失才尝试下一来源。"""
    return next((value for value in values if value is not None), None)


def _finite_calculation(*values):
    if not all(math.isfinite(value) for value in values):
        raise OverflowError("non_finite_audit_calculation")


def _extract_unit(params: Mapping[str, Any], key: str) -> str:
    if key not in params or params[key] is None:
        return ""
    obj = params[key]
    if hasattr(obj, "unit"):
        return str(obj.unit or "")
    if isinstance(obj, Mapping):
        return str(obj.get("unit") or "")
    return ""


def _extract_palette(params: Mapping[str, Any], key: str) -> Dict[str, Any]:
    if key not in params or params[key] is None:
        return {}
    obj = params[key]
    pal = getattr(obj, "palette", None)
    if pal is not None:
        if hasattr(pal, "as_dict"):
            return pal.as_dict()
        if isinstance(pal, Mapping):
            return dict(pal)
    if isinstance(obj, Mapping) and isinstance(obj.get("palette"), Mapping):
        return dict(obj["palette"])
    return {}


_EXISTING_SI_SCALES = {
    "Wb": {"Wb": 1, "mWb": 1e-3, "": 1e-3},
    "N.m/A": {"N.m/A": 1, "mN.m/A": 1e-3, "mNm/A": 1e-3},
    "N.m": {"N.m": 1, "mN.m": 1e-3, "mNm": 1e-3},
    "Ohm": {"Ohm": 1, "mOhm": 1e-3},
}


def _si_scale(unit: str, target: str) -> Optional[float]:
    normalized = unit.strip().replace("·", ".").replace("⋅", ".").replace("∙", ".")
    normalized = normalized.replace("Ω", "Ohm").replace("ω", "Ohm")
    return _EXISTING_SI_SCALES[target].get(normalized)


def _to_si(val: Optional[float], unit: str, target: str) -> Optional[float]:
    """仅转换现有公式已支持的输入单位，其他单位没有可计算值。"""
    scale = _si_scale(unit, target)
    return val * scale if val is not None and scale is not None else None


def _exact_si(value, unit, target):
    """适用性及浮点输入域已核对，缩放前取本次使用的十进制输入。"""
    exact = value if type(value) is Fraction else shortest_fraction(value)
    return exact * shortest_fraction(_si_scale(unit, target))


_EM_DENOMINATOR_FLOOR = shortest_fraction(1e-12)
# 电磁闭合判定与结果适配器共用的阈值，单位分别为比值、比值、百分点。
C2A_COPPER_LOSS_RELATIVE_THRESHOLD = 0.03
C3A_MECHANICAL_POWER_RELATIVE_THRESHOLD = 0.015
C3B_EFFICIENCY_DIFFERENCE_THRESHOLD_PP = 0.08


_DECIMAL_CELSIUS_LABEL = re.compile(r"([+-]?[0-9]+(?:\.[0-9]+)?)(?:C|°C|℃)")


def same_temperature_basis(left, right):
    """比较正式审计的温度基准标签，只认数字原文相同的摄氏后缀别名。"""
    if left == right:
        return True
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    a = _DECIMAL_CELSIUS_LABEL.fullmatch(left)
    b = _DECIMAL_CELSIUS_LABEL.fullmatch(right)
    return a is not None and b is not None and a[1] == b[1]


def _c2b_meta_reference_temperature(phase_temp, meta):
    """meta 参考电阻仅凭两侧已声明的非空字符串核对温标。"""
    ref_temp = _extract_palette(meta, "R_ref").get("temp_basis")
    if all(isinstance(label, str) and label.strip() for label in (phase_temp, ref_temp)):
        return ref_temp
    return None


class _NativeEMInputs(dict):
    """原生适配器已校验的参数，value 保留同一原始 Decimal。"""


def _em_fraction(params, key, projected):
    if type(params) is _NativeEMInputs:
        return Fraction(params[key]["value"])
    return shortest_fraction(projected)


def _em_relative_error(reported, reference):
    return abs(reported - reference) / max(reference, _EM_DENOMINATOR_FLOOR)


def _pi_relative_comparison(reported, reference, reference_approx, threshold, *, reported_exact=None):
    """保留既有参考投影和数值不可用行为，以高精近似比较实际边界。"""
    error = abs(reported - reference) / max(reference, 1e-12)
    comparison = dict(reported=reported, reference=reference, relative_error=error, threshold=threshold,
                      operator=">", exceeds_threshold=error > threshold)
    if reference_approx is not None and math.isfinite(error):
        declared = shortest_fraction(reported) if reported_exact is None else reported_exact
        precise_error = _em_relative_error(declared, reference_approx)
        comparison["exceeds_threshold"] = precise_error > shortest_fraction(threshold)
        try:
            comparison["relative_error"] = float(precise_error)
        except OverflowError:
            # 保留原先可输出的有限投影，高精结果仍用于判定。
            pass
        comparison["high_precision_approximation"] = {
            "reference": decimal_approximation(reference_approx),
            "relative_error": decimal_approximation(precise_error),
        }
    return comparison


def _le_root2_multiple(left, coefficient):
    """比较 left ≤ coefficient·√2，按符号选择平方后的比较方向。"""
    if left < 0 <= coefficient:
        return True
    if coefficient < 0 <= left:
        return False
    if left < 0:
        return left * left >= 2 * coefficient * coefficient
    return left * left <= 2 * coefficient * coefficient


def _rms_kt_comparison(reported, peak, tolerance):
    """先用有理式判断 RMS 边界，再投影同一公式的数值供报告使用。"""
    if _le_root2_multiple(_EM_DENOMINATOR_FLOOR, peak):
        within = (_le_root2_multiple(-reported, -peak * (1 - tolerance))
                  and _le_root2_multiple(reported, peak * (1 + tolerance)))
    else:
        allowance = _EM_DENOMINATOR_FLOOR * tolerance
        within = (_le_root2_multiple(reported - allowance, peak)
                  and _le_root2_multiple(-reported - allowance, -peak))
    # 只在独立上下文投影，不使用调用者的舍入、指数范围或陷阱设置。
    context = Context(prec=80, rounding=ROUND_HALF_EVEN, Emin=-999999, Emax=999999,
                      capitals=1, clamp=0, flags=[], traps=[InvalidOperation, DivisionByZero, Overflow])
    with localcontext(context):
        reference = (Decimal(peak.numerator) / peak.denominator) * Decimal(2).sqrt()
        value = Decimal(reported.numerator) / reported.denominator
        error = abs(value - reference) / max(reference, Decimal("1e-12"))
    return float(reference), float(error), within


# ==========================================================================
# 引擎 A：电磁与功率链自洽性审计（C1 ~ C3）
# ==========================================================================


SLOT_FILL_AREAS = {
    "net_cu_over_envelope": ("A_cu_net", "A_env"),
    "net_cu_over_slot": ("A_cu_net", "A_slot"),
    "enamel_cu_over_slot": ("A_cu_enamel", "A_slot"),
    "enamel_cu_over_envelope": ("A_cu_enamel", "A_env"),
}


def audit_electromagnetic_chain(
    params: Mapping[str, Any],
    meta: Optional[Mapping[str, Any]] = None,
    *, skip_checks=(),
) -> Tuple[Dict[str, Any], List[AuditFinding]]:
    """审计候选方案中的电磁参数与功率链是否闭合自洽。

    支持可选参数（给哪些审哪些，没给的跳过，绝不强迫纯热算例填电磁参数）：
      极对数与几何：p (极对数), Z (槽数), kw (绕组系数), N_series (每相串联匝数),
                    N_coil (每线圈匝数), coils_per_phase (每相串联线圈数),
                    B_delta (气隙磁密 T), alpha_p (极弧系数), tau_p (极距 mm), L_stack (叠长 mm)
      磁链与反电势：Phi_pole (每极磁通 mWb/Wb), lambda_pm (永磁磁链 mWb/Wb),
                    n_rpm (转速 rpm), E_line_pk (线反电势峰值 V), U_bus (母线电压 V)
      转矩与电流  ：Kt (转矩常数 mN·m/A 或 N·m/A), I_rms (相电流有效值 A),
                    I_peak (相电流峰值 A), T_out (输出转矩 N·m)
      绕组与损耗  ：R_phase (参考温度相电阻 Ω/mΩ), N_ref / R_ref (改匝数前基准),
                    Pcu (铜损 W), Pcu_2d (2D 槽内铜损 W), D_slot (槽中心直径 mm)
      槽满率      ：K_f (申报槽满率), A_cu_net (每槽净铜 mm²), A_cu_enamel (含漆铜 mm²),
                    A_slot (槽面积 mm²), A_env (绕组包络面积 mm²)
      功率与效率  ：P_out (机械输出功率 W), P_loss (同一边界的总损耗 W), eta (效率 %)
    """
    meta = dict(meta or {})
    findings: List[AuditFinding] = []
    report: Dict[str, Any] = {"checks_run": [], "details": {}}

    p_pairs = _first_value(_extract_val(params, "p"), meta.get("p"))
    kw = _first_value(_extract_val(params, "kw"), meta.get("kw"))
    n_series = _extract_val(params, "N_series")
    n_coil = _extract_val(params, "N_coil")
    n_c = _first_value(_extract_val(params, "coils_per_phase"), meta.get("coils_per_phase"))

    phi_raw = _extract_val(params, "Phi_pole")
    phi_unit = _extract_unit(params, "Phi_pole") or "mWb"
    phi_wb = _to_si(phi_raw, phi_unit, "Wb")
    lam_raw = _extract_val(params, "lambda_pm")
    lam_unit = _extract_unit(params, "lambda_pm") or "mWb"
    lam_wb = _to_si(lam_raw, lam_unit, "Wb")

    # ---- C1a: 磁链 λpm ↔ N_series · kw · Φ_pole（含 4 倍抵消陷阱检测） ----
    b_delta = _extract_val(params, "B_delta")
    alpha_p = _extract_val(params, "alpha_p")
    tau_p_mm = _extract_val(params, "tau_p")
    l_stack_mm = _extract_val(params, "L_stack")

    phi_geom_wb: Optional[float] = None
    if ("C1a_flux_linkage" not in skip_checks and lam_wb is not None and phi_wb is not None and kw is not None
            and all(v is not None for v in (b_delta, alpha_p, tau_p_mm, l_stack_mm))):
        phi_geom_wb = float(alpha_p) * float(b_delta) * (float(tau_p_mm) * 1e-3) * (float(l_stack_mm) * 1e-3)
        _finite_calculation(phi_geom_wb)

    if ("C1a_flux_linkage" not in skip_checks
            and lam_wb is not None and kw is not None and phi_wb is not None):
        # 单线圈匝数和每相线圈数不能证明并联支路接法，仅供几何抵消疑点复核。
        n_used = n_series if n_series is not None else (n_coil if phi_geom_wb is not None else None)
        if n_used is not None and n_used > 0:
            _finite_calculation(n_used * kw * phi_wb)
            phi_exact = _exact_si(phi_raw, phi_unit, "Wb")
            lambda_exact = _exact_si(lam_raw, lam_unit, "Wb")
            reference_exact = shortest_fraction(n_used) * shortest_fraction(kw) * phi_exact
            error = abs(lambda_exact - reference_exact) / max(abs(reference_exact), _EM_DENOMINATOR_FLOOR)
            exceeds = error > shortest_fraction(0.025)
            lam_calc, rel_err = float(reference_exact), float(error)
            c1a_info: Dict[str, Any] = {
                "comparison": dict(reported=float(lambda_exact), reference=lam_calc, relative_error=rel_err,
                                   threshold=0.025, operator=">", exceeds_threshold=exceeds),
                "lambda_reported_mWb": round(lam_wb * 1e3, 4),
                "lambda_calc_mWb": round(lam_calc * 1e3, 4),
                "turns_basis": "N_series" if n_series is not None else "N_coil_hypothesis",
                "rel_error": round(rel_err, 5),
            }
            # 检查是否存在「N 用了每线圈匝数、Φ 用了 4 个线圈合计磁通」的抵消陷阱
            if phi_geom_wb is not None and phi_geom_wb > 0:
                geometry_exact = (shortest_fraction(alpha_p) * shortest_fraction(b_delta)
                                  * shortest_fraction(tau_p_mm) * shortest_fraction(l_stack_mm) / 10**6)
                ratio_exact = phi_exact / geometry_exact
                ratio_phi = float(ratio_exact)
                c1a_info["phi_reported_mWb"] = round(phi_wb * 1e3, 4)
                c1a_info["phi_geom_per_pole_mWb"] = round(float(geometry_exact) * 1e3, 4)
                c1a_info["phi_ratio_to_single_pole"] = round(ratio_phi, 3)
                if abs(ratio_exact - 1) > shortest_fraction(0.25) and error < shortest_fraction(0.03):
                    c1a_info["fingerprint"] = "em_flux_turns_cancellation_trap"
                    findings.append(AuditFinding(
                        "C1_flux_turns_trap", "REVIEW",
                        f"λpm={lam_wb*1e3:.3f} mWb 数值虽与 N×kw×Φ 闭合，但申报每极磁通 "
                        f"Φ={phi_wb*1e3:.4f} mWb 是几何单极磁通 {phi_geom_wb*1e3:.4f} mWb 的 "
                        f"{ratio_phi:.2f} 倍（疑似把每相线圈数乘进了 Φ、同时把 N_series 写成了单线圈匝数，"
                        f"两个倍数互相抵消）",
                        ("lambda_pm", "Phi_pole"), c1a_info,
                    ))
            if n_series is not None and exceeds:
                # 看是不是差了一个 coils_per_phase 倍数
                ratio_lam = lambda_exact / max(reference_exact, _EM_DENOMINATOR_FLOOR)
                c1a_info["ratio_reported_to_calc"] = round(float(ratio_lam), 3)
                if n_c and abs(ratio_lam - shortest_fraction(n_c)) / shortest_fraction(n_c) < shortest_fraction(0.05):
                    c1a_info["fingerprint"] = "em_coil_vs_series_turns_mismatch"
                findings.append(AuditFinding(
                    "C1_flux_mismatch", "BLOCK",
                    f"磁链不闭合：申报 λpm={lam_wb*1e3:.3f} mWb，按 N·kw·Φ 算得 "
                    f"{lam_calc*1e3:.3f} mWb（偏差 {rel_err*100:.1f}%）",
                    ("lambda_pm", "Phi_pole"), c1a_info,
                ))
            if n_series is not None:
                report["checks_run"].append("C1a_flux_linkage")
                report["details"]["C1a_flux_linkage"] = c1a_info

    # ---- C1b: 转矩常数 Kt ↔ 1.5 · p · λpm（含 Peak / RMS √2 倍错配诊断） ----
    kt_raw = _extract_val(params, "Kt")
    kt_unit = _extract_unit(params, "Kt") or "mN.m/A"
    kt_nm_a = _to_si(kt_raw, kt_unit, "N.m/A")
    basis = _extract_palette(params, "Kt").get("current_basis")
    if ("C1b_kt_flux" not in skip_checks
            and kt_nm_a is not None and lam_wb is not None and p_pairs is not None and basis in ("peak", "rms")):
        report["checks_run"].append("C1b_kt_flux")
        binary_peak = 1.5 * float(p_pairs) * lam_wb
        _finite_calculation(binary_peak, binary_peak * math.sqrt(2.0))
        reported = _exact_si(kt_raw, kt_unit, "N.m/A")
        peak_exact = shortest_fraction(1.5) * shortest_fraction(p_pairs) * _exact_si(lam_raw, lam_unit, "Wb")
        threshold = shortest_fraction(0.025)
        peak_error = _em_relative_error(reported, peak_exact)
        kt_peak_theory = float(peak_exact)
        kt_rms_theory, rms_error, rms_within = _rms_kt_comparison(reported, peak_exact, threshold)
        peak_within = peak_error <= threshold
        if basis == "rms":
            expected, rel_err, within = kt_rms_theory, rms_error, rms_within
            alternative, alt_err, alternative_within = kt_peak_theory, float(peak_error), peak_within
        else:
            expected, rel_err, within = kt_peak_theory, float(peak_error), peak_within
            alternative, alt_err, alternative_within = kt_rms_theory, rms_error, rms_within

        c1b_info: Dict[str, Any] = {
            "comparison": dict(reported=float(reported), reference=expected, relative_error=rel_err, threshold=0.025,
                               operator=">", exceeds_threshold=not within, alternate=alternative,
                               alternate_relative_error=alt_err, alternate_within_threshold=alternative_within),
            "Kt_reported_mNm_per_A": round(kt_nm_a * 1e3, 3),
            "declared_current_basis": basis,
            "Kt_peak_theory_mNm_per_A": round(kt_peak_theory * 1e3, 3),
            "Kt_rms_theory_mNm_per_A": round(kt_rms_theory * 1e3, 3),
            "rel_error": round(rel_err, 5),
        }
        if not within:
            if alternative_within:
                c1b_info["fingerprint"] = "em_kt_rms_peak_sqrt2_mismatch"
                findings.append(AuditFinding(
                    "C1_kt_basis_mismatch", "BLOCK",
                    f"Kt 电流基准错配（差 √2 倍）：申报 Kt={kt_nm_a*1e3:.2f} mN·m/A "
                    f"声明为 {basis} 口径（理论 {expected*1e3:.2f}），实际与 "
                    f"{'peak' if basis == 'rms' else 'rms'} 口径（{alternative*1e3:.2f}）吻合",
                    ("Kt", "lambda_pm"), c1b_info,
                ))
            else:
                findings.append(AuditFinding(
                    "C1_kt_mismatch", "BLOCK",
                    f"Kt 与磁链 λpm 不自洽：申报 Kt={kt_nm_a*1e3:.2f} mN·m/A，"
                    f"由 1.5·p·λpm（{basis}）算得 {expected*1e3:.2f} mN·m/A"
                    f"（偏差 {rel_err*100:.1f}%）",
                    ("Kt", "lambda_pm"), c1b_info,
                ))
        report["details"]["C1b_kt_flux"] = c1b_info

    # ---- C1c: 线反电势峰值 E_line_pk ↔ √3 · ωe · λpm 与母线电压余量 ----
    e_line = _extract_val(params, "E_line_pk")
    n_rpm = _first_value(_extract_val(params, "n_rpm"), meta.get("n_rpm"))
    u_bus = _first_value(_extract_val(params, "U_bus"), meta.get("U_bus"))
    if ("C1c_back_emf" not in skip_checks
            and e_line is not None and lam_wb is not None and n_rpm is not None and p_pairs is not None):
        report["checks_run"].append("C1c_back_emf")
        omega_e = 2.0 * math.pi * (float(n_rpm) / 60.0) * float(p_pairs)
        e_line_calc = math.sqrt(3.0) * omega_e * lam_wb
        phase_approx = None
        if math.isfinite(e_line_calc) and math.isfinite(e_line):
            phase_approx = (angular_speed_approx(n_rpm) * shortest_fraction(float(p_pairs))
                            * _exact_si(lam_raw, lam_unit, "Wb"))
        line_approx = SQRT_THREE_APPROX * phase_approx if phase_approx is not None else None
        comparison = _pi_relative_comparison(e_line, e_line_calc, line_approx, 0.05)
        rel_err = comparison["relative_error"]
        c1c_info: Dict[str, Any] = {
            "comparison": comparison,
            "E_line_pk_reported_V": round(e_line, 3),
            "E_line_pk_calc_V": round(e_line_calc, 3),
            "n_rpm": n_rpm,
            "rel_error": round(rel_err, 5),
        }
        if comparison["exceeds_threshold"]:
            # 检查是不是把相反电势当成了线反电势（差 √3 倍）
            e_phase_calc = omega_e * lam_wb
            _finite_calculation(e_phase_calc)
            phase_comparison = _pi_relative_comparison(e_line, e_phase_calc, phase_approx, 0.05)
            phase_comparison["operator"] = "<="
            phase_comparison["within_threshold"] = not phase_comparison.pop("exceeds_threshold")
            comparison["phase_hypothesis"] = phase_comparison
            if phase_comparison["within_threshold"]:
                c1c_info["fingerprint"] = "em_phase_vs_line_emf_sqrt3_mismatch"
            findings.append(AuditFinding(
                "C1_emf_mismatch", "BLOCK",
                f"线反电势峰值与磁链不闭合：申报 E_line_pk={e_line:.2f} V，"
                f"按 √3·ωe·λpm (@{n_rpm:g} rpm) 算得 {e_line_calc:.2f} V"
                f"（偏差 {rel_err*100:.1f}%）",
                ("E_line_pk", "lambda_pm"), c1c_info,
            ))
        report["details"]["C1c_back_emf"] = c1c_info

    if ("C1d_bus_voltage_margin" not in skip_checks
            and e_line is not None and u_bus is not None and u_bus > 0):
        report["checks_run"].append("C1d_bus_voltage_margin")
        _finite_calculation(e_line / u_bus)
        ratio_exact = shortest_fraction(e_line) / shortest_fraction(u_bus)
        ratio_u = float(ratio_exact)
        at_or_above = ratio_exact >= shortest_fraction(0.88)
        c1d_info = {
            "comparison": dict(reported=e_line, reference=u_bus, utilization=ratio_u, threshold=0.88, operator=">=",
                               at_or_above_threshold=at_or_above),
            "E_line_pk_V": round(e_line, 3),
            "U_bus_V": round(u_bus, 3),
            "voltage_utilization": round(ratio_u, 4),
            "voltage_basis": "open_circuit_line_peak_over_dc_bus",
            "loaded_feasibility_checked": False,
        }
        if at_or_above:
            findings.append(AuditFinding(
                "C1_bus_voltage_tight", "REVIEW",
                f"空载线反电势峰值 {e_line:.2f} V 占母线电压 {u_bus:.2f} V 的 "
                f"{ratio_u*100:.1f}%（≥88%）。带载可行性需结合调制方式、弱磁电流和电压电流限值复核。",
                ("E_line_pk", "U_bus"), c1d_info,
            ))
        report["details"]["C1d_bus_voltage_margin"] = c1d_info

    # ---- C2a: 铜损闭合 Pcu ↔ 3 · I_rms² · R_phase ----
    pcu = _extract_val(params, "Pcu")
    r_raw = _extract_val(params, "R_phase")
    r_unit = _extract_unit(params, "R_phase") or "Ohm"
    r_ohm = _to_si(r_raw, r_unit, "Ohm")
    declared_rms = _extract_val(params, "I_rms")
    i_rms = declared_rms
    i_peak = _extract_val(params, "I_peak")
    if i_rms is None and i_peak is not None:
        i_rms = i_peak / math.sqrt(2.0)

    if ("C2a_copper_loss_ohm" not in skip_checks
            and pcu is not None and r_ohm is not None and i_rms is not None):
        report["checks_run"].append("C2a_copper_loss_ohm")
        _finite_calculation(3.0 * (i_rms ** 2) * r_ohm)
        use_rms = declared_rms is not None
        current_field = "I_rms" if use_rms else "I_peak"
        current_value = declared_rms if use_rms else i_peak
        # 保留原判据的精确平方；峰值回退沿用正弦波的平方折算。
        current_squared = _em_fraction(params, current_field, current_value) ** 2 / (1 if use_rms else 2)
        try:
            square_display = float(current_squared)
        except OverflowError:
            square_display = None
        if square_display == 0 and current_squared:
            square_display = None
        current_input = {
            "field": current_field,
            "path": f"params.{current_field}",
            "basis": "rms" if use_rms else "peak",
            "value_A": current_value,
            "conversion": "none" if use_rms else "sinusoidal_peak_to_rms",
            "rms_squared_A2": square_display,
            "rms_squared_exact_A2": str(current_squared),
        }
        if not use_rms:
            current_input["waveform_assumption"] = "sinusoidal"
        resistance = _exact_si(_em_fraction(params, "R_phase", r_raw), r_unit, "Ohm")
        reported = _em_fraction(params, "Pcu", pcu)
        reference = 3 * current_squared * resistance
        error = _em_relative_error(reported, reference)
        threshold = shortest_fraction(C2A_COPPER_LOSS_RELATIVE_THRESHOLD)
        exceeds = error > threshold
        pcu_calc, rel_err = float(reference), float(error)
        c2a_info: Dict[str, Any] = {
            "comparison": dict(reported=pcu, reference=pcu_calc, relative_error=rel_err,
                               threshold=C2A_COPPER_LOSS_RELATIVE_THRESHOLD, operator=">", exceeds_threshold=exceeds),
            "current_input": current_input,
            "Pcu_reported_W": round(pcu, 3),
            "Pcu_calc_3I2R_W": round(pcu_calc, 3),
            "I_rms_A": round(i_rms, 3),
            "R_phase_Ohm": round(r_ohm, 5),
            "rel_error": round(rel_err, 5),
        }
        if exceeds:
            # 诊断常见错法：1) 用了 I_peak 未除 √2（差 2 倍）；2) 漏乘 3（差 3 倍）；3) 2D 不含端部
            if _em_relative_error(reported, 2 * reference) <= threshold:
                c2a_info["fingerprint"] = "copper_loss_used_peak_current_squared"
            elif _em_relative_error(reported, reference / 3) <= threshold:
                c2a_info["fingerprint"] = "copper_loss_single_phase_not_three_phase"
            elif reported < reference * shortest_fraction(0.75):
                c2a_info["fingerprint"] = "copper_loss_2d_excluding_end_winding"
            conversion_note = "" if use_rms else f"按正弦波假设折算 I_peak={i_peak:g} A，"
            findings.append(AuditFinding(
                "C2_copper_loss_mismatch", "BLOCK",
                f"铜损与 3·I_rms²·R 不闭合：申报 Pcu={pcu:.2f} W，"
                f"{conversion_note}按 3×{i_rms:.2f}²×{r_ohm:.4f} 算得 {pcu_calc:.2f} W"
                f"（偏差 {rel_err*100:.1f}%）",
                ("Pcu", current_field, "R_phase"), c2a_info,
            ))
        report["details"]["C2a_copper_loss_ohm"] = c2a_info

    # ---- C2b: R = ρℓ/A；仅在已声明的绕组约束下判定改匝电阻 ----
    n_curr = n_series if n_series is not None else n_coil
    n_ref = _extract_val(params, "N_ref")
    if n_ref is None:
        n_ref = _extract_val(meta, "N_ref")
    r_ref_source, r_ref_fields = "params", params
    r_ref_raw = _extract_val(r_ref_fields, "R_ref")
    if r_ref_raw is None:
        r_ref_source, r_ref_fields = "meta", meta
        r_ref_raw = _extract_val(r_ref_fields, "R_ref")
    r_ref_unit = _extract_unit(r_ref_fields, "R_ref") or "Ohm"
    r_ref_ohm = _to_si(r_ref_raw, r_ref_unit, "Ohm")
    if ("C2b_turn_scaling_R" not in skip_checks and
            r_ohm is not None and r_ref_ohm is not None and r_ref_ohm > 0
            and n_curr is not None and n_curr > 0 and n_ref is not None and n_ref > 0):
        binary_ratio = n_curr / n_ref
        binary_quad, binary_linear = r_ref_ohm * binary_ratio ** 2, r_ref_ohm * binary_ratio
        _finite_calculation(binary_quad, binary_linear)
        if binary_quad == 0 or binary_linear == 0:
            raise ZeroDivisionError("turn_scaling_reference_underflow")
        ratio = shortest_fraction(n_curr) / shortest_fraction(n_ref)
        reported = _exact_si(r_raw, r_unit, "Ohm")
        reference = _exact_si(r_ref_raw, r_ref_unit, "Ohm")
        quadratic = reference * ratio ** 2
        linear = reference * ratio
        error_quadratic = abs(reported - quadratic) / quadratic
        error_linear = abs(reported - linear) / linear
        threshold = shortest_fraction(0.04)
        r_quad, r_lin = float(quadratic), float(linear)
        err_quad, err_lin = float(error_quadratic), float(error_linear)
        winding = _extract_palette(params, "R_phase")
        declared = winding.get("winding_constraint")
        model = declared if declared in ("fixed_wire", "fixed_total_copper") else None
        temp = winding.get("temp_basis")
        if r_ref_source == "params":
            ref_temp = _extract_palette(r_ref_fields, "R_ref").get("temp_basis")
        else:
            ref_temp = _c2b_meta_reference_temperature(temp, r_ref_fields)
        same_temp = same_temperature_basis(temp, ref_temp) if temp and ref_temp else None
        reference_basis = {
            "R_phase_path": "params.R_phase", "R_ref_path": f"{r_ref_source}.R_ref",
            "temperature_bases_match": same_temp,
        }
        if same_temp is False:
            reference_basis.update(R_phase_temp_basis=temp, R_ref_temp_basis=ref_temp)

        c2b_info = {
            "comparison": dict(reported=r_ohm, reference_linear=r_lin, reference_quadratic=r_quad,
                            relative_error_linear=err_lin, relative_error_quadratic=err_quad,
                            threshold=0.04, operator=">"),
            "declared_model": declared,
            "selected_model": model,
            "R_reported_Ohm": round(r_ohm, 5),
            "R_fixed_wire_Ohm": round(r_lin, 5),
            "R_fixed_total_copper_Ohm": round(r_quad, 5),
            "R_quadratic_theory_Ohm": round(r_quad, 5),
            "turns_ratio": round(float(ratio), 4),
            "rel_error_linear": round(err_lin, 5),
            "rel_error_quadratic": round(err_quad, 5),
            "reference_basis": reference_basis,
        }
        if model is None or same_temp is False:
            c2b_info["selected_model"] = None
            message = ("请声明 R_phase.palette.winding_constraint 为 fixed_wire 或 fixed_total_copper"
                       if model is None else f"请将 R_phase（{temp}）和 R_ref（{ref_temp}）折算到同温")
            findings.append(AuditFinding(
                "C2_turn_scaling_mismatch", "REVIEW",
                f"{message}；同温且平均匝长、材料及并联方式相同的参照为"
                f"固定线规 {r_lin:.5g} Ω、固定总净铜面积 {r_quad:.5g} Ω",
                ("R_phase", "R_ref"), c2b_info,
            ))
        else:
            report["checks_run"].append("C2b_turn_scaling_R")
            if model == "fixed_total_copper" and error_quadratic > threshold and error_linear <= shortest_fraction(0.03):
                c2b_info["fingerprint"] = "winding_resistance_linear_turn_scaling"
                findings.append(AuditFinding(
                    "C2_turn_scaling_linear_bug", "BLOCK",
                    f"已声明固定总净铜面积，应为 {r_quad:.5g} Ω；申报值 {r_ohm:.5g} Ω "
                    f"与固定线规的一次缩放 {r_lin:.5g} Ω 一致",
                    ("R_phase",), c2b_info,
                ))
            elif (error_linear if model == "fixed_wire" else error_quadratic) > threshold:
                expected_r = r_lin if model == "fixed_wire" else r_quad
                findings.append(AuditFinding(
                    "C2_turn_scaling_mismatch", "REVIEW",
                    f"绕组声明 {model} 对应 {expected_r:.5g} Ω，申报值为 {r_ohm:.5g} Ω",
                    ("R_phase",), c2b_info,
                ))
        report["details"]["C2b_turn_scaling_R"] = c2b_info

    # ---- C2c: 仅对实际提供的分子、分母计算面积比 ----
    kf = _extract_val(params, "K_f")
    if ("C2c_slot_fill_factor" not in skip_checks
            and kf is not None):
        areas = {}
        area_scales = {"": 1.0, "mm2": 1.0, "cm2": 100.0, "m2": 1e6}
        for key in ("A_cu_net", "A_cu_enamel", "A_env", "A_slot"):
            value = _extract_val(params, key)
            unit = _extract_unit(params, key).strip().replace("²", "2").replace("^", "")
            if value is not None and value > 0 and unit in area_scales:
                _finite_calculation(value * area_scales[unit])
                areas[key] = shortest_fraction(value) * shortest_fraction(area_scales[unit])
        definitions = {name: areas[num] / areas[den] for name, (num, den) in SLOT_FILL_AREAS.items()
                       if num in areas and den in areas}
        candidates = {name: float(value) for name, value in definitions.items()}
        declared = _extract_palette(params, "K_f").get("slot_fill_basis")
        if candidates:
            reported = shortest_fraction(kf)
            differences = {name: abs(reported - reference) for name, reference in definitions.items()}
            matched = [name for name, difference in differences.items() if difference <= shortest_fraction(0.015)]
            c2c_info = {
                "comparison": dict(reported=kf, references=candidates, threshold=0.015, match_operator="<=",
                                   differences={name: float(value) for name, value in differences.items()}),
                "K_f_reported": round(kf, 4),
                "declared_definition": declared,
                "computed_definitions": {name: round(value, 4) for name, value in candidates.items()},
                "matched_definitions": matched,
                "matched_definition": matched[0] if len(matched) == 1 else None,
            }
            if declared is not None and (not isinstance(declared, str) or declared not in candidates):
                findings.append(AuditFinding(
                    "C2_slot_fill_unmatched", "REVIEW",
                    f"槽满率声明 {declared} 缺少可核算的面积或口径说明",
                    ("K_f",), c2c_info,
                ))
            else:
                report["checks_run"].append("C2c_slot_fill_factor")
                if declared is not None and declared not in matched:
                    findings.append(AuditFinding(
                        "C2_slot_fill_unmatched", "BLOCK",
                        f"申报槽满率 {kf:.3f} 与声明口径 {declared} 的面积比 "
                        f"{candidates[declared]:.4f} 不闭合", ("K_f",), c2c_info,
                    ))
                elif not matched:
                    findings.append(AuditFinding(
                        "C2_slot_fill_unmatched", "REVIEW",
                        f"申报槽满率 {kf:.3f} 与现有面积比均不闭合，请明确分子与分母",
                        ("K_f",), c2c_info,
                    ))
                elif len(candidates) > 1:
                    findings.append(AuditFinding(
                        "C2_slot_fill_basis_note", "INFO",
                        f"申报槽满率 {kf:.3f} 与以下口径相容：{', '.join(matched)}",
                        ("K_f",), c2c_info,
                    ))
            report["details"]["C2c_slot_fill_factor"] = c2c_info

    # ---- C3: 机械功率与效率分母闭合（含误用 P_out 作分母指纹识别） ----
    p_out = _extract_val(params, "P_out")
    t_out = _extract_val(params, "T_out")
    if ("C3a_mech_power" not in skip_checks
            and p_out is not None and t_out is not None and n_rpm is not None):
        report["checks_run"].append("C3a_mech_power")
        p_calc = t_out * (2.0 * math.pi * float(n_rpm) / 60.0)
        power_approx = reported_exact = None
        if math.isfinite(p_calc) and math.isfinite(p_out):
            speed = _em_fraction(params, "n_rpm", float(n_rpm))
            power_approx = _em_fraction(params, "T_out", t_out) * angular_speed_approx(speed)
            reported_exact = _em_fraction(params, "P_out", p_out)
        comparison = _pi_relative_comparison(p_out, p_calc, power_approx, C3A_MECHANICAL_POWER_RELATIVE_THRESHOLD,
                                             reported_exact=reported_exact)
        rel_err = comparison["relative_error"]
        c3a_info = {
            "comparison": comparison,
            "P_out_reported_W": round(p_out, 3),
            "P_out_calc_Tw_W": round(p_calc, 3),
            "rel_error": round(rel_err, 5),
        }
        if comparison["exceeds_threshold"]:
            findings.append(AuditFinding(
                "C3_mech_power_mismatch", "BLOCK",
                f"机械输出功率不闭合：申报 P_out={p_out:.2f} W，"
                f"由 T·ω ({t_out} N·m @ {n_rpm} rpm) 算得 {p_calc:.2f} W"
                f"（偏差 {rel_err*100:.2f}%）",
                ("P_out", "T_out", "n_rpm"), c3a_info,
            ))
        report["details"]["C3a_mech_power"] = c3a_info

    eta_pct = _extract_val(params, "eta")
    p_loss = _extract_val(params, "P_loss")

    if ("C3b_efficiency_closure" not in skip_checks
            and eta_pct is not None and p_out is not None and p_out > 0 and p_loss is not None and p_loss >= 0):
        report["checks_run"].append("C3b_efficiency_closure")
        _finite_calculation(p_out + p_loss, (1.0 - p_loss / p_out) * 100.0)
        output = _em_fraction(params, "P_out", p_out)
        loss = _em_fraction(params, "P_loss", p_loss)
        reported = _em_fraction(params, "eta", eta_pct)
        true_efficiency = 100 * output / (output + loss)
        wrong_efficiency = 100 * (1 - loss / output)  # 误用 P_out 作分母
        true_difference = abs(reported - true_efficiency)
        wrong_difference = abs(reported - wrong_efficiency)
        threshold = shortest_fraction(C3B_EFFICIENCY_DIFFERENCE_THRESHOLD_PP)
        exceeds, alternate_within = true_difference > threshold, wrong_difference <= threshold
        eta_true_in, eta_wrong_out = float(true_efficiency), float(wrong_efficiency)
        diff_true, diff_wrong = float(true_difference), float(wrong_difference)
        c3b_info: Dict[str, Any] = {
            "comparison": dict(reported=eta_pct, reference=eta_true_in, alternate=eta_wrong_out,
                               difference=diff_true, alternate_difference=diff_wrong,
                               threshold=C3B_EFFICIENCY_DIFFERENCE_THRESHOLD_PP, operator=">",
                               exceeds_threshold=exceeds, alternate_within_threshold=alternate_within),
            "eta_reported_pct": round(eta_pct, 3),
            "eta_input_denom_pct": round(eta_true_in, 3),
            "eta_output_denom_pct": round(eta_wrong_out, 3),
            "P_out_W": round(p_out, 3),
            "P_loss_W": round(p_loss, 3),
            "diff_from_true_pp": round(diff_true, 4),
        }
        if exceeds:
            if alternate_within:
                c3b_info["fingerprint"] = "efficiency_output_power_as_denominator"
                findings.append(AuditFinding(
                    "C3_efficiency_denom_bug", "REVIEW",
                    f"效率分母口径错误：申报 η={eta_pct:.2f}% 等于 1 - P_loss/P_out "
                    f"（{eta_wrong_out:.2f}%，误用输出功率作分母）；"
                    f"按严格定义 P_out/(P_out+P_loss) 应为 {eta_true_in:.2f}%"
                    f"（差 {float(true_efficiency - reported):+.2f} 个百分点）",
                    ("eta", "P_out", "P_loss"), c3b_info,
                ))
            else:
                findings.append(AuditFinding(
                    "C3_efficiency_mismatch", "BLOCK",
                    f"效率与损耗不闭合：申报 η={eta_pct:.2f}%，"
                    f"按 P_out={p_out:.1f} W、P_loss={p_loss:.2f} W 算得 {eta_true_in:.2f}%"
                    f"（差 {diff_true:.2f} 个百分点）",
                    ("eta", "P_out", "P_loss"), c3b_info,
                ))
        report["details"]["C3b_efficiency_closure"] = c3b_info

    return report, findings


# ==========================================================================
# 引擎 B：热网络反推与多工况自洽性审计（I1 ~ I4）
# ==========================================================================


def kcl_diagnostic_notes(detail: Mapping[str, Any]) -> List[str]:
    """审计与预审共用的排查线索。候选只解释偏差，不参与拦截判定。"""
    notes = []
    comparison = detail.get("comparison")
    candidates = detail.get("Tw_fingerprint_candidates")
    if candidates:
        prefix = "绕组可能原因" if len(candidates) == 1 else "绕组有多种可能原因，仅凭温度无法区分"
        notes.append(prefix + "：" + "；".join(
            f"[{c['fingerprint']}] {c['check']}" for c in candidates))
    elif candidates == []:
        windows = comparison.get("Tw_windows") if isinstance(comparison, Mapping) else None
        if isinstance(windows, list) and any(isinstance(window, Mapping) and window.get("matched")
                                             and window.get("projection_unavailable") for window in windows):
            notes.append("绕组有匹配线索的显示量不可表示，精确依据见比较记录")
        else:
            notes.append("绕组未匹配已知指纹，请核对损耗分配和测温位置")
    elif detail.get("Tw_fingerprint"):  # 兼容仅含单值指纹的旧报告
        notes.append(f"绕组可能原因：待核对 {detail['Tw_fingerprint']}")
    if detail.get("Tr_fingerprint"):
        notes.append(f"转子可能原因：[{detail['Tr_fingerprint']}] 核对转子热阻是否接到绕组 Tw 而非定子 Ts")
    if isinstance(comparison, Mapping):
        for node in ("Tw", "Tr"):
            reported = comparison.get(f"{node}_reported_C")
            if (comparison.get(f"{node}_exceeded") is True and comparison.get(f"{node}_projection_unavailable")
                    and None in (comparison.get(f"{node}_model_C"), comparison.get(f"{node}_residual_K"))
                    and type(reported) in (int, float)):
                notes.append(f"申报 {node}={reported:g}℃，复算温度或残差不可投影，按精确残差判定超差")
    return notes


def _rounded_projection(value, places):
    projected = finite_float_projection(value) if value is not None else None
    return round(projected, places) if projected is not None else None


def _projection_text(value, places):
    projected = finite_float_projection(value)
    return f"{projected:.{places}f}" if projected is not None else "超出显示范围（精确值见报告）"


def _projection_unavailable(projected):
    return {key: FLOAT_PROJECTION_UNAVAILABLE for key, value in projected.items() if value is None}


def _thermal_residual_evidence(node, reported, model, limit):
    residual = reported - model
    values = {"reported_C": reported, "model_C": model, "residual_K": residual, "limit_K": limit}
    projected = {key: finite_float_projection(value) for key, value in values.items()}
    comparison = {f"{node}_{key}": value for key, value in projected.items()}
    comparison[f"{node}_exact"] = {key: str(value) for key, value in values.items()}
    unavailable = _projection_unavailable(projected)
    exceeded = abs(residual) > limit
    if unavailable:
        comparison[f"{node}_projection_unavailable"] = unavailable
    if not exceeded and any(abs(values[key]) > sys.float_info.max for key in unavailable):
        comparison[f"{node}_comparison_unavailable"] = "numeric_projection_unavailable"
    else:
        comparison[f"{node}_exceeded"] = exceeded
    return comparison


def _thermal_window(value, tolerance, reported):
    """按精确值核对诊断窗口，保存超出显示范围的候选及差值。"""
    low, high = value - tolerance, value + tolerance
    values = {"low_C": low, "high_C": high, "reference_C": value, "difference_K": abs(reported - value)}
    projected = {key: finite_float_projection(number) for key, number in values.items()}
    window = {"low_C": projected["low_C"], "high_C": projected["high_C"],
              "low_exact_C": str(low), "high_exact_C": str(high), "matched": low <= reported <= high}
    unavailable = _projection_unavailable(projected)
    if unavailable:
        window["projection_unavailable"] = unavailable
        for key, exact_key in (("reference_C", "reference_exact_C"), ("difference_K", "difference_exact_K")):
            if key in unavailable:
                window[key] = None
                window[exact_key] = str(values[key])
    display = None
    if window["matched"] and not any(abs(values[key]) > sys.float_info.max for key in unavailable):
        # 候选沿用 3/4 位舍入显示。下溢可显示为舍入零，精确值和不可投影原因仍在窗口中。
        display = {"value_C": round(float(value), 3), "diff_K": round(float(values["difference_K"]), 4)}
    return window, display


def _explicit_zero_eddy(params):
    raw = params.get("Peddy")
    value = raw.get("value") if isinstance(raw, Mapping) else getattr(raw, "value", raw)
    return type(value) in (int, float) and value == 0


def audit_thermal_kcl_and_inversion(
    params: Mapping[str, Any],
    reported: Optional[Mapping[str, Any]] = None,
    meta: Optional[Mapping[str, Any]] = None,
    *, skip_i1: bool = False, skip_i2: bool = False, rejected=(), thermal_inputs_used=None,
) -> Tuple[Dict[str, Any], List[AuditFinding]]:
    """单工况热网络反推与 KCL 守恒残差审计（I1 & I2）。

    正式入口先归一单位并记录拒收。直接调用须使用公式单位，且传入既有 rejected 和停审标志。

    数据来源：
      - 损耗 Pcu, Pfe, [Peddy] 与环境温度 Ta 来自 params；
      - 申报温度 Tw, [Tr], [Ts] 可来自 reported 字典（如 case["_ai_reported"] 或 case["reported"]），
        也可直接作为 params["Tw"], params["Tr"], params["Ts"] 传入；
      - 若同时给出了 Rws, Rsa, [Rrs]，则运行 I1（KCL 残差与 6 种错法指纹识别）；
      - 无论是否给热阻，只要给了申报温度 Tw，就运行 I2（反推隐含热阻、物理正定性与 Boglietti 量级对照）。
    """
    meta = dict(meta or {})
    rep = dict(reported or {})
    findings: List[AuditFinding] = []
    out: Dict[str, Any] = {"checks_run": []}

    pcu0 = _extract_val(params, "Pcu")
    pfe = _extract_val(params, "Pfe")
    declared_peddy = _extract_val(params, "Peddy")
    peddy = _first_value(declared_peddy, 0.0)
    ta = _extract_val(params, "Ta")
    declared_alpha = alpha = _extract_val(params, "alpha")
    if alpha is None:
        alpha = ALPHA_CU_DEFAULT
    declared_tref = tref = _extract_val(params, "Tref")
    if tref is None:
        tref = TREF_DEFAULT

    rws = _extract_val(params, "Rws")
    rsa = _extract_val(params, "Rsa")
    zero_eddy = "Peddy" not in rejected and _explicit_zero_eddy(params)
    rrs = None if zero_eddy or "Rrs" in rejected else _extract_val(params, "Rrs")

    tw_rep = rep.get("Tw") if rep.get("Tw") is not None else _extract_val(params, "Tw")
    tr_rep = rep.get("Tr") if rep.get("Tr") is not None else _extract_val(params, "Tr")
    ts_rep = rep.get("Ts") if rep.get("Ts") is not None else _extract_val(params, "Ts")

    if pcu0 is None or pfe is None or ta is None:
        return out, findings

    # ------------------------------------------------------------------
    # I1: 当同时给出了 (Rws, Rsa) 和申报温度 Tw_rep 时，检验 KCL 与热反馈方程自洽性
    # ------------------------------------------------------------------
    tw_ready = tw_rep is not None and not {"Tw", "Tw_unc"} & set(rejected)
    tr_basis_ready = not {"Tr", "Tr_unc", "Peddy"} & set(rejected) and (zero_eddy or "Rrs" not in rejected)
    tr_ready = (tr_rep is not None and tr_basis_ready and declared_peddy is not None
                and (rrs is not None or zero_eddy))
    if not skip_i1 and rws is not None and rsa is not None and (tw_ready or tr_ready):
        out["checks_run"].append("I1_thermal_kcl")
        if alpha != 0 and pcu0 != 0:
            # 精确反馈为零时不求无关的二进制热阻和。非零反馈仍使用原保护。
            _finite_calculation(rws + rsa, alpha * (rws + rsa) * pcu0)
        (exact_alpha, exact_rws, exact_rsa, exact_pcu, exact_pfe, exact_peddy, exact_ta, exact_tref) = map(
            shortest_fraction, (alpha, rws, rsa, pcu0, pfe, peddy, ta, tref))
        req = exact_rws + exact_rsa
        stator_loss = exact_pfe + exact_peddy
        gain = thermal_feedback_gain(exact_alpha, exact_rws, exact_rsa, exact_pcu)
        g_true = float(gain)
        i1_used = (thermal_inputs_used.setdefault("I1_thermal_kcl", {})
                   if thermal_inputs_used is not None else None)
        if i1_used is not None:
            i1_used["alpha"] = (alpha, declared_alpha is None)
        # 门槛随申报的读数不确定度放宽：真实台架 ±2 K 的电偶误差不该被当成建模错误。
        tw_unc = _declared_uncertainty(rep, "Tw_unc")
        tr_unc = _declared_uncertainty(rep, "Tr_unc")
        base_tol = shortest_fraction(KCL_TOL_K)
        tol_tw = base_tol + shortest_fraction(tw_unc)
        tol_tr = base_tol + shortest_fraction(tr_unc)
        i1_detail: Dict[str, Any] = {
            "Tw_reported_C": round(float(tw_rep), 3) if tw_ready else None,
            "Tr_reported_C": round(float(tr_rep), 3) if tr_rep is not None else None,
            "g_true": round(g_true, 5),
            # 保留旧摘要，同时记录实际比较量，不能用三位小数回推边界判定。
            "comparison": {"gain": g_true, "gain_exact": str(gain),
                           "Tw_reported_C": float(tw_rep) if tw_ready else None,
                           "Tw_limit_K": float(tol_tw), "Tw_window_K": TW_FINGERPRINT_TOL_K},
            "tolerance_K": {"Tw": round(float(tol_tw), 3), "Tr": round(float(tol_tr), 3)},
            "declared_uncertainty_K": {"Tw": tw_unc, "Tr": tr_unc},
        }

        if gain >= 1:
            i1_detail["status"] = "feedback_divergent_g_ge_1"
            reported_nodes = tuple(node for node, ready in (("Tw", tw_ready), ("Tr", tr_ready)) if ready)
            findings.append(AuditFinding(
                "I1_feedback_unstable", "BLOCK",
                f"申报参数的热反馈增益 g = α·(Rws+Rsa)·Pcu = {g_true:.3f} ≥ 1.0："
                f"线性稳态解不存在（热失稳），但对方却报出了有限稳态温度",
                ("Rws", "Rsa", "Pcu", *reported_nodes), i1_detail,
            ))
        else:
            # 1) 真实满足 KCL 的不动点解
            n_true = thermal_winding_numerator(exact_ta, exact_tref, exact_rsa, req, exact_pcu, stator_loss)
            feedback_gap = 1 - gain
            tw_true = exact_tref + n_true / feedback_gap
            pcu_true = exact_pcu * (1 + exact_alpha * (tw_true - exact_tref))
            ts_true = exact_ta + exact_rsa * (pcu_true + stator_loss)
            _finite_calculation(n_true, tw_true, pcu_true, ts_true)
            if i1_used is not None:
                i1_used["Peddy"] = (peddy, declared_peddy is None)
                i1_used["Tref"] = (tref, declared_tref is None)
            tr_true = None
            rotor_rise = None
            if tr_basis_ready and rrs is not None and peddy > 0:
                rotor_rise = shortest_fraction(rrs) * exact_peddy
                tr_true = ts_true + rotor_rise
            elif tr_ready and zero_eddy:
                # 零涡流没有转子支路温降。缺失的涡流证据不能推出这一关系。
                tr_true = ts_true

            i1_detail["Ts_kcl_true_C"] = _rounded_projection(ts_true, 3)
            i1_detail["Tr_kcl_true_C"] = _rounded_projection(tr_true, 3)
            comparison = i1_detail["comparison"]
            if i1_detail["Ts_kcl_true_C"] is None:
                comparison["Ts_model_exact_C"] = str(ts_true)
                comparison["Ts_projection_unavailable"] = {"model_C": FLOAT_PROJECTION_UNAVAILABLE}
            if not tr_ready and tr_true is not None and i1_detail["Tr_kcl_true_C"] is None:
                comparison["Tr_model_exact_C"] = str(tr_true)
                comparison["Tr_projection_unavailable"] = {"model_C": FLOAT_PROJECTION_UNAVAILABLE}
            tw_input = shortest_fraction(float(tw_rep)) if tw_ready else None
            if tw_ready:
                i1_detail["Tw_kcl_true_C"] = _rounded_projection(tw_true, 3)
                comparison.update(_thermal_residual_evidence("Tw", tw_input, tw_true, tol_tw))
                i1_detail["Tw_residual_K"] = _rounded_projection(comparison["Tw_residual_K"], 3)

                # 2) 仅对已知超差评估诊断假设，不影响主模型的可执行性。
                if comparison.get("Tw_exceeded"):
                    tw_cold = exact_ta + exact_rsa * stator_loss + req * exact_pcu
                    pcu_1step = exact_pcu * (1 + exact_alpha * (tw_cold - exact_tref))
                    tw_1step = exact_ta + exact_rsa * stator_loss + req * pcu_1step

                    g_no_rsa = thermal_feedback_gain(exact_alpha, exact_rws, 0, exact_pcu)
                    tw_no_rsa_pcu = (
                        (exact_ta + exact_rsa * stator_loss + exact_rws * exact_pcu * (1 - exact_alpha * exact_tref))
                        / (1 - g_no_rsa) if g_no_rsa < 1 else None
                    )
                    tw_pfe_thru_rws = exact_tref + thermal_winding_numerator(
                        exact_ta, exact_tref, req, req, exact_pcu, stator_loss) / feedback_gap
                    tw_no_peddy = exact_tref + thermal_winding_numerator(
                        exact_ta, exact_tref, exact_rsa, req, exact_pcu, exact_pfe) / feedback_gap
                    hypotheses = {
                        "kcl_missing_pcu_in_rsa": (tw_no_rsa_pcu, "核对定子到环境的温升是否漏算 Rsa·Pcu"),
                        "unconverged_cold": (tw_cold, "核对铜损是否直接用了冷态值，未按温度修正"),
                        "unconverged_1step": (tw_1step, "查看迭代记录，核对铜损是否只更新了一次"),
                        "kcl_pfe_through_rws": (tw_pfe_thru_rws, "核对绕组热阻 Rws 支路是否误计铁损"),
                        "kcl_missing_peddy": (tw_no_peddy, "核对定子热流合计是否漏掉涡流损耗 Peddy"),
                    }
                    # 用未舍入值检查闭区间；按标识排序只为输出稳定，不表示可能性。
                    matches = []
                    windows = []
                    for fp, (value, hint) in sorted(hypotheses.items()):
                        if value is None:
                            continue
                        window, display = _thermal_window(value, shortest_fraction(TW_FINGERPRINT_TOL_K), tw_input)
                        windows.append({"fingerprint": fp, **window})
                        if display is not None:
                            matches.append({"fingerprint": fp, **display, "check": hint})
                    i1_detail["comparison"]["Tw_windows"] = windows
                    i1_detail["Tw_fingerprint_candidates"] = matches
                    # 可显示的候选只有一个时，也须确认其为唯一精确匹配。
                    if len(matches) == 1 and sum(window["matched"] for window in windows) == 1:
                        match = matches[0]
                        i1_detail["Tw_fingerprint"] = match["fingerprint"]
                        i1_detail["Tw_fingerprint_value_C"] = match["value_C"]
                        i1_detail["Tw_fingerprint_diff_K"] = match["diff_K"]

            # 3) 转子温度 Tr 残差与拓扑挂错指纹
            if tr_ready and tr_true is not None:
                tr_input = shortest_fraction(float(tr_rep))
                tr_window = 0.15
                comparison.update(_thermal_residual_evidence("Tr", tr_input, tr_true, tol_tr),
                                  Tr_window_K=tr_window)
                i1_detail["Tr_residual_K"] = _rounded_projection(comparison["Tr_residual_K"], 3)
                # 指纹：Tr = Tw_rep + Rrs * Peddy（把转子热阻挂在绕组 Tw 上而非定子 Ts 上）
                if (tw_ready and rotor_rise is not None and comparison.get("Tr_exceeded")
                        and abs(tw_input - ts_true) > tol_tw):
                    tr_on_winding = tw_input + rotor_rise
                    window, display = _thermal_window(tr_on_winding, shortest_fraction(tr_window), tr_input)
                    comparison["Tr_candidate_window"] = window
                    if window["low_C"] is None or window["high_C"] is None:
                        comparison.setdefault("Tr_projection_unavailable", {})["candidate_window_C"] = (
                            FLOAT_PROJECTION_UNAVAILABLE)
                    if display is not None:
                        i1_detail["Tr_fingerprint"] = "topo_rotor_on_winding"
                        i1_detail["Tr_fingerprint_value_C"] = display["value_C"]
                        i1_detail["Tr_fingerprint_diff_K"] = display["diff_K"]

            exceeded = tuple(node for node in ("Tw", "Tr") if comparison.get(f"{node}_exceeded"))
            if exceeded:
                fields = (*exceeded, "Rws", "Rsa", "Pcu")
                if "Tr" in exceeded:
                    fields += ("Peddy",)
                    if rotor_rise is not None:
                        fields += ("Rrs",)
                msg_parts = ["申报温度与给定损耗/热阻不满足稳态热流守恒（KCL）"]
                for node in ("Tw", "Tr"):
                    if f"{node}_residual_K" not in comparison or comparison.get(f"{node}_comparison_unavailable"):
                        continue
                    residual = comparison[f"{node}_residual_K"]
                    model = comparison[f"{node}_model_C"]
                    if residual is not None and model is not None:
                        msg_parts.append(f"申报 {node}={comparison[f'{node}_reported_C']:.3f}℃，"
                                         f"模型复算 {model:.3f}℃（偏差 {residual:+.3f} K）")
                msg_parts.extend(kcl_diagnostic_notes(i1_detail))
                findings.append(AuditFinding(
                    "I1_kcl_violation", "BLOCK",
                    "；".join(msg_parts),
                    fields, i1_detail,
                ))
        out["I1_kcl"] = i1_detail

    # ------------------------------------------------------------------
    # I2: 从申报温度 + 损耗反推隐含热阻（Implied Thermal Resistances）
    # ------------------------------------------------------------------
    if not skip_i2 and tw_rep is not None:
        out["checks_run"].append("I2_implied_resistance")
        tw_v = float(tw_rep)
        exact_tw, exact_ta, exact_tref, exact_alpha, exact_pcu, exact_pfe, exact_peddy = map(
            shortest_fraction, (tw_v, ta, tref, alpha, pcu0, pfe, peddy))
        pcu_at_tw = exact_pcu * (1 + exact_alpha * (exact_tw - exact_tref))
        ptot_at_tw = pcu_at_tw + exact_pfe + exact_peddy
        delta_tw_ta = exact_tw - exact_ta
        _finite_calculation(pcu_at_tw, ptot_at_tw, delta_tw_ta)
        if thermal_inputs_used is not None:
            thermal_inputs_used["I2_implied_resistance"] = {
                "Peddy": (peddy, declared_peddy is None),
                "Tref": (tref, declared_tref is None),
                "alpha": (alpha, declared_alpha is None),
            }

        exact = dict(Tw_C=exact_tw, Ta_C=exact_ta, rise_K=delta_tw_ta,
                     Pcu_W=pcu_at_tw, total_loss_W=ptot_at_tw)
        nonpositive = {key: exact[key] <= 0 for key in ("rise_K", "Pcu_W", "total_loss_W")}
        comparison = {"threshold": 0.0, "operator": "<=", "nonpositive": nonpositive}
        i2_detail: Dict[str, Any] = {
            "comparison": comparison,
            "Tw_C": round(tw_v, 3),
            "Ta_C": round(ta, 3),
            "Pcu_at_Tw_W": _rounded_projection(pcu_at_tw, 3),
            "Ptot_at_Tw_W": _rounded_projection(ptot_at_tw, 3),
        }

        rsa_implied = None
        if any(nonpositive.values()):
            i2_detail["valid"] = False
            findings.append(AuditFinding(
                "I2_non_positive_temp_rise", "BLOCK",
                f"申报绕组温度 Tw={tw_v:.2f}℃ 不高于环境温度 Ta={ta:.2f}℃（或热态铜损 ≤ 0）："
                f"隐含热阻非正，违反热力学第二定律",
                ("Tw", "Ta"), i2_detail,
            ))
        else:
            # 严格代数上下界（无需 Ts）：
            # Tw - Ta = Rws * Pcu(Tw) + Rsa * Ptot(Tw)
            # 当 Rws -> 0 时，Rsa 取严格上界 (Tw - Ta) / Ptot(Tw)，同时也是 Req 的下界
            # 当 Rsa -> 0 时，Rws 取严格上界 (Tw - Ta) / Pcu(Tw)，同时也是 Req 的上界
            req_min = delta_tw_ta / ptot_at_tw
            req_max = delta_tw_ta / pcu_at_tw
            exact.update(Req_min_KpW=req_min, Req_max_KpW=req_max, Rsa_upper_bound_KpW=req_min)
            i2_detail["Req_strict_bounds_KpW"] = [_rounded_projection(bound, 5) for bound in (req_min, req_max)]
            i2_detail["Rsa_upper_bound_KpW"] = _rounded_projection(req_min, 5)

            # 若同时给出了 Ts_rep，则完全解耦反推 Rws, Rsa, Rrs
            if ts_rep is not None:
                ts_v = float(ts_rep)
                exact_ts = shortest_fraction(ts_v)
                rws_implied = (exact_tw - exact_ts) / pcu_at_tw
                rsa_implied = (exact_ts - exact_ta) / ptot_at_tw
                req_implied = rws_implied + rsa_implied
                exact.update(Ts_C=exact_ts, Rws=rws_implied, Rsa=rsa_implied)
                i2_detail["Rws_implied_KpW"] = _rounded_projection(rws_implied, 5)
                i2_detail["Rsa_implied_KpW"] = _rounded_projection(rsa_implied, 5)
                i2_detail["Req_implied_KpW"] = _rounded_projection(req_implied, 5)
                if i2_detail["Req_implied_KpW"] is None:
                    exact["Req_implied_KpW"] = req_implied
                if req_implied > 0:
                    share = rws_implied / req_implied
                    i2_detail["Rws_share"] = _rounded_projection(share, 4)
                    if i2_detail["Rws_share"] is None:
                        exact["Rws_share"] = share
                nonpositive.update(Rws=rws_implied <= 0, Rsa=rsa_implied <= 0)
                if nonpositive["Rws"] or nonpositive["Rsa"]:
                    findings.append(AuditFinding(
                        "I2_negative_implied_R", "BLOCK",
                        f"由节点温度 (Tw={tw_v}℃, Ts={ts_v}℃, Ta={ta}℃) 反推的热阻出现非正值："
                        f"Rws={_projection_text(rws_implied, 4)} K/W, Rsa={_projection_text(rsa_implied, 4)} K/W",
                        ("Tw", "Ts", "Ta"), i2_detail,
                    ))
                if tr_rep is not None and peddy > 0:
                    exact_tr = shortest_fraction(float(tr_rep))
                    rrs_implied = (exact_tr - exact_ts) / exact_peddy
                    exact.update(Tr_C=exact_tr, Rrs=rrs_implied)
                    i2_detail["Rrs_implied_KpW"] = _rounded_projection(rrs_implied, 5)
                    nonpositive["Rrs"] = rrs_implied <= 0
                    if nonpositive["Rrs"]:
                        findings.append(AuditFinding(
                            "I2_negative_implied_Rrs", "BLOCK",
                            f"反推转子热阻 Rrs=(Tr-Ts)/Peddy={_projection_text(rrs_implied, 4)} K/W ≤ 0",
                            ("Tr", "Ts", "Peddy"), i2_detail,
                        ))
            # 若未给 Ts，但给了 Rsa，则可反推隐含 Rws_implied
            elif rsa is not None and not {"Ts", "Rsa"} & set(rejected):
                exact_rsa = shortest_fraction(rsa)
                ts_from_rsa = exact_ta + exact_rsa * ptot_at_tw
                rws_imp_given_rsa = (exact_tw - ts_from_rsa) / pcu_at_tw
                exact.update(Rsa_declared=exact_rsa, Ts_from_Rsa=ts_from_rsa, Rws_given_Rsa=rws_imp_given_rsa)
                i2_detail["Rws_implied_given_Rsa_KpW"] = _rounded_projection(rws_imp_given_rsa, 5)
                nonpositive["Rws_given_Rsa"] = rws_imp_given_rsa <= 0
                if nonpositive["Rws_given_Rsa"]:
                    findings.append(AuditFinding(
                        "I2_negative_implied_Rws", "BLOCK",
                        f"在给定 Rsa={rsa} K/W 下，仅定子到环境温升就使铁芯达 {_projection_text(ts_from_rsa, 2)}℃，"
                        f"达到或高于申报绕组温度 Tw={tw_v:.2f}℃ ⇒ 隐含 Rws={_projection_text(rws_imp_given_rsa, 4)} K/W ≤ 0",
                        ("Tw", "Rsa"), i2_detail,
                    ))

        # Boglietti 2008 Eq.(2) 机壳散热系数对照（当提供 A_case 时）
        a_case = _first_value(_extract_val(params, "A_case"), meta.get("A_case"))
        rsa_to_check = None
        if not {"A_case", "Ts"} & set(rejected) and a_case is not None and float(a_case) > 0:
            # 由有效 Ts 反推时无需申报 Rsa。沿用原门控，仅在备用分支读申报热阻。
            rsa_to_check = rsa_implied
            if rsa_to_check is None and rsa is not None and "Rsa" not in rejected:
                rsa_to_check = shortest_fraction(rsa)
        if rsa_to_check is not None and rsa_to_check > 0:
            a_m2 = float(a_case)
            area = shortest_fraction(a_m2)
            # R0 系数与 h0 是既有的独立参考量，各自使用原定义。
            coefficient = shortest_fraction(BOGLIETTI_R0_COEFF)
            natural_h = shortest_fraction(BOGLIETTI_H0)
            r0_boglietti = coefficient / area
            h_eff = 1 / (rsa_to_check * area)
            mult = h_eff / natural_h
            cooling = str(meta.get("cooling_type") or "").strip().lower()
            cooling_values = dict(A_case_m2=area, Rsa_KpW=rsa_to_check, R0_coefficient=coefficient,
                                  R0_natural_KpW=r0_boglietti, H0_W_m2K=natural_h, h_eff_W_m2K=h_eff,
                                  multiplier=mult)
            from_ts = rsa_implied is not None
            cooling_fields = ("Ts",) if from_ts else ("Rsa",)
            projected = {key: finite_float_projection(value) for key, value in cooling_values.items()}
            cooling_comparison = {
                **projected,
                "exact": {key: str(value) for key, value in cooling_values.items()},
                "Rsa_source": "Ts_inversion" if from_ts else "declared_Rsa",
                "range": None,
            }
            unavailable = _projection_unavailable(projected)
            if unavailable:
                cooling_comparison["projection_unavailable"] = unavailable
            comparison["cooling"] = cooling_comparison
            h_report = cooling_comparison["h_eff_W_m2K"]
            mult_report = cooling_comparison["multiplier"]
            r0_report = cooling_comparison["R0_natural_KpW"]
            i2_detail["boglietti_R0_natural_KpW"] = _rounded_projection(r0_report, 4)
            i2_detail["implied_h_eff_W_m2K"] = _rounded_projection(h_report, 2)
            i2_detail["multiplier_vs_natural_convection"] = _rounded_projection(mult_report, 2)

            if cooling in COOLING_MULTIPLIER_REF:
                lo_m, hi_m = COOLING_MULTIPLIER_REF[cooling]
                lo_exact, hi_exact = map(shortest_fraction, (lo_m, hi_m))
                within = lo_exact <= mult <= hi_exact
                cooling_comparison["range"] = {
                    "cooling_type": cooling, "lower": lo_m, "upper": hi_m, "operator": "<=",
                    "lower_exact": str(lo_exact), "upper_exact": str(hi_exact), "within": within,
                }
                if not within:
                    displayed = f"{mult_report:.1f}" if mult_report is not None else None
                    boundary, direction = (lo_m, "低于参考下界") if mult < lo_exact else (hi_m, "高于参考上界")
                    note = ""
                    if displayed == f"{boundary:.1f}":
                        note = (f"。倍率按一位小数展示，原始倍率{direction} {boundary}×。"
                                "精确分数见 comparison.cooling.exact.multiplier，边界见 comparison.cooling.range")
                    quantity = (f"隐含机壳换热系数 h_eff={h_report:.1f} W/(m²·K)（为 Boglietti 自然对流基准 "
                                f"5.95 的 {displayed}×），" if h_report is not None and displayed is not None else
                                "换热系数或倍率超出显示范围，按精确倍率判定")
                    findings.append(AuditFinding(
                        "I2_cooling_regime_mismatch", "REVIEW",
                        f"{quantity}超出所声明冷却方式 {cooling!r} 的参考量级 [{lo_m}, {hi_m}]×" + note,
                        cooling_fields, i2_detail,
                    ))
            else:
                findings.append(AuditFinding(
                    "I2_boglietti_cooling_ref", "INFO",
                    f"Boglietti 2008 机壳散热对照：A_case={a_m2:.4f} m² 的裸机壳自然对流基准 "
                    f"R0={_projection_text(r0_boglietti, 2)} K/W；当前 Rsa={_projection_text(rsa_to_check, 3)} K/W 对应 "
                    f"h_eff={_projection_text(h_eff, 1)} W/(m²·K)（自然对流的 {_projection_text(mult, 1)}×）",
                    cooling_fields, i2_detail,
                ))

        projected = {key: finite_float_projection(value) for key, value in exact.items()}
        unavailable = _projection_unavailable(projected)
        if unavailable:
            comparison["projection_unavailable"] = unavailable
        comparison.update(projected)
        comparison["exact"] = {key: str(value) for key, value in exact.items()}
        out["I2_implied"] = i2_detail

    return out, findings


# ==========================================================================
# 引擎 B-3：多工况集合成员交集检验（Set-Membership / Bounded-Error Inversion）
# ==========================================================================


def _rank_products(xs: Sequence[float], ys: Sequence[float]) -> Optional[Tuple[int, int, int]]:
    """用二倍平均秩的中心值计算交叉积和两侧平方和。"""
    n = len(xs)
    if n < 3 or len(ys) != n:
        return None

    def centered_doubled_ranks(values):
        indexed = sorted(enumerate(values), key=lambda item: item[1])
        ranks = [0] * n
        i = 0
        while i < n:
            j = i
            while j + 1 < n and indexed[j + 1][1] == indexed[i][1]:
                j += 1
            # 并列的一基秩平均值乘二后为 i+j+2，全列的二倍平均秩为 n+1。
            centered = i + j + 2 - (n + 1)
            for k in range(i, j + 1):
                ranks[indexed[k][0]] = centered
            i = j + 1
        return ranks

    left, right = centered_doubled_ranks(xs), centered_doubled_ranks(ys)
    return (sum(a * b for a, b in zip(left, right)),
            sum(a * a for a in left), sum(b * b for b in right))


def _rank_projection(products):
    """沿用基于原秩尺度的浮点展示，退化秩列仍按零处理。"""
    if products is None:
        return 0.0
    cross, left_square, right_square = products
    if not left_square or not right_square:
        return 0.0
    return (cross / 4) / (math.sqrt(left_square / 4) * math.sqrt(right_square / 4))


def _rank_corr(xs: Sequence[float], ys: Sequence[float]) -> float:
    """仅需展示时返回 Spearman 秩相关的原浮点投影。"""
    return _rank_projection(_rank_products(xs, ys))


def _rank_comparison(products, threshold):
    """在非负阈值下比较秩相关绝对值的平方，避免平方根的舍入参与判定。"""
    comparison = {"absolute_threshold": float(threshold), "absolute_threshold_exact": str(threshold),
                  "operator": ">=", "rho_squared_exact": None, "meets_threshold": False}
    if products is None:
        comparison["unavailable_reason"] = "insufficient_points"
        return comparison
    cross, left_square, right_square = products
    product = left_square * right_square
    if not product:
        comparison["unavailable_reason"] = "zero_rank_variance"
        return comparison
    rho_squared = Fraction(cross * cross, product)
    comparison["rho_squared_exact"] = str(rho_squared)
    comparison["meets_threshold"] = rho_squared >= threshold ** 2
    return comparison


def _i3_report_number(record, key, value, places=None, *, exact=None):
    """单独记录不可表示的展示值，调用方仍使用原有理数判定。"""
    projected = finite_float_projection(value) if places is None else _rounded_projection(value, places)
    record[key] = projected
    if projected is None:
        record.setdefault("projection_unavailable", {})[key] = FLOAT_PROJECTION_UNAVAILABLE
        exact_values = record.setdefault("exact", {}) if exact is None else exact
        exact_values[key] = str(value)


def _i3_report_interval(record, key, exact_key, endpoints, places):
    projected = [_rounded_projection(value, places) for value in endpoints]
    record[key] = projected
    record[exact_key] = list(map(str, endpoints))
    unavailable = _projection_unavailable({f"{key}[{index}]": value for index, value in enumerate(projected)})
    if unavailable:
        record.setdefault("projection_unavailable", {}).update(unavailable)


def _interval_intersection(intervals):
    """比较未舍入闭区间；保留展示用的六位小数和原始有理端点。"""
    max_lo = max(lo for lo, _ in intervals)
    min_hi = min(hi for _, hi in intervals)
    half_gap = max(0, (max_lo - min_hi) / 2)
    result = {"set_intersection_non_empty": max_lo <= min_hi}
    _i3_report_interval(result, "intersection_bounds", "intersection_bounds_exact", (max_lo, min_hi), 6)
    return result, half_gap


def _point_loss_input(point, index, field):
    value = point.get(field)
    source = "declared"
    if value is None:
        source = "default_null" if field in point else "default_missing"
        value = 0
    return {"path": f"operating_points[{index}].{field}", "value_W": float(value), "source": source}


def _node_loss_denominators(point, index):
    """用同一组规范损耗值计算热阻分母并记录输入来源。"""
    copper = _point_loss_input(point, index, "Pcu")
    pcu = shortest_fraction(copper["value_W"])
    rws = {"source": "Pcu", "denominator_exact_W": str(pcu), "inputs": [copper]}

    total = _point_loss_input(point, index, "Ptot")
    if total["source"] == "declared":
        ptot = shortest_fraction(total["value_W"])
        rsa = {"source": "Ptot", "inputs": [total]}
    else:
        terms = [copper, _point_loss_input(point, index, "Pfe"), _point_loss_input(point, index, "Peddy")]
        losses = [term["value_W"] for term in terms]
        _finite_calculation(sum(losses))
        ptot = sum(map(shortest_fraction, losses))
        rsa = {
            "source": "components", "inputs": terms,
            "Ptot_fallback": {"path": total["path"], "reason": "null" if "Ptot" in point else "missing"},
        }
    rsa["denominator_exact_W"] = str(ptot)
    return pcu, ptot, {"Rws": rws, "Rsa": rsa}


I3_NONNEGATIVE_FIELDS = ("Pcu", "Pfe", "Peddy", "Ptot")
I3_POSITIVE_FIELDS = ("R",)
I4_POSITIVE_FIELDS = ("Rew_a", "Ks", "Np", "claimed_Rsa")
_I3_NODES = ("Tw", "Ts", "Ta", "Pcu")
_I3_NODE_INPUTS = (*_I3_NODES, "Ptot", "Pfe", "Peddy")
_I3_RESIDUAL_INPUTS = ("Tw_calc", "Tw_exp", "Ta", "P_kW", "Tw_max")


def _reject_domain(values, path, findings, *, positive=(), nonnegative=(), **location):
    """直接调用引擎也检查被动支路与损耗的既有正值域。"""
    result = []
    for field in (*positive, *nonnegative):
        raw = values.get(field)
        if raw is not None and (float(raw) <= 0 if field in positive else float(raw) < 0):
            record = {"path": f"{path}.{field}", "field": field, "value": raw,
                      "code": "V6_positive", "reason": "invalid_value", **location}
            result.append(record)
            findings.append(AuditFinding("V6_positive", "BLOCK", f"{record['path']} 超出被动热路取值域",
                                         (field,), {**record, "record": raw}))
    return result


def _point_input(index, field, point, reason):
    return {"index": index, "field": field, "path": f"operating_points[{index}].{field}",
            "value": point.get(field), "reason": reason}


def _skip_branch(out, branch, inputs):
    if inputs:
        reasons = sorted({entry["reason"] for entry in inputs})
        out.setdefault("skipped_branches", {})[branch] = {
            "reason": reasons[0] if len(reasons) == 1 else "branch_inputs_unavailable",
            "point_indices": sorted({entry["index"] for entry in inputs if "index" in entry}),
            "inputs": inputs,
        }


def _point_branch_inputs(points, required, dependencies, selected_by, rejected, records):
    """一列坏点使整条分支停审，其他分支仍使用相同的点序。"""
    affected = [item for item in records if item["field"] is None or item["field"] in dependencies]
    declared = (any(item["field"] in selected_by for item in affected)
                or any(any(point.get(key) is not None for key in selected_by) for point in points))
    if not declared:
        return False, []
    if affected:
        return False, affected
    if legacy_rejected := set(dependencies).intersection(rejected):
        affected = [_point_input(index, key, point, "dependency_rejected")
                    for index, point in enumerate(points) for key in sorted(legacy_rejected)]
        return False, affected
    missing = [_point_input(index, key, point, "missing_fields") for index, point in enumerate(points)
               for key in required if point.get(key) is None]
    return not missing, missing


def _i3_node_rejections(points, rejected, records):
    """有效显式 Ptot 不需要同一工况的铁耗、涡流分项。"""
    located = []
    invalid_totals = set()
    total_reasons = set()
    for item in records:
        field, index = item["field"], item.get("index")
        point_path = f"operating_points[{index}]"
        path = point_path if field is None else f"{point_path}.{field}"
        if type(index) is not int or not 0 <= index < len(points) or item.get("path") != path:
            index = None
        located.append((item, index))
        if field in (None, "Ptot"):
            if index is None:
                return rejected, records
            invalid_totals.add(index)
            if field == "Ptot":
                total_reasons.add(item["reason"])

    aggregate = rejected if isinstance(rejected, Mapping) else {}

    def fully_located(field, reasons):
        known = aggregate.get(field)
        return isinstance(known, (set, frozenset)) and bool(known) and known <= reasons

    if "Ptot" in rejected and not fully_located("Ptot", total_reasons):
        return rejected, records

    retained = []
    unused_reasons = {}
    for item, index in located:
        field = item["field"]
        unused_candidate = field in ("Pfe", "Peddy") and index is not None and index not in invalid_totals
        total = _extract_val(points[index], "Ptot") if unused_candidate else None
        if total is not None and math.isfinite(total) and total > 0:
            unused_reasons.setdefault(field, set()).add(item["reason"])
        else:
            retained.append(item)
    # 正式入口汇总逐点原因。不能用局部记录消除无法定位的旧式拒收。
    remaining = set(rejected)
    for field, reasons in unused_reasons.items():
        if fully_located(field, reasons):
            remaining.discard(field)
    return remaining, retained


def _node_divisors_and_intervals(points, delta_T_K):
    """只接受非零分母及与非负域有交集的原始温差区间。"""
    rejected = []
    double_error = 2 * shortest_fraction(delta_T_K)
    for index, point in enumerate(points):
        if float(point["Pcu"]) == 0:
            rejected.append(_point_input(index, "Pcu", point, "zero_loss_denominator"))
        if point.get("Ptot") is not None and shortest_fraction(float(point["Ptot"])) == 0:
            rejected.append(_point_input(index, "Ptot", point, "zero_loss_denominator"))
        for high, low in (("Tw", "Ts"), ("Ts", "Ta")):
            rise = shortest_fraction(float(point[high])) - shortest_fraction(float(point[low]))
            if rise + double_error < 0:
                rejected.extend(_point_input(index, key, point, "empty_physical_interval") for key in (high, low))
    return rejected


def _resistance_interval(rise, loss, temperature_error, power_error):
    """与非负域相交后，按两个测点和功率的不确定度求端点。"""
    return (max(0, rise - temperature_error) / (loss * (1 + power_error)),
            (rise + temperature_error) / (loss * max(1 - power_error, shortest_fraction(1e-6))))


def _node_statistics(values, ambient):
    """中心值落在非负域外时不据此推断热阻跨度或相关性。"""
    if min(values) < 0:
        return None, None
    spread = max(values) - min(values)
    denominator = max(sum(values) / len(values), 1e-12)
    if isinstance(denominator, float):
        # 保持既有下限及正常浮点投影，避免非零跨度在除法前被提前投影为零。
        span = spread / denominator or spread / shortest_fraction(denominator)
    else:
        span = spread / denominator
    projected = finite_float_projection(span)
    return span if projected is None else projected, _rank_products(ambient, values)


def _i3_node_summary(values, span_ratio, intersection):
    summary = {"min_KpW": None, "max_KpW": None, "relative_span": None, **intersection}
    if span_ratio is not None:
        _i3_report_number(summary, "min_KpW", min(values), 5)
        _i3_report_number(summary, "max_KpW", max(values), 5)
        _i3_report_number(summary, "relative_span", span_ratio, 4)
    return summary


def audit_multipoint_consistency(
    points: Sequence[Mapping[str, Any]],
    *,
    delta_T_K: float = 1.0,
    rel_P_unc: float = 0.02,
    tw_limit_C: Optional[float] = None,
    rejected=(),
    rejected_inputs=(),
) -> Tuple[Dict[str, Any], List[AuditFinding]]:
    """I3: 多工况有界误差反推与集合成员交集检验（Ragot & Maquin 2005 / Raïssi 2005）。

    支持三类真实多工况场景：
      场景 1 · 带节点温度 (Tw, Ts, [Tr]) 与损耗 (Pcu_hot 或 Pcu0, Ptot)：
               如 Motor-CAD 5 温度点扫描 —— 逐点独立反推 Rws_k 和 Rsa_k 的可行区间，
               分别检验 ∩ Rws_k 和 ∩ Rsa_k 是否非空，从而机器区分「Rws 可当常数、Rsa 随温度降 63%」。
      场景 2 · 带「计算温度 Tw_calc vs 实测温度 Tw_exp」（以及功率/环境温度）：
               如 AIP Advances 2023 的 5 个功率点、或盲测任务 2 的 7 个温度点 ——
               审计残差 e_k = Tw_exp - Tw_calc 的单调性、最大正残差（决定 Δ_cal）、
               以及在给定限值 tw_limit_C 下是否存在「计算通过 (≤ Tw_max) 但实测超限 (> Tw_max)」的漏报点！
      场景 3 · 直接给定多工况下辨识出的某支路热阻序列 (x_var, R_k)：
               如 Energies 2021 Table 3 在 10/20/30/50 Hz 下的 Rfc 序列 ——
               检验常值交集是否为空，并核对申报的 x 与 R_k 的秩相关。
    """
    findings: List[AuditFinding] = []
    if len(points) < 2:
        return {"ok": False, "reason": "多工况审计至少需要 2 个工况点"}, findings

    out: Dict[str, Any] = {
        "point_count": len(points),
        "bounds_assumed": {"delta_T_K": delta_T_K, "rel_P_unc": rel_P_unc},
    }

    records = list(rejected_inputs)
    for index, point in enumerate(points):
        records.extend(_reject_domain(point, f"operating_points[{index}]", findings,
                                      positive=I3_POSITIVE_FIELDS, nonnegative=I3_NONNEGATIVE_FIELDS, index=index))

    # ---- 分支 1：有 (Tw, Ts, Pcu, Ptot, Ta) 的完整节点反推（Motor-CAD 类） ----
    response_pairs = []
    node_rejected, node_records = _i3_node_rejections(points, rejected, records)
    ready, stopped = _point_branch_inputs(points, _I3_NODES, _I3_NODE_INPUTS,
                                          ("Tw", "Ts", "Pcu", "Ptot", "Pfe", "Peddy"), node_rejected, node_records)
    if ready:
        stopped = _node_divisors_and_intervals(points, delta_T_K)
    _skip_branch(out, "nodes", stopped)
    if ready and not stopped:
        out["checks_run"] = ["nodes"]
        rws_vals, rsa_vals = [], []
        rws_ivs, rsa_ivs = [], []
        temperature_error = 2 * shortest_fraction(delta_T_K)
        power_error = shortest_fraction(rel_P_unc)
        ta_vals: List[float] = []
        tw_vals: List[float] = []
        per_point: List[Dict[str, Any]] = []

        for idx, pt in enumerate(points):
            ta = float(pt["Ta"])
            ts = float(pt["Ts"])
            tw = float(pt["Tw"])
            pcu, ptot, loss_basis = _node_loss_denominators(pt, idx)
            exact_tw, exact_ts, exact_ta = map(shortest_fraction, (tw, ts, ta))
            rise_ws, rise_sa = exact_tw - exact_ts, exact_ts - exact_ta
            rws_c = rise_ws / pcu
            rsa_c = rise_sa / ptot

            rws_iv = _resistance_interval(rise_ws, pcu, temperature_error, power_error)
            rsa_iv = _resistance_interval(rise_sa, ptot, temperature_error, power_error)
            rws_vals.append(rws_c)
            rsa_vals.append(rsa_c)
            rws_ivs.append(rws_iv)
            rsa_ivs.append(rsa_iv)
            ta_vals.append(ta)
            tw_vals.append(tw)
            row = {"index": idx, "Ta_C": ta, "Ts_C": ts, "Tw_C": tw}
            for name, rise_field, rise, center, interval in (
                ("Rws", "Tw_minus_Ts_K", rise_ws, rws_c, rws_iv),
                ("Rsa", "Ts_minus_Ta_K", rise_sa, rsa_c, rsa_iv),
            ):
                if center >= 0:
                    _i3_report_number(row, f"{name}_KpW", center, 5)
                else:
                    row[f"{name}_KpW"] = None
                    _i3_report_number(row, f"{name}_unconstrained_KpW", center)
                    _i3_report_number(row, rise_field, rise)
                    row[f"{name}_nonnegative_domain_clipped"] = True
                _i3_report_interval(row, f"{name}_interval_KpW", f"{name}_interval_exact_KpW", interval, 5)
            row["loss_basis"] = loss_basis
            if per_point:
                previous = per_point[-1]
                ta_increased = ta > previous["Ta_C"]
                tw_decreased = tw < previous["Tw_C"]
                ts_decreased = ts < previous["Ts_C"]
                decreased = [name for name, flag in (("Tw", tw_decreased), ("Ts", ts_decreased)) if flag]
                response_pairs.append({
                    "point_indices": [previous["index"], idx],
                    "Ta_increased": ta_increased,
                    "decreased_temperatures": decreased,
                    "Pcu_changed": pcu != previous_pcu,
                    "effective_total_loss_changed": ptot != previous_ptot,
                    "matches_check": ta_increased and bool(decreased),
                })
            per_point.append(row)
            previous_pcu, previous_ptot = pcu, ptot

        rws_intersection, _ = _interval_intersection(rws_ivs)
        rsa_intersection, rsa_gap = _interval_intersection(rsa_ivs)
        rws_span_ratio, rws_ranks = _node_statistics(rws_vals, ta_vals)
        rsa_span_ratio, rsa_ranks = _node_statistics(rsa_vals, ta_vals)
        rho_rws = _rank_projection(rws_ranks) if rws_span_ratio is not None else None
        rho_rsa = _rank_projection(rsa_ranks) if rsa_span_ratio is not None else None

        matched_pairs = [pair["point_indices"] for pair in response_pairs if pair["matches_check"]]
        non_monotonic_temp = bool(matched_pairs)

        out["mode"] = "full_node_inversion"
        out["points"] = per_point
        rws_summary = _i3_node_summary(rws_vals, rws_span_ratio, rws_intersection)
        rws_summary["spearman_vs_Ta"] = round(rho_rws, 3) if rho_rws is not None else None
        out["Rws_summary"] = rws_summary
        rsa_summary = _i3_node_summary(rsa_vals, rsa_span_ratio, rsa_intersection)
        _i3_report_number(rsa_summary, "half_gap_KpW", rsa_gap, 6)
        rsa_summary["half_gap_exact_KpW"] = str(rsa_gap)
        rsa_summary["spearman_vs_Ta"] = round(rho_rsa, 3) if rho_rsa is not None else None
        rank_comparison = _rank_comparison(rsa_ranks, Fraction(17, 20)) if rsa_span_ratio is not None else None
        if rank_comparison is not None:
            rsa_summary["spearman_comparison"] = rank_comparison
        out["Rsa_summary"] = rsa_summary
        out["non_monotonic_temperature_response"] = non_monotonic_temp

        if not rsa_intersection["set_intersection_non_empty"]:
            rsa_span_text = _projection_text(rsa_span_ratio * 100, 1) if rsa_span_ratio is not None else None
            drift_note = (
                f"且对 Ta 呈较强{'正' if rho_rsa > 0 else '负'}秩相关"
                f"（Spearman ρ={rho_rsa:+.2f}，极差达均值 {rsa_span_text}%）"
                if rank_comparison is not None and rank_comparison["meets_threshold"] else
                f"极差达均值 {rsa_span_text}%" if rsa_span_ratio is not None else ""
            )
            rsa_range = (f"（范围 [{_projection_text(min(rsa_vals), 4)}, "
                         f"{_projection_text(max(rsa_vals), 4)}] K/W，{drift_note}）"
                         if rsa_span_ratio is not None else "")
            rws_range = (f"（极差 {_projection_text(rws_span_ratio * 100, 1)}%）"
                         if rws_span_ratio is not None else "")
            findings.append(AuditFinding(
                "I3_rsa_non_constant", "REVIEW",
                f"多工况集合成员检验：Rsa 的有界误差可行区间交集为空{rsa_range}，"
                f"证伪「Rsa 为常数」假设；而 Rws 交集{'非空' if rws_intersection['set_intersection_non_empty'] else '亦为空'}{rws_range}",
                ("Rsa", "Rws"), out,
            ))
        if non_monotonic_temp:
            findings.append(AuditFinding(
                "I3_non_monotonic_response", "REVIEW",
                "原申报相邻工况中，Ta 升高时 Tw 或 Ts 下降。"
                "对于以 Ta 为唯一热沉温度的线性热网络，热源、热阻与其余边界条件固定时有 ∂T/∂Ta = 1。"
                "热源发生变化时，应使用实际工况核对模型。"
                "损耗数值相同的工况仍需独立核对其他冷却边界。",
                ("Ta", "Tw", "Ts"), {"Ta_series": ta_vals, "Tw_series": tw_vals,
                                     "matched_point_pairs": matched_pairs},
            ))

    # ---- 分支 2：模型预测 Tw_calc vs 实验/高保真基准 Tw_exp（AIP 2023 / 任务 2 类） ----
    # 已声明且可用的功率优先作为残差排序轴，该点不依赖环境温度。
    residual_records = [item for item in records if item["field"] != "Ta" or "index" not in item
                        or points[item["index"]].get("P_kW") is None]
    flat_rejected = set(rejected) - {item["field"] for item in records}
    ready, stopped = _point_branch_inputs(points, ("Tw_calc", "Tw_exp"), _I3_RESIDUAL_INPUTS,
                                          ("Tw_calc", "Tw_exp"), flat_rejected, residual_records)
    _skip_branch(out, "residuals", stopped)
    if ready:
        out.setdefault("checks_run", []).append("residuals")
        residuals = []
        exact_limit = shortest_fraction(tw_limit_C) if tw_limit_C is not None else None
        threshold = 2 * shortest_fraction(delta_T_K)
        x_vals: List[float] = []
        missed_violations: List[Dict[str, Any]] = []
        false_alarms: List[Dict[str, Any]] = []
        rows: List[Dict[str, Any]] = []

        for idx, pt in enumerate(points):
            tw_c = float(pt["Tw_calc"])
            tw_e = float(pt["Tw_exp"])
            exact_calc, exact_reference = map(shortest_fraction, (tw_c, tw_e))
            res = exact_reference - exact_calc  # 正值 = 计算低估（危险方向）
            x_v = float(_first_value(pt.get("P_kW"), pt.get("Ta"), idx))
            residuals.append(res)
            x_vals.append(x_v)
            row: Dict[str, Any] = {
                "index": idx, "x": x_v,
                "Tw_calc_C": round(tw_c, 2),
                "Tw_exp_C": round(tw_e, 2),
                "underestimation_K": None,
                "source_paths": [f"operating_points[{idx}].Tw_calc", f"operating_points[{idx}].Tw_exp"],
                "comparison": {
                    "Tw_calc_C": tw_c, "Tw_exp_C": tw_e,
                    "exact": {"Tw_calc_C": str(exact_calc), "Tw_exp_C": str(exact_reference),
                              "underestimation_K": str(res)},
                },
            }
            _i3_report_number(row, "underestimation_K", res, 2, exact=row["comparison"]["exact"])
            if exact_limit is not None:
                calc_pass = exact_calc <= exact_limit
                exp_pass = exact_reference <= exact_limit
                row["calc_pass"] = calc_pass
                row["exp_pass"] = exp_pass
                if calc_pass and not exp_pass:
                    missed_violations.append(row)
                elif (not calc_pass) and exp_pass:
                    false_alarms.append(row)
            rows.append(row)

        worst_residual = max(residuals)
        worst_point = rows[residuals.index(worst_residual)]
        max_under = max(0, worst_residual)
        exceeds_threshold = max_under > threshold
        delta_cal = 2 * max_under
        rho_res = _rank_corr(x_vals, residuals)
        # 检查残差是否非单调（先升后降或剧烈振荡）
        diffs = [residuals[i + 1] - residuals[i] for i in range(len(residuals) - 1)]
        flip_threshold = -shortest_fraction(1e-6)
        sign_flips = sum(
            1 for before, after in zip(diffs, diffs[1:])
            if before * after < flip_threshold
        )

        cmp_summary: Dict[str, Any] = {
            "rows": rows,
            "max_underestimation_K": None,
            "worst_point": worst_point,
            "required_delta_cal_gamma2_K": None,
            "comparison": {
                "threshold_K": None, "operator": ">", "exceeds_threshold": exceeds_threshold,
                "temperature_limit_operator": "<=",
                "exact": {"max_underestimation_K": str(max_under), "threshold_K": str(threshold),
                          "tw_limit_C": str(exact_limit) if exact_limit is not None else None},
            },
            "residual_spearman_vs_x": round(rho_res, 3),
            "residual_direction_flips": sign_flips,
            "tw_limit_C": tw_limit_C,
            "missed_violation_count": len(missed_violations),
            "missed_violations": missed_violations,
        }
        comparison = cmp_summary["comparison"]
        _i3_report_number(comparison, "threshold_K", threshold, exact=comparison["exact"])
        _i3_report_number(cmp_summary, "max_underestimation_K", max_under, 3, exact=comparison["exact"])
        _i3_report_number(cmp_summary, "required_delta_cal_gamma2_K", delta_cal, 3, exact=comparison["exact"])
        out["model_vs_reference"] = cmp_summary

        if missed_violations:
            observations = []
            missed_paths = []
            for row in missed_violations:
                tw_c, tw_e = row["Tw_calc_C"], row["Tw_exp_C"]
                # 展示舍入掩盖越限时，改用实际比较的两个值。
                if not tw_c <= tw_limit_C < tw_e:
                    tw_c, tw_e = row["comparison"]["Tw_calc_C"], row["comparison"]["Tw_exp_C"]
                paths = row["source_paths"]
                missed_paths.extend(paths)
                observations.append(
                    f"x={row['x']}（计算 {tw_c}℃ ≤ {tw_limit_C}℃，对照 {tw_e}℃ > {tw_limit_C}℃，"
                    f"回查 {'、'.join(paths)}）"
                )
            findings.append(AuditFinding(
                "I3_missed_violation_detected", "BLOCK",
                f"检出 {len(missed_violations)} 个计算通过、对照值超限的工况：{'、'.join(observations)}",
                ("Tw_calc", "Tw_exp"), {**cmp_summary, "source_paths": missed_paths},
            ))
        if exceeds_threshold:
            paths = worst_point["source_paths"]
            residual_text = _projection_text(max_under, 1)
            if cmp_summary["max_underestimation_K"] is not None:
                residual_text = "+" + residual_text
            findings.append(AuditFinding(
                "I3_systematic_underestimation", "REVIEW",
                f"模型相对基准存在显著低估：最大正残差 {residual_text} K"
                f"（出现在 x={worst_point['x']}，回查 {'、'.join(paths)}），"
                f"按 γ=2 需校准裕度 Δ_cal={_projection_text(delta_cal, 1)} K",
                ("Tw_calc", "Tw_exp"), {**cmp_summary, "source_paths": paths},
            ))

    # ---- 分支 3：给定多工况辨识热阻序列 (x, R)（Energies 2021 Table 3 类） ----
    ready, stopped = _point_branch_inputs(points, ("R", "x"), ("R", "x"), ("R",), rejected, records)
    _skip_branch(out, "resistance_series", stopped)
    if ready:
        out.setdefault("checks_run", []).append("resistance_series")
        xs = [float(pt["x"]) for pt in points]
        rs = [float(pt["R"]) for pt in points]
        rel_unc = shortest_fraction(max(rel_P_unc, 0.05))
        ivs = [(r * (1 - rel_unc), r * (1 + rel_unc)) for r in map(shortest_fraction, rs)]
        intersection, _ = _interval_intersection(ivs)
        products = _rank_products(xs, rs)
        rho = _rank_projection(products)
        rank_comparison = _rank_comparison(products, Fraction(9, 10))
        high, low = max(rs), min(rs)
        ratio = high / max(low, 1e-12)
        series = {"x": xs, "R_KpW": rs, **intersection, "spearman_vs_x": round(rho, 3),
                  "spearman_comparison": rank_comparison}
        _i3_report_number(series, "ratio_max_to_min", ratio if math.isfinite(ratio) else
                          shortest_fraction(high) / max(shortest_fraction(low), shortest_fraction(1e-12)), 3)
        out["resistance_series"] = series
        if not intersection["set_intersection_non_empty"] and rank_comparison["meets_threshold"]:
            direction = "正" if rho > 0 else "负"
            series["rank_direction"] = "positive" if rho > 0 else "negative"
            series["R_range_KpW"] = [low, high]
            # 保留原带分母下限的摘要，证据与文案另用无分母下限的实际比值。
            unfloored_ratio = shortest_fraction(high) / shortest_fraction(low)
            _i3_report_number(series, "unfloored_ratio_max_to_min", unfloored_ratio)
            series.setdefault("exact", {})["unfloored_ratio_max_to_min"] = str(unfloored_ratio)
            shown_ratio = series["unfloored_ratio_max_to_min"]
            ratio_text = f"为 {shown_ratio:.6g}×" if shown_ratio is not None else "超出显示范围（精确值见报告）"
            findings.append(AuditFinding(
                "I3_speed_dependent_resistance", "REVIEW",
                f"工况变量 x 与支路热阻 R 呈{direction}秩相关（Spearman ρ={rho:+.3f}）。"
                f"R 的实际范围为 {low} 至 {high} K/W，实际最大值与最小值之比{ratio_text}。"
                "常参数可行区间的交集为空，请核实工况变量 x 的定义与对应工况。",
                ("R",), out["resistance_series"],
            ))

    if response_pairs:
        # Rsa 旧发现的明细沿用原报告，新增逐对证据仅在 I3 报告留一份。
        out = {**out, "temperature_response": {"order": "submitted_adjacent", "pairs": response_pairs}}
    return out, findings


# ==========================================================================
# 引擎 B-4：串并联拓扑与端部二阶网络合成审计（Energies 2021 类）
# ==========================================================================


def _endwinding_fraction(ks, poles):
    product = float(poles) * float(ks)
    if not math.isfinite(product) or product <= 0:
        return None
    product_approx = shortest_fraction(float(poles)) * shortest_fraction(float(ks))
    return PI_APPROX / (PI_APPROX + product_approx)


def audit_topology_reduction(spec: Mapping[str, Any], *, rejected_inputs=()) -> Tuple[Dict[str, Any], List[AuditFinding]]:
    """I4: 检验论文或报告声称的多支路热阻（如 Energies 2021 的 Req,w / Req,sr / Rfc / Rew,a）
    合成关系与端部二阶分流公式是否自洽。
    """
    findings: List[AuditFinding] = []
    req_w = spec.get("Req_w")
    req_sr = spec.get("Req_sr")
    rfc = spec.get("Rfc")
    rew_a = spec.get("Rew_a")

    out: Dict[str, Any] = {}
    records = [*rejected_inputs, *_reject_domain(spec, "topology_spec", findings, positive=I4_POSITIVE_FIELDS)]
    rejected = {item["field"] for item in records}
    for branch, dependencies in (
            ("endwinding", ("Rew_a",)),
            ("geometry", ("Ks", "Np")),
            ("claimed_Rsa", ("claimed_Rsa",)),
            ("alpha_ew", ("alpha_ew",))):
        _skip_branch(out, branch, [item for item in records if item["field"] in dependencies])
    if req_w is None or req_sr is None or rfc is None:
        return out, findings

    rw = float(req_w)
    rsr = float(req_sr)
    rf = float(rfc)
    if rw <= 0 or rsr <= 0 or rf <= 0:
        findings.append(AuditFinding(
            "I4_non_positive_branch", "BLOCK",
            f"拓扑支路热阻必须为正：Req,w={rw}, Req,sr={rsr}, Rfc={rf}",
            ("Req_w", "Req_sr", "Rfc"), {},
        ))
        return out, findings

    # 定子铁芯到环境：导热支路 Req,sr 与强迫对流支路 Rfc 并联
    exact_rw, exact_rsr, exact_rf = map(shortest_fraction, (rw, rsr, rf))
    rsa_parallel = (exact_rsr * exact_rf) / (exact_rsr + exact_rf)
    req_standstill = exact_rw + exact_rsr                  # DC 静止测试：Rfc = ∞
    req_rotating_no_ew = exact_rw + rsa_parallel     # 旋转无端部旁路
    rws_share_rot = exact_rw / req_rotating_no_ew

    rsa_report = float(rsa_parallel)
    out["Rsa_parallel_sr_fc_KpW"] = round(rsa_report, 5)
    out["Req_dc_standstill_KpW"] = round(float(req_standstill), 5)
    out["Req_ac_rotating_KpW"] = round(float(req_rotating_no_ew), 5)
    out["Rws_share_in_rotating"] = round(float(rws_share_rot), 4)
    out["comparison"] = {"Rsa_parallel_KpW": rsa_report, "Rsa_parallel_exact_KpW": str(rsa_parallel)}

    # 若包含改进模型的端部对流支路 Rew,a 与形状因子 Ks = L/D, Np (极数)
    if rew_a is not None and "Rew_a" not in rejected:
        rew = float(rew_a)
        ks = spec.get("Ks")
        np_poles = spec.get("Np")
        alpha_rep = spec.get("alpha_ew")
        out["Rew_a_KpW"] = round(rew, 5)
        exact_rew = shortest_fraction(rew)
        total_with_ew = (req_rotating_no_ew * exact_rew) / (req_rotating_no_ew + exact_rew)
        out["Req_total_with_endwinding_parallel_KpW"] = round(float(total_with_ew), 5)
        if ks is not None and np_poles is not None and not rejected.intersection(("Ks", "Np")):
            alpha_eq4 = _endwinding_fraction(ks, np_poles)
            if alpha_eq4 is None:
                _skip_branch(out, "geometry", [
                    {"path": f"topology_spec.{field}", "field": field, "value": spec[field],
                     "reason": "numeric_calculation_unavailable"} for field in ("Ks", "Np")
                ])
            else:
                alpha_reference = float(alpha_eq4)
                out["alpha_ew_eq4"] = round(alpha_reference, 4)
                if alpha_rep is not None and "alpha_ew" not in rejected:
                    alpha_reported = float(alpha_rep)
                    difference = abs(alpha_reported - alpha_reference)
                    comparison = {
                        "reported": alpha_reported, "reference": alpha_reference,
                        "difference": difference, "threshold": 0.05, "operator": ">",
                        "exceeds_threshold": difference > 0.05,
                    }
                    if math.isfinite(alpha_reported):
                        difference_approx = abs(shortest_fraction(alpha_reported) - alpha_eq4)
                        comparison.update(difference=float(difference_approx),
                                          exceeds_threshold=difference_approx > shortest_fraction(0.05),
                                          high_precision_approximation={
                                              "reference": decimal_approximation(alpha_eq4),
                                              "difference": decimal_approximation(difference_approx),
                                          })
                    out["comparison"]["alpha_ew"] = comparison
                    if comparison["exceeds_threshold"]:
                        findings.append(AuditFinding(
                            "I4_endwinding_alpha_mismatch", "REVIEW",
                            f"端部铜损占比申报值 α={float(alpha_rep):.3f} 与 Energies 2021 Eq.(4) "
                            f"几何公式计算值 {alpha_reference:.3f}（Np={np_poles}, Ks={ks}）偏差较大",
                            ("alpha_ew",), out,
                        ))

    # 检查申报的 Rws_share 或 Rsa_equiv 是否与并联拓扑一致
    claimed_rsa = spec.get("claimed_Rsa")
    if claimed_rsa is not None and "claimed_Rsa" not in rejected:
        claimed_rsa = float(claimed_rsa)
        difference = abs(shortest_fraction(claimed_rsa) - rsa_parallel)
        diff = float(difference)
        threshold = 0.005
        exceeded = difference > shortest_fraction(threshold)
        out["claimed_Rsa_KpW"] = claimed_rsa
        out["comparison"]["Rsa_KpW"] = {
            "reported": claimed_rsa, "reference": rsa_report,
            "difference": diff, "difference_exact": str(difference),
            "threshold": threshold, "operator": ">", "exceeds_threshold": exceeded,
        }
        if exceeded:
            findings.append(AuditFinding(
                "I4_topology_reduction_mismatch", "BLOCK",
                f"申报等效 Rsa={float(claimed_rsa):.4f} K/W 与 Req,sr || Rfc 并联值 "
                f"{rsa_report:.4f} K/W 不一致（差 {diff:.4f} K/W）",
                ("Rsa",), out,
            ))

    return out, findings


# ==========================================================================
# 审计覆盖率：每次 PASS 都要说清「审了哪些、哪些因缺字段没审」
# ==========================================================================
#
# 为什么要有它：只给 Pcu/Pfe/Ta 三个数的候选，所有判据都跳过，结果是 AUDIT_PASS。
# 读者会把它读成「很干净」，实际是「没东西可审」。覆盖率把这两件事分开：
#   AUDIT_PASS + 覆盖率 1/11  = 干净，但基本没审
#   AUDIT_PASS + 覆盖率 11/11 = 干净，审全了
#
def _coverage_view(params: Mapping[str, Any], reported: Mapping[str, Any]) -> Dict[str, Any]:
    """把 reported 里的 Tw/Tr/Ts 并进视图——它们常不在 params 里，但判据要用。"""
    view: Dict[str, Any] = dict(params)
    for k in ("Tw", "Tr", "Ts"):
        if _extract_val(view, k) is None and reported.get(k) is not None:
            view[k] = reported[k]
    return view


def _declared_uncertainty(reported: Mapping[str, Any], key: str) -> float:
    """读申报的读数不确定度（K）。缺失或非法一律按 0 处理，不放宽门槛。"""
    raw = reported.get(key)
    if raw is None:
        raw = reported.get(key.replace("_unc", "_uncertainty"))
    if raw is None:
        return 0.0
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 0.0


def build_coverage(params: Mapping[str, Any], reported: Mapping[str, Any],
                   checks_run: Sequence[str], meta: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """算出「审了哪些、哪些因为缺字段没审」。"""
    view = _coverage_view(params, reported)
    for key in ("kw", "p", "n_rpm", "U_bus", "N_ref", "R_ref"):
        if _extract_val(view, key) is None and meta and key in meta:
            view[key] = meta[key]

    def supplied(field: str) -> bool:
        if field == "Kt.palette.current_basis":
            return _extract_palette(view, "Kt").get("current_basis") in ("peak", "rms")
        if field == "R_phase.palette.winding_constraint":
            return _extract_palette(view, "R_phase").get("winding_constraint") in ("fixed_wire", "fixed_total_copper")
        return any(_extract_val(view, key) is not None for key in field.split(" | "))
    ran = [c for c in checks_run if c in CHECK_REQUIREMENTS]
    ran_set = set(ran)
    skipped: List[Dict[str, Any]] = []
    for name, needs in CHECK_REQUIREMENTS.items():
        if name in ran_set:
            continue
        if name == "C2c_slot_fill_factor":
            basis = _extract_palette(view, "K_f").get("slot_fill_basis")
            if isinstance(basis, str) and basis in SLOT_FILL_AREAS:
                needs = ("K_f", *SLOT_FILL_AREAS[basis])
        miss = [field for field in needs if not supplied(field)]
        row = {"check": name, "desc": CHECK_DESC[name], "missing": miss}
        if not miss:
            row["reason"] = "输入数值或口径未满足此判据的执行条件"
        skipped.append(row)

    total = len(CHECK_REQUIREMENTS)
    audited = len(ran)
    if not skipped:
        note = f"审了 {audited}/{total} 条判据，无因缺字段未审项"
    else:
        note = f"审了 {audited}/{total} 条判据，{len(skipped)} 条未审"
    return {
        "audited": sorted(ran),
        "skipped": skipped,
        "audited_count": audited,
        "skipped_count": len(skipped),
        "total": total,
        "note": note,
    }


# ==========================================================================
# 统一入口：供 mdca.py 的 audit(case) 调用
# ==========================================================================


def _keep_current_declaration(evidence, raw):
    """保留原申报值，解析的浮点投影有差异时单独展示实际采用值。"""
    declared = raw.get("value") if isinstance(raw, Mapping) else None
    if type(declared) not in (int, float):
        return
    effective = evidence["value_A"]
    try:
        if float(declared) != effective:
            return
    except OverflowError:
        return
    if declared != effective:
        evidence["effective_value_A"] = effective
    evidence["value_A"] = declared


def _thermal_node_records(original, reported, usable, invalid, node_fields, detail, common, declarations):
    """只把实际运行的已批准比较计作节点已审。"""
    records = {}
    comparisons = (detail or {}).get("comparison", {})
    for node, fields in node_fields.items():
        sources = [entry["path"] for entry in declarations.get(node, [])]
        if not sources:
            original_params = (getattr(original, "original_input", None) or {}).get("params") or {}
            if node in getattr(original, "params", {}) or node in original_params:
                sources.append(f"params.{node}")
            if not sources and reported.get(node) is not None:
                sources.append(f"reported.{node}")
        declared = bool(sources)
        missing = []
        rejected = {key: sorted(invalid[key]) for key in sorted(fields | common | {"Rws", "Rsa"})
                    if key in invalid} if declared else {}
        evidence = None
        if f"{node}_residual_K" in comparisons:
            evidence = {key: val for key, val in comparisons.items() if key.startswith(f"{node}_")
                        and key not in ("Tw_windows", "Tw_window_K", "Tr_window_K")}
            unavailable = comparisons.get(f"{node}_comparison_unavailable")
            status, reason = ("SKIPPED", unavailable) if unavailable else ("EXECUTED", None)
        elif not declared:
            status, reason = "NOT_APPLICABLE", "node_not_declared"
        elif rejected:
            status, reason = "SKIPPED", "dependency_rejected"
        elif node == "Ts":
            status, reason = "SKIPPED", "stator_comparison_tolerance_not_approved"
        else:
            required = ("Pcu", "Pfe", "Ta", "Rws", "Rsa")
            missing = [key for key in required if key not in usable]
            if node == "Tr":
                peddy = _extract_val(usable, "Peddy")
                if peddy is None:
                    missing.append("Peddy")
                elif peddy > 0 and "Rrs" not in usable:
                    missing.append("Rrs")
            status = "SKIPPED"
            reason = ("missing_fields" if missing else "no_steady_state" if
                      (detail or {}).get("status") == "feedback_divergent_g_ge_1" else "precondition_unmet")
        records[node] = {"declared": declared, "status": status, "reason": reason,
                         "source_paths": sources, "missing_fields": missing,
                         "rejected_fields": rejected, "evidence": evidence}
    return records


def _inversion_node_records(i1_nodes, detail, invalid):
    """记录 I2 反推各节点的证据，与 I1 温差核对分开。"""
    records = {}
    comparison = (detail or {}).get("comparison", {})
    required_values = {
        "Tw": ("Tw_C", "rise_K", "Pcu_W", "total_loss_W"),
        "Ts": ("Ts_C", "Rws", "Rsa"),
        "Tr": ("Rrs",),
    }
    for node, keys in required_values.items():
        previous = i1_nodes[node]
        declared = previous["declared"]
        evidence = {key: comparison[key] for key in keys if key in comparison}
        executed = len(evidence) == len(keys)
        unavailable = {key: FLOAT_PROJECTION_UNAVAILABLE for key, value in evidence.items() if value is None}
        if unavailable:
            evidence["projection_unavailable"] = unavailable
            evidence["exact"] = {key: comparison["exact"][key] for key in unavailable}
        rejected = {key: sorted(invalid[key]) for key in (node, "Tw", "Ta", "Pcu", "Pfe", "Peddy", "alpha", "Tref")
                    if key in invalid} if declared and not executed else {}
        missing = (["Ts"] if not i1_nodes["Ts"]["declared"] else []) if node == "Tr" else []
        records[node] = {
            "declared": declared, "source_paths": previous["source_paths"],
            "status": "EXECUTED" if executed else "SKIPPED" if declared else "NOT_APPLICABLE",
            "reason": (None if executed else "node_not_declared" if not declared else
                       "dependency_rejected" if rejected else "missing_fields" if missing else
                       "inversion_precondition_unmet"),
            "missing_fields": missing if declared and not executed else [], "rejected_fields": rejected,
            "evidence": evidence if executed else None,
        }
    return records


def audit_case_consistency(case: Any, raw_doc: Optional[Mapping[str, Any]] = None, *,
                           invalid_units=(), invalid=None, nested_gates=None, original_case=None,
                           declarations=None) -> Dict[str, Any]:
    """对一个 Case 运行 A 路全部适用的自洽性判据（引擎 A + 引擎 B）。

    返回：
      {
        "ran": bool,
        "checks_run": [...],
        "electromagnetic": {...},
        "thermal_single": {...},
        "multipoint": {...} | None,
        "topology": {...} | None,
        "issues": [ {code, severity, message, params, detail}, ... ],
      }
    """
    raw = dict(raw_doc or {})
    meta = dict(getattr(case, "meta", None) or raw.get("meta") or {})
    if getattr(case, "limits", None):
        meta.setdefault("Tw_max", case.limits.get("Tw_max"))
    reported = (
        getattr(case, "reported", None)
        or raw.get("reported")
        or raw.get("_ai_reported")
        or {}
    )

    invalid = {key: set(reasons) for key, reasons in (invalid or {}).items()}
    for key in invalid_units:
        invalid.setdefault(key, set()).add("invalid_unit")
    nested_gates = nested_gates or {}
    original_case = original_case or case
    usable = {k: v for k, v in case.params.items() if k not in invalid}
    meta = {k: v for k, v in meta.items() if k not in invalid}
    effective_reported = {k: v for k, v in reported.items() if k not in invalid}
    common = {"Pcu", "Pfe", "Peddy", "Ta", "alpha", "Tref"}
    needs = dict(CHECK_REQUIREMENTS)
    basis = _extract_palette(case.params, "K_f").get("slot_fill_basis")
    if isinstance(basis, str) and basis in SLOT_FILL_AREAS:
        needs["C2c_slot_fill_factor"] = ("K_f", *SLOT_FILL_AREAS[basis])
    dependencies = {name: {item.split(".")[0] for group in fields for item in group.split(" | ")}
                    for name, fields in needs.items()}
    dependencies["I1_thermal_kcl"] |= common | {"Rrs", "Tw_unc", "Tw_uncertainty",
                                                "Tr_unc", "Tr_uncertainty"}
    dependencies["I2_implied_resistance"] |= common | {"Ts", "Tr", "A_case", "Rsa"}
    c2a_name = "C2a_copper_loss_ohm"
    if "I_rms" in usable:
        dependencies[c2a_name].discard("I_peak")
    if "N_series" in usable:
        dependencies["C2b_turn_scaling_R"].discard("N_coil")
    if "N_series" not in case.params:
        dependencies["C1a_flux_linkage"].update(("N_coil", "B_delta", "alpha_p", "tau_p", "L_stack"))
    zero_eddy = _explicit_zero_eddy(usable)
    if zero_eddy:
        dependencies["I1_thermal_kcl"].discard("Rrs")
    blocked = {name: sorted(keys & invalid.keys()) for name, keys in dependencies.items()}
    skip = {name for name, fields in blocked.items() if fields}
    i1_name, i2_name = "I1_thermal_kcl", "I2_implied_resistance"
    node_fields = {"Tw": {"Tw", "Tw_unc", "Tw_uncertainty"},
                   "Ts": {"Ts"}, "Tr": {"Tr", "Tr_unc", "Tr_uncertainty", "Rrs"}}
    if zero_eddy:
        node_fields["Tr"].discard("Rrs")
    if not (common | {"Rws", "Rsa"}) & invalid.keys():
        skip.discard(i1_name)
    if not (common | {"Tw"}) & invalid.keys():
        skip.discard(i2_name)
    em_meta = meta
    if "C2b_turn_scaling_R" not in skip and "R_ref" not in usable and type(meta.get("R_ref")) is float:
        # 仅给电磁链保留已规范电阻值与同一原申报中的温标。
        original_meta = getattr(original_case, "meta", None) or raw.get("meta") or {}
        phase_temp = _extract_palette(usable, "R_phase").get("temp_basis")
        ref_temp = _c2b_meta_reference_temperature(phase_temp, original_meta)
        if ref_temp is not None:
            em_meta = {**meta, "R_ref": {"value": meta["R_ref"], "palette": {"temp_basis": ref_temp}}}
    em_rep, em_findings = audit_electromagnetic_chain(usable, meta=em_meta, skip_checks=skip)
    declared_input = getattr(original_case, "original_input", None)
    current_input = em_rep["details"].get(c2a_name, {}).get("current_input")
    if current_input is not None:
        current_field = current_input["field"]
        # 只修正已执行记录的依赖，前置拒收仍使用上面各个备选来源的门控。
        dependencies[c2a_name].intersection_update(("Pcu", "R_phase", current_field))
        raw_params = (declared_input or {}).get("params")
        if isinstance(raw_params, Mapping):
            _keep_current_declaration(current_input, raw_params.get(current_field))
    thermal_inputs_used = {}
    th_rep, th_findings = audit_thermal_kcl_and_inversion(
        usable, reported=effective_reported, meta=meta,
        skip_i1=i1_name in skip, skip_i2=i2_name in skip, rejected=invalid,
        thermal_inputs_used=thermal_inputs_used)
    cooling = th_rep.get("I2_implied", {}).get("comparison", {}).get("cooling", {})
    if cooling.get("Rsa_source") == "Ts_inversion":
        # 反推和换热量级均采用同一 Ts；输入校验和 I1 仍保留申报热阻的拒收。
        dependencies[i2_name].discard("Rsa")
        blocked[i2_name] = [key for key in blocked[i2_name] if key != "Rsa"]

    all_findings: List[AuditFinding] = list(em_findings) + list(th_findings)
    checks_run: List[str] = list(em_rep["checks_run"]) + list(th_rep["checks_run"])
    mp_name, topo_name = "I3_multipoint_consistency", "I4_topology_reduction"
    mp_rep, topo_rep = None, None
    mp_points = getattr(case, "operating_points", None) or raw.get("operating_points") or []
    topo_spec = getattr(case, "topology_spec", None) or raw.get("topology_spec") or {}
    rejected_inputs = nested_gates.get("rejected_inputs", {})
    mp_rejected = nested_gates.get(mp_name, {})
    if len(mp_points) >= 2:
        tw_lim = (getattr(case, "limits", None) or {}).get("Tw_max")
        mp_rep, mp_f = audit_multipoint_consistency(mp_points, tw_limit_C=tw_lim, rejected=mp_rejected,
                                                   rejected_inputs=rejected_inputs.get(mp_name, ()))
        source_points = getattr(original_case, "operating_points", None) or mp_points
        for branch in mp_rep.get("skipped_branches", {}).values():
            for item in branch["inputs"]:
                index, field = item.get("index"), item["field"]
                if index is not None and field is not None and index < len(source_points):
                    original = source_points[index]
                    if isinstance(original, Mapping) and field in original:
                        item["value"] = original[field]
        all_findings.extend(mp_f)
        if mp_rep.get("checks_run"):
            checks_run.append(mp_name)
    main_branches = ("Req_w", "Req_sr", "Rfc")
    if topo_spec and not set(main_branches).intersection(nested_gates.get(topo_name, {})):
        topo_rep, topo_f = audit_topology_reduction(topo_spec, rejected_inputs=rejected_inputs.get(topo_name, ()))
        all_findings.extend(topo_f)
        if topo_rep.get("comparison") or any(f.code == "I4_non_positive_branch" for f in topo_f):
            checks_run.append(topo_name)

    # 兼容覆盖率以旧分母输出，逐项记录以真实执行与来源证据为准。
    coverage = build_coverage(usable, effective_reported, checks_run, meta)
    missing = {row["check"]: row["missing"] for row in coverage["skipped"]}
    available_points = ("operating_points" in (declared_input or raw)
                        or bool(getattr(original_case, "operating_points", ())))
    available_topology = ("topology_spec" in (declared_input or raw)
                          or bool(getattr(original_case, "topology_spec", {})))
    needs.update(OPTIONAL_CHECK_REQUIREMENTS)
    missing[mp_name] = ([] if mp_name in checks_run else
                        ["至少两个具有同一组字段的工况点"])
    missing[topo_name] = [key for key in needs[topo_name] if topo_spec.get(key) is None]

    details = em_rep["details"] | {"I1_thermal_kcl": th_rep.get("I1_kcl"),
                                      "I2_implied_resistance": th_rep.get("I2_implied"),
                                      mp_name: mp_rep, topo_name: topo_rep}
    i1 = details["I1_thermal_kcl"]
    if i1:
        details["I1_thermal_kcl"] = {**i1, "comparison": {
            **i1["comparison"], "gain_threshold": 1.0, "gain_operator": ">=",
            "residual_operator": ">", "candidate_operator": "<=",
        }}
    declarations = declarations or {}
    thermal_nodes = _thermal_node_records(
        original_case, reported, usable, invalid, node_fields, i1, common, declarations)
    i2_nodes = _inversion_node_records(thermal_nodes, details[i2_name], invalid)
    findings_by_check = {}
    for finding in all_findings:
        owner = _finding_check(finding.code)
        if owner is not None:
            findings_by_check.setdefault(owner, []).append(finding)
    execution = []
    for name, fields in needs.items():
        applicable = {mp_name: available_points, topo_name: available_topology}.get(name, True)
        rejected = {key: invalid[key] for key in blocked.get(name, ())}
        rejected.update(nested_gates.get(name, {}))
        executed = name in checks_run
        missing_fields = [] if executed or not applicable else [
            field for field in missing.get(name, [])
            if not any(key.split(".")[0] in rejected for key in field.split(" | "))]
        associated = findings_by_check.get(name, ())
        reason = ("not_applicable" if not applicable else "dependency_rejected" if rejected else
                  "empty_operating_points" if name == mp_name and not mp_points else
                  "empty_topology_spec" if name == topo_name and not topo_spec else
                  "insufficient_operating_points" if name == mp_name and len(mp_points) < 2 else
                  "no_supported_point_field_set" if name == mp_name and not executed else
                  "missing_fields" if missing_fields else "precondition_unmet")
        partial = name == i1_name and executed and any(
            item["status"] == "SKIPPED" for item in thermal_nodes.values())
        if name == i1_name and partial:
            reason = "thermal_nodes_unreviewed"
        skipped = (details.get(name) or {}).get("skipped_branches", {}) if name in (mp_name, topo_name) else {}
        if skipped:
            partial = executed
            branch_reasons = {branch["reason"] for branch in skipped.values()}
            if not rejected:
                reason = next(iter(branch_reasons)) if len(branch_reasons) == 1 else "branches_unreviewed"
        execution.append({
            "check": name, "applicable": applicable, "executed": executed,
            "status": ("PARTIAL" if partial else "EXECUTED" if executed else
                       "SKIPPED" if applicable else "NOT_APPLICABLE"),
            "required_fields": list(fields),
            "depends_on": sorted(dependencies.get(name, fields)),
            "missing_fields": missing_fields,
            "rejected_fields": {k: sorted(v) for k, v in sorted(rejected.items())},
            "invalid_units": sorted(k for k, reasons in rejected.items() if "invalid_unit" in reasons),
            "reason": reason if partial or not executed else None,
            "applicability_reason": (None if applicable else
                                     "operating_points_not_declared" if name == mp_name else
                                     "topology_spec_not_declared"),
            "anomaly": any(finding_is_anomaly(f.code, f.severity) for f in associated) if executed else None,
            "finding_codes": sorted({f.code for f in associated}),
            "evidence": details.get(name) if executed else None,
            **({"skipped_branches": skipped} if skipped else {}),
            **({"nodes": thermal_nodes} if name == i1_name else
               {"nodes": i2_nodes} if name == i2_name else {}),
        })
    by_check = {row["check"]: row for row in execution}
    for row in coverage["skipped"]:
        record = by_check[row["check"]]
        row["missing"] = record["missing_fields"]
        if record["invalid_units"]:
            row["invalid_units"] = record["invalid_units"]
            row["reason"] = "单位不符，停审：" + "、".join(record["invalid_units"])
        elif record["rejected_fields"]:
            row["reason"] = "依赖字段被门控拒绝：" + "、".join(record["rejected_fields"])

    return {
        "_thermal_inputs_used": thermal_inputs_used,  # 由工程报告构造器消费。
        "ran": bool(checks_run),
        "checks_run": checks_run,
        "coverage": coverage,
        "execution": execution,
        "declarations": declarations,
        "electromagnetic": em_rep.get("details") or {},
        "thermal_single": {k: v for k, v in th_rep.items() if k != "checks_run"},
        "multipoint": mp_rep,
        "topology": topo_rep,
        "issues": [f.as_dict() for f in all_findings],
    }


# ==========================================================================
# 自测（12 条，覆盖引擎 A 电磁闭合 + 引擎 B 热网络反推与多工况集合交集）
# ==========================================================================


def selftest() -> bool:
    ok = True

    def check(label: str, good: bool, detail: str = "") -> None:
        nonlocal ok
        print(f"  {label:<50}{'PASS' if good else 'FAIL'}"
              + (f"  {detail}" if detail and not good else ""))
        ok = ok and good

    print("=== inverter.py 自测（反推器 + 电磁-热自洽性判据集）===")

    # 1) C1a: 课设报告 λpm = 8 × 0.933 × 1.8685 的 4 倍抵消陷阱
    _, f1 = audit_electromagnetic_chain({
        "N_coil": {"value": 8, "unit": "turns"},
        "kw": {"value": 0.933, "unit": "1"},
        "Phi_pole": {"value": 1.8685, "unit": "mWb"},
        "lambda_pm": {"value": 13.9465, "unit": "mWb"},
        "B_delta": {"value": 0.85, "unit": "T"},
        "alpha_p": {"value": 0.82, "unit": "1"},
        "tau_p": {"value": 22.18, "unit": "mm"},
        "L_stack": {"value": 30.0, "unit": "mm"},
    })
    check("① C1a 检出 λpm 匝数与磁通 4 倍互相抵消陷阱",
          any(x.code == "C1_flux_turns_trap" for x in f1), str([x.code for x in f1]))

    # 2) C1b: Kt 的 RMS / Peak √2 倍口径错配
    _, f2 = audit_electromagnetic_chain({
        "p": {"value": 5, "unit": "1"},
        "lambda_pm": {"value": 10.46, "unit": "mWb"},
        "Kt": {"value": 78.45 * math.sqrt(2.0), "unit": "mN.m/A",
               "palette": {"current_basis": "peak"}},
    })
    check("② C1b 检出 Kt 的 RMS/Peak √2 倍口径错配",
          any(x.code == "C1_kt_basis_mismatch" for x in f2), str([x.code for x in f2]))

    # 3) C1d: 8 匝线反电势 23.49 V 占 24 V 母线 97.9% 余量告警
    _, f3 = audit_electromagnetic_chain({
        "E_line_pk": {"value": 23.49, "unit": "V"},
        "U_bus": {"value": 24.0, "unit": "V"},
    })
    check("③ C1d 检出 8 匝线反电势占母线 97.9% 余量不足",
          any(x.code == "C1_bus_voltage_tight" for x in f3), str([x.code for x in f3]))

    # 4) C2b: 固定槽满率 8 匝→6 匝时误按一次方缩放电阻 (0.032 * 6/8 = 0.024 Ω vs 0.018 Ω)
    _, f4 = audit_electromagnetic_chain({
        "N_coil": {"value": 6, "unit": "turns"},
        "N_ref": {"value": 8, "unit": "turns"},
        "R_ref": {"value": 0.032, "unit": "Ohm"},
        "R_phase": {"value": 0.024, "unit": "Ohm", "palette": {"winding_constraint": "fixed_total_copper"}},
    })
    check("④ C2b 检出改匝数时电阻误按一次方 N 而非 N² 缩放",
          any(x.code == "C2_turn_scaling_linear_bug" for x in f4), str([x.code for x in f4]))

    # 5) C3b: 效率误用输出功率 P_out 作分母 (95.9% = 1 - 13.6/334.4 vs 96.09%)
    _, f5 = audit_electromagnetic_chain({
        "P_out": {"value": 334.4, "unit": "W"},
        "P_loss": {"value": 13.6, "unit": "W"},
        "eta": {"value": 95.93, "unit": "%"},
    })
    check("⑤ C3b 检出效率误用输出功率 P_out 作分母",
          any(x.code == "C3_efficiency_denom_bug" for x in f5), str([x.code for x in f5]))

    # 6) I1: 精确检出 AI 组方案 1 的「铜损漏乘 Rsa 违反 KCL + 转子挂在 Tw 上」
    rep6, f6 = audit_thermal_kcl_and_inversion(
        {
            "Rws": 1.16, "Rsa": 2.03, "Rrs": 1.2,
            "Pcu": 13.6, "Pfe": 5.33, "Peddy": 15.24, "Ta": 40.0,
        },
        reported={"Tw": 102.66, "Tr": 120.95},
    )
    i1 = rep6.get("I1_kcl") or {}
    check("⑥ I1 检出 AI 方案 1 违反 KCL 並命中 kcl_missing_pcu_in_rsa 指纹",
          any(x.code == "I1_kcl_violation" for x in f6)
          and i1.get("Tw_fingerprint") == "kcl_missing_pcu_in_rsa"
          and i1.get("Tr_fingerprint") == "topo_rotor_on_winding",
          str(i1))

    # 7) I1: 精确检出早期「铁损 Pfe 误乘 Req」指纹 (116.91℃ vs 109.46℃)
    rep7, f7 = audit_thermal_kcl_and_inversion(
        {"Rws": 1.16, "Rsa": 2.03, "Pcu": 13.6, "Pfe": 5.33, "Ta": 40.0},
        reported={"Tw": 116.91},
    )
    check("⑦ I1 检出早期「铁损误流经绕组热阻 Rws」指纹",
          (rep7.get("I1_kcl") or {}).get("Tw_fingerprint") == "kcl_pfe_through_rws",
          str(rep7.get("I1_kcl")))

    # 8) I2: 从给定 Rsa 反推隐含 Rws 为负（物理不可行）
    _, f8 = audit_thermal_kcl_and_inversion(
        {"Rsa": 2.03, "Pcu": 13.6, "Pfe": 5.33, "Peddy": 15.24, "Ta": 40.0},
        reported={"Tw": 90.0},  # 仅定子温升就使 Ts > 110℃，Tw=90℃ 要求 Rws < 0
    )
    check("⑧ I2 检出隐含热阻 Rws ≤ 0（违反热力学第二定律）",
          any(x.code == "I2_negative_implied_Rws" for x in f8), str([x.code for x in f8]))

    # 9) I2: Boglietti 2008 自然对流声称 vs 隐含高换热系数矛盾
    _, f9 = audit_thermal_kcl_and_inversion(
        {"Rsa": 0.70, "Pcu": 9.0, "Pfe": 3.0, "Peddy": 5.5, "Ta": 40.0, "A_case": 0.01429},
        reported={"Tw": 59.46},
        meta={"cooling_type": "natural"},
    )
    check("⑨ I2 检出自然对流声称与隐含 16.7× 换热系数的量级矛盾",
          any(x.code == "I2_cooling_regime_mismatch" for x in f9), str([x.code for x in f9]))

    # 10) I3: Motor-CAD 五温度点集合成员交集检验（Rws 交集非空 vs Rsa 交集为空）
    mc_pts = [
        {"Ta": 45, "Ts": 96.82, "Tw": 160.43, "Pcu": 572.17, "Ptot": 705.42},
        {"Ta": 65, "Ts": 92.34, "Tw": 155.50, "Pcu": 571.49, "Ptot": 704.84},
        {"Ta": 85, "Ts": 108.08, "Tw": 172.81, "Pcu": 573.97, "Ptot": 707.00},
        {"Ta": 105, "Ts": 126.93, "Tw": 193.52, "Pcu": 576.59, "Ptot": 709.31},
    ]
    rep10, f10 = audit_multipoint_consistency(mc_pts, delta_T_K=1.5, rel_P_unc=0.03)
    check("⑩ I3 Motor-CAD 多工况：Rws 交集非空、Rsa 交集为空且检出非单调温升",
          rep10["Rws_summary"]["set_intersection_non_empty"] is True
          and rep10["Rsa_summary"]["set_intersection_non_empty"] is False
          and rep10["non_monotonic_temperature_response"] is True
          and any(x.code == "I3_rsa_non_constant" for x in f10),
          str(rep10.get("Rsa_summary")))

    # 11) I3: AIP 2023 五功率点检出 6.4kW 最大正残差 16.5K 与 8.8kW 漏报点
    aip_pts = [
        {"P_kW": 5.5, "Tw_calc": 106.5, "Tw_exp": 112.0},
        {"P_kW": 6.4, "Tw_calc": 118.0, "Tw_exp": 134.5},
        {"P_kW": 7.4, "Tw_calc": 133.0, "Tw_exp": 141.0},
        {"P_kW": 8.4, "Tw_calc": 147.0, "Tw_exp": 152.0},
        {"P_kW": 8.8, "Tw_calc": 151.0, "Tw_exp": 158.5},
    ]
    rep11, f11 = audit_multipoint_consistency(aip_pts, tw_limit_C=155.0)
    mvr = rep11.get("model_vs_reference") or {}
    check("⑪ I3 AIP 五功率点：检出 16.5K 最大残差与 8.8kW 漏报点",
          abs(mvr.get("max_underestimation_K", 0) - 16.5) < 1e-6
          and mvr.get("missed_violation_count") == 1
          and any(x.code == "I3_missed_violation_detected" for x in f11),
          str(mvr))

    # 12) I4: Energies 2021 三热阻并联合成检验 (Req,w=0.07, Req,sr=0.382, Rfc=0.167 -> Rsa=0.1162, share=37.6%)
    rep12, f12 = audit_topology_reduction({
        "Req_w": 0.07, "Req_sr": 0.382, "Rfc": 0.167, "Rew_a": 0.446,
        "claimed_Rsa": 0.1162,
    })
    check("⑫ I4 Energies 2021 串并联拓扑合成：Rsa=0.1162 K/W、Rws 占比 37.6%",
          not f12 and abs(rep12.get("Rws_share_in_rotating", 0) - 0.376) < 0.001,
          str(rep12))

    # 13) 覆盖率：只给最小集时，必须明说「一条判据都没触发」
    #     否则 AUDIT_PASS 会被读成「很干净」，实际是「没东西可审」。
    bare = {"Pcu": 13.6, "Pfe": 5.33, "Ta": 40.0}
    cov_bare = build_coverage(bare, {}, [])
    check("⑬ 覆盖率：最小集（Pcu/Pfe/Ta）→ 0 条触发、全部记为缺字段",
          cov_bare["audited_count"] == 0
          and cov_bare["skipped_count"] == cov_bare["total"]
          and "0/" in cov_bare["note"],
          cov_bare["note"])

    # 14) 覆盖率：补齐 I_rms / R_phase 后，C2a 必须从「未审」变为「已审」
    rich = dict(bare, I_rms=15.9, R_phase=0.018)
    cov_rich = build_coverage(rich, {}, [])
    check("⑭ 覆盖率：补 I_rms/R_phase → 仍有 0 条触发（C2a 需真跑过才算）",
          cov_rich["audited_count"] == 0,
          f"skipped={cov_rich['skipped_count']}")

    cov_ran = build_coverage(rich, {}, ["C2a_copper_loss_ohm"])
    skipped_names = {s["check"] for s in cov_ran["skipped"]}
    check("⑮ 覆盖率：跑过 C2a 后它从「未审」列表消失，且缺字段标注准确",
          cov_ran["audited_count"] == 1
          and "C2a_copper_loss_ohm" not in skipped_names
          and any("C1a_flux_linkage" == s["check"] and "lambda_pm" in s["missing"]
                  for s in cov_ran["skipped"]),
          cov_ran["note"])

    # 16~18) KCL 门槛随申报的读数不确定度放宽（真实台架 ±2 K 电偶误差不该被当成建模错误），
    #        但门槛以外的偏差必须照样拦。
    _p = {"Pcu": 13.6, "Pfe": 5.33, "Ta": 40.0, "Rws": 1.16, "Rsa": 2.03}
    _d0 = audit_thermal_kcl_and_inversion(_p, reported={"Tw": 100.0})[0].get("I1_kcl") or {}
    tw_true = float(_d0.get("Tw_kcl_true_C"))

    _c16, _f16 = audit_thermal_kcl_and_inversion(_p, reported={"Tw": tw_true + 2.0})
    check("⑯ KCL 门槛：残差 2.0K 且未申报不确定度 → BLOCK",
          any(f.code == "I1_kcl_violation" for f in _f16),
          f"findings={[f.code for f in _f16]}")

    _c17, _f17 = audit_thermal_kcl_and_inversion(
        _p, reported={"Tw": tw_true + 2.0, "Tw_unc": 2.5})
    check("⑰ KCL 门槛：同残差但申报 Tw_unc=2.5K → 不 BLOCK（门槛 3.0K）",
          not any(f.code == "I1_kcl_violation" for f in _f17),
          f"tolerance={(_c17.get('I1_kcl') or {}).get('tolerance_K')}")

    _c18, _f18 = audit_thermal_kcl_and_inversion(
        _p, reported={"Tw": tw_true + 3.5, "Tw_unc": 2.5})
    check("⑱ KCL 门槛：放宽后残差 3.5K 超门槛 3.0K → 仍 BLOCK",
          any(f.code == "I1_kcl_violation" for f in _f18),
          f"residual={(_c18.get('I1_kcl') or {}).get('Tw_residual_K')}")

    # 19) 完整模型 20 + 30 / 0.9；冷态直代 20 + 30 与漏计 Peddy 的 20 + 27 / 0.9 同为 50℃。
    collision = {"Ta": 20, "Tref": 20, "Pcu": 10, "Pfe": 1, "Peddy": 1.5,
                 "Rws": 0.5, "Rsa": 2, "alpha": 0.004}
    report, findings = audit_thermal_kcl_and_inversion(collision, reported={"Tw": 50})
    detail = report["I1_kcl"]
    check("⑲ KCL 超差但两种错法同温 → 仍拦截，保留两条线索",
          any(f.code == "I1_kcl_violation" and f.severity == "BLOCK" for f in findings)
          and detail["Tw_residual_K"] == -3.333 and "Tw_fingerprint" not in detail
          and sorted(c["fingerprint"] for c in detail.get("Tw_fingerprint_candidates", []))
          == ["kcl_missing_peddy", "unconverged_cold"], str(detail))

    print(f"自测结果：{'全部通过' if ok else '有失败项'}")
    return ok


def main(argv: List[str]) -> int:
    if not argv or argv[0] == "selftest":
        return 0 if selftest() else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    raise SystemExit(main(sys.argv[1:]))

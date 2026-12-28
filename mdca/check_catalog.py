"""正式判据的覆盖字段、旧描述和发现码归属。"""

from typing import NamedTuple, Optional, Tuple


class CheckDefinition(NamedTuple):
    """保留运行记录需要的字段和发现码，兼容覆盖组额外需要旧描述。"""

    check_id: str
    fields: Tuple[str, ...]
    findings: Tuple[str, ...]
    legacy_description: Optional[str] = None


_EFFICIENCY_DENOMINATOR_FINDING = "C3_efficiency_denom_bug"

LEGACY_COVERAGE_CHECKS = (
    CheckDefinition("C1a_flux_linkage", ("lambda_pm", "kw", "Phi_pole", "N_series"),
                    ("C1_flux_turns_trap", "C1_flux_mismatch"), "磁链 λpm = N·kw·Φ 闭合"),
    CheckDefinition("C1b_kt_flux", ("Kt", "lambda_pm", "p", "Kt.palette.current_basis"),
                    ("C1_kt_basis_mismatch", "C1_kt_mismatch"), "转矩常数 Kt = 1.5·p·λpm"),
    CheckDefinition("C1c_back_emf", ("E_line_pk", "lambda_pm", "n_rpm", "p"),
                    ("C1_emf_mismatch",), "线反电势 = √3·ωe·λpm"),
    CheckDefinition("C1d_bus_voltage_margin", ("E_line_pk", "U_bus"),
                    ("C1_bus_voltage_tight",), "反电势占母线余量"),
    CheckDefinition("C2a_copper_loss_ohm", ("Pcu", "R_phase", "I_rms | I_peak"),
                    ("C2_copper_loss_mismatch",), "铜损 = 3·I²·R"),
    CheckDefinition("C2b_turn_scaling_R",
                    ("R_phase", "R_ref", "N_ref", "N_series | N_coil", "R_phase.palette.winding_constraint"),
                    ("C2_turn_scaling_mismatch", "C2_turn_scaling_linear_bug"), "按申报的线规或总净铜面积约束核对相电阻"),
    CheckDefinition("C2c_slot_fill_factor", ("K_f", "A_cu_net | A_cu_enamel", "A_env | A_slot"),
                    ("C2_slot_fill_unmatched", "C2_slot_fill_basis_note"), "核对槽满率的分子与分母"),
    CheckDefinition("C3a_mech_power", ("P_out", "T_out", "n_rpm"),
                    ("C3_mech_power_mismatch",), "机械功率 = T·ω"),
    CheckDefinition("C3b_efficiency_closure", ("eta", "P_out", "P_loss"),
                    (_EFFICIENCY_DENOMINATOR_FINDING, "C3_efficiency_mismatch"), "效率分母闭合"),
    CheckDefinition("I1_thermal_kcl", ("Rws", "Rsa", "Tw", "Pcu", "Pfe", "Ta"),
                    ("I1_feedback_unstable", "I1_kcl_violation"), "稳态热流守恒（KCL）"),
    CheckDefinition("I2_implied_resistance", ("Tw", "Pcu", "Pfe", "Ta"),
                    ("I2_non_positive_temp_rise", "I2_negative_implied_R", "I2_negative_implied_Rrs",
                     "I2_negative_implied_Rws", "I2_cooling_regime_mismatch", "I2_boglietti_cooling_ref"),
                    "隐含热阻反推"),
)

OPTIONAL_CHECKS = (
    CheckDefinition("I3_multipoint_consistency", ("Tw/Ts/Ta/Pcu", "Tw_calc/Tw_exp", "R/x"),
                    ("I3_rsa_non_constant", "I3_non_monotonic_response", "I3_missed_violation_detected",
                     "I3_systematic_underestimation", "I3_speed_dependent_resistance")),
    CheckDefinition("I4_topology_reduction", ("Req_w", "Req_sr", "Rfc"),
                    ("I4_non_positive_branch", "I4_endwinding_alpha_mismatch", "I4_topology_reduction_mismatch")),
)


CHECK_CATALOG = LEGACY_COVERAGE_CHECKS + OPTIONAL_CHECKS


def _index_finding_owners(rows):
    """生成静态归属索引，并在字典覆盖前报告重复定义。"""
    ids = set()
    owners = {}
    for row in rows:
        if row.check_id in ids:
            raise ValueError(f"判据 ID 重复 {row.check_id}")
        ids.add(row.check_id)
        for code in row.findings:
            if code in owners:
                raise ValueError(f"发现码 {code} 重复归属 {owners[code]}、{row.check_id}")
            owners[code] = row.check_id
    return owners


def _legacy_coverage_tables(rows):
    """投影已明确列入兼容组的行，缺失描述作为目录错误。"""
    requirements, descriptions = {}, {}
    for row in rows:
        description = row.legacy_description
        if not isinstance(description, str) or not description.strip():
            raise ValueError(f"兼容覆盖判据 {row.check_id} 缺少描述")
        requirements[row.check_id] = row.fields
        descriptions[row.check_id] = description
    return requirements, descriptions


# 保留旧覆盖清单的普通字典、字段元组和原顺序。
FINDING_OWNERS = _index_finding_owners(CHECK_CATALOG)
CHECK_REQUIREMENTS, CHECK_DESC = _legacy_coverage_tables(LEGACY_COVERAGE_CHECKS)
OPTIONAL_CHECK_REQUIREMENTS = {row.check_id: row.fields for row in OPTIONAL_CHECKS}
REVIEW_ANOMALY_CODES = frozenset({_EFFICIENCY_DENOMINATOR_FINDING})


def finding_check(code):
    """只认登记的发现码，输入门控等全局发现没有判据归属。"""
    return FINDING_OWNERS.get(code)


def finding_is_anomaly(code, severity):
    """正式判据行与工程汇总按同一严重级别和迁移规则认定异常。"""
    return severity == "BLOCK" or (severity == "REVIEW" and code in REVIEW_ANOMALY_CODES)

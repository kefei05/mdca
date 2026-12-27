"""单案审计内核和 schema 1.0 输入解析。"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from copy import deepcopy
from decimal import Decimal
from itertools import combinations
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import run_diagnostics as diag
from .audit_result import PURPOSES, _same_input, build_result, declared_winding_limit_conflict
from .case_io import _check_json_values, check_case_input_numbers, loads_case_input
from .palette import MIX_BLOCKING, PALETTE_FIELDS, Palette
from .plugins import (PluginError, all_names as plugin_names, from_case as plugins_from_case,
                      resolve as resolve_plugins, run as run_plugin)
from .provenance import (CONSTRAINT_VERSION, check_sources, code_fingerprint,
                         fingerprint_digest, input_fingerprints, now_iso)
from .schema import (CALIBRATION_SOURCE_TYPES, LIMIT_UNITS, META_NUMBER_FIELDS, PALETTE_ENUMS, POINT_UNITS,
                     REPORTED_UNITS, SCALING_GEOMETRY_UNITS, SCALING_OPTION_UNITS, SCALING_SECTION_UNITS,
                     TOPOLOGY_UNITS, UNCERTAINTY_ALIASES, UNCERTAINTY_UNITS, calibration_contract_errors,
                     validate_document)
from .thermal_interval_coverage import WINDING_AXES, build_thermal_interval_coverage


_INVERTER_EXPORTS = {"I3_NONNEGATIVE_FIELDS", "I3_POSITIVE_FIELDS", "I4_POSITIVE_FIELDS",
                     "audit_case_consistency", "same_temperature_basis"}


def __getattr__(name):
    """显式使用旧导出时返回原对象，读档导入不加载反推器。"""
    if name in _INVERTER_EXPORTS:
        from . import inverter

        return getattr(inverter, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


SCHEMA_VERSION = "1.0"
ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "out"

# A 路必需参数（审计只要求「有损耗、有环境」，不要求热阻）
REQUIRED_A: Dict[str, str] = {
    "Pcu": "W",       # 参考温度下铜损
    "Pfe": "W",       # 注入铁芯的其它损耗
    "Ta": "C",        # 环境温度
}
# 可选参数：不要求存在，但一旦出现，单位必须对（V1_unit）
# 分成四组：热学 / 申报节点温度 / 电磁与功率链 / 槽与几何
OPTIONAL: Dict[str, str] = {
    # ---- 热学 ----
    "Rws": "K/W",     # A 路可选：给了就参与反推对照（路线图第 3 步）
    "Rsa": "K/W",
    "Rrs": "K/W",
    "Peddy": "W",
    "alpha": "1/K",
    "Tref": "C",
    "Tw_max": "C",
    "Tr_max": "C",
    # ---- 申报的节点温度（A 路反推器用；也可放在顶层 reported / _ai_reported）----
    "Tw": "C",
    "Ts": "C",
    "Tr": "C",
    # ---- 引擎 A：电磁与功率链闭合 ----
    "p": "1",                 # 极对数
    "kw": "1",                # 绕组系数
    "N_series": "turns",      # 每相串联匝数
    "N_coil": "turns",        # 每线圈匝数
    "coils_per_phase": "1",   # 每相串联线圈数
    "N_ref": "turns",         # 改匝数前的基准匝数
    "Phi_pole": "mWb",        # 每极磁通
    "lambda_pm": "mWb",       # 永磁磁链
    "B_delta": "T",           # 气隙磁密
    "alpha_p": "1",           # 极弧系数
    "tau_p": "mm",            # 极距
    "L_stack": "mm",          # 叠长
    "Kt": "mN.m/A",           # 转矩常数
    "E_line_pk": "V",         # 线反电势峰值
    "U_bus": "V",             # 母线电压
    "n_rpm": "rpm",           # 转速
    "I_rms": "A",
    "I_peak": "A",
    "R_phase": "Ohm",         # 参考温度相电阻
    "R_ref": "Ohm",           # 改匝数前的基准相电阻
    "K_f": "1",               # 槽满率
    "A_cu_net": "mm2",        # 每槽净铜面积
    "A_cu_enamel": "mm2",     # 每槽含漆铜面积
    "A_slot": "mm2",          # 槽面积
    "A_env": "mm2",           # 绕组包络面积
    "A_case": "m2",           # 机壳外部散热面积
    "T_out": "N.m",
    "P_out": "W",
    "P_loss": "W",
    "eta": "%",
}
INTERVAL_CAPABLE = WINDING_AXES
_V6_POSITIVE = ("Rws", "Rsa", "Rrs")
_V6_NONNEGATIVE = ("Pcu", "Pfe", "Peddy")

# 单位等价归一化：工程文档里 mm² / mm2、N·m / N.m、℃ / C、Ω / Ohm 混用是常态，
# 严格字符比较会把合法数据误拦成 BLOCK。只归一化写法，不改物理含义。
_UNIT_ALIASES = {
    "Ω": "Ohm", "ω": "Ohm", "ohm": "Ohm", "OHM": "Ohm",
    "℃": "C", "°C": "C", "c": "C", "°c": "C",
    "mm²": "mm2", "m²": "m2",
    "N·m": "N.m", "N⋅m": "N.m", "N∙m": "N.m",
    "mN·m/A": "mN.m/A", "mN⋅m/A": "mN.m/A", "mN∙m/A": "mN.m/A",
    "RPM": "rpm",
}


def _norm_unit(unit: str) -> str:
    """仅统一明确同义的拼写。SI 符号和前缀保留大小写。"""
    spelling = str(unit or "").replace(" ", "").strip()
    return _UNIT_ALIASES.get(spelling, spelling)

# A 路三状态
AUDIT_PASS = "AUDIT_PASS"
AUDIT_REVIEW = "AUDIT_REVIEW"
AUDIT_BLOCKED = "AUDIT_BLOCKED"

STATUS_RANK = {
    "POINT_PASS": 0, "BOX_PASS": 0, "AUDIT_PASS": 0,
    "MODEL_REVIEW": 1, "SOLVER_UNKNOWN": 1, "AUDIT_REVIEW": 1,
    "MODEL_FAIL": 2, "COUPLING_FAILED": 2, "AUDIT_BLOCKED": 2,
}


# --------------------------------------------------------------------------
# 数据结构
# --------------------------------------------------------------------------


@dataclass
class Param:
    key: str
    value: float
    unit: str
    palette: Palette
    verified: bool = True
    conservatism: Optional[str] = None
    source: str = ""
    interval: Optional[Tuple[float, float]] = None

    def as_dict(self) -> Dict[str, Any]:
        out = {"value": self.value, "unit": self.unit,
               "palette": self.palette.as_dict(),
               "verified": self.verified, "source": self.source}
        if self.conservatism:
            out["conservatism"] = self.conservatism
        if self.interval:
            out["interval"] = list(self.interval)
        return out


@dataclass
class Issue:
    code: str
    severity: str          # BLOCK / REVIEW / WARN / INFO
    message: str
    params: Tuple[str, ...] = ()
    detail: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Case:
    case_id: str
    description: str
    params: Dict[str, Param]
    limits: Dict[str, Any]
    calibration: Dict[str, Any]
    domain: Dict[str, Any]
    scaling: Dict[str, Any] = field(default_factory=dict)
    sources: List[Dict[str, Any]] = field(default_factory=list)
    source_file: str = ""
    contract_errors: List[str] = field(default_factory=list)
    source_type: str = ""
    benchmark: str = ""
    plugins: Optional[List[str]] = None   # case 里显式声明的插件；None = 文件里没这个字段
                                          # 不用 [] 作默认：[] 是「显式关闭全部」，
                                          # 与「没声明」必须区分，否则 env/默认两级永远走不到
    # ---- A 路反推器所需的顶层扩展（都可缺省）----
    reported: Dict[str, Any] = field(default_factory=dict)          # 对方申报的节点温度
    meta: Dict[str, Any] = field(default_factory=dict)              # 冷却方式、极对数等辅助口径
    operating_points: List[Dict[str, Any]] = field(default_factory=list)  # 多工况点
    topology_spec: Dict[str, Any] = field(default_factory=dict)     # 支路热阻拓扑声明

    source_path: Optional[Path] = field(default=None, repr=False, compare=False)
    original_input: Optional[Dict[str, Any]] = field(default=None, repr=False, compare=False)

    def get(self, key: str) -> Optional[Param]:
        return self.params.get(key)

    def val(self, key: str, default: float = 0.0) -> float:
        p = self.params.get(key)
        return p.value if p else default


# --------------------------------------------------------------------------
# 加载
# --------------------------------------------------------------------------


def _numeric_type(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _param_number(value):
    # 类型非法时保留申报，交由门控拒绝或由 API 调用方修正。
    return float(value) if _numeric_type(value) else value


def _mk_param(key: str, raw: Dict[str, Any]) -> Param:
    pal_raw = raw.get("palette", {}) or {}
    pal = Palette(**{k: v for k, v in pal_raw.items() if k in PALETTE_FIELDS})
    interval = raw.get("interval")
    interval_t = None
    if isinstance(interval, (list, tuple)) and len(interval) == 2:
        interval_t = tuple(_param_number(item) for item in interval)
    return Param(
        key=key,
        value=_param_number(raw["value"]),
        unit=str(raw.get("unit", "")),
        palette=pal,
        verified=False if raw.get("verified", True) is None else raw.get("verified", True),
        conservatism=raw.get("conservatism"),
        source=str(raw.get("source", "")),
        interval=interval_t,
    )


def load_case(path: Path) -> Case:
    raw = loads_case_input(path.read_text(encoding="utf-8-sig"))
    check_case_input_numbers(raw)
    return parse_case_doc(raw, str(path), source_path=path)


def parse_case_doc(raw: Dict[str, Any], source: str, *, source_path: Optional[Path] = None) -> Case:
    """从 dict 构造 Case。JSONL 与单文件共用此入口。"""
    if not isinstance(raw, dict):
        raise ValueError("顶层必须是 JSON 对象")
    _check_json_values(raw)
    # 解析后的 Case 可以编辑，嵌套记录也不应继续引用调用方的输入字典。
    raw = deepcopy(raw)
    contract = validate_document(raw)
    params: Dict[str, Param] = {}
    for k, v in (raw.get("params") or {}).items():
        try:
            params[k] = _mk_param(k, v)
        except Exception as e:
            contract.append(f"params.{k} 解析失败: {type(e).__name__}")
    decl: Optional[List[str]] = None
    if raw.get("plugins") is not None:
        try:
            decl = plugins_from_case(raw) or []
        except PluginError as e:
            decl = None
            contract.append(f"plugins 字段非法：{e}")
    calibration = raw.get("calibration")
    return Case(
        case_id=str(raw.get("case_id") or Path(source).stem),
        description=str(raw.get("description", "")),
        params=params,
        limits=raw.get("limits") or {},
        calibration={} if calibration is None else calibration,
        domain=raw.get("domain") or {},
        scaling=raw.get("scaling") or {},
        sources=raw.get("sources") or [],
        source_file=source,
        source_path=source_path,
        original_input=deepcopy(raw),
        contract_errors=contract,
        source_type=str(raw.get("source_type") or ""),
        benchmark=str(raw.get("benchmark") or ""),
        plugins=decl,
        # 顶层 reported 与 AI 组存档用的 _ai_reported 是同一个语义：对方申报的温度
        reported=dict(raw.get("reported") or raw.get("_ai_reported") or {}),
        meta=dict(raw.get("meta") or {}),
        operating_points=list(raw.get("operating_points") or []),
        topology_spec=dict(raw.get("topology_spec") or {}),
    )


def _snapshot_case(case: Case) -> Case:
    """冻结本次审计输入，同时保留未编辑记录的原始写法及独立申报来源。"""
    snapshot = deepcopy(case)
    raw = snapshot.original_input
    if raw is None:
        return snapshot

    changed = False
    # Case.reported 对应解析时选中的来源。其他来源仍是独立证据。
    report_source = "_ai_reported" if not raw.get("reported") and raw.get("_ai_reported") else "reported"
    if not _same_input(snapshot.reported, raw.get(report_source) or {}):
        raw[report_source] = snapshot.reported
        changed = True

    # 只把缺失或 null 视为空记录，保留假值非对象以便拒收和编辑对比。
    declared_calibration = raw.get("calibration")
    if not _same_input(snapshot.calibration, {} if declared_calibration is None else declared_calibration):
        raw["calibration"] = snapshot.calibration
        changed = True

    for name in ("limits", "domain", "scaling", "sources", "meta",
                 "operating_points", "topology_spec"):
        value = getattr(snapshot, name)
        if not _same_input(value, raw.get(name) or type(value)()):
            raw[name] = value
            changed = True

    original_params = raw.get("params")
    parameters = original_params if isinstance(original_params, dict) else {}
    for key in dict.fromkeys((*parameters, *snapshot.params)):
        current = snapshot.params.get(key)
        record = parameters.get(key)
        try:
            parsed = _mk_param(key, record) if key in parameters else None
        except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
            parsed = None
        previous = parsed.as_dict() if parsed is not None else None
        latest = current.as_dict() if current is not None else None
        if _same_input(previous, latest):
            continue
        changed = True
        if latest is None:
            parameters.pop(key)
        else:
            updated = dict(record) if isinstance(record, Mapping) else {}
            previous = previous or {}
            for field in previous.keys() - latest.keys():
                updated.pop(field, None)
            for field, value in latest.items():
                if field not in previous or not _same_input(value, previous[field]):
                    updated[field] = value
            parameters[key] = updated
    if parameters:
        raw["params"] = parameters
    if changed:
        # 重验当前快照。只继承调用方主动追加的错误，已修正的输入错误不随解析历史流转。
        refreshed = parse_case_doc(raw, snapshot.source_file, source_path=snapshot.source_path)
        extra = snapshot.contract_errors
        if extra:
            baseline = parse_case_doc(case.original_input, case.source_file, source_path=case.source_path)
            extra = [error for error in extra if error not in baseline.contract_errors]
        snapshot.contract_errors = refreshed.contract_errors + extra
        snapshot.params = refreshed.params
    return snapshot


# --------------------------------------------------------------------------
# 插件结果 → 审计 Issue
# --------------------------------------------------------------------------


_SEVERITIES = ("BLOCK", "REVIEW", "WARN", "INFO")


def _to_issues(raw: Iterable[Dict[str, Any]]) -> List[Issue]:
    out: List[Issue] = []
    for d in raw or []:
        sev = str(d.get("severity", "INFO")).upper()
        out.append(Issue(
            code=str(d.get("code") or "B0_plugin_issue"),
            severity=sev if sev in _SEVERITIES else "INFO",
            message=str(d.get("message", "")),
            params=tuple(d.get("params") or ()),
            detail=dict(d.get("detail") or {}),
        ))
    return out


def _run_plugin_into(name: str, case: Case, issues: List[Issue], invoke) -> Dict[str, Any]:
    """跑一个插件，把它的 issues 并入审计 Issue 表。

    约定：插件被**显式启用**却跑不起来，一定记 BLOCK，不静默降级。
    """
    out = diag.run_plugin(name, case, invoke)
    if out.get("failure_kind") == "numeric_error":
        raise OverflowError(name)
    got = _to_issues(out.get("issues") or [])
    issues.extend(got)
    if not out.get("ok") and not any(i.severity == "BLOCK" for i in got):
        issues.append(Issue(
            "B0_plugin_failed", "BLOCK",
            f"插件 {name} 运行失败：{out.get('reason')}",
            (), {"plugin": name, "traceback": out.get("traceback")}))
    return out


# --------------------------------------------------------------------------
# 校验与硬拦截（方案 7.2）
# --------------------------------------------------------------------------


def validate(case: Case) -> List[Issue]:
    issues: List[Issue] = []

    # V1 必需参数缺失 / 单位不符（A 路口径：只要损耗与环境）
    for key, unit in REQUIRED_A.items():
        p = case.params.get(key)
        if p is None:
            issues.append(Issue("V1_missing", "BLOCK", f"缺少必需参数 {key}", (key,)))
            continue
    for key, unit in {**REQUIRED_A, **OPTIONAL}.items():
        p = case.params.get(key)
        if p is not None and _norm_unit(p.unit) != _norm_unit(unit):
            issues.append(Issue(
                "V1_unit", "BLOCK", f"{key} 单位应为 {unit}，实际 {p.unit or '(空)'}", (key,),
                {"path": f"params.{key}", "value": p.value, "unit": p.unit, "source": p.source,
                 "expected_unit": unit}))

    # V2 未验证数据硬拦截（方案 7.2 的核心）
    # benchmark 例外：基准数据的用途是测试规则，不是产生推荐。若没有这个例外，
    # 任何由文献反推的基准都会在第一步就被拦死，其余规则根本没机会被测试。
    # 例外只放宽「是否允许计算」，不放宽「结论等级」——benchmark 的结论仍强制 REVIEW。
    is_benchmark = bool(case.benchmark)
    for key, p in case.params.items():
        if p.verified:
            continue
        if p.conservatism == "conservative":
            issues.append(Issue(
                "V2_conservative", "INFO",
                f"{key} 是未验证数据，已声明按保守方向使用（结论偏安全，须在报告注明）",
                (key,), {"source": p.source}))
        elif p.conservatism == "optimistic":
            issues.append(Issue(
                "V2_optimistic", "BLOCK",
                f"{key} 是未验证数据且声明为乐观方向：不得进入合格性判断",
                (key,), {"source": p.source}))
        elif is_benchmark:
            issues.append(Issue(
                "V2_benchmark_exempt", "REVIEW",
                f"{key} 未验证（benchmark 基准数据）：允许计算，但结论强制 REVIEW",
                (key,), {"source": p.source}))
        else:
            issues.append(Issue(
                "V2_unverified", "BLOCK",
                f"{key} 未验证且未声明 conservatism：按方案 7.2 拒绝进入计算",
                (key,), {"source": p.source}))

    # V3 参数间口径冲突
    from .inverter import same_temperature_basis

    keys = sorted(case.params)
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            a, b = case.params[keys[i]], case.params[keys[j]]
            for f, av, bv in a.palette.conflicts_with(b.palette, MIX_BLOCKING):
                if f == "temp_basis" and same_temperature_basis(av, bv):
                    continue
                issues.append(Issue(
                    "V3_palette_mix", "BLOCK",
                    f"参数 {a.key}({f}={av}) 与 {b.key}({f}={bv}) 口径冲突",
                    (a.key, b.key), {"field": f}))

    # V4 未标记口径
    for key, p in case.params.items():
        if not p.palette.is_tagged():
            issues.append(Issue(
                "V4_untagged", "WARN",
                f"{key} 未声明任何口径字段", (key,)))

    # V5 区间合法性
    for key in INTERVAL_CAPABLE:
        p = case.params.get(key)
        if p is None or p.interval is None or not all(map(_numeric_type, (*p.interval, p.value))):
            continue
        lo, hi = p.interval
        if lo > hi:
            issues.append(Issue("V5_interval", "BLOCK",
                                f"{key} 区间下界 {lo} 大于上界 {hi}", (key,)))
        elif not (lo <= p.value <= hi):
            issues.append(Issue("V5_interval", "WARN",
                                f"{key} 点值 {p.value} 不在区间 [{lo},{hi}] 内", (key,)))

    # V6 物理正值
    for key in _V6_POSITIVE:
        p = case.params.get(key)
        if p is not None and _numeric_type(p.value) and p.value <= 0:
            issues.append(Issue("V6_positive", "BLOCK",
                                f"{key} 必须为正，实际 {p.value}", (key,),
                                {"path": f"params.{key}", "value": p.value, "unit": p.unit}))
    for key in _V6_NONNEGATIVE:
        p = case.params.get(key)
        if p is not None and _numeric_type(p.value) and p.value < 0:
            issues.append(Issue("V6_positive", "BLOCK",
                                f"{key} 不得为负，实际 {p.value}", (key,),
                                {"path": f"params.{key}", "value": p.value, "unit": p.unit}))
    return issues


def finite_number(value):
    """兼容历史辅助字段的数字字符串，拒绝布尔值和非有限数。"""
    try:
        return not isinstance(value, bool) and math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def gate_reason(code):
    return {"V1_unit": "invalid_unit", "P2_temp_basis": "basis_conflict",
            "V3_palette_mix": "basis_conflict",
            "V2_unverified": "unverified_input", "V2_optimistic": "unverified_input"}.get(
        code, "invalid_value")


def parameter_gate(case):
    """对覆盖或派生之前的申报字段保留拒收记录。"""
    findings = [issue for issue in validate(case)
                if issue.severity == "BLOCK" and issue.code not in ("V1_missing", "V2_unverified", "V2_optimistic")]
    raw_params = (case.original_input or {}).get("params")
    if not isinstance(raw_params, Mapping):
        raw_params = {}
    for key in sorted(set(case.params) | set(raw_params)):
        param = case.params.get(key)
        record = raw_params.get(key)
        value = record.get("value") if isinstance(record, Mapping) else param.value if param else None
        if param is None or not finite_number(value) or (record is not None
                and not isinstance(value, (int, float))):
            findings.append(Issue("P0_contract", "BLOCK", f"{key} 数值不可使用", (key,),
                                  {"path": f"params.{key}", "record": record}))
        elif param.interval and not all(_numeric_type(v) and finite_number(v) for v in param.interval):
            findings.append(Issue("P0_contract", "BLOCK", f"{key} 区间数值不可使用", (key,),
                                  {"path": f"params.{key}.interval", "record": record}))
        palette = param.palette if param else None
        for name, allowed in PALETTE_ENUMS.items():
            tag = getattr(palette, name, None)
            if tag is not None and tag not in allowed:
                findings.append(Issue("V3_palette_mix", "BLOCK", f"{key} 口径字段非法", (key,),
                                      {"path": f"params.{key}.palette.{name}", "value": tag}))
        current = getattr(palette, "current_basis", None)
        if (key == "I_rms" and current == "peak") or (key == "I_peak" and current == "rms"):
            findings.append(Issue("V3_palette_mix", "BLOCK", f"{key} 电流口径冲突", (key,),
                                  {"path": f"params.{key}.palette.current_basis", "value": current}))
    return findings


def _thermal_box_endpoint_issues(case, scaling_fields):
    """仅核对已通过原有门控、热插件实际接收的区间端点。"""
    from .plugin_thermal import NEED

    if not all(key in case.params for key in NEED):
        return []
    raw_params = (case.original_input or {}).get("params")
    raw_params = raw_params if isinstance(raw_params, Mapping) else {}
    issues = []
    for key in INTERVAL_CAPABLE:
        if key not in _V6_POSITIVE and key not in _V6_NONNEGATIVE:
            continue
        param = case.params[key]
        interval = param.interval
        if not interval or not all(_numeric_type(value) and finite_number(value) for value in interval):
            continue
        scaled = key in scaling_fields
        raw_param = raw_params.get(key)
        raw_interval = raw_param.get("interval") if not scaled and isinstance(raw_param, Mapping) else None
        if (not isinstance(raw_interval, (list, tuple)) or len(raw_interval) != len(interval)
                or any(not _numeric_type(raw) or not finite_number(raw) or float(raw) != effective
                       for raw, effective in zip(raw_interval, interval))):
            raw_interval = interval
        strict_positive = key in _V6_POSITIVE
        for index, value in enumerate(interval):
            if value < 0 or (strict_positive and value == 0):
                path = f"params.{key}.interval[{index}]"
                display_value = raw_interval[index]
                requirement = "必须为正" if strict_positive else "不得为负"
                issues.append(Issue("V6_positive", "BLOCK", f"{path} {requirement}，实际 {display_value}", (key,),
                                    {"path": path, "index": index, "value": display_value, "unit": param.unit,
                                     "source": param.source, "interval_source": "scaling" if scaled else "declared"}))
    return issues


def thermal_reference_basis(params, invalid):
    """仅核对已明确声明的铜损参考温度与现有公式的温度基准。"""
    pcu = params.get("Pcu")
    if pcu is None or "Pcu" in invalid or "Tref" in invalid:
        return []
    stated = pcu.palette.temp_basis
    if not isinstance(stated, str) or not stated.endswith(("C", "c", "℃")):
        return []
    declared = stated[:-1].rstrip("° ")
    if not finite_number(declared):
        return []
    from .inverter import TREF_DEFAULT
    tref = params["Tref"].value if "Tref" in params else TREF_DEFAULT
    if float(declared) == tref:
        return []
    invalid.setdefault("Pcu", set()).add("basis_conflict")
    return [Issue("P2_temp_basis", "BLOCK", "铜损参考温度与热公式基准不一致", ("Pcu",),
                  {"path": "params.Pcu.palette.temp_basis", "declared": stated, "Tref_C": tref})]


def scalar_fields(values, units, path, issues, rejected, *, nonnegative=(), positive=()):
    """检查带单位的辅助字段。旧式标量按原契约隐含单位读取。"""
    cleaned = dict(values)
    for key, expected in units.items():
        if key not in values or values[key] is None:
            continue
        raw = values[key]
        tagged = isinstance(raw, Mapping)
        tags = raw.get("palette") if tagged else None
        value = raw.get("value") if tagged else raw
        unit = raw.get("unit") if tagged else expected
        if expected and tagged and _norm_unit(unit) != _norm_unit(expected):
            code = "V1_unit"
        elif tags is not None and (not isinstance(tags, Mapping) or any(
                key in tags and tags[key] not in allowed for key, allowed in PALETTE_ENUMS.items())):
            code = "V3_palette_mix"
        elif not finite_number(value) or (key in UNCERTAINTY_UNITS and float(value) < 0):
            code = "P0_contract"
        elif ((key == "Peddy" or key in nonnegative) and float(value) < 0
              or key in positive and float(value) <= 0):
            code = "V6_positive"
        else:
            cleaned[key] = float(value)
            continue
        issues.append(Issue(code, "BLOCK", f"{path}.{key} 无法进入计算", (key,),
                            {"path": f"{path}.{key}", "record": raw, "expected_unit": expected}))
        rejected.setdefault(key, set()).add(gate_reason(code))
        cleaned.pop(key, None)
    return cleaned


META_UNITS = {key: OPTIONAL[key] for key in META_NUMBER_FIELDS}


DUPLICATE_BASIS_FIELDS = (*MIX_BLOCKING, "winding_constraint", "slot_fill_basis")


def normalize_declarations(case, issues, rejected):
    """核对同一语义的所有已支持来源，并保留每份原始记录。"""
    from .inverter import same_temperature_basis

    originals = case.original_input or {}
    raw_params = originals.get("params", {}) or {}
    uncertainty_params = {
        key: raw_params[key] if key in raw_params else case.params[key].as_dict()
        for key in UNCERTAINTY_UNITS if key in raw_params or key in case.params
    }
    declarations = {}
    for path, values in (("$", originals), ("meta", case.meta), ("limits", case.limits)):
        for key in UNCERTAINTY_UNITS:
            if values.get(key) is None:
                continue
            canonical = UNCERTAINTY_ALIASES.get(key, key)
            entry = {"path": f"{path}.{key}", "record": values[key],
                     "reason": "unsupported_uncertainty_source"}
            issues.append(Issue("P0_contract", "BLOCK", f"{path}.{key} 不是受支持的不确定度来源",
                                (canonical,), entry))
            declarations.setdefault(canonical, []).append(entry)
            rejected.setdefault(canonical, set()).add("unsupported_uncertainty_source")

    effective = {}
    for path, values, units in (
        ("params", uncertainty_params, UNCERTAINTY_UNITS),
        ("reported", originals.get("reported", case.reported if "_ai_reported" not in originals else {}),
         REPORTED_UNITS),
        ("_ai_reported", originals.get("_ai_reported", {}), REPORTED_UNITS),
        ("meta", case.meta, META_UNITS),
        ("limits", case.limits, LIMIT_UNITS),
    ):
        values = values or {}
        local = {}
        effective[path] = scalar_fields(values, units, path, issues, local)
        for key in units:
            canonical = UNCERTAINTY_ALIASES.get(key, key)
            for reason in local.get(key, ()):
                rejected.setdefault(canonical, set()).add(reason)
            if values.get(key) is not None:
                declarations.setdefault(canonical, []).append({
                    "path": f"{path}.{key}", "record": values[key], "implicit_unit": units[key],
                })

    for key, entries in declarations.items():
        if key in case.params and key not in UNCERTAINTY_UNITS:
            entry = raw_params.get(key, case.params[key].as_dict())
            entries.insert(0, {"path": f"params.{key}", "record": entry, "implicit_unit": None})
        if len(entries) < 2:
            continue
        records = []
        for entry in entries:
            if entry.get("reason") == "unsupported_uncertainty_source":
                continue
            raw = entry["record"]
            if isinstance(raw, Mapping):
                records.append((raw.get("value"), _norm_unit(raw.get("unit")), raw.get("palette") or {}))
            else:
                records.append((raw, entry["implicit_unit"], {}))
        conflicts = set()
        expected = (REPORTED_UNITS | META_UNITS | LIMIT_UNITS)[key]
        for (left, unit, basis), (right, other_unit, other_basis) in combinations(records, 2):
            if unit != expected or other_unit != expected:
                # 不受支持的单位由各来源的 V1_unit 拒收。
                continue
            if finite_number(left) and finite_number(right) and Decimal(str(left).strip()) != Decimal(str(right).strip()):
                conflicts.add("value")
            if isinstance(basis, Mapping) and isinstance(other_basis, Mapping):
                conflicts.update(field for field in DUPLICATE_BASIS_FIELDS
                                 if basis.get(field) is not None and other_basis.get(field) is not None
                                 and basis[field] != other_basis[field]
                                 and (field != "temp_basis" or not same_temperature_basis(basis[field], other_basis[field])))
        if conflicts:
            issues.append(Issue("V3_palette_mix", "BLOCK", f"{key} 有冲突的重复申报", (key,),
                                {"reason": "conflicting_declarations", "conflicts": sorted(conflicts),
                                 "declarations": entries}))
            rejected.setdefault(key, set()).add("conflicting_declarations")

    reported = {key: value for path in ("_ai_reported", "reported")
                for key, value in effective[path].items() if key not in UNCERTAINTY_UNITS and value is not None}
    for path in ("params", "_ai_reported", "reported"):
        for key in UNCERTAINTY_UNITS:
            value = effective[path].get(key)
            canonical = UNCERTAINTY_ALIASES.get(key, key)
            if value is not None and canonical not in rejected:
                reported[canonical] = value
    return reported, effective["meta"], effective["limits"], declarations


def _winding_limit_comparison(report, original, invalid):
    """只对实际可用的绕组测点口径与显式限值类型判定比较资格。"""
    if ("thermal" not in report["plugins"]["active"] or "Tw" in invalid
            or (report.get("temperature") or {}).get("winding_corrected_C") is None):
        return None
    return declared_winding_limit_conflict(original)


def _clear_winding_margin(report):
    """保留复算与旧判定，撤下点值和箱上界对异类限值的裕量。"""
    precision = report["temperature"].get("winding_precision") or {}
    evidence = (precision.get("point"), precision.get("interval"),
                (report.get("verdict_point") or {}).get("winding_precision"),
                (report.get("verdict_box") or {}).get("winding_precision"))
    for item in evidence:
        if not isinstance(item, dict):
            continue
        if "margin_K" in item:
            item["margin_K"] = None
        equilibrium = item.get("equilibrium")
        if isinstance(equilibrium, dict) and "margin_exact_K" in equilibrium:
            equilibrium["margin_exact_K"] = None


def _nested_rejected_input(issue, **location):
    """给分支执行记录保留原字段路径、值和拒收依据。"""
    return {"path": issue.detail["path"], "value": issue.detail["record"],
            "field": next(iter(issue.params), None), "code": issue.code, "reason": gate_reason(issue.code), **location}


def normalize_consistency_inputs(case):
    issues = []
    mp_name, topo_name = "I3_multipoint_consistency", "I4_topology_reduction"
    gates = {key: {} for key in ("single", mp_name, topo_name)}
    records = gates["rejected_inputs"] = {mp_name: [], topo_name: []}
    reported, meta, limits, declarations = normalize_declarations(case, issues, gates["single"])
    if "Tw_max" in gates["single"]:
        reasons = gates[mp_name]["Tw_max"] = gates["single"]["Tw_max"]
        records[mp_name].append({"path": "limits.Tw_max", "field": "Tw_max", "value": case.limits.get("Tw_max"),
                                 "reason": min(reasons)})

    from .inverter import I3_NONNEGATIVE_FIELDS, I3_POSITIVE_FIELDS, I4_POSITIVE_FIELDS

    points = []
    for index, point in enumerate(case.operating_points):
        path = f"operating_points[{index}]"
        start = len(issues)
        if not isinstance(point, Mapping):
            gates[mp_name][path] = {"invalid_value"}
            issues.append(Issue("P0_contract", "BLOCK", f"{path} 必须是对象", (),
                                {"path": path, "record": point}))
            points.append({})
        else:
            points.append(scalar_fields(point, POINT_UNITS, path, issues, gates[mp_name],
                                        nonnegative=I3_NONNEGATIVE_FIELDS, positive=I3_POSITIVE_FIELDS))
        records[mp_name].extend(_nested_rejected_input(issue, index=index) for issue in issues[start:])

    start = len(issues)
    topology = scalar_fields(case.topology_spec, TOPOLOGY_UNITS, "topology_spec", issues, gates[topo_name],
                             positive=I4_POSITIVE_FIELDS)
    records[topo_name].extend(_nested_rejected_input(issue) for issue in issues[start:])
    return (replace(case, meta=meta, reported=reported, limits=limits,
                    operating_points=points, topology_spec=topology), issues, gates, declarations)


def normalize_scaling(scaling, issues):
    working = dict(scaling)
    for section, units in SCALING_SECTION_UNITS.items():
        if isinstance(scaling.get(section), Mapping):
            working[section] = scalar_fields(scaling[section], units, f"scaling.{section}", issues, {})
            for key in units:
                value = working[section].get(key)
                if value is not None and value <= 0:
                    issues.append(Issue("P0_contract", "BLOCK", f"scaling.{section}.{key} 必须为正数",
                                        (key,), {"path": f"scaling.{section}.{key}", "value": value}))
    return scalar_fields(working, SCALING_OPTION_UNITS, "scaling", issues, {})


def check_domain(case: Case) -> List[Issue]:
    """方案 11.10：候选超出校准适用域 ⇒ REVIEW。

    domain 支持两种写法：
        [lo, hi]                                   旧形式，无参考温度声明
        {"interval": [lo, hi], "temp_basis": "20C"} 新形式，可做机器校验

    参考温度一致性（P2_temp_basis，2026-11-22 新增）：
        domain 的区间与 params 的值若不在同一参考温度下，超域判断无意义。
        曾出现的错误：Pcu 已折算到 20℃（372.9 W），domain 却按工况值写（540~600 W），
        于是把合格候选误判为超域。这条就是把它从文档约定改成机器检查。
    """
    issues: List[Issue] = []
    domain = case.domain or {}
    if not domain:
        return issues
    if not isinstance(domain, Mapping):
        return issues
    from .inverter import same_temperature_basis

    for key, spec in domain.items():
        if isinstance(spec, dict):
            rng = spec.get("interval")
            dom_tb = spec.get("temp_basis")
        else:
            rng = spec
            dom_tb = None
        if not (isinstance(rng, (list, tuple)) and len(rng) == 2):
            continue
        p = case.params.get(key)
        if p is None:
            continue

        # ---- 参考温度一致性（新） ----
        # palette 是 Palette 数据类，不是 dict —— 用 getattr 读，不要 isinstance(dict)
        prm_tb = getattr(p.palette, "temp_basis", None) if p.palette is not None else None
        if dom_tb is not None and not isinstance(dom_tb, str):
            continue
        if prm_tb or dom_tb:
            if not prm_tb or not dom_tb:
                issues.append(Issue(
                    "P2_temp_basis", "BLOCK",
                    f"{key} 的 domain 与 params 参考温度必须同时声明："
                    f"params={'已声明 ' + prm_tb if prm_tb else '未声明'}，"
                    f"domain={'已声明 ' + dom_tb if dom_tb else '未声明'}",
                    (key,), {"params_temp_basis": prm_tb, "domain_temp_basis": dom_tb}))
                continue
            elif not same_temperature_basis(prm_tb, dom_tb):
                issues.append(Issue(
                    "P2_temp_basis", "BLOCK",
                    f"{key} 的 domain 参考温度 {dom_tb} 与 params 的 {prm_tb} 不一致，"
                    f"超域判断无意义",
                    (key,), {"params_temp_basis": prm_tb, "domain_temp_basis": dom_tb}))
                continue  # 口径未对齐时不继续做超域判断，避免给出误导性结论

        # 单位未对齐时，数值与校准区间不可比较。V1 负责记录错误。
        expected = REQUIRED_A.get(key) or OPTIONAL.get(key)
        if expected and _norm_unit(p.unit) != _norm_unit(expected):
            continue
        # 用 value 与 interval 的并集：只看 interval 会漏掉「点值越界但区间没改」的情况，
        # 只看 value 会漏掉「区间端点越界」。两者都要覆盖。
        lo_t, hi_t = p.value, p.value
        if p.interval:
            lo_t = min(lo_t, p.interval[0])
            hi_t = max(hi_t, p.interval[1])
        target = (lo_t, hi_t)
        if not all(map(finite_number, rng)):
            continue
        lo, hi = float(rng[0]), float(rng[1])
        if target[0] < lo or target[1] > hi:
            issues.append(Issue(
                "D1_out_of_domain", "REVIEW",
                f"{key} 取值 [{target[0]:g},{target[1]:g}] 超出校准域 [{lo:g},{hi:g}]",
                (key,), {"domain": [lo, hi], "target": list(target)}))
    return issues


# --------------------------------------------------------------------------
# 审计
# --------------------------------------------------------------------------


def _audit_only_status(issues: List[Issue]) -> Dict[str, Any]:
    """A 路结论：只看口径/契约/溯源，不产生温度。"""
    review = [i for i in issues if i.severity == "REVIEW"]
    if review:
        return {"status": AUDIT_REVIEW,
                "reasons": sorted({i.code for i in review})}
    return {"status": AUDIT_PASS, "reasons": []}


def audit(case: Case, plugins: Any = None, *, purpose=None, _invoke=run_plugin, _check_sources=check_sources) -> Dict[str, Any]:
    """审计一个算例。

    plugins=None 时按 4 级优先级解析（默认一个都不开 = A 路）。
    plugins=("thermal",) 或 "thermal,scaling" 时才运行 B 路能力。
    """
    if purpose is not None and purpose not in PURPOSES:
        raise ValueError(f"未知审计用途：{purpose}")
    case = _snapshot_case(case)
    issues: List[Issue] = []
    plugin_failure = None

    # ---- 插件解析 ----
    try:
        active, plugin_source = resolve_plugins(explicit=plugins, case=case)
    except PluginError as e:
        active, plugin_source = [], "error"
        plugin_failure = "plugin_selection_invalid"
        issues.append(Issue("B0_plugin_name", "BLOCK", str(e), ()))
        diag.event("plugin_selection_failed", logging.WARNING, stage="plugin",
                   exception_type=type(e).__name__, message="无法解析有效插件")
    diag.event("plugin_selected", stage="plugin", plugins=active, plugin_source=plugin_source,
               message="已解析有效插件")

    if plugins is not None and case.plugins:
        # CLI 显式覆盖了 case 的声明：留痕，免得「我明明在文件里写了插件」变成悬案
        missing = [p for p in case.plugins if p not in active]
        if missing:
            issues.append(Issue(
                "B1_plugin_overridden", "INFO",
                f"case 声明了插件 {', '.join(missing)}，被命令行显式覆盖为关闭",
                tuple(missing), {"active": list(active)}))

    # ---- scaling（可选）：先跑，因为它改写 Rws/Rsa/Rrs ----
    scaling_result: Optional[Dict[str, Any]] = None
    original = case
    overwritten: List[Dict[str, Any]] = []
    scaling_fields = set()
    declared_gate = parameter_gate(case)
    scaling_errors = []
    working_scaling = normalize_scaling(case.scaling, scaling_errors) if "scaling" in active else case.scaling
    issues.extend(scaling_errors)
    normalized = normalize_consistency_inputs(case)
    calculation_case, auxiliary_issues, nested_gates, declarations = normalized
    issues.extend(auxiliary_issues)
    invalid = {key: {"upstream_rejected"} for key in ("Rws", "Rsa", "Rrs")} if scaling_errors else {}
    for finding in declared_gate:
        for key in finding.params:
            invalid.setdefault(key, set()).add(gate_reason(finding.code))
    if "scaling" in active:
        case = deepcopy(case)
        working = replace(case, scaling=deepcopy(working_scaling))
        out = ({"ok": False} if scaling_errors else
               _run_plugin_into("scaling", working, issues, _invoke))
        if not out.get("ok") and any(i.code == "B0_plugin_failed" for i in issues):
            plugin_failure = "scaling_failed"
        if out.get("ok"):
            for k, raw in (out.get("answer", {}).get("derived") or {}).items():
                if k in invalid:
                    continue
                old = case.params.get(k)
                try:
                    new = _mk_param(k, raw)
                    if not _numeric_type(new.value):
                        raise ValueError("缩放结果必须是数值")
                except Exception as e:  # noqa: BLE001
                    plugin_failure = "scaling_invalid_output"
                    invalid.setdefault(k, set()).add("invalid_value")
                    issues.append(Issue(
                        "B0_plugin_bad_param", "BLOCK",
                        f"scaling 插件给出的 {k} 无法解析：{type(e).__name__}", (k,)))
                    continue
                if old is not None and abs(old.value - new.value) > 1e-9:
                    overwritten.append({
                        "param": k,
                        "declared": old.value,
                        "scaled": new.value,
                        "unit": new.unit,
                        "declared_source": old.source,
                    })
                case.params[k] = new
                scaling_fields.add(k)
            scaling_result = out.get("answer", {}).get("result")
            if overwritten:
                # 静默覆盖是本项目最危险的失败方式：case 里手填的 Rws 被缩放值换掉，
                # 而读文件的人以为手填的生效。这里记一条 INFO 并单独存字段，报告里必须显示。
                issues.append(Issue(
                    "S3_params_overwritten", "INFO",
                    "几何缩放覆盖了 case 里手填的值：" + "；".join(
                        f"{d['param']} {d['declared']}→{d['scaled']} {d['unit']}"
                        for d in overwritten),
                    tuple(d["param"] for d in overwritten),
                    {"overwritten": overwritten}))
    elif case.scaling:
        diag.event("plugin_skipped", stage="plugin", plugin="scaling", reason="not_enabled",
                   message="算例含缩放输入，插件未启用")
        issues.append(Issue(
            "B1_scaling_skipped", "INFO",
            "case 有 scaling 段但 scaling 插件未启用：Rws/Rsa/Rrs 用 case 里的原值，不缩放",
            ("Rws", "Rsa", "Rrs")))

    # ---- 溯源：case 哈希 + 外部来源哈希校验（方案 7.2） ----
    base_dir = (case.source_path or Path(case.source_file)).parent if case.source_file else Path.cwd()
    with diag.stage("source_check", logging.INFO if case.sources else logging.DEBUG,
                    source=diag.source_label(case.source_file), sources=len(case.sources)):
        src_checks = _check_sources(case.sources, base_dir)
    src_bad = [s for s in src_checks if not s.ok]
    if src_bad:
        diag.event("source_check_rejected", logging.WARNING, stage="source_check",
                   rejected=len(src_bad), message="来源校验未通过")
    # 哈希基于「规范化审计输入」而非文件字节：
    # 同样的内容无论是 .json 还是 .jsonl 的一行，指纹必须相同，
    # 否则账本会把"换了个文件格式"误报成"输入被修改"。
    # 插件列表也算输入的一部分：A 路与 B 路的审计输入本来就不同，
    # 混用同一个 hash 会让账本把"换了运行模式"误报成"输入被改"。
    hashes = input_fingerprints(original, case, active, src_checks)
    fp = code_fingerprint()
    code_digest = fingerprint_digest(fp)

    validation = validate(case)
    if case is not original:
        # 新产生的口径、区间和值也必须通过门控。
        validation.extend(finding for finding in parameter_gate(replace(case, original_input=None))
                          if finding not in validation)
    for finding in declared_gate:
        if not any(finding.code == item.code and finding.params == item.params
                   and finding.detail == item.detail for item in validation):
            validation.append(finding)
    for finding in validation:
        if finding.severity == "BLOCK" and finding.code not in ("V1_missing", "V2_unverified", "V2_optimistic"):
            for key in finding.params:
                invalid.setdefault(key, set()).add(gate_reason(finding.code))
    # 域比较只读门控合格的字段。
    domain_case = replace(case, params={k: v for k, v in case.params.items() if k not in invalid})
    domain_issues = check_domain(domain_case)
    for finding in domain_issues:
        if finding.severity == "BLOCK":
            for key in finding.params:
                invalid.setdefault(key, set()).add(gate_reason(finding.code))
    issues.extend(validation + domain_issues)
    for key, reasons in nested_gates["single"].items():
        invalid.setdefault(key, set()).update(reasons)
    calibration = case.calibration if isinstance(case.calibration, dict) else {}
    cal_errors = calibration_contract_errors(case.calibration)
    contract_errors = list(case.contract_errors)
    for _, error in cal_errors:
        if error not in contract_errors:
            contract_errors.append(error)
    if contract_errors:
        detail = {"errors": contract_errors}
        if cal_errors:
            detail["calibration_rejections"] = [
                {"path": path, "record": case.calibration if path == "calibration" else calibration[path.split(".")[1]],
                 "reason": error}
                for path, error in cal_errors
            ]
        issues.append(Issue(
            "P0_contract", "BLOCK",
            "不符合候选契约（schema 1.0）：" + "；".join(contract_errors[:4]), (), detail))
    if src_bad:
        issues.append(Issue(
            "P1_source_hash", "BLOCK",
            "外部来源哈希不符或文件缺失：" + "；".join(f"{s.path}（{s.reason}）" for s in src_bad),
            (), {"sources": [s.__dict__ for s in src_bad]}))

    # ---- A 路反推器与电磁-热自洽性判据集（路线图第 3、4 步）----
    from .inverter import audit_case_consistency

    # 统一同义拼写给公式读取，保留输入值、原单位及旧哈希。
    units = {**REQUIRED_A, **OPTIONAL}
    effective = {key: replace(param, unit=units[key])
                 if key in units and key not in invalid else param for key, param in case.params.items()}
    basis_issues = thermal_reference_basis(effective, invalid)
    issues.extend(basis_issues)
    calculation_case = replace(calculation_case, params=effective)
    consistency = audit_case_consistency(calculation_case, invalid=invalid, nested_gates=nested_gates,
                                         original_case=original, declarations=declarations)
    if "thermal" not in active:
        # 只在 A 路并入 issues。B 路只把 consistency 挂在 result 上供查阅——
        # 否则会改变 v0.2 已冻结的 B 路 34 算例结论（cases_ai 的 V2_optimistic 拦截）。
        issues.extend(_to_issues(consistency.get("issues") or []))

    box_issues = []
    if "thermal" in active and not any(issue.severity == "BLOCK" for issue in issues):
        box_issues = _thermal_box_endpoint_issues(case, scaling_fields)
        issues.extend(box_issues)
    blocked = [i for i in issues if i.severity == "BLOCK"]
    review = [i for i in issues if i.severity == "REVIEW"]

    delta_cal = float(calibration.get("delta_cal_K") or 0.0) if not cal_errors else 0.0
    cal_source = calibration.get("source_type")
    cal_present = not cal_errors and cal_source in CALIBRATION_SOURCE_TYPES

    result: Dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "case_id": case.case_id,
        "description": case.description,
        "source_file": case.source_file,
        "plugins": {
            "active": list(active),
            "source": plugin_source,
            "declared_in_case": list(case.plugins or []),
            "available": plugin_names(),
        },
        "params": {k: v.as_dict() for k, v in case.params.items()},
        "limits": case.limits,
        "reported": deepcopy(case.reported),
        "calibration": {
            "delta_cal_K": delta_cal,
            "source_type": cal_source,
            "fitted_on_same_points": calibration.get("fitted_on_same_points"),
            "model_similarity_assumed": calibration.get("model_similarity_assumed"),
            "present": cal_present,
        },
        "validation": {
            "blocked": bool(blocked),
            "issues": [i.__dict__ for i in issues],
            "block_count": len(blocked),
            "review_count": len(review),
        },
        "scaling": scaling_result,
        "params_overwritten": overwritten,
        "consistency": consistency,
        "provenance": {
            **hashes,
            "code_digest": code_digest,
            "code_fingerprint": fp,
            "constraint_version": CONSTRAINT_VERSION,
            "sources": [
                {"path": s.path, "expected": s.expected, "actual": s.actual,
                 "ok": s.ok, "reason": s.reason}
                for s in src_checks
            ],
            "audited_at": now_iso(),
        },
        "disclaimer": (
            "A-road: palette/contract/provenance audit only; no temperature is produced."
            if "thermal" not in active else
            "Model-level constraint audit only; not physical validation."
        ),
    }

    original_input = original.original_input if original.original_input is not None else {
        "case_id": original.case_id,
        "params": {k: v.as_dict() for k, v in original.params.items()},
        "limits": original.limits, "reported": original.reported, "meta": original.meta,
        "operating_points": original.operating_points, "topology_spec": original.topology_spec,
        "scaling": original.scaling, "domain": original.domain, "calibration": original.calibration,
        "sources": original.sources,
    }

    thermal_fixed_values = {}

    def finish():
        interval_invalid = {**invalid, **{key: invalid.get(key, set()) | {gate_reason(finding.code)}
                                         for finding in box_issues for key in finding.params}}
        interval_coverage = build_thermal_interval_coverage(
            result, original_input, case.params, scaling_fields, interval_invalid,
            bool(cal_errors), plugin_failure, thermal_fixed_values)
        limit_comparison = _winding_limit_comparison(result, original_input, invalid)
        if limit_comparison is not None:
            _clear_winding_margin(result)
        result["engineering_audit"] = build_result(
            result, purpose, deepcopy(original_input), plugin_failure, interval_coverage, limit_comparison)
        _check_json_values(result, number_error=OverflowError)
        return result

    # ---- 硬拦截：不计算温度 ----
    if blocked:
        if "thermal" in active:
            diag.event("plugin_skipped", stage="plugin", plugin="thermal", reason="validation_blocked",
                       message="输入校验拦截，跳过热插件")
        result["coupling"] = {
            "status": "NOT_RUN",
            "reason": "blocked_by_validation",
        }
        result["temperature"] = None
        # 输入被判死，与「是否算温度」无关：A 路与 B 路统一报 AUDIT_BLOCKED。
        # 只有「求解器没给出结论」（插件失败 / 插件缺参）才报 SOLVER_UNKNOWN——
        # 前者是数据不可用，后者是求解器不可用，两个概念不能混。
        result["audit"] = {
            "overall_status": AUDIT_BLOCKED,
            "reasons": ["input_blocked: " + ", ".join(sorted({i.code for i in blocked}))],
        }
        return finish()

    # ---- B 路：插件跑温度 ----
    if "thermal" in active:
        thermal_case = replace(deepcopy(case), limits=deepcopy(calculation_case.limits),
                               calibration=deepcopy(calibration))
        tout = diag.run_plugin("thermal", thermal_case, _invoke)
        if tout.get("failure_kind") == "numeric_error":
            raise OverflowError("thermal")
        plugin_issues = _to_issues(tout.get("issues") or [])
        issues.extend(plugin_issues)
        result["validation"]["issues"] = [i.__dict__ for i in issues]

        if plugin_issues:
            pb = [i for i in plugin_issues if i.severity == "BLOCK"]
            if pb:
                result["validation"]["blocked"] = True
                result["validation"]["block_count"] = len(pb)
                result["coupling"] = {"status": "NOT_RUN",
                                      "reason": "plugin_rejected_input"}
                result["temperature"] = None
                result["audit"] = {
                    "overall_status": "SOLVER_UNKNOWN",
                    "reasons": ["plugin_blocked: "
                                + ", ".join(sorted({i.code for i in pb}))],
                }
                return finish()

        if not tout.get("ok"):
            plugin_failure = "thermal_failed"
            result["validation"]["blocked"] = True
            result["validation"]["block_count"] = 1
            result["coupling"] = {"status": "NOT_RUN", "reason": "plugin_failed"}
            result["temperature"] = None
            result["audit"] = {
                "overall_status": "SOLVER_UNKNOWN",
                "reasons": [f"plugin_failed: {tout.get('reason')}"],
            }
            return finish()

        answer = tout.get("answer") or {}
        thermal_fixed_values = answer.get("point_inputs") or {}
        for k in ("model", "coupling", "temperature", "verdict_point",
                  "verdict_box", "box_coupling", "stress_tests"):
            if k in answer:
                result[k] = answer[k]

        overall = str(answer.get("verdict_status", "SOLVER_UNKNOWN"))
        reasons = list(answer.get("verdict_reasons") or [])

        # 与 v0.2 逐行等价：耦合失败时早退，不叠加域/校准降级。
        # （v0.2 就是这样：早退分支只带 divergence 原因。这里先保持等价，
        #   「耦合失败时是否该同时报出输入超域」留到第 3 步一起改。）
        if overall == "COUPLING_FAILED":
            result["audit"] = {
                "overall_status": overall,
                "reasons": sorted(set(reasons), key=str),
            }
            return finish()

        # 方案 6.1：无校准 ⇒ 不得推荐
        if not cal_present and overall in ("POINT_PASS", "BOX_PASS"):
            overall = "MODEL_REVIEW"
            reasons.append("calibration_missing")

        # 方案 11.10：超适用域 ⇒ 不得推荐
        if review:
            if overall in ("POINT_PASS", "BOX_PASS"):
                overall = "MODEL_REVIEW"
            reasons.extend(sorted({i.code for i in review}))

        result["audit"] = {
            "overall_status": overall,
            "reasons": sorted(set(reasons), key=str),
        }
        return finish()

    # ---- A 路：不给温度，只给口径/契约/溯源结论 ----
    result["coupling"] = {
        "status": "DISABLED",
        "reason": "thermal plugin not enabled (A-road mode)",
    }
    result["temperature"] = None
    v = _audit_only_status(issues)
    cov = consistency.get("coverage") or {}
    note = ("AUDIT_PASS 表示口径/契约/溯源及已提供的电磁-热自洽性判据过审，"
            "不表示数据可信，也不表示任何电机的真实合格性。")
    if v["status"] == AUDIT_PASS and cov.get("audited_count", 0) == 0:
        note += (f" ⚠ 本次自洽性判据 0/{cov.get('total', '?')} 条被触发（字段不足），"
                 f"该 PASS 只覆盖口径层，不代表数据自洽性已被检验。")
    result["audit"] = {
        "overall_status": v["status"],
        "reasons": v["reasons"],
        "note": note,
        "coverage": cov,
    }
    return finish()

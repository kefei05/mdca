"""版本化工程审计结果与旧状态迁移。"""

from collections.abc import Mapping
import json
from math import isfinite

from .check_catalog import REVIEW_ANOMALY_CODES, finding_is_anomaly
from .schema import TEMP_TYPES
from .thermal_interval_coverage import UNCOVERED_REASON


RESULT_VERSION = "1.1"
WINDING_LIMIT_BASIS_REASON = "winding_temperature_type_mismatch"
THERMAL_REQUIRED = ("I1_thermal_kcl", "I2_implied_resistance")
THERMAL_INPUT_UNITS = {"Peddy": "W", "Tref": "C", "alpha": "1/K"}
PURPOSES = {"thermal": ("thermal-2", THERMAL_REQUIRED)}
REVIEW_MIGRATION = {
    "V2_benchmark_exempt": "missing_evidence",
    "D1_out_of_domain": "missing_evidence",
    "S2_extrapolation": "missing_evidence",
    "C1_flux_turns_trap": "manual_review",
    "C1_bus_voltage_tight": "manual_review",
    "C2_turn_scaling_mismatch": "pending_confirmation",
    "C2_slot_fill_unmatched": "pending_confirmation",
    **dict.fromkeys(REVIEW_ANOMALY_CODES, "anomaly"),
    "I2_cooling_regime_mismatch": "manual_review",
    "I3_rsa_non_constant": "pending_confirmation",
    "I3_non_monotonic_response": "pending_confirmation",
    "I3_systematic_underestimation": "manual_review",
    "I3_speed_dependent_resistance": "manual_review",
    "I4_endwinding_alpha_mismatch": "pending_confirmation",
}
NON_ANOMALY_BLOCKS = {
    "V1_missing": "missing_evidence",
    "V1_plugin_missing": "missing_evidence",
    "B0_plugin_failed": "execution_error",
    "B0_plugin_bad_param": "execution_error",
    "B0_plugin_name": "input_error",
}


def _basis_number(value):
    try:
        return value if type(value) in (int, float) and isfinite(value) else None
    except OverflowError:
        return None


def _input_basis(checks, original_input, used):
    """投影已执行判据的实际取值，分别保留原始申报和拒收依据。"""
    if used is None:
        return None
    params = original_input.get("params")
    params = params if isinstance(params, dict) else {}
    basis = []
    for check in checks:
        name = check["check"]
        if name not in THERMAL_REQUIRED:
            continue
        consumed = used.get(name, {})
        for field, unit in THERMAL_INPUT_UNITS.items():
            raw = params.get(field)
            raw = raw if isinstance(raw, dict) else {}
            declared = _basis_number(raw.get("value"))
            row = {"check": name, "field": field, "path": f"params.{field}",
                   "declared": declared, "effective": None, "unit": unit}
            rejected = check["rejected_fields"].get(field)
            if rejected:
                reason = "invalid_unit" if "invalid_unit" in rejected else min(rejected)
                row.update(source="rejected", reason=reason)
                if reason == "invalid_unit" and isinstance(raw.get("unit"), str):
                    row["declared_unit"] = raw["unit"]
            elif field in consumed:
                effective, defaulted = consumed[field]
                if defaulted and field not in params:
                    source, reason = "default", "missing_input"
                elif not defaulted and declared == effective:
                    source, reason = "explicit", "declared_input"
                else:
                    source, reason = "unknown", "effective_origin_unknown"
                row.update(source=source, effective=effective, reason=reason)
            else:
                reason = "no_steady_state" if "I1_feedback_unstable" in check["finding_codes"] else (
                    check["reason"] or "not_executed")
                row.update(source="not_used", reason=reason)
            basis.append(row)
    return basis


def declared_winding_limit_conflict(original):
    """从原申报提取明确异类的口径，计算入口另行确认输入有效。"""
    limits = original.get("limits") if isinstance(original, Mapping) else None
    limit_type = limits.get("temperature_type") if isinstance(limits, Mapping) else None
    if limit_type not in TEMP_TYPES:
        return None
    # 与 I1/I2 的有效读数顺序一致，未标记的有效声明不借用低优先级来源的标签。
    for source in ("reported", "_ai_reported", "params"):
        values = original.get(source)
        raw = values.get("Tw") if isinstance(values, Mapping) else None
        if raw is None:
            continue
        palette = raw.get("palette") if isinstance(raw, Mapping) else None
        declared_type = palette.get("temp_basis") if isinstance(palette, Mapping) else None
        if declared_type not in TEMP_TYPES or declared_type == limit_type:
            return None
        return {
            "status": "UNAVAILABLE", "reason": WINDING_LIMIT_BASIS_REASON,
            "limit": {"path": "limits.temperature_type", "temperature_type": limit_type},
            "winding": [{"path": f"{source}.Tw.palette.temp_basis", "temperature_type": declared_type}],
        }
    return None


def winding_limit_unavailable(result):
    """现行冲突信号优先，避免从缺损的比较证据恢复已停用裕量。"""
    if not isinstance(result, dict):
        return False
    if "thermal_limit_comparison" in result:
        # 现行契约只有停用时才写此字段，无法解释的记录继续停用。
        return True
    evidence = result.get("evidence")
    unresolved = evidence.get("unresolved") if isinstance(evidence, dict) else None
    return any(reasons == WINDING_LIMIT_BASIS_REASON
               or isinstance(reasons, (list, tuple)) and WINDING_LIMIT_BASIS_REASON in reasons
               for reasons in (result.get("status_reasons"), unresolved))


def _recorded_winding_conflict(document, *, effective_view=False):
    """只在同一份申报内确认有效读数和显式异类限值。"""
    conflict = declared_winding_limit_conflict(document)
    if conflict is None:
        return False
    limit = _basis_number(document["limits"].get("Tw_max"))
    if limit is None or limit <= 0:
        return False
    from .audit_core import _norm_unit, finite_number

    source = conflict["winding"][0]["path"].split(".", 1)[0]
    if effective_view and source == "params":
        # 顶层报告可能省略仍被 I1 取用的 _ai_reported，不能因此改选 params。
        consistency = document.get("consistency")
        execution = consistency.get("execution") if isinstance(consistency, Mapping) else None
        for check in execution if isinstance(execution, (list, tuple)) else ():
            if isinstance(check, Mapping) and check.get("check") == THERMAL_REQUIRED[0]:
                nodes = check.get("nodes")
                winding = nodes.get("Tw") if isinstance(nodes, Mapping) else None
                paths = winding.get("source_paths") if isinstance(winding, Mapping) else None
                if isinstance(paths, (list, tuple)) and any(path in paths for path in ("reported.Tw", "_ai_reported.Tw")):
                    return False
    raw = document[source]["Tw"]
    value = raw.get("value")
    valid = _basis_number(value) is not None if source == "params" else finite_number(value)
    return valid and _norm_unit(raw.get("unit")) == "C"


def _hidden_ai_winding_conflict(report):
    """顶层省略的 AI 绕组读数须与同报告的声明、I1 节点和限值相符。"""
    for source in ("reported", "_ai_reported"):
        visible = report.get(source)
        if visible is not None and (not isinstance(visible, Mapping) or visible.get("Tw") is not None):
            return False
    consistency = report.get("consistency")
    declarations = consistency.get("declarations") if isinstance(consistency, Mapping) else None
    if not isinstance(declarations, Mapping):
        return False
    entries = declarations.get("Tw")
    if not isinstance(entries, list) or any(not isinstance(row, Mapping) for row in entries):
        return False
    paths = [row.get("path") for row in entries]
    # I1 的路径保留实际的声明顺序。参数的同值旁证不改变 AI 读数优先级。
    if paths not in (["_ai_reported.Tw"], ["params.Tw", "_ai_reported.Tw"]):
        return False
    entry = entries[-1]
    limits = report.get("limits")
    raw = entry.get("record")
    if (entry.get("implicit_unit") != "C" or entry.get("reason") is not None
            or not _recorded_winding_conflict({"_ai_reported": {"Tw": raw}, "limits": limits})):
        return False
    limit_entry = {"path": "limits.Tw_max", "record": limits["Tw_max"], "implicit_unit": "C"}
    if not _same_input(declarations.get("Tw_max"), [limit_entry]):
        return False
    execution = consistency.get("execution")
    if not isinstance(execution, list):
        return False
    matches = [row for row in execution if isinstance(row, Mapping) and row.get("check") == THERMAL_REQUIRED[0]]
    if len(matches) != 1:
        return False
    check = matches[0]
    if (check.get("executed") is not True or check.get("applicable") is not True
            or check.get("status") not in ("EXECUTED", "PARTIAL")):
        return False
    nodes = check.get("nodes")
    node = nodes.get("Tw") if isinstance(nodes, Mapping) else None
    if (not isinstance(node, Mapping) or node.get("status") != "EXECUTED" or node.get("declared") is not True
            or node.get("source_paths") != paths or node.get("reason") is not None
            or node.get("missing_fields") != [] or node.get("rejected_fields") != {}):
        return False
    detail = node.get("evidence")
    evidence = check.get("evidence")
    comparison = evidence.get("comparison") if isinstance(evidence, Mapping) else None
    saved = _basis_number(detail.get("Tw_reported_C")) if isinstance(detail, Mapping) else None
    return (saved == float(raw["value"]) and isinstance(comparison, Mapping)
            and _same_input(comparison.get("Tw_reported_C"), saved))


def report_winding_limit_unavailable(report):
    """读回报告时保留已有停用信号，并从独立完整的申报确认异类。"""
    if not isinstance(report, Mapping):
        return False
    engineering = report.get("engineering_audit")
    if winding_limit_unavailable(engineering):
        return True
    plugin = report.get("plugins")
    active = plugin.get("active") if isinstance(plugin, Mapping) else None
    temperature = report.get("temperature")
    point = temperature.get("winding_corrected_C") if isinstance(temperature, Mapping) else None
    if not isinstance(active, (list, tuple)) or "thermal" not in active or _basis_number(point) is None:
        return False
    original = engineering.get("original_input") if isinstance(engineering, Mapping) else None
    return (_recorded_winding_conflict(original) or _recorded_winding_conflict(report, effective_view=True)
            or _hidden_ai_winding_conflict(report))


def winding_limit_comparison_evidence(result):
    """仅展示能与原申报相互印证的路径，保持存档原文。"""
    if not isinstance(result, dict):
        return None
    record = result.get("thermal_limit_comparison")
    if isinstance(record, dict) and record == declared_winding_limit_conflict(result.get("original_input")):
        return record
    return None


def _pressure_review_masks_box_failure(report, interval_coverage):
    """旧压力汇总可以盖过已记录的箱角失败，工程异常仍保留该失败。"""
    plugins = report.get("plugins")
    active = plugins.get("active") if isinstance(plugins, Mapping) else None
    reasons = report["audit"].get("reasons")
    if (not isinstance(active, (list, tuple)) or "thermal" not in active
            or not isinstance(reasons, (list, tuple))
            or "decision_flipped_under_stress" not in reasons):
        return False
    point = report.get("verdict_point")
    coupling = report.get("coupling")
    box = report.get("box_coupling")
    winding = interval_coverage.get("winding")
    if not all(isinstance(record, dict) for record in (point, coupling, box, winding)):
        return False
    status, reason = box.get("status"), box.get("reason")
    return (point.get("status") == "POINT_PASS" and coupling.get("status") == "CONVERGED"
            and status == "COUPLING_FAILED" and reason == "corner_solve_failed" and reason in reasons
            and _same_input(box, report.get("verdict_box"))
            and winding.get("box_status") == status and winding.get("box_reason") == reason)


def build_result(report, purpose, original_input, plugin_failure, interval_coverage, limit_comparison=None):
    """从内核的执行记录与证据计算唯一工程状态。"""
    profile, required = PURPOSES.get(purpose, (None, ()))
    physical = report["consistency"]
    checks = physical["execution"]
    input_basis = _input_basis(checks, original_input, physical.pop("_thermal_inputs_used", None))
    nodes = {}
    for row in checks:
        row["required"] = row["check"] in required
        for name, node in row.get("nodes", {}).items():
            primary = row["check"] == "I1_thermal_kcl"
            node["required"] = primary and purpose == "thermal" and node["declared"]
            if primary:
                nodes[name] = node
    issues = {}
    for evidence in (report["validation"]["issues"], physical["issues"]):
        for issue in evidence:
            key = (issue["code"], issue["severity"])
            if key not in issues or not issue.get("detail", {}).get("errors"):
                issues[key] = issue
    anomalies, unresolved, migration = set(), set(), []
    for (code, severity), issue in issues.items():
        if severity == "BLOCK":
            contract_errors = issue.get("detail", {}).get("errors", [])
            missing_only = bool(contract_errors) and all(
                err.startswith(("params 缺少必需参数 ", "limits 缺少 ")) for err in contract_errors)
            if code in NON_ANOMALY_BLOCKS or (code == "P0_contract" and missing_only):
                unresolved.add(code)
                continue
        if severity == "REVIEW":
            kind = REVIEW_MIGRATION.get(code, "pending_confirmation")
            migration.append({"code": code, "classification": kind})
            if kind not in ("anomaly", "information"):
                unresolved.add(code)
        if finding_is_anomaly(code, severity):
            anomalies.add(code)

    legacy = report["audit"]["overall_status"]
    if legacy in ("MODEL_FAIL", "COUPLING_FAILED"):
        anomalies.add(legacy)
    elif legacy == "MODEL_REVIEW" and not plugin_failure and _pressure_review_masks_box_failure(report, interval_coverage):
        anomalies.add("COUPLING_FAILED")
    if legacy in ("MODEL_REVIEW", "SOLVER_UNKNOWN"):
        unresolved.add(legacy)
    if not required:
        unresolved.add("purpose_unspecified")
    missing = [row["check"] for row in checks if row["required"] and not row["executed"]]
    if missing:
        unresolved.add("required_checks_not_executed")
    missing_nodes = [name for name, node in nodes.items() if node["required"] and node["status"] != "EXECUTED"]
    if missing_nodes:
        unresolved.add("required_nodes_not_executed")
    if plugin_failure:
        unresolved.add(plugin_failure)
    if interval_coverage["status"] == "INCOMPLETE":
        unresolved.add(UNCOVERED_REASON)
    if limit_comparison is not None:
        unresolved.add(WINDING_LIMIT_BASIS_REASON)
    if "P1_source_hash" in anomalies:
        unresolved.add("source_evidence_rejected")
    reviewed = [row["check"] for row in checks if row["executed"]]
    unreviewed = [row["check"] for row in checks if row["applicable"] and not row["executed"]]
    excluded = [row["check"] for row in checks if row["applicable"] is False]
    execution = {
        "status": "INPUT_ERROR" if plugin_failure == "plugin_selection_invalid" else
                  "EXECUTION_ERROR" if plugin_failure else "COMPLETED",
        "reason": plugin_failure,
    }
    status_reasons = set(anomalies or unresolved)
    if limit_comparison is not None:
        status_reasons.add(WINDING_LIMIT_BASIS_REASON)
    temperature = report.get("temperature") or {}
    precision = temperature.get("winding_precision") or {}
    equilibrium_branches = [name for name in ("point", "interval")
                            if isinstance(precision.get(name), dict) and "equilibrium" in precision[name]]
    return {
        "version": RESULT_VERSION,
        **({"thermal_equilibrium": {"version": 1, "branches": equilibrium_branches}} if equilibrium_branches else {}),
        "purpose": purpose,
        "required_configuration": profile,
        "required_checks": list(required),
        "status": "BLOCK" if anomalies else "INCOMPLETE" if unresolved else "PASS",
        "status_reasons": sorted(status_reasons) or ["required_checks_executed_without_anomaly"],
        "execution": execution,
        "coverage": {
            "required_total": len(required), "required_executed": len(required) - len(missing),
            "required_fully_executed": [
                row["check"] for row in checks if row["required"] and row["status"] == "EXECUTED"],
            "required_unreviewed": missing, "executed": reviewed, "unreviewed": unreviewed,
            "not_applicable": excluded,
            "required_nodes": [name for name, node in nodes.items() if node["required"]],
            "required_nodes_executed": [name for name, node in nodes.items()
                                        if node["required"] and node["status"] == "EXECUTED"],
            "required_nodes_unreviewed": missing_nodes,
        },
        "evidence": {"complete": not unresolved, "unresolved": sorted(unresolved)},
        "anomalies": sorted(anomalies),
        "source": report["source_file"],
        "case_hash": report["provenance"]["case_hash"],
        "code_digest": report["provenance"]["code_digest"],
        "input_status": "INVALID" if anomalies.intersection({
            "V1_unit", "V3_palette_mix", "V5_interval", "V6_positive", "P0_contract",
            "P2_temp_basis", "V2_unverified", "V2_optimistic", "P1_source_hash", "S0_scaling_input",
        }) else "MISSING" if unresolved.intersection({
            "V1_missing", "V1_plugin_missing", "P0_contract",
        }) else "PARSED",
        "review_migration": migration,
        "checks": checks,
        "input_basis": input_basis,
        "thermal_interval_coverage": interval_coverage,
        **({"thermal_limit_comparison": limit_comparison} if limit_comparison is not None else {}),
        "declarations": physical["declarations"],
        "original_input": original_input,
        "legacy_status": legacy,
    }


def engineering_exit_code(results, *, input_errors=0, execution_errors=0):
    """供未来显式进程退出策略使用。"""
    outcomes = {result["execution"]["status"] for result in results}
    states = {result["status"] for result in results}
    if execution_errors or "EXECUTION_ERROR" in outcomes:
        return 4
    if input_errors or "INPUT_ERROR" in outcomes:
        return 2
    if "BLOCK" in states:
        return 1
    return 3 if not states or "INCOMPLETE" in states else 0


def _same_input(left, right, *, json_arrays=False):
    """比较记录的结构和叶值类型。比较 JSON 投影时元组与列表同属数组。"""
    if type(left) is not type(right) and not (
            json_arrays and isinstance(left, (list, tuple)) and isinstance(right, (list, tuple))):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _same_input(value, right[key], json_arrays=json_arrays) for key, value in left.items())
    if isinstance(left, (list, tuple)):
        return len(left) == len(right) and all(_same_input(a, b, json_arrays=json_arrays) for a, b in zip(left, right))
    return left == right


def report_issues(report):
    """按整条记录配对 A 路的镜像，保留每一侧未配对的异常及原顺序。"""
    issues = list((report.get("validation") or {}).get("issues") or [])
    unmatched = issues.copy()
    for issue in (report.get("consistency") or {}).get("issues") or []:
        for index, original in enumerate(unmatched):
            if _same_input(issue, original, json_arrays=True):
                unmatched.pop(index)
                break
        else:
            issues.append(issue)
    return issues


class ReportReadError(ValueError):
    """独立报告文件的可公开读取错误。"""


def _unique_report_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ReportReadError("报告 JSON 包含重复键")
    return result


def _finite_report_float(token):
    value = float(token)
    if not isfinite(value):
        raise ReportReadError("报告 JSON 包含非有限数值")
    return value


def read_report_json(path):
    """只打开指定报告，拒绝重复键和非有限数值。"""
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_report_keys,
                          parse_float=_finite_report_float, parse_constant=_finite_report_float)
    except ReportReadError:
        raise
    except OSError:
        raise ReportReadError("无法读取报告文件") from None
    except (ValueError, RecursionError):
        raise ReportReadError("报告 JSON 无效") from None


def read_audit_cases(document):
    """读取旧版或新版单案和批次，保留历史结论及工程结果缺失的事实。"""
    if not isinstance(document, dict) or document.get("schema") != "1.0":
        raise ValueError("需要 schema 1.0 的审计报告")
    reports = document.get("reports", [document])
    if not isinstance(reports, list):
        raise ValueError("审计报告的 reports 需要是列表")
    for entry in reports:
        if not isinstance(entry, dict) or not isinstance(entry.get("audit"), dict):
            raise ValueError("审计报告缺少旧版 audit 字段")
        engineering = entry.get("engineering_audit")
        if engineering is not None:
            if not isinstance(engineering, dict):
                raise ValueError("engineering_audit 必须是对象")
            if engineering.get("status") not in (None, "PASS", "BLOCK", "INCOMPLETE"):
                raise ValueError("engineering_audit.status 必须是 PASS、BLOCK、INCOMPLETE 或空值")
        yield {
            "report": entry, "legacy_status": entry["audit"].get("overall_status"),
            "engineering_audit": engineering,
        }

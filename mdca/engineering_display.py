"""工程状态和必审记录的人读投影。"""

from math import isfinite

from .audit_core import _norm_unit, _same_input, finite_number
from .audit_result import (PURPOSES, THERMAL_REQUIRED, WINDING_LIMIT_BASIS_REASON,
                           winding_limit_comparison_evidence, winding_limit_unavailable)
from .thermal_interval_coverage import (NODE_COVERAGE_VERSION, UNCOVERED_REASON, recorded_winding_equilibrium,
                                        valid_pass_interval_evidence, valid_pass_winding_equilibrium)


def _strings(value):
    if isinstance(value, (list, tuple, dict)):
        return [item for item in value if isinstance(item, str) and item]
    return []


def _ids(value):
    """读取覆盖清单的唯一 ID，缺失与空清单分开处理。"""
    if isinstance(value, list):
        ids = set(_strings(value))
        if len(ids) == len(value):
            return ids
    return None


def _pass_coverage_conflicts(result):
    """对照必审配置、判据与节点的同一份执行记录。"""
    coverage = result.get("coverage")
    counts = _coverage_counts(result)
    if counts is None or not 0 < counts[0] == counts[2]:
        yield "coverage 记录必审未完成、缺失或无效"
    purpose = result.get("purpose")
    profile, required = PURPOSES.get(purpose, (None, ())) if isinstance(purpose, str) else (None, ())
    expected = set(required)
    if not expected or result.get("required_configuration") != profile or _ids(result.get("required_checks")) != expected:
        yield "required_checks 与用途或必审配置冲突"
    checks = result.get("checks")
    if not isinstance(checks, list) or not checks or any(not isinstance(check, dict) for check in checks):
        yield "checks 缺失或无效"
        return
    if _ids([check.get("check") for check in checks]) is None:
        yield "checks 中的判据标识缺失或重复"
        return
    mandatory = [check for check in checks if check.get("required") is True]
    if {check["check"] for check in mandatory} != expected:
        yield "checks 的必审判据与 required_checks 不一致"
    if any(check.get("status") != "EXECUTED" or check.get("executed") is not True
           or check.get("applicable") is not True or check.get("anomaly") for check in mandatory):
        yield "checks 中存在未完整执行或有异常的必审判据"

    nodes = [(name, node) for check in checks if isinstance(check.get("nodes"), dict)
             for name, node in check["nodes"].items() if isinstance(node, dict) and node.get("required") is True]
    required_nodes = _ids([name for name, _ in nodes])
    if required_nodes is None or any(node.get("status") != "EXECUTED" or node.get("declared") is not True
                                     for _, node in nodes):
        yield "checks 中的必审节点身份冲突或未完成"
    if isinstance(coverage, dict):
        if (_ids(coverage.get("required_fully_executed")) != expected
                or _ids(coverage.get("required_unreviewed")) != set()
                or counts is not None and counts[2] != len(expected)):
            yield "coverage.required_fully_executed 或必审数量与判据记录不一致"
        scopes = {key: _ids(coverage.get(key)) for key in ("executed", "unreviewed", "not_applicable")}
        if (any(value is None for value in scopes.values()) or not expected <= scopes["executed"]
                or expected.intersection(scopes["unreviewed"] | scopes["not_applicable"])):
            yield "coverage.executed、unreviewed 或 not_applicable 与必审记录不一致"
        if (required_nodes is None or _ids(coverage.get("required_nodes")) != required_nodes
                or _ids(coverage.get("required_nodes_executed")) != required_nodes
                or _ids(coverage.get("required_nodes_unreviewed")) != set()):
            yield "coverage.required_nodes 或节点完成清单与判据记录不一致"


def _pass_thermal_coverage_valid(result, original, legacy_status):
    """核对已保存覆盖范围和定点判定，不重跑审计。"""
    if "thermal_interval_coverage" in result and not valid_pass_interval_evidence(
            result["thermal_interval_coverage"], original, legacy_status):
        return False
    limits = _record(_record(original).get("limits"))
    raw_limit = limits.get("Tw_max", 155.0)
    if isinstance(raw_limit, dict):
        raw_limit = raw_limit.get("value") if _norm_unit(raw_limit.get("unit")) == "C" else None
    limit = float(raw_limit) if finite_number(raw_limit) else None
    return valid_pass_winding_equilibrium(result, limit)


def engineering_state(result, legacy_status, *, case_id, blocked=False, consistency=None):
    """读取现行状态，缺失或互相冲突的结果显示为未知。"""
    if result is None:
        return "UNKNOWN", ["旧报告缺少 engineering_audit"]
    if not isinstance(result, dict):
        return "UNKNOWN", ["engineering_audit 格式无效"]
    state = result.get("status")
    if state not in ("PASS", "BLOCK", "INCOMPLETE"):
        return "UNKNOWN", ["engineering_audit.status 缺失或无效"]
    reasons = _strings(result.get("status_reasons"))
    if state != "PASS":
        return state, reasons or ["未记录工程结论原因"]

    conflicts = []
    if blocked:
        conflicts.append("旧版校验仍有 BLOCK")
    if result.get("legacy_status", legacy_status) != legacy_status or legacy_status in (
            "AUDIT_BLOCKED", "MODEL_FAIL", "COUPLING_FAILED", "MODEL_REVIEW", "SOLVER_UNKNOWN"):
        conflicts.append("legacy_status 与工程通过冲突")
    if result.get("input_status", "PARSED") != "PARSED":
        conflicts.append("input_status 与工程通过冲突")
    execution = result.get("execution", {"status": "COMPLETED"})
    if not isinstance(execution, dict) or execution.get("status") != "COMPLETED":
        conflicts.append("execution.status 未完成或无效")
    evidence = result.get("evidence", {"complete": True})
    if not isinstance(evidence, dict) or evidence.get("complete") is not True or evidence.get("unresolved", []) != []:
        conflicts.append("evidence 记录证据未完成或无效")
    if result.get("anomalies") != []:
        conflicts.append("anomalies 缺失、无效或仍有异常")
    if result.get("status_reasons") != ["required_checks_executed_without_anomaly"]:
        conflicts.append("status_reasons 缺失或与工程通过冲突")
    original = result.get("original_input")
    if not case_id or not isinstance(original, dict) or original.get("case_id") != case_id:
        conflicts.append("original_input.case_id 缺失或与报告编号不一致")
    if not _pass_thermal_coverage_valid(result, original, legacy_status):
        conflicts.append("thermal_interval_coverage 热区间证据缺失、无效或与工程通过冲突")
    limit_note = winding_limit_note(result)
    if limit_note:
        conflicts.append(limit_note)
    conflicts.extend(_pass_coverage_conflicts(result))
    if isinstance(consistency, dict):
        if "execution" in consistency and consistency["execution"] != result.get("checks"):
            conflicts.append("consistency.execution 与工程 checks 不一致")
        issues = consistency.get("issues")
        if isinstance(issues, list):
            conflicts.extend(f"consistency.issues {issue.get('code') or '原因未记录'} 仍有 BLOCK"
                             for issue in issues if isinstance(issue, dict) and issue.get("severity") == "BLOCK")
    if conflicts:
        return "UNKNOWN", ["工程状态字段冲突（原记录 PASS）", *conflicts]
    return state, reasons


def external_review(state, tier):
    """旧档位只在可信的工程 PASS 下用于评估是否送审。"""
    if state == "PASS":
        return "可评估送审" if tier == "external" else "按审计用途复核"
    return {
        "INCOMPLETE": "暂缓送审，补齐证据后复核",
        "BLOCK": "暂缓送审，核对拦截原因",
        "UNKNOWN": "暂缓送审，核对报告或重跑工程审计",
    }[state]


def _coverage_counts(result):
    coverage = result.get("coverage") if isinstance(result, dict) else None
    if not isinstance(coverage, dict):
        return None
    total, started = coverage.get("required_total"), coverage.get("required_executed")
    fully = coverage.get("required_fully_executed")
    if (type(total) is not int or type(started) is not int or not isinstance(fully, list)
            or len(set(_strings(fully))) != len(fully) or not 0 <= len(fully) <= started <= total):
        return None
    return len(fully), started, total


def coverage_text(result):
    """使用完整执行清单，兼容执行次数中包含的部分执行。"""
    counts = _coverage_counts(result)
    if counts is None:
        return "必审完成数未知"
    full, started, total = counts
    return f"必审完整 {full}/{total} · 部分 {started - full} · 未执行 {total - started}"


def unreviewed_lines(result):
    """保留判据和节点的未审原因，容许历史记录缺少细项。"""
    checks = result.get("checks") if isinstance(result, dict) else None
    if not isinstance(checks, list):
        return
    for check in checks:
        if not isinstance(check, dict):
            continue
        if check.get("required") and (check.get("status") != "EXECUTED" or check.get("executed") is False):
            label = "必审部分执行" if check.get("status") == "PARTIAL" else "必审未执行"
            detail = [check.get("check") or "判据未知", check.get("reason") or "原因未记录"]
            detail.extend(_strings(check.get("missing_fields")) + _strings(check.get("rejected_fields")))
            yield label + " " + " · ".join(map(str, detail))
        nodes = check.get("nodes")
        if not isinstance(nodes, dict):
            continue
        for node, record in nodes.items():
            if isinstance(record, dict) and record.get("required") and record.get("status") != "EXECUTED":
                detail = [node, record.get("reason") or "原因未记录"]
                detail.extend(_strings(record.get("missing_fields")) + _strings(record.get("rejected_fields")))
                yield "必审节点未核对 " + " · ".join(map(str, detail))



_THERMAL_SCOPE_REASONS = {
    "blocked_by_validation": "输入校验拦截",
    "calibration_rejected": "校准输入拒收",
    "plugin_rejected_input": "插件拒收输入",
    "plugin_failed": "热插件执行失败",
    "scaling_failed": "缩放插件执行失败",
    "scaling_invalid_output": "缩放派生值拒收",
    "point_solver_no_solution": "点值求解未得到有效温度",
    "box_solver_no_bounds": "绕组区间求解未得到有效上下界",
    "peddy_crosses_zero_branch": "范围涉及两节点与三节点切换",
    "fixed_at_nominal": "求解固定在标称值",
    "fixed_at_different_point": "区间端点与求解固定值不同",
    "rotor_point_only": "转子仅比较点值",
}

def _record(value):
    return value if isinstance(value, dict) else {}


def _reason_recorded(record, field, reason):
    entries = record.get(field)
    return (ids := _ids(entries)) is not None and reason in ids


def _archived_winding_declarations(original, recorded, consistency):
    """核对两份声明快照，保留 I1 中多个同值来源的原顺序。"""
    declarations = [dict(path=f"{section}.Tw", record=raw, implicit_unit="C")
                    for section in ("reported", "_ai_reported")
                    if (raw := _record(original.get(section)).get("Tw")) is not None]
    parameter = _record(original.get("params")).get("Tw")
    if declarations and parameter is not None:
        declarations.insert(0, dict(path="params.Tw", record=parameter, implicit_unit=None))
    if any(not isinstance(item, dict) or not _same_input(item.get("Tw", []), declarations)
           for item in (recorded, consistency)):
        return None
    return [row["path"] for row in declarations] or (["params.Tw"] if parameter is not None else [])


def _archived_i1_winding(checks, execution, paths, value):
    """已执行的节点须有相符的原值和路径，跳过的节点仍可核对原申报。"""
    def i1(rows):
        if not isinstance(rows, list):
            return None
        matches = [row for row in rows if isinstance(row, dict) and row.get("check") == THERMAL_REQUIRED[0]]
        return matches[0] if len(matches) == 1 else None

    check = i1(checks)
    if check is None or not _same_input(check, i1(execution)):
        return False
    node = _record(_record(check.get("nodes")).get("Tw"))
    if node.get("declared") is not True or node.get("source_paths") != paths:
        return False
    comparison = _record(_record(check.get("evidence")).get("comparison"))
    if node.get("status") == "SKIPPED":
        return (node.get("evidence") is None and isinstance(node.get("reason"), str)
                and "Tw_residual_K" not in comparison
                and (check.get("status"), check.get("executed")) in (("PARTIAL", True), ("SKIPPED", False)))
    detail = _record(node.get("evidence"))
    saved = detail.get("Tw_reported_C")
    return (node.get("status") == "EXECUTED" and check.get("executed") is True
            and check.get("status") in ("EXECUTED", "PARTIAL")
            and _temperature_text(saved) is not None and saved == float(value)
            and all(key in comparison and _same_input(item, comparison[key]) for key, item in detail.items()))


def archived_winding_limit_evidence(report, engineering):
    """交叉核对归档的绕组口径和停用依据，返回可展示的申报路径。"""
    evidence = winding_limit_comparison_evidence(engineering)
    anomalies = _ids(engineering.get("anomalies"))
    pending = _record(engineering.get("evidence"))
    active = _record(report.get("plugins")).get("active")
    temperature = _record(report.get("temperature"))
    limits = _record(report.get("limits"))
    if (evidence is None or anomalies is None
            or engineering.get("status") != ("BLOCK" if anomalies else "INCOMPLETE")
            or pending.get("complete") is not False
            or not _reason_recorded(engineering, "status_reasons", WINDING_LIMIT_BASIS_REASON)
            or not _reason_recorded(pending, "unresolved", WINDING_LIMIT_BASIS_REASON)
            or not isinstance(active, list) or "thermal" not in active
            or _temperature_text(temperature.get("winding_corrected_C")) is None
            or limits.get("temperature_type") != evidence["limit"]["temperature_type"]):
        return None

    winding, = evidence["winding"]
    source = winding["path"].split(".", 1)[0]
    original = engineering["original_input"]
    declared = original[source]["Tw"]
    value = declared.get("value")
    if not finite_number(value) or _norm_unit(declared.get("unit")) != "C":
        return None
    consistency = _record(report.get("consistency"))
    paths = _archived_winding_declarations(original, engineering.get("declarations"), consistency.get("declarations"))
    if paths is None or not _archived_i1_winding(engineering.get("checks"), consistency.get("execution"), paths, value):
        return None

    reported = _record(report.get("reported")).get("Tw")
    if source == "params":
        effective = _record(_record(report.get("params")).get("Tw"))
        measured = effective.get("value")
        compatible = (reported is None and type(value) in (int, float)
                      and _temperature_text(measured) is not None and float(value) == float(measured)
                      and _norm_unit(effective.get("unit")) == "C"
                      and _record(effective.get("palette")).get("temp_basis") == winding["temperature_type"])
    else:
        compatible = _same_input(reported, declared) or source == "_ai_reported" and reported is None
    return evidence if compatible else None


def winding_limit_note(result, *, evidence_verified=True):
    """共享人读提示，路径交叉核验失败时只说明比较证据缺项。"""
    if evidence_verified and winding_limit_comparison_evidence(result) is not None:
        return "绕组温度与限值的均温/热点口径不同，绕组裕量不可用"
    if winding_limit_unavailable(result):
        return "绕组限值比较证据不完整，绕组裕量不可用"
    return None


def _thermal_reason(reason):
    return _THERMAL_SCOPE_REASONS.get(reason, "原因未记录") if isinstance(reason, str) else "原因未记录"


def _temperature_text(value):
    try:
        return f"{value:g}" if type(value) in (int, float) and isfinite(value) else None
    except OverflowError:
        return None


def thermal_interval_gap_recorded(result):
    """发现档案中的区间缺口信号，供查询保留补证入口。"""
    scope = _record(result.get("thermal_interval_coverage"))
    evidence = _record(result.get("evidence"))
    if (UNCOVERED_REASON in _strings(result.get("status_reasons"))
            or UNCOVERED_REASON in _strings(evidence.get("unresolved"))
            or scope.get("status") == "INCOMPLETE" or scope.get("reason") == UNCOVERED_REASON
            or scope.get("uncovered_axes")):
        return True
    return any(_record(row).get("status") in ("UNCOVERED", "PARTIAL")
               or _record(row).get("uncovered_temperatures") for row in _record(scope.get("axes")).values())


def _valid_interval_gap(result, scope):
    """对照未覆盖标记和实际轴记录，不执行区间计算。"""
    evidence = _record(result.get("evidence"))
    axes = scope.get("axes")
    uncovered, expanded = (_ids(scope.get(key)) for key in ("uncovered_axes", "expanded_axes"))
    if (result.get("status") not in ("BLOCK", "INCOMPLETE") or evidence.get("complete") is not False
            or not _reason_recorded(evidence, "unresolved", UNCOVERED_REASON)
            or scope.get("status") != "INCOMPLETE" or scope.get("reason") != UNCOVERED_REASON
            or not uncovered or expanded is None or not isinstance(axes, dict)
            or any(not isinstance(row, dict) for row in axes.values())):
        return False
    actual = ({name for name, row in axes.items() if row.get("status") in ("UNCOVERED", "PARTIAL")},
              {name for name, row in axes.items() if row.get("status") in ("EXPANDED", "PARTIAL")})
    if (uncovered, expanded) != actual:
        return False
    if "node_coverage_version" not in scope:
        return True
    if type(scope["node_coverage_version"]) is not int or scope["node_coverage_version"] != NODE_COVERAGE_VERSION:
        return False
    for name, row in axes.items():
        checked, missing = (_ids(row.get(key)) for key in ("covered_temperatures", "uncovered_temperatures"))
        involved = _ids(row.get("temperatures"))
        if (checked is None or missing is None or involved is None or checked & missing
                or not involved <= {"Tw", "Tr"} or bool(checked) != (name in expanded)
                or bool(missing) != (name in uncovered)
                or (checked or missing) and checked | missing != involved):
            return False
    return True


def thermal_interval_lines(result, *, hide_temperatures=False):
    """呈现热区间覆盖与温度证据，读档冲突时可单独保留覆盖信息。"""
    if not isinstance(result, dict) or "thermal_interval_coverage" not in result:
        if isinstance(result, dict) and result.get("status") == "PASS" and "thermal_equilibrium" in result:
            yield "热区间覆盖未知（证据冲突）"
        else:
            yield "热区间覆盖未知"
        return
    scope = result["thermal_interval_coverage"]
    if thermal_interval_gap_recorded(result) and not _valid_interval_gap(result, _record(scope)):
        yield "热区间覆盖未知（证据冲突）"
        return
    if not isinstance(scope, dict):
        yield "热区间覆盖未知"
        return
    if result.get("status") == "PASS" and not _pass_thermal_coverage_valid(
            result, result.get("original_input"), result.get("legacy_status")):
        yield "热区间覆盖未知（证据冲突）"
        return
    status = scope.get("status")
    if status == "NOT_ENABLED":
        yield "热区间未评估（未启用热插件）"
        return
    if status == "NOT_EVALUATED":
        reason = _thermal_reason(scope.get("reason"))
        yield f"热区间未评估（{reason}）"
        return
    if status not in ("INCOMPLETE", "COVERED", "POINT_ONLY"):
        yield "热区间覆盖未知"
        return

    current = scope.get("node_coverage_version") == NODE_COVERAGE_VERSION
    parts = ["热区间覆盖不足" if status == "INCOMPLETE" else
             "热区间已覆盖" if status == "COVERED" else "热模型点值"]
    if not current:
        parts = ["历史热区间记录 · 节点覆盖未知"]
    expanded = _strings(scope.get("expanded_axes"))
    if expanded:
        parts.append("绕组已展开 " + "、".join(key for key in expanded if key.isidentifier()))
    if not hide_temperatures:
        winding = scope.get("winding")
        known, equilibrium = recorded_winding_equilibrium(result)
        if isinstance(winding, dict):
            interval = winding.get("corrected_interval_C")
            point_exact, interval_exact = equilibrium or (None, None)
            if isinstance(interval, list) and len(interval) == 2:
                lo, hi = map(_temperature_text, interval)
                if lo is not None and hi is not None:
                    name = "绕组已算子区间" if winding.get("status") == "PARTIAL_INTERVAL" else "已算绕组区间"
                    note = "（迭代展示）" if interval_exact is not None else ""
                    parts.append(f"{name} [{lo}, {hi}] °C{note}")
            elif (point := _temperature_text(winding.get("corrected_point_C"))) is not None:
                note = "（迭代展示）" if point_exact is not None else ""
                parts.append(f"修正绕组点值 {point} °C{note}")
            if equilibrium is not None:
                unavailable = winding_limit_unavailable(result)
                label = "定点复算" if unavailable else "定点判定"
                note = "（限值比较停用）" if unavailable else ""
                if interval_exact is not None:
                    lo, hi = interval_exact
                    parts.append(f"{label}区间 [{lo}, {hi}] °C{note}")
                else:
                    parts.append(f"{label}点值 {point_exact} °C{note}")
            elif known:
                parts.append("定点温度证据无效")
        rotor = scope.get("rotor")
        if isinstance(rotor, dict) and (point := _temperature_text(rotor.get("point_C"))) is not None:
            parts.append(f"转子仅点值 {point} °C")
    elif status == "POINT_ONLY" and current:
        parts[0] = "热模型仅评估单点"
    yield " · ".join(parts)

    axes = scope.get("axes")
    if not isinstance(axes, dict):
        return
    missing = []
    for key in _strings(scope.get("uncovered_axes")):
        row = axes.get(key)
        if key.isidentifier() and isinstance(row, dict):
            reason = _thermal_reason(row.get("reason"))
            nodes = {"Tw": "绕组", "Tr": "转子"}
            fields = "、".join(nodes[node] for node in _strings(row.get("uncovered_temperatures")) if node in nodes)
            missing.append(f"{key}（{fields} · {reason}）" if current and fields else f"{key}（{reason}）")
    if missing:
        yield "热区间未覆盖 " + "、".join(missing)

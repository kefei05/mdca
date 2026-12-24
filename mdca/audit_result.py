"""版本化工程审计结果与旧状态迁移。"""

from math import isfinite


RESULT_VERSION = "1.1"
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
    "C3_efficiency_denom_bug": "anomaly",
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


def build_result(report, purpose, original_input, plugin_failure):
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
            else:
                anomalies.add(code)
        if severity == "REVIEW":
            kind = REVIEW_MIGRATION.get(code, "pending_confirmation")
            migration.append({"code": code, "classification": kind})
            if kind == "anomaly":
                anomalies.add(code)
            elif kind != "information":
                unresolved.add(code)

    legacy = report["audit"]["overall_status"]
    if legacy in ("MODEL_FAIL", "COUPLING_FAILED"):
        anomalies.add(legacy)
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
    return {
        "version": RESULT_VERSION,
        "purpose": purpose,
        "required_configuration": profile,
        "required_checks": list(required),
        "status": "BLOCK" if anomalies else "INCOMPLETE" if unresolved else "PASS",
        "status_reasons": sorted(anomalies or unresolved) or ["required_checks_executed_without_anomaly"],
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

"""以唯一候选 ID 对照两批预审报告。"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from hashlib import sha256
from math import isfinite
from pathlib import Path

from .audit_core import (LIMIT_UNITS, META_UNITS, OPTIONAL, POINT_UNITS, REPORTED_UNITS, REQUIRED_A,
                         TOPOLOGY_UNITS, _norm_unit, _same_input, finite_number)
from .audit_result import REVIEW_MIGRATION, read_report_json
from .inverter import COOLING_MULTIPLIER_REF, _finding_check
from .schema import CASE_ID_RE
from .thermal_receipt import INVALID_THERMAL_EQUILIBRIUM


_FINDING_CODE = re.compile(r"[A-Z][A-Z0-9]*_[A-Za-z0-9_]{1,63}")
_POINT_PATH = re.compile(r"operating_points\[(0|[1-9][0-9]{0,8})\]\.([A-Za-z][A-Za-z0-9_]*)")
_FINDING_FIELDS = frozenset((*REQUIRED_A, *OPTIONAL, *REPORTED_UNITS, *POINT_UNITS, *TOPOLOGY_UNITS))
_PARAMETER_FINDINGS = {
    "BLOCK:V2_unverified", "BLOCK:V2_optimistic", "REVIEW:V2_benchmark_exempt", "REVIEW:D1_out_of_domain",
}
_UNIT_FINDING = "BLOCK:V1_unit"
_UNIT_FIELDS = {"params": {**REQUIRED_A, **OPTIONAL}, "reported": REPORTED_UNITS,
                "_ai_reported": REPORTED_UNITS, "meta": META_UNITS, "limits": LIMIT_UNITS}
_COOLING_CODE = "I2_cooling_regime_mismatch"
_COOLING_FINDING = f"REVIEW:{_COOLING_CODE}"
_I3_FINDING_BRANCH = {
    "I3_rsa_non_constant": "nodes",
    "I3_non_monotonic_response": "nodes",
    "I3_missed_violation_detected": "residuals",
    "I3_systematic_underestimation": "residuals",
    "I3_speed_dependent_resistance": "resistance_series",
}
_INFORMATION_FINDINGS = {"C2_slot_fill_basis_note", "I2_boglietti_cooling_ref"}
_REVIEW_WITH_BLOCK = {"C2_slot_fill_unmatched"}
_COOLING_TEXT = {
    "checked": "已按本轮申报的冷却方式核对。仍需结合两轮申报和依据复核。",
    "evidence_unknown": "量级核对证据未知，请查看原始记录。",
    "area_missing": "缺少机壳面积，本轮未复核冷却量级。",
    "cooling_type_missing": "本轮仍有换热量级记录，但未记录冷却方式，无法核对申报方式。",
    "cooling_type_invalid": "本轮仍有换热量级记录，但冷却方式不在参考范围表中。",
    "quantitative_evidence_missing": "本轮缺少量级证据，无法确认冷却方式提醒已解决。",
    "not_executed": "I2 本轮未执行，冷却量级未复核。",
}


def trace_entry(label, case_id, provenance):
    """保留审计时算出的指纹与来源核验结果，不重复打开外部文件。"""
    return {
        "source": label, "case_id": case_id,
        "case_hash_version": provenance["case_hash_version"],
        "case_hash": provenance["case_hash"],
        "sources": [
            {"name": Path(item["path"]).name, "expected": item["expected"],
             "actual": item["actual"], "ok": item["ok"], "reason": item["reason"]}
            for item in provenance["sources"]
        ],
    }


def _validate_trace(report):
    if "trace" not in report:
        return
    entries = report["trace"]
    if not isinstance(entries, list) or len(entries) != len(report["rows"]):
        raise ValueError("参照报告 trace 与 rows 数量不一致")
    for index, (row, item) in enumerate(zip(report["rows"], entries)):
        if (not isinstance(item, dict) or item.get("case_id") != row["case_id"]
                or item.get("source") != row.get("source")
                or type(item.get("case_hash_version")) is not int
                or not isinstance(item.get("case_hash"), str)
                or not re.fullmatch("[a-f0-9]{64}", item["case_hash"])
                or not isinstance(item.get("sources"), list)):
            raise ValueError(f"参照报告 trace[{index}] 缺失、错位或指纹无效")
        for evidence in item["sources"]:
            if (not isinstance(evidence, dict) or not isinstance(evidence.get("name"), str)
                    or type(evidence.get("ok")) is not bool or "expected" not in evidence
                    or "actual" not in evidence):
                raise ValueError(f"参照报告 trace[{index}] 来源格式无效")


def review_archive_warning(row):
    """缺省允许旧预审行，显式警告只接受已有的热凭据代码。"""
    if "archive_warning" not in row:
        return None
    warning = row["archive_warning"]
    if type(warning) is not str or warning != INVALID_THERMAL_EQUILIBRIUM:
        raise ValueError("预审行 archive_warning 无效")
    return warning


_REFERENCE_SHAPE_ERROR = "参照报告的比较数据格式无效"
_COVERAGE_LISTS = (
    "required_fully_executed", "required_unreviewed", "executed", "unreviewed", "not_applicable",
    "required_nodes", "required_nodes_executed", "required_nodes_unreviewed",
)


def _text_list(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _nullable_text(value):
    return value is None or isinstance(value, str)


def _valid_reference_coverage(coverage):
    return (isinstance(coverage, dict)
            and all(_text_list(coverage.get(key, [])) for key in _COVERAGE_LISTS)
            and all(type(coverage.get(key, 0)) is int and coverage.get(key, 0) >= 0
                    for key in ("required_total", "required_executed")))


def _valid_reference_execution(record):
    """核对共享的判据及节点字段，保留历史缺项和内核原有空值。"""
    if not isinstance(record, dict):
        return False
    rejected = record.get("rejected_fields", {})
    return (_text_list(record.get("missing_fields", []))
            and isinstance(rejected, dict) and all(_text_list(reasons) for reasons in rejected.values())
            and all(type(record.get(key, False)) is bool for key in ("required", "applicable", "executed", "declared"))
            and type(record.get("anomaly")) in (bool, type(None))
            and all(_nullable_text(record.get(key)) for key in ("status", "reason", "applicability_reason"))
            and (record.get("evidence") is None or isinstance(record["evidence"], dict)))


def _valid_reference_check(check):
    if not _valid_reference_execution(check):
        return False
    nodes = check.get("nodes", {})
    return (isinstance(check.get("check"), str) and bool(check["check"].strip())
            and _text_list(check.get("finding_codes", []))
            and isinstance(nodes, dict) and all(_valid_reference_execution(node) for node in nodes.values()))


def _validate_reference_engineering(result):
    """辨别已声明的坏形状。既有证据含义与比较仍由原读档逻辑判断。"""
    if result is None:
        return
    if not isinstance(result, dict):
        raise ValueError(_REFERENCE_SHAPE_ERROR)
    checks, coverage = result.get("checks", []), result.get("coverage", {})
    evidence, migration = result.get("evidence", {}), result.get("review_migration", [])
    if (not all(_nullable_text(result.get(key)) for key in ("status", "purpose", "required_configuration"))
            or not all(_text_list(result.get(key, [])) for key in ("required_checks", "anomalies"))
            or not _valid_reference_coverage(coverage)
            or not isinstance(checks, list) or not all(_valid_reference_check(check) for check in checks)
            or not isinstance(evidence, dict) or not _text_list(evidence.get("unresolved", []))
            or type(evidence.get("complete", False)) is not bool
            or not isinstance(migration, list)
            or not all(isinstance(item, dict) and isinstance(item.get("code"), str)
                       and _nullable_text(item.get("classification")) for item in migration)):
        raise ValueError(_REFERENCE_SHAPE_ERROR)


def read_reference(path):
    report = read_report_json(path)
    if (not isinstance(report, dict) or report.get("generated_by") != "review.py"
            or report.get("schema") != "1.0" or not isinstance(report.get("rows"), list)
            or not report["rows"]):
        raise ValueError("请提供有候选记录的 MDCA review.json 1.0")
    failures = report.get("failures", [])
    if (not isinstance(failures, list) or not all(isinstance(item, dict) for item in failures)
            or not isinstance(report.get("versions", {}), dict)):
        raise ValueError(_REFERENCE_SHAPE_ERROR)
    for index, row in enumerate(report["rows"]):
        if not isinstance(row, dict):
            raise ValueError(f"参照报告 rows[{index}] 应为对象")
        review_archive_warning(row)
        for key in ("case_id", "status", "tier", "class"):
            if not isinstance(row.get(key), str) or not row[key].strip():
                raise ValueError(f"参照报告 rows[{index}].{key} 缺失或无效")
        for key in ("block_codes", "review_codes", "checks_run", "plugins", "fingerprints"):
            if key == "checks_run" and key not in row:
                continue
            if not _text_list(row.get(key)):
                raise ValueError(f"参照报告 rows[{index}].{key} 应为文本列表")
        _validate_reference_engineering(row.get("engineering_audit"))
    if "report_id" in report and not re.fullmatch("R-[0-9a-f]{32}", str(report["report_id"])):
        raise ValueError("参照报告的 report_id 无效")
    _validate_trace(report)
    return report


def failure_ids(report):
    """仅采用失败记录中可明确关联的合法 ID。"""
    failures = report.get("failures")
    if not isinstance(failures, list):
        return Counter()
    return Counter(item["case_id"] for item in failures
                   if isinstance(item, dict) and isinstance(item.get("case_id"), str)
                   and CASE_ID_RE.fullmatch(item["case_id"]))


def _unidentified_count(report, identified):
    failures = report.get("failures")
    return len(failures) - sum(identified.values()) if isinstance(failures, list) else 0


def duplicate_ids(rows, failed_ids):
    counts = Counter(row["case_id"] for row in rows) + failed_ids
    return {key for key, count in counts.items() if count > 1}


def _group(rows):
    grouped = defaultdict(list)
    for row in rows:
        review_archive_warning(row)
        grouped[row["case_id"]].append(row)
    return grouped


def _findings(row):
    return {f"BLOCK:{code}" for code in row["block_codes"]} | {
        f"REVIEW:{code}" for code in row["review_codes"]}


def _recorded_checks(result):
    """读取判据行，重复判据身份没有可核对的唯一记录。"""
    rows = result.get("checks") if isinstance(result, dict) else None
    checks = {}
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and isinstance(name := row.get("check"), str):
                checks[name] = None if name in checks else row
    return checks


def _issue_names(value):
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        unique = set(value)
        if len(unique) == len(value):
            return unique
    return None


def _migration_codes(result):
    reviews = result.get("review_migration")
    if not isinstance(reviews, list):
        return None
    codes = {}
    for row in reviews:
        if not isinstance(row, dict) or not isinstance(code := row.get("code"), str) or code in codes:
            return None
        codes[code] = row.get("classification")
    return codes


def _executed_check(row, name, check, *, allow_partial):
    """只认可整行执行和比较证据；部分执行仅用于证明已有命中。"""
    return (isinstance(check, dict) and name in row.get("checks_run", ())
            and check.get("executed") is True and check.get("applicable") is True
            and type(check.get("anomaly")) is bool
            and (check.get("status") == "EXECUTED" or allow_partial and check.get("status") == "PARTIAL")
            and isinstance(check.get("evidence"), dict) and bool(check["evidence"]))


def _archive_case_matches(row, trace):
    result = row.get("engineering_audit")
    original = result.get("original_input") if isinstance(result, dict) else None
    if not isinstance(original, dict) or original.get("case_id") != row["case_id"]:
        return False
    if trace is None:
        return True
    stored_hash = result.get("case_hash")
    return (isinstance(stored_hash, str) and re.fullmatch("[a-f0-9]{64}", stored_hash) is not None
            and stored_hash == trace.get("case_hash"))


def _comparison_numbers(record, names):
    return isinstance(record, dict) and all(type(record.get(key)) in (int, float) and finite_number(record[key])
                                          for key in names)


def _threshold_marker(comparison, quantities):
    if (_comparison_numbers(comparison, (*quantities, "threshold")) and comparison.get("operator") == ">"
            and type(comparison.get("exceeds_threshold")) is bool):
        return comparison["exceeds_threshold"]
    return None


def _thermal_residual_markers(comparison):
    """核对已有节点比较形状，仅采用内核写入的超差标记。"""
    markers = []
    for node in ("Tw", "Tr"):
        marker = f"{node}_exceeded"
        residual = f"{node}_residual_K"
        if marker in comparison or residual in comparison:
            if (type(comparison.get(marker)) is not bool
                    or not _comparison_numbers(comparison, (residual, f"{node}_reported_C",
                                                            f"{node}_model_C", f"{node}_limit_K"))):
                return None
            markers.append(comparison[marker])
    return markers


def _checked_outcome(check, anomalies, code, outcomes, *, require_engineering_anomalies=False):
    """一并核对互斥码、单项异常标记及原工程异常集合。"""
    names = _issue_names(check.get("finding_codes"))
    if names is None or anomalies is None or any(value is None for value in outcomes.values()):
        return None
    owner = check["check"]
    if any(_finding_check(name) != owner for name in names):
        return None
    owned_anomalies = {name for name in anomalies if _finding_check(name) == owner}
    if not owned_anomalies <= names or check.get("anomaly") is not bool(owned_anomalies):
        return None
    expected = {name for name, hit in outcomes.items() if hit}
    if names & outcomes.keys() != expected:
        return None
    if require_engineering_anomalies and owned_anomalies & outcomes.keys() != expected:
        return None
    return outcomes.get(code)


def _recorded_finding_outcome(check, anomalies, code):
    """从判据原有结果标记确认命中或未命中，证据不足时保留未知。"""
    evidence = check.get("evidence")
    comparison = evidence.get("comparison") if isinstance(evidence, dict) else None
    if not isinstance(comparison, dict):
        return None
    if check["check"] in ("C3b_efficiency_closure", "C1b_kt_flux"):
        efficiency = check["check"] == "C3b_efficiency_closure"
        difference = ("difference", "alternate_difference") if efficiency else ("relative_error", "alternate_relative_error")
        exceeded = _threshold_marker(comparison, ("reported", "reference", "alternate", *difference))
        alternate = comparison.get("alternate_within_threshold")
        if exceeded is None or type(alternate) is not bool:
            return None
        normal, alternative, fingerprint = (
            ("C3_efficiency_mismatch", "C3_efficiency_denom_bug", "efficiency_output_power_as_denominator")
            if efficiency else ("C1_kt_mismatch", "C1_kt_basis_mismatch", "em_kt_rms_peak_sqrt2_mismatch"))
        matched = alternative if exceeded and alternate else normal if exceeded else None
        if evidence.get("fingerprint") != (fingerprint if matched == alternative else None):
            return None
        outcomes = {normal: matched == normal, alternative: matched == alternative}
        # 这两对互斥码每次命中均构成工程异常，包括效率分母口径的 REVIEW。
        return _checked_outcome(check, anomalies, code, outcomes, require_engineering_anomalies=True)
    if code == "C2_copper_loss_mismatch" or (
            code == "C1_flux_mismatch" and evidence.get("turns_basis") == "N_series"):
        hit = _threshold_marker(comparison, ("reported", "reference", "relative_error"))
        return _checked_outcome(check, anomalies, code, {code: hit})
    if code == "I4_topology_reduction_mismatch":
        hit = _threshold_marker(comparison.get("Rsa_KpW"), ("reported", "reference", "difference"))
        return _checked_outcome(check, anomalies, code, {code: hit})
    if code in ("I1_kcl_violation", "I1_feedback_unstable"):
        if not _comparison_numbers(comparison, ("gain",)) or not isinstance(comparison.get("gain_exact"), str):
            return None
        divergent = evidence.get("status") == "feedback_divergent_g_ge_1"
        markers = _thermal_residual_markers(comparison)
        if divergent and markers == [] and code == "I1_feedback_unstable":
            return _checked_outcome(check, anomalies, code, {"I1_feedback_unstable": True, "I1_kcl_violation": False})
        if not divergent and markers:
            return _checked_outcome(check, anomalies, code,
                                    {"I1_feedback_unstable": False, "I1_kcl_violation": any(markers)})
    if code == "I2_cooling_regime_mismatch":
        cooling = comparison.get("cooling")
        if _comparison_numbers(cooling, ("Rsa_KpW", "A_case_m2", "multiplier")):
            band = cooling.get("range")
            if _comparison_numbers(band, ("lower", "upper")) and type(band.get("within")) is bool:
                return _checked_outcome(check, anomalies, code, {code: not band["within"]})
    return None


def _archived_severity(result, code, check, anomalies, migration):
    """按原档迁移与异常归属核对严重度。"""
    if anomalies is None or migration is None or code in _INFORMATION_FINDINGS:
        return None
    expected = REVIEW_MIGRATION.get(code)
    if code in migration:
        is_anomaly = expected == "anomaly"
        pending = result.get("evidence")
        unresolved = _issue_names(pending.get("unresolved")) if isinstance(pending, dict) else None
        if (expected is not None and migration[code] == expected and (code in anomalies) == is_anomaly
                and (check.get("anomaly") is True if is_anomaly else unresolved is not None and code in unresolved)):
            return "REVIEW"
        return None
    if (code in anomalies and check.get("anomaly") is True
            and (expected is None or code in _REVIEW_WITH_BLOCK)):
        return "BLOCK"
    return None


def _archived_findings(row, trace, checks, codes):
    """仅在热插件行恢复明确留存的物理异常，缺口保留为未知。"""
    result = row.get("engineering_audit")
    active = row.get("plugins")
    if not isinstance(active, (list, tuple)) or "thermal" not in active or not isinstance(result, dict):
        return set(), set()
    anomalies = _issue_names(result.get("anomalies"))
    migration = _migration_codes(result)
    claims = defaultdict(set)
    for name, record in checks.items():
        if record is not None:
            for code in _issue_names(record.get("finding_codes")) or ():
                claims[code].add(name)
    known = {item.partition(":")[2] for item in codes}
    identity_matches = _archive_case_matches(row, trace)
    restored, unknown = set(), set()
    for code in set(anomalies or ()) | set(migration or ()) | claims.keys():
        name = _finding_check(code)
        if name is None or code in _INFORMATION_FINDINGS:
            continue
        check = checks.get(name)
        severity = None
        status = result.get("status")
        if (identity_matches and claims[code] == {name} and status in ("BLOCK", "INCOMPLETE")
                and bool(anomalies) == (status == "BLOCK")
                and _executed_check(row, name, check, allow_partial=True)
                and _recorded_finding_outcome(check, anomalies, code) is True):
            severity = _archived_severity(result, code, check, anomalies, migration)
        if code in known:
            if severity and f"{severity}:{code}" not in codes and code not in _REVIEW_WITH_BLOCK:
                unknown.add(code)
        elif severity:
            restored.add(f"{severity}:{code}")
        else:
            unknown.add(code)
    return restored, unknown


def _can_compare_absence(previous, current, trace, checks, codes, code):
    if any(item.partition(":")[2] == code for item in codes):
        return True
    name = _finding_check(code)
    check = checks.get(name)
    if not _archive_case_matches(current, trace) or not _executed_check(current, name, check, allow_partial=False):
        return False
    anomalies = _issue_names(current["engineering_audit"].get("anomalies"))
    if _recorded_finding_outcome(check, anomalies, code) is not False:
        return False
    if name == "I1_thermal_kcl":
        original = _recorded_checks(previous.get("engineering_audit")).get(name) or {}
        was = original.get("nodes")
        now = check.get("nodes")
        if isinstance(was, dict):
            now = now if isinstance(now, dict) else {}
            if any(isinstance(item, dict) and item.get("status") == "EXECUTED"
                   and (not isinstance(now.get(node), dict) or now[node].get("status") != "EXECUTED")
                   for node, item in was.items()):
                return False
    if code == _COOLING_CODE and _cooling_review(previous, current) != "checked":
        return False
    return True


def _branches_available(check, evidence, *branches):
    for record in (check, evidence):
        skipped = record.get("skipped_branches", {})
        if not isinstance(skipped, dict) or any(branch in skipped for branch in branches):
            return False
    return True


def _i1_residual_nodes(check):
    evidence = (check or {}).get("evidence")
    comparison = evidence.get("comparison") if isinstance(evidence, dict) else None
    if not isinstance(comparison, dict) or _thermal_residual_markers(comparison) is None:
        return ()
    return tuple(node for node in ("Tw", "Tr") if comparison.get(f"{node}_exceeded") is True)


def _check_covers_finding(previous, current, name, check, code):
    """只采用该原因所依赖的已存比较，不借用其他支路结论。"""
    if not _executed_check(current, name, check, allow_partial=True):
        return False
    evidence = check["evidence"]
    if code in _I3_FINDING_BRANCH:
        branch = _I3_FINDING_BRANCH[code]
        return (branch in (_issue_names(evidence.get("checks_run")) or ())
                and _branches_available(check, evidence, branch)
                and (code != "I3_missed_violation_detected"
                     or _comparison_numbers(evidence.get("model_vs_reference"), ("tw_limit_C",))))

    comparison = evidence.get("comparison")
    if not isinstance(comparison, dict):
        return False
    if code == "I4_non_positive_branch":
        return _comparison_numbers(comparison, ("Rsa_parallel_KpW",)) and comparison["Rsa_parallel_KpW"] > 0
    if code == "I4_endwinding_alpha_mismatch":
        return (_branches_available(check, evidence, "endwinding", "geometry", "alpha_ew")
                and _threshold_marker(comparison.get("alpha_ew"), ("reported", "reference", "difference")) is False)
    if code == "I4_topology_reduction_mismatch" and not _branches_available(check, evidence, "claimed_Rsa"):
        return False

    anomalies = _issue_names(current["engineering_audit"].get("anomalies"))
    if _recorded_finding_outcome(check, anomalies, code) is not False:
        return False
    if code != "I1_kcl_violation":
        return True

    implicated = _i1_residual_nodes(previous)
    nodes = check.get("nodes")
    return bool(implicated and isinstance(nodes, dict) and all(
        isinstance(nodes.get(node), dict) and nodes[node].get("status") == "EXECUTED"
        and comparison.get(f"{node}_exceeded") is False for node in implicated))


def _recorded_coverage_gap(previous_row, previous_checks, current, checks, code):
    name = _finding_check(code)
    check = checks.get(name)
    if check is None:
        return False
    status = check.get("status")
    if status in ("SKIPPED", "NOT_APPLICABLE"):
        return True
    previous = previous_checks.get(name)
    if status in ("PARTIAL", "EXECUTED") and code == _COOLING_CODE:
        return _cooling_review(previous_row, current) != "checked"
    if status == "PARTIAL" or status == "EXECUTED" and (
            code in _I3_FINDING_BRANCH or name == "I4_topology_reduction"):
        return not _check_covers_finding(previous, current, name, check, code)
    if status == "EXECUTED" and code == "I1_kcl_violation":
        nodes = check.get("nodes")
        # 其他节点仍可执行，但原超差节点撤回时已无法比较该原因。
        return isinstance(nodes, dict) and any(
            isinstance(nodes.get(node), dict) and nodes[node].get("status") in ("SKIPPED", "NOT_APPLICABLE")
            for node in _i1_residual_nodes(previous))
    return False


def _finding_projection(prior, current, old_trace, new_trace):
    """归并可比的异常码，保留缺口以及需要隐藏的指纹差异。"""
    old_codes, new_codes = _findings(prior), _findings(current)
    old_checks, new_checks = (_recorded_checks(row.get("engineering_audit")) for row in (prior, current))
    before, left_unknown = _archived_findings(prior, old_trace, old_checks, old_codes)
    after, right_unknown = _archived_findings(current, new_trace, new_checks, new_codes)
    old_codes |= before
    new_codes |= after
    unknown = left_unknown | right_unknown
    for present, recovered, previous, previous_checks, other, trace, checks, codes in (
            (old_codes, before, prior, old_checks, current, new_trace, new_checks, new_codes),
            (new_codes, after, current, new_checks, prior, old_trace, old_checks, old_codes)):
        other_codes = {item.partition(":")[2] for item in codes}
        for item in present - codes:
            code = item.partition(":")[2]
            if code in other_codes:
                continue
            if item in recovered:
                if not _can_compare_absence(previous, other, trace, checks, codes, code):
                    unknown.add(code)
            elif _recorded_coverage_gap(previous, previous_checks, other, checks, code):
                unknown.add(code)
    fingerprint_gaps = unknown | {item.partition(":")[2] for item in before | after}
    return old_codes, new_codes, before, after, unknown, fingerprint_gaps


def _comparable_fingerprints(prior, current, ignored):
    left, right = (row.get("fingerprints") for row in (prior, current))
    if not all(isinstance(items, (list, tuple)) and all(isinstance(item, str) for item in items)
               for items in (left, right)):
        return None, set()
    if not ignored:
        return [left, right], set()
    affected = {item.partition("[")[0] for item in (*left, *right)} & ignored
    # 旧档可能两个扁平列表都缺项，但原执行证据仍明确记录了指纹。
    for row in (prior, current):
        checks = _recorded_checks(row.get("engineering_audit"))
        for code in ignored - affected:
            check = checks.get(_finding_check(code)) or {}
            evidence = check.get("evidence")
            if (code in (_issue_names(check.get("finding_codes")) or ())
                    and isinstance(evidence, dict)
                    and any(value for key, value in evidence.items()
                            if key == "fingerprint" or key.endswith(("_fingerprint", "_fingerprint_candidates")))):
                affected.add(code)
    if not affected:
        return [left, right], affected
    return [[item for item in items if item.partition("[")[0] not in affected] for items in (left, right)], affected


def finding_field_groups(issues):
    """从原始问题的参数数组投影字段组，显示用补件文本不参与匹配。"""
    groups, unknown = defaultdict(set), set()
    for issue in issues:
        code, severity = issue.get("code"), issue.get("severity")
        if severity not in ("BLOCK", "REVIEW") or not isinstance(code, str) or not _FINDING_CODE.fullmatch(code):
            continue
        finding = f"{severity}:{code}"
        fields = issue.get("params")
        if (not isinstance(fields, (list, tuple)) or not fields
                or any(not isinstance(field, str) or field not in _FINDING_FIELDS for field in fields)):
            unknown.add(finding)
        else:
            groups[finding].add(tuple(sorted(set(fields))))
    return {finding: [list(group) for group in sorted(groups[finding])] for finding in sorted(groups.keys() - unknown)}


def _parameter_record(original, field):
    """只采用已知参数区中的完整原申报记录。"""
    if not isinstance(field, str) or field not in _UNIT_FIELDS["params"]:
        return None
    params = original.get("params") if isinstance(original, dict) else None
    raw = params.get(field) if isinstance(params, dict) else None
    if (not isinstance(raw, dict) or type(raw.get("value")) not in (int, float)
            or not finite_number(raw["value"]) or not isinstance(raw.get("unit"), str) or not raw["unit"]):
        return None
    return raw


def finding_parameter_paths(issues, original, result, active):
    """用判据的参数区来源和本轮原记录按异常顺序建立回查路径。"""
    # 缩放后的值与原申报即使数值相同，也不能据此证明来自原参数。
    if "scaling" in active or not isinstance(original, dict):
        return [None] * len(issues)
    audited = result.get("original_input")
    conflicting = set()
    for issue in issues:
        detail = issue.get("detail") or {}
        path = detail.get("path")
        if (issue["code"] == "V3_palette_mix" and detail.get("reason") == "conflicting_declarations"
                or issue["code"] == "V1_unit" and isinstance(path, str) and path.startswith(("reported.", "_ai_reported."))):
            conflicting.update(issue["params"])

    paths = []
    for issue in issues:
        path = None
        finding = f"{issue['severity']}:{issue['code']}"
        fields, detail = issue.get("params"), issue.get("detail")
        if finding in _PARAMETER_FINDINGS and isinstance(fields, (list, tuple)) and len(fields) == 1:
            field = fields[0]
            raw = _parameter_record(audited, field)
            if (raw is not None and field not in conflicting and _same_input(raw, _parameter_record(original, field))
                    and isinstance(detail, dict)):
                if issue["code"] == "D1_out_of_domain":
                    # D1 已保存内核比较结果。这里只核对同一原申报存在域记录。
                    domain = audited.get("domain")
                    if isinstance(domain, dict) and field in domain and {"target", "domain"} <= detail.keys():
                        path = f"params.{field}"
                else:
                    verified = raw.get("verified", True)
                    if (verified is False or verified is None) and detail.get("source") == raw.get("source", ""):
                        path = f"params.{field}"
        paths.append(path)
    return paths


def _unit_input(result):
    original = result.get("original_input") if isinstance(result, dict) else None
    if not isinstance(original, dict):
        return None
    selected = {}
    for section, fields in _UNIT_FIELDS.items():
        records = original.get(section)
        if isinstance(records, dict) and (keys := records.keys() & fields.keys()):
            selected[section] = {key: records[key] for key in keys}
    return selected


def _unit_location(path, original):
    if not isinstance(path, str) or not isinstance(original, dict):
        return None
    section, _, field = path.partition(".")
    expected = _UNIT_FIELDS.get(section, {}).get(field)
    records = original.get(section)
    raw = records.get(field) if isinstance(records, dict) else None
    if not expected or not isinstance(raw, dict) or _norm_unit(raw.get("unit")) == _norm_unit(expected):
        return None
    return section, field, raw, expected


def unit_source_path(issue, original):
    """用问题详情核对本案原申报，返回可公开的跨段字段位置。"""
    if issue.get("code") != "V1_unit" or issue.get("severity") != "BLOCK":
        return None
    detail = issue.get("detail")
    location = _unit_location(detail.get("path") if isinstance(detail, dict) else None, original)
    if location is None:
        return None
    section, field, raw, expected = location
    if issue.get("params") not in ([field], (field,)) or detail.get("expected_unit") != expected:
        return None
    if section == "params":
        value, unit = raw.get("value"), raw.get("unit", "")
        recorded_value = detail.get("value")
        if (type(value) not in (int, float) or type(recorded_value) not in (int, float)
                or value != recorded_value or not isinstance(unit, str) or detail.get("unit") != unit):
            return None
    elif "record" not in detail or json.dumps(detail["record"], sort_keys=True) != json.dumps(raw, sort_keys=True):
        return None
    return f"{section}.{field}"


def finding_unit_sources(issues, result):
    original = _unit_input(result)
    if original is None:
        return None
    paths = set()
    for issue in issues:
        if issue.get("code") != "V1_unit" or issue.get("severity") != "BLOCK":
            continue
        detail = issue.get("detail")
        path = detail.get("path") if isinstance(detail, dict) else None
        if isinstance(path, str) and path.startswith("operating_points"):
            continue
        verified = unit_source_path(issue, original)
        if verified is None:
            return None
        paths.add(verified)
    return {"positions": sorted(paths), "count": len(paths)}


def unit_sources_digest(case_id, result, evidence):
    original = _unit_input(result)
    if original is None or not isinstance(case_id, str):
        return None
    try:
        data = json.dumps([case_id, original, evidence], ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        return None
    return sha256(data).hexdigest()


def _read_unit_sources(row, groups):
    result, evidence = row.get("engineering_audit"), row.get("finding_unit_sources")
    digest = unit_sources_digest(row.get("case_id"), result, evidence)
    if digest is None or digest != row.get("finding_unit_sources_sha256") or not isinstance(evidence, dict):
        return None
    positions = evidence.get("positions")
    if not isinstance(positions, list) or type(evidence.get("count")) is not int or evidence["count"] != len(positions):
        return None
    original = _unit_input(result)
    for path in positions:
        location = _unit_location(path, original)
        if location is None or (location[1],) not in groups:
            return None
    return {"positions": sorted(positions), "count": len(positions)} if len(set(positions)) == len(positions) else None


def _finding_unit_source_delta(prior, current, shared, comparable):
    if _UNIT_FINDING not in shared:
        return [], False
    before_fields, after_fields = (_recorded_groups(row, _UNIT_FINDING) for row in (prior, current))
    if not comparable or before_fields is None or after_fields is None:
        return [], True
    shared_fields = {field for group in before_fields for field in group} & {
        field for group in after_fields for field in group
    }
    if not shared_fields:
        return [], False
    before, after = _read_unit_sources(prior, before_fields), _read_unit_sources(current, after_fields)
    if before is None or after is None:
        return [], True
    prior_paths, current_paths = (
        {path for path in evidence["positions"] if path.partition(".")[2] in shared_fields}
        for evidence in (before, after)
    )
    if prior_paths == current_paths:
        return [], False
    return [{"severity": "BLOCK", "code": "V1_unit", "before": before, "after": after}], False


def _operating_points(result):
    original = result.get("original_input") if isinstance(result, dict) else None
    if not isinstance(original, dict):
        return None
    points = original.get("operating_points", [])
    return points if isinstance(points, list) else None


def _point_location(points, path):
    match = _POINT_PATH.fullmatch(path) if isinstance(path, str) else None
    if match is None or not isinstance(points, list):
        return None
    index, field = int(match[1]), match[2]
    if (field not in POINT_UNITS or index >= len(points) or not isinstance(points[index], dict)
            or field not in points[index] or points[index][field] is None):
        return None
    return index, field


def finding_point_evidence(issues, result):
    """仅保留问题记录与原案工况字段一致的本轮位置。"""
    points = _operating_points(result)
    locations, unknown = defaultdict(set), set()
    for issue in issues:
        severity, code = issue.get("severity"), issue.get("code")
        if severity not in ("BLOCK", "REVIEW") or not isinstance(code, str) or not _FINDING_CODE.fullmatch(code):
            continue
        detail = issue.get("detail")
        path = detail.get("path") if isinstance(detail, dict) else None
        finding = f"{severity}:{code}"
        if not isinstance(path, str) or not path.startswith("operating_points"):
            if code.startswith("I3_"):
                unknown.add(finding)
            continue
        location = _point_location(points, path)
        params = issue.get("params")
        if (location is None or not isinstance(params, (tuple, list)) or list(params) != [location[1]]
                or "record" not in detail
                or json.dumps(detail["record"], sort_keys=True) != json.dumps(points[location[0]][location[1]], sort_keys=True)):
            unknown.add(finding)
        else:
            locations[finding].add(location)
    return {finding: None if finding in unknown else _point_positions(locations[finding])
            for finding in sorted(locations.keys() | unknown)}


def point_evidence_digest(case_id, result, evidence):
    """绑定同一案例的原始工况数组与位置投影，仅供核对完整性。"""
    points = _operating_points(result)
    if points is None or not isinstance(evidence, dict) or not isinstance(case_id, str):
        return None
    try:
        data = json.dumps([case_id, points, evidence], ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        return None
    return sha256(data).hexdigest()


def _has_point_evidence_binding(row):
    digest = point_evidence_digest(row.get("case_id"), row.get("engineering_audit"), row.get("finding_point_evidence"))
    return digest is not None and row.get("finding_point_evidence_sha256") == digest


def _point_positions(locations):
    return {"positions": [f"operating_points[{index}].{field}" for index, field in sorted(locations)],
            "count": len(locations)}


def _read_point_evidence(row, points, evidence, finding):
    if not isinstance(points, list) or not isinstance(evidence, dict):
        return None
    if finding not in evidence:
        return _point_positions(set())
    record = evidence[finding]
    if not isinstance(record, dict) or not isinstance(record.get("positions"), list):
        return None
    locations = {_point_location(points, path) for path in record["positions"]}
    if (not locations or None in locations or type(record.get("count")) is not int
            or record["count"] != len(locations) or len(locations) != len(record["positions"])):
        return None
    fields = _recorded_groups(row, finding) if locations else []
    if fields is None or any((field,) not in fields for _, field in locations):
        return None
    return _point_positions(locations)


def _finding_point_delta(prior, current, shared, comparable):
    old_points, new_points = (_operating_points(row.get("engineering_audit")) for row in (prior, current))
    old, new = (row.get("finding_point_evidence") for row in (prior, current))
    if not shared or not (old_points or new_points or old or new):
        return [], False
    same_points = old_points is not None and new_points is not None and (
        json.dumps(old_points, sort_keys=True) == json.dumps(new_points, sort_keys=True))
    old_bound, new_bound = (_has_point_evidence_binding(row) for row in (prior, current))
    if not old_bound or not new_bound:
        # 已记录的证据错位，即使两轮数组字面相同也需要复核。
        invalid = any(not bound and (evidence or "finding_point_evidence_sha256" in row)
                      for row, evidence, bound in ((prior, old, old_bound), (current, new, new_bound)))
        return [], invalid or not same_points
    if same_points:
        return [], False
    findings = shared & ((old.keys() if isinstance(old, dict) else set()) |
                         (new.keys() if isinstance(new, dict) else set()))
    unavailable = False
    changes = []
    for finding in sorted(findings):
        severity, code = finding.split(":", 1)
        before = _read_point_evidence(prior, old_points, old, finding)
        after = _read_point_evidence(current, new_points, new, finding)
        if not comparable or before is None or after is None or not _FINDING_CODE.fullmatch(code):
            unavailable = True
        elif before["count"] or after["count"]:
            changes.append({"severity": severity, "code": code, "before": before, "after": after,
                            "point_assignment": "unresolved"})
    return changes, unavailable


def _recorded_groups(row, finding):
    recorded = row.get("finding_fields")
    groups = recorded.get(finding) if isinstance(recorded, dict) else None
    if not isinstance(groups, list) or not groups:
        return None
    if any(not isinstance(group, list) or not group
           or any(not isinstance(field, str) or field not in _FINDING_FIELDS for field in group) for group in groups):
        return None
    return sorted({tuple(sorted(set(group))) for group in groups})


def _finding_field_delta(prior, current, shared):
    changes, unknown = [], False
    for finding in sorted(shared):
        severity, code = finding.split(":", 1)
        old, new = _recorded_groups(prior, finding), _recorded_groups(current, finding)
        if old is None or new is None or not _FINDING_CODE.fullmatch(code):
            unknown = True
        elif old != new:
            changes.append({"severity": severity, "code": code,
                            "before": [list(group) for group in old], "after": [list(group) for group in new]})
    return changes, unknown


def _parameter_path_original(row):
    """对齐预审行、工程结果及原输入。CSV 映射行仍使用原列名。"""
    plugins = row.get("plugins")
    if (not isinstance(plugins, (list, tuple)) or any(not isinstance(plugin, str) for plugin in plugins)
            or "scaling" in plugins or "csv_numeric_plan" in row):
        return None
    result = row.get("engineering_audit")
    if not isinstance(result, dict):
        return None
    original = result.get("original_input")
    source, audited_source = row.get("source"), result.get("source")
    if (not isinstance(original, dict) or not isinstance(row.get("case_id"), str)
            or original.get("case_id") != row["case_id"]
            or not isinstance(source, str) or not source or not isinstance(audited_source, str)):
        return None
    label = source.replace("\\", "/")
    audited = audited_source.replace("\\", "/")
    # 单文件工程记录可保留完整路径，预审行只保留能区分同名文件的末尾部分。
    if ((label != audited and not audited.endswith("/" + label))
            or re.search(r"\.csv(?::[0-9]+|#[0-9]+)?$", label, re.IGNORECASE)):
        return None
    return original


def _parameter_finding_declaration(finding, original, field):
    raw = _parameter_record(original, field)
    if raw is None:
        return False
    if finding == "REVIEW:D1_out_of_domain":
        # 只认存在可读域申报的位置，超域结论由原审计提供。
        domain = original.get("domain")
        bounds = domain.get(field) if isinstance(domain, dict) else None
        if isinstance(bounds, dict):
            bounds = bounds.get("interval")
        return (isinstance(bounds, list) and len(bounds) == 2
                and all(type(value) in (int, float) and finite_number(value) for value in bounds))
    verified = raw.get("verified", True)
    if verified is not False and verified is not None:
        return False
    conservatism = raw.get("conservatism")
    if finding == "BLOCK:V2_optimistic":
        return conservatism == "optimistic"
    return conservatism is None and bool(original.get("benchmark")) == (finding == "REVIEW:V2_benchmark_exempt")


def _recorded_parameter_paths(row, finding, evidence):
    paths = evidence.get(finding) if isinstance(evidence, dict) else None
    recorded = row.get("finding_fields")
    groups = recorded.get(finding) if isinstance(recorded, dict) else None
    original = _parameter_path_original(row)
    # 这里必须检查原始组和原始路径次数，旧字段对照的集合投影会合并重复成员。
    if (original is None or not isinstance(paths, list) or not paths or any(not isinstance(path, str) for path in paths)
            or not isinstance(groups, list) or not groups
            or any(not isinstance(group, list) or len(group) != 1 or not isinstance(group[0], str)
                   for group in groups)):
        return None
    expected = {f"params.{group[0]}" for group in groups}
    if len(expected) != len(groups) or len(paths) != len(expected) or set(paths) != expected:
        return None
    fields = {group[0] for group in groups}
    # 同一字段的独立申报若因单位拒收，历史路径和本轮生成的路径一样不可采信。
    if any(_unit_location(f"{section}.{field}", original) is not None
           for section in ("reported", "_ai_reported") for field in fields):
        return None
    checks = row["engineering_audit"].get("checks")
    for check in checks if isinstance(checks, (list, tuple)) else ():
        rejected = check.get("rejected_fields") if isinstance(check, dict) else None
        if isinstance(rejected, dict) and any(
            isinstance(reasons, list) and "conflicting_declarations" in reasons
            for field, reasons in rejected.items() if field in fields
        ):
            return None
    if any(not _parameter_finding_declaration(finding, original, field) for field in fields):
        return None
    return paths


def _finding_parameter_path_delta(prior, current, shared, comparable):
    old = prior.get("finding_parameter_paths", {})
    new = current.get("finding_parameter_paths", {})
    if not isinstance(old, dict) or not isinstance(new, dict):
        return [], bool(shared & _PARAMETER_FINDINGS)
    recorded = old.keys() | new.keys()
    changes, unknown = [], False
    for finding in sorted(shared & recorded & _PARAMETER_FINDINGS):
        before = _recorded_parameter_paths(prior, finding, old)
        after = _recorded_parameter_paths(current, finding, new)
        if not comparable or before is None or after is None:
            unknown = True
        elif set(before) != set(after):
            severity, code = finding.split(":", 1)
            changes.append({"severity": severity, "code": code, "before": before, "after": after})
    return changes, unknown


def _engineering_snapshot(row):
    """提取可比的工程状态与覆盖，保留旧报告缺失信息。"""
    result = row.get("engineering_audit")
    if not isinstance(result, dict) or not result.get("status"):
        return None
    checks = {}
    for name, item in _recorded_checks(result).items():
        if item is None:
            continue
        checks[name] = {
            k: item.get(k) for k in ("required", "applicable", "status", "executed", "reason",
                                     "applicability_reason", "missing_fields", "rejected_fields")
        }
        if isinstance(item.get("nodes"), dict):
            checks[name]["nodes"] = {
                node: {k: record.get(k) for k in ("status", "required", "declared", "reason",
                                                   "missing_fields", "rejected_fields")}
                for node, record in item["nodes"].items() if isinstance(record, dict)
            }
    return {
        "status": result["status"], "purpose": result.get("purpose"),
        "required_configuration": result.get("required_configuration"),
        "required_checks": sorted(result.get("required_checks", [])),
        "coverage": result.get("coverage"), "checks": checks,
        "evidence": result.get("evidence"),
    }


def _compare_engineering(prior, current):
    left, right = _engineering_snapshot(prior), _engineering_snapshot(current)
    if left is None or right is None:
        return {"comparison": "unknown", "before": left, "after": right, "fields": {}}
    fields = {key: [left[key], right[key]] for key in left if left[key] != right[key]}
    scope = {"purpose", "required_configuration", "required_checks"}
    kind = "scope_changed" if scope & fields.keys() else "same_scope"
    return {"comparison": kind, "before": left, "after": right, "fields": fields}


def _cooling_record(row):
    """只读已记录的 I2 证据、面积来源和冷却方式。"""
    result = row.get("engineering_audit")
    if not isinstance(result, dict):
        return {}, None
    check = _recorded_checks(result).get("I2_implied_resistance") or {}
    return check, result.get("original_input")


def _has_cooling_quantities(evidence):
    values = (evidence.get(key) for key in ("boglietti_R0_natural_KpW", "implied_h_eff_W_m2K",
                                            "multiplier_vs_natural_convection"))
    return all(type(value) is int or type(value) is float and isfinite(value) for value in values)


def _cooling_review(prior, current):
    old, original = _cooling_record(prior)
    old_evidence = old.get("evidence")
    if not isinstance(original, dict) or not isinstance(old_evidence, dict) or not _has_cooling_quantities(old_evidence):
        return "evidence_unknown"

    check, document = _cooling_record(current)
    if check.get("executed") is False:
        return "not_executed"
    evidence = check.get("evidence")
    if check.get("executed") is not True or not isinstance(document, dict) or not isinstance(evidence, dict):
        return "evidence_unknown"
    params, meta = document.get("params"), document.get("meta", {})
    if not isinstance(params, dict) or not isinstance(meta, dict):
        return "evidence_unknown"
    if not _has_cooling_quantities(evidence):
        area = params.get("A_case")
        if isinstance(area, dict):
            area = area.get("value")
        return "area_missing" if area is None and meta.get("A_case") is None else "quantitative_evidence_missing"
    cooling = meta.get("cooling_type")
    if cooling is None or isinstance(cooling, str) and not cooling.strip():
        return "cooling_type_missing"
    if str(cooling).strip().lower() not in COOLING_MULTIPLIER_REF:
        return "cooling_type_invalid"
    return "checked"


def compare_reports(before, after):
    """按两轮均唯一的 ID 比较，保留缺席、重复、批次失败和版本信息。"""
    from .execution_archive import EXECUTION_ARCHIVE_FIELD, review_execution_conflicts

    old = _group(before["rows"])
    new = _group(after["rows"])
    old_failed, new_failed = failure_ids(before), failure_ids(after)
    duplicate = duplicate_ids(before["rows"], old_failed) | duplicate_ids(after["rows"], new_failed)
    failed = (old_failed.keys() | new_failed.keys()) - duplicate
    shared = (old.keys() & new.keys()) - duplicate
    old_trace = {item["case_id"]: item for item in before.get("trace", [])}
    new_trace = {item["case_id"]: item for item in after.get("trace", [])}
    input_changed, input_unknown, evidence_changed = [], [], []
    changes, engineering_unknown, scope_changed, finding_fields_unknown = [], [], [], []
    projection_notes, archive_warnings = [], []
    execution_conflicts = []
    finding_point_evidence_unknown, finding_unit_sources_unknown, finding_parameter_paths_unknown = [], [], []
    same_version = bool(before.get("versions")) and before["versions"] == after["versions"]
    for key in sorted(shared):
        previous, latest = old_trace.get(key), new_trace.get(key)
        if not previous or not latest or previous["case_hash_version"] != latest["case_hash_version"]:
            input_unknown.append(key)
        else:
            if previous["case_hash"] != latest["case_hash"]:
                input_changed.append(key)
            if _evidence(previous) != _evidence(latest):
                evidence_changed.append(key)
        prior, current = old[key][0], new[key][0]
        # 精简行只传递已记录的警告，缺少警告时无法复核原热凭据。
        before_warning = prior.get("archive_warning")
        after_warning = current.get("archive_warning")
        if before_warning or after_warning:
            archive_warnings.append({"case_id": key, "before": before_warning, "after": after_warning})
        before_execution, after_execution = (review_execution_conflicts(row) for row in (prior, current))
        if before_execution or after_execution:
            execution_conflicts.append({"case_id": key, "before": before_execution, "after": after_execution})
            # 直接校验的新增异常可以随原状态展示。凭据冲突期间不作撤销或覆盖变化。
            added = {item for item in _findings(current) - _findings(prior)
                     if item.partition(":")[2].startswith(("V1_", "V2_", "V3_", "V5_", "V6_", "P0_", "P1_", "P2_"))}
            if added:
                _, _, _, _, unknown, fingerprint_gaps = _finding_projection(prior, current, previous, latest)
                fingerprints, fingerprints_unknown = _comparable_fingerprints(prior, current, fingerprint_gaps)
                added_codes = {item.partition(":")[2] for item in added}
                added_fingerprints = ([entry for entry in fingerprints[1] if entry.partition("[")[0] in added_codes]
                                      if fingerprints is not None else [])
                fields = {"fingerprints": [[], added_fingerprints]} if added_fingerprints else {}
                statuses = [result.get("status") if isinstance(result, dict) else None
                            for result in (prior.get("engineering_audit"), current.get("engineering_audit"))]
                before_state, after_state = ({"status": status} if isinstance(status, str) and status else None
                                             for status in statuses)
                changes.append({"case_id": key, "before": prior["status"], "after": current["status"],
                                "fields": fields, "engineering": {"comparison": "unknown", "before": before_state,
                                                                  "after": after_state, "fields": {}},
                                "findings_removed": [], "findings_added": sorted(added),
                                "checks_added": [], "checks_lost": []})
                if unknown or fingerprints_unknown:
                    projection_notes.append({"case_id": key, "before_recovered": [], "after_recovered": [],
                                             "findings_unknown": sorted(unknown),
                                             "fingerprints_unknown": sorted(fingerprints_unknown)})
            continue
        prior_codes, current_codes, recovered_before, recovered_after, unknown, fingerprint_gaps = _finding_projection(
            prior, current, previous, latest)
        checks_known = "checks_run" in prior and "checks_run" in current
        prior_checks = set(prior["checks_run"]) if checks_known else set()
        current_checks = set(current["checks_run"]) if checks_known else set()
        delta = {
            "findings_removed": sorted(item for item in prior_codes - current_codes if item.partition(":")[2] not in unknown),
            "findings_added": sorted(item for item in current_codes - prior_codes if item.partition(":")[2] not in unknown),
            "checks_added": sorted(current_checks - prior_checks),
            "checks_lost": sorted(prior_checks - current_checks),
        }
        cooling = {}
        if _COOLING_FINDING in delta["findings_removed"]:
            cooling["cooling_review"] = _cooling_review(prior, current)
        elif (_COOLING_CODE in unknown and _COOLING_CODE in prior["review_codes"]
              and _COOLING_FINDING not in current_codes):
            cooling_state = _cooling_review(prior, current)
            if cooling_state != "checked":
                cooling["cooling_review"] = cooling_state
        changed = [field for field in ("status", "tier", "class") if prior[field] != current[field]]
        left, right = prior.get("plugins"), current.get("plugins")
        if (all(isinstance(items, (list, tuple)) and all(isinstance(item, str) for item in items)
                for items in (left, right)) and sorted(left) != sorted(right)):
            changed.append("plugins")
        fingerprints, fingerprints_unknown = _comparable_fingerprints(prior, current, fingerprint_gaps)
        fingerprint_changed = fingerprints is not None and sorted(fingerprints[0]) != sorted(fingerprints[1])
        if recovered_before or recovered_after or unknown or fingerprints_unknown:
            projection_notes.append({"case_id": key, "before_recovered": sorted(recovered_before),
                                     "after_recovered": sorted(recovered_after), "findings_unknown": sorted(unknown),
                                     "fingerprints_unknown": sorted(fingerprints_unknown)})
        engineering = _compare_engineering(prior, current)
        if engineering["comparison"] == "unknown":
            engineering_unknown.append(key)
        if engineering["comparison"] == "scope_changed":
            scope_changed.append(key)
        common_findings = prior_codes & current_codes
        comparable = same_version and engineering["comparison"] == "same_scope"
        point_changes, point_unavailable = _finding_point_delta(prior, current, common_findings, comparable)
        if point_unavailable:
            finding_point_evidence_unknown.append(key)
        if point_changes:
            delta["finding_point_changes"] = point_changes
        unit_changes, unit_unavailable = _finding_unit_source_delta(prior, current, common_findings, comparable)
        if unit_unavailable:
            finding_unit_sources_unknown.append(key)
        if unit_changes:
            delta["finding_unit_source_changes"] = unit_changes
        path_changes, paths_unavailable = _finding_parameter_path_delta(prior, current, common_findings, comparable)
        if paths_unavailable:
            finding_parameter_paths_unknown.append(key)
        if path_changes:
            delta["finding_parameter_path_changes"] = path_changes
        field_changes, unavailable = [], bool(common_findings)
        if comparable:
            field_changes, unavailable = _finding_field_delta(prior, current, common_findings)
        if unavailable:
            finding_fields_unknown.append(key)
        availability_changed = (engineering["before"] is None) != (engineering["after"] is None)
        fields = {field: [prior[field], current[field]] for field in changed}
        if fingerprint_changed:
            fields["fingerprints"] = fingerprints
        if (not fields and not any(delta.values()) and not engineering["fields"]
                and not availability_changed and not field_changes and not cooling):
            continue
        if field_changes:
            delta["finding_field_changes"] = field_changes
        changes.append({"case_id": key, "before": prior["status"], "after": current["status"],
                        "fields": fields,
                        "engineering": engineering, **delta, **cooling})
    return {
        "added": sorted(new.keys() - old.keys() - duplicate - failed),
        "absent": sorted(old.keys() - new.keys() - duplicate - failed),
        "ambiguous": sorted(duplicate),
        "failed_ids": sorted(failed),
        "input_changed": input_changed,
        "input_unknown": input_unknown,
        "evidence_changed": evidence_changed,
        "engineering_unknown": engineering_unknown,
        "engineering_scope_changed": scope_changed,
        **({"finding_projection": projection_notes} if projection_notes else {}),
        **({"archive_warnings": archive_warnings} if archive_warnings else {}),
        **({EXECUTION_ARCHIVE_FIELD: execution_conflicts} if execution_conflicts else {}),
        **({"finding_fields_unknown": finding_fields_unknown} if finding_fields_unknown else {}),
        **({"finding_point_evidence_unknown": finding_point_evidence_unknown} if finding_point_evidence_unknown else {}),
        **({"finding_unit_sources_unknown": finding_unit_sources_unknown} if finding_unit_sources_unknown else {}),
        **({"finding_parameter_paths_unknown": finding_parameter_paths_unknown} if finding_parameter_paths_unknown else {}),
        "unchanged_count": len(shared - {item["case_id"] for item in (*changes, *execution_conflicts)}),
        "changes": changes,
        "partial": bool(before.get("failures") or after.get("failures")),
        "unidentified_failures": {
            "reference": _unidentified_count(before, old_failed),
            "current": _unidentified_count(after, new_failed),
        },
        "reference_report_id": before.get("report_id"),
        "reference_version": before.get("versions"),
        "current_version": after["versions"],
    }


def _evidence(entry):
    return [(item["name"], item["expected"], item["actual"], item["ok"]) for item in entry["sources"]]


def comparison_lines(summary):
    if summary.get("reference_report_id"):
        yield f"参照报告编号 {summary['reference_report_id']}"
    overview = (f"已配对案例的已知审计结果 · 未见变化 {summary['unchanged_count']} 案，"
                f"记录到变化 {len(summary['changes'])} 案")
    unknown_fields = summary.get("finding_fields_unknown")
    if unknown_fields:
        overview += f"（仅比较已知项，另有 {len(unknown_fields)} 案字段归属待核，可能与变化案例重叠）"
    archive_warnings = summary.get("archive_warnings") or []
    if archive_warnings:
        overview += f"（另有 {len(archive_warnings)} 案存档热证据待核）"
    yield overview + "。审计输入与来源证据另列。"
    if archive_warnings:
        yield "精简预审行只保留已记录的警告。未记录警告的一轮也需看原报告才能核对热凭据。"
        for warning in archive_warnings:
            rounds = "、".join(label for field, label in (("before", "基准轮"), ("after", "本轮"))
                              if warning.get(field) == INVALID_THERMAL_EQUILIBRIUM)
            yield (f"{warning['case_id']} · {rounds}记录热证据警告（{INVALID_THERMAL_EQUILIBRIUM}）"
                   " · 暂缓送审，核对原报告")
    if summary.get("engineering_unknown"):
        yield "工程状态未知 · " + "、".join(summary["engineering_unknown"])
    from .execution_archive import EXECUTION_ARCHIVE_FIELD, EXECUTION_HOLD

    for conflict in summary.get(EXECUTION_ARCHIVE_FIELD, ()):
        yield f"{conflict['case_id']} · 执行凭据冲突 · {EXECUTION_HOLD}"
    if unknown_fields:
        yield "同一原因的字段归属无法核对 · " + "、".join(unknown_fields)
    if summary.get("finding_point_evidence_unknown"):
        yield "同一原因的工况位置证据不足 · " + "、".join(summary["finding_point_evidence_unknown"])
    if summary.get("finding_unit_sources_unknown"):
        yield "单位问题的申报位置证据不足 · " + "、".join(summary["finding_unit_sources_unknown"])
    if summary.get("finding_parameter_paths_unknown"):
        yield "原参数回查位置无法核对 · " + "、".join(summary["finding_parameter_paths_unknown"])
    if summary.get("engineering_scope_changed"):
        yield "用途或必审配置有变化，工程结论的可比性受限。请按同一配置重跑以判断设计变化。"
    unidentified = summary.get("unidentified_failures") or {}
    reference_count = unidentified.get("reference", 0)
    current_count = unidentified.get("current", 0)
    if reference_count or current_count:
        if reference_count and current_count:
            rounds = "两轮"
        else:
            rounds = "基准轮" if reference_count else "本轮"
        yield (f"无法核对编号的失败记录，基准轮 {reference_count} 条，本轮 {current_count} 条。"
               "同名配对未充分核实，不能把本轮未触发视为异常已解决。"
               f"请用原表重跑{rounds}或人工核对两轮记录。")
    elif summary["partial"]:
        yield "有候选读取或审计失败，请核对两轮失败清单后再判断缺席原因。"
    if not summary["reference_version"]:
        yield "参照报告缺少版本记录，需另行核实判据与分级配置。"
    elif summary["reference_version"] != summary["current_version"]:
        yield "代码、约束或分级配置有变化，请用同一版本复核两批输入。"
    for field, label in (("input_changed", "审计输入变化"), ("evidence_changed", "证据变化"),
                         ("input_unknown", "输入无法核对"), ("failed_ids", "读取或审计失败，无法核对"),
                         ("added", "新增"),
                         ("absent", "本轮缺席"), ("ambiguous", "ID 重复，无法逐例匹配")):
        if summary.get(field):
            yield label + " · " + "、".join(summary[field])
            if field == "evidence_changed":
                yield "证据变化表示来源核验记录有变化。文件内容是否变化，请核对两轮实际 SHA-256。"
    for note in summary.get("finding_projection", []):
        for field, label in (("before_recovered", "基准轮按原工程记录核对原因"),
                             ("after_recovered", "本轮按原工程记录核对原因"),
                             ("findings_unknown", "部分原因证据不足，变化未知"),
                             ("fingerprints_unknown", "部分指纹证据不足，变化未知")):
            if note[field]:
                yield f"{note['case_id']} · {label} · " + "、".join(note[field])
    for row in summary["changes"]:
        engineering = row.get("engineering")
        if engineering:
            before = (engineering["before"] or {}).get("status", "未知")
            after = (engineering["after"] or {}).get("status", "未知")
            yield f"{row['case_id']} · 工程状态 {before} → {after}"
            if engineering["comparison"] == "scope_changed":
                yield "  用途或必审配置变化，工程状态变化不能用于推断设计改善。"
            for key in ("purpose", "required_configuration", "required_checks"):
                if key in engineering["fields"]:
                    left, right = engineering["fields"][key]
                    yield f"  {key} · {left} → {right}"
            for key, label in (("coverage", "覆盖"), ("checks", "判据、节点或停审原因"),
                               ("evidence", "证据完整度")):
                if key in engineering["fields"]:
                    yield f"  工程{label}有变化"
        yield f"{row['case_id']} · 旧版兼容状态 {row['before']} → {row['after']}"
        for name, pair in row["fields"].items():
            if name != "status":
                yield f"  {name} · {pair[0]} → {pair[1]}"
        for field, label in (("checks_lost", "本轮未审"), ("checks_added", "新增检查"),
                             ("findings_added", "新增原因"), ("findings_removed", "本轮未触发")):
            if row[field]:
                yield f"  {label} · " + "、".join(row[field])
        for item in row.get("finding_point_changes", []):
            before, after = (f"{item[side]['count']} 处（{'、'.join(item[side]['positions']) or '无'}）"
                             for side in ("before", "after"))
            yield f"  同一原因的工况位置与数量 · {item['severity']}:{item['code']} · 原轮 {before} → 本轮 {after} · 工况归属待核"
        for item in row.get("finding_unit_source_changes", []):
            before, after = (f"{item[side]['count']} 处（{'、'.join(item[side]['positions']) or '无'}）"
                             for side in ("before", "after"))
            yield f"  同一单位问题的申报位置与数量 · 原轮 {before} → 本轮 {after} · 仅统计固定字段，工况点另计"
        for item in row.get("finding_field_changes", []):
            before, after = ("；".join("、".join(group) for group in item[side])
                             for side in ("before", "after"))
            yield f"  同一原因涉及字段变化 · {item['severity']}:{item['code']} · {before} → {after}"
        for item in row.get("finding_parameter_path_changes", []):
            before, after = ("、".join(item[side]) for side in ("before", "after"))
            yield f"  同一原因的原参数回查位置 · {item['severity']}:{item['code']} · {before} → {after}"
        if cooling := _COOLING_TEXT.get(row.get("cooling_review")):
            yield f"  I2 冷却量级 · {cooling}"
        if row["checks_lost"] and row["findings_removed"]:
            yield "  审查覆盖减少，请补齐缺项后确认原问题是否解决。"

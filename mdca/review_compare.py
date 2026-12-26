"""以唯一候选 ID 对照两批预审报告。"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from hashlib import sha256
from math import isfinite
from pathlib import Path

from .audit_core import LIMIT_UNITS, META_UNITS, OPTIONAL, POINT_UNITS, REPORTED_UNITS, REQUIRED_A, TOPOLOGY_UNITS, _norm_unit
from .inverter import COOLING_MULTIPLIER_REF
from .schema import CASE_ID_RE


_FINDING_CODE = re.compile(r"[A-Z][A-Z0-9]*_[A-Za-z0-9_]{1,63}")
_POINT_PATH = re.compile(r"operating_points\[(0|[1-9][0-9]{0,8})\]\.([A-Za-z][A-Za-z0-9_]*)")
_FINDING_FIELDS = frozenset((*REQUIRED_A, *OPTIONAL, *REPORTED_UNITS, *POINT_UNITS, *TOPOLOGY_UNITS))
_UNIT_FINDING = "BLOCK:V1_unit"
_UNIT_FIELDS = {"params": {**REQUIRED_A, **OPTIONAL}, "reported": REPORTED_UNITS,
                "_ai_reported": REPORTED_UNITS, "meta": META_UNITS, "limits": LIMIT_UNITS}
_COOLING_FINDING = "REVIEW:I2_cooling_regime_mismatch"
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


def read_reference(path):
    report = json.loads(path.read_text(encoding="utf-8-sig"))
    if (not isinstance(report, dict) or report.get("generated_by") != "review.py"
            or report.get("schema") != "1.0" or not isinstance(report.get("rows"), list)
            or not report["rows"]):
        raise ValueError("请提供有候选记录的 MDCA review.json 1.0")
    for index, row in enumerate(report["rows"]):
        if not isinstance(row, dict):
            raise ValueError(f"参照报告 rows[{index}] 应为对象")
        for key in ("case_id", "status", "tier", "class"):
            if not isinstance(row.get(key), str) or not row[key].strip():
                raise ValueError(f"参照报告 rows[{index}].{key} 缺失或无效")
        for key in ("block_codes", "review_codes", "checks_run", "plugins", "fingerprints"):
            if not isinstance(row.get(key), list) or not all(isinstance(v, str) for v in row[key]):
                raise ValueError(f"参照报告 rows[{index}].{key} 应为文本列表")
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
        grouped[row["case_id"]].append(row)
    return grouped


def _findings(row):
    return {f"BLOCK:{code}" for code in row["block_codes"]} | {
        f"REVIEW:{code}" for code in row["review_codes"]}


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


def _engineering_snapshot(row):
    """提取可比的工程状态与覆盖，保留旧报告缺失信息。"""
    result = row.get("engineering_audit")
    if not isinstance(result, dict) or not result.get("status"):
        return None
    checks = {}
    for item in result.get("checks", []):
        checks[item["check"]] = {
            k: item.get(k) for k in ("required", "applicable", "status", "executed", "reason",
                                     "applicability_reason", "missing_fields", "rejected_fields")
        }
        if "nodes" in item:
            checks[item["check"]]["nodes"] = {
                node: {k: record.get(k) for k in ("status", "required", "declared", "reason",
                                                   "missing_fields", "rejected_fields")}
                for node, record in item["nodes"].items()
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
    checks = result.get("checks") or []
    check = next((item for item in checks if item.get("check") == "I2_implied_resistance"), {})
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
    finding_point_evidence_unknown, finding_unit_sources_unknown = [], []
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
        prior_codes, current_codes = _findings(prior), _findings(current)
        prior_checks, current_checks = set(prior["checks_run"]), set(current["checks_run"])
        delta = {
            "findings_removed": sorted(prior_codes - current_codes),
            "findings_added": sorted(current_codes - prior_codes),
            "checks_added": sorted(current_checks - prior_checks),
            "checks_lost": sorted(prior_checks - current_checks),
        }
        cooling = ({"cooling_review": _cooling_review(prior, current)}
                   if _COOLING_FINDING in delta["findings_removed"] else {})
        changed = [field for field in ("status", "tier", "class") if prior[field] != current[field]]
        for field in ("plugins", "fingerprints"):
            if sorted(prior[field]) != sorted(current[field]):
                changed.append(field)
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
        field_changes, unavailable = [], bool(common_findings)
        if comparable:
            field_changes, unavailable = _finding_field_delta(prior, current, common_findings)
        if unavailable:
            finding_fields_unknown.append(key)
        availability_changed = (engineering["before"] is None) != (engineering["after"] is None)
        if not changed and not any(delta.values()) and not engineering["fields"] and not availability_changed and not field_changes:
            continue
        if field_changes:
            delta["finding_field_changes"] = field_changes
        changes.append({"case_id": key, "before": prior["status"], "after": current["status"],
                        "fields": {field: [prior[field], current[field]] for field in changed},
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
        **({"finding_fields_unknown": finding_fields_unknown} if finding_fields_unknown else {}),
        **({"finding_point_evidence_unknown": finding_point_evidence_unknown} if finding_point_evidence_unknown else {}),
        **({"finding_unit_sources_unknown": finding_unit_sources_unknown} if finding_unit_sources_unknown else {}),
        "unchanged_count": len(shared) - len(changes),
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
    yield overview + "。审计输入与来源证据另列。"
    if summary.get("engineering_unknown"):
        yield "工程状态未知 · " + "、".join(summary["engineering_unknown"])
    if unknown_fields:
        yield "同一原因的字段归属无法核对 · " + "、".join(unknown_fields)
    if summary.get("finding_point_evidence_unknown"):
        yield "同一原因的工况位置证据不足 · " + "、".join(summary["finding_point_evidence_unknown"])
    if summary.get("finding_unit_sources_unknown"):
        yield "单位问题的申报位置证据不足 · " + "、".join(summary["finding_unit_sources_unknown"])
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
        if cooling := _COOLING_TEXT.get(row.get("cooling_review")):
            yield f"  I2 冷却量级 · {cooling}"
        if row["checks_lost"] and row["findings_removed"]:
            yield "  审查覆盖减少，请补齐缺项后确认原问题是否解决。"

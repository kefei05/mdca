"""以唯一候选 ID 对照两批预审报告。"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path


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


def _group(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["case_id"]].append(row)
    return grouped


def _findings(row):
    return {f"BLOCK:{code}" for code in row["block_codes"]} | {
        f"REVIEW:{code}" for code in row["review_codes"]}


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


def compare_reports(before, after):
    """按两轮均唯一的 ID 比较，保留缺席、重复、批次失败和版本信息。"""
    old = _group(before["rows"])
    new = _group(after["rows"])
    duplicate = {key for group in (old, new) for key, rows in group.items() if len(rows) > 1}
    shared = (old.keys() & new.keys()) - duplicate
    old_trace = {item["case_id"]: item for item in before.get("trace", [])}
    new_trace = {item["case_id"]: item for item in after.get("trace", [])}
    input_changed, input_unknown, evidence_changed = [], [], []
    changes, engineering_unknown, scope_changed = [], [], []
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
        changed = [field for field in ("status", "tier", "class") if prior[field] != current[field]]
        for field in ("plugins", "fingerprints"):
            if sorted(prior[field]) != sorted(current[field]):
                changed.append(field)
        engineering = _compare_engineering(prior, current)
        if engineering["comparison"] == "unknown":
            engineering_unknown.append(key)
        if engineering["comparison"] == "scope_changed":
            scope_changed.append(key)
        availability_changed = (engineering["before"] is None) != (engineering["after"] is None)
        if not changed and not any(delta.values()) and not engineering["fields"] and not availability_changed:
            continue
        changes.append({"case_id": key, "before": prior["status"], "after": current["status"],
                        "fields": {field: [prior[field], current[field]] for field in changed},
                        "engineering": engineering, **delta})
    return {
        "added": sorted(new.keys() - old.keys() - duplicate),
        "absent": sorted(old.keys() - new.keys() - duplicate),
        "ambiguous": sorted(duplicate),
        "input_changed": input_changed,
        "input_unknown": input_unknown,
        "evidence_changed": evidence_changed,
        "engineering_unknown": engineering_unknown,
        "engineering_scope_changed": scope_changed,
        "unchanged_count": len(shared) - len(changes),
        "changes": changes,
        "partial": bool(before.get("failures") or after.get("failures")),
        "reference_report_id": before.get("report_id"),
        "reference_version": before.get("versions"),
        "current_version": after["versions"],
    }


def _evidence(entry):
    return [(item["name"], item["expected"], item["actual"], item["ok"]) for item in entry["sources"]]


def comparison_lines(summary):
    if summary.get("reference_report_id"):
        yield f"参照报告编号 {summary['reference_report_id']}"
    yield f"两轮已知记录相同 {summary['unchanged_count']} 条，有变化 {len(summary['changes'])} 条"
    if summary.get("engineering_unknown"):
        yield "工程状态未知 · " + "、".join(summary["engineering_unknown"])
    if summary.get("engineering_scope_changed"):
        yield "用途或必审配置有变化，工程结论的可比性受限。请按同一配置重跑以判断设计变化。"
    if summary["partial"]:
        yield "有候选读取或审计失败，请核对两轮失败清单后再判断缺席原因。"
    if not summary["reference_version"]:
        yield "参照报告缺少版本记录，需另行核实判据与分级配置。"
    elif summary["reference_version"] != summary["current_version"]:
        yield "代码、约束或分级配置有变化，请用同一版本复核两批输入。"
    for field, label in (("input_changed", "审计输入变化"), ("evidence_changed", "证据变化"),
                         ("input_unknown", "输入无法核对"), ("added", "新增"),
                         ("absent", "本轮缺席"), ("ambiguous", "ID 重复，无法逐例匹配")):
        if summary[field]:
            yield label + " · " + "、".join(summary[field])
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
        if row["checks_lost"] and row["findings_removed"]:
            yield "  审查覆盖减少，请补齐缺项后确认原问题是否解决。"

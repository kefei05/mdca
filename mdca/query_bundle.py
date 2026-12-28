"""聚合已有审计报告与只读查询证据。"""
from __future__ import annotations

from pathlib import Path

from .audit_result import read_audit_cases, read_report_json
from .case_io import _check_json_values
from .execution_archive import EXECUTION_ARCHIVE_FIELD
from .locate import THERMAL_LEGACY, _archive_queries, select_case


def _object(value, field):
    if not isinstance(value, dict):
        raise ValueError(f"{field} 必须是对象")
    return value


def _array(value, field):
    if not isinstance(value, list):
        raise ValueError(f"{field} 必须是数组")
    return value


def _check_code(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("判据标识必须是非空字符串")
    return value


def _check_codes(entry):
    """按报告原顺序收集已知判据。旧报告只使用实际留存的清单和明细。"""
    report = entry["report"]
    engineering = entry["engineering_audit"]
    if engineering is not None:
        _object(engineering, "engineering_audit")
        records = _array(engineering.get("checks", []), "engineering_audit.checks")
        current = [_check_code(_object(row, "engineering_audit.checks 条目").get("check"))
                   for row in records]
        if len(current) != len(set(current)):
            raise ValueError("engineering_audit.checks 的判据标识重复")
    else:
        current = []

    consistency = _object(report.get("consistency", {}), "consistency")
    validation = _object(report.get("validation", {}), "validation")
    for name, section in (("validation", validation), ("consistency", consistency)):
        for finding in _array(section.get("issues", []), f"{name}.issues"):
            _check_code(_object(finding, f"{name}.issues 条目").get("code"))
    for record in _array(report.get("candidate_evidence", []), "candidate_evidence"):
        _object(record, "candidate_evidence 条目")
    coverage = _object(consistency.get("coverage", {}), "consistency.coverage")
    ran = _array(consistency.get("checks_run", coverage.get("audited", [])), "checks_run")
    skipped = _array(coverage.get("skipped", []), "coverage.skipped")
    em = _object(consistency.get("electromagnetic", {}), "consistency.electromagnetic")
    thermal = _object(consistency.get("thermal_single", {}), "consistency.thermal_single")
    # 旧说明查询只将报告明确列为已执行的量作为有效比较证据。
    legacy = [*ran, *(_object(row, "coverage.skipped 条目").get("check") for row in skipped), *em,
              *(code for code, key in THERMAL_LEGACY.items() if thermal.get(key) is not None)]
    return list(dict.fromkeys(_check_code(code) for code in [*current, *legacy]))


def _validate_sequences(document, entries, failures):
    """一个已知输入序号只能归属一个结果；旧报告缺省序号保持未知。"""
    summary = _object(document.get("batch_summary", {}), "batch_summary")
    total = summary.get("input_records")
    if total is not None and (type(total) is not int or total < 0):
        raise ValueError("输入序号上界 batch_summary.input_records 必须是非负整数")

    positions = []
    for entry in entries:
        report = entry["report"]
        name = report.get("case_id")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("审计报告缺少有效的 case_id")
        positions.append((name, report.get("input_sequence")))
    for failure in failures:
        record = _object(failure, "failures 条目")
        positions.append((str(record.get("source") or "失败记录"), record.get("sequence")))

    seen = {}
    for name, number in positions:
        if number is None:
            continue
        if type(number) is not int or number < 1:
            raise ValueError(f"{name} 的输入序号必须是正整数")
        if total is not None and number > total:
            raise ValueError(f"{name} 的输入序号 {number} 超出批次输入记录数 {total}")
        if number in seen:
            raise ValueError(f"输入序号 {number} 重复 · {seen[number]} / {name}")
        seen[number] = name


def build_query_bundle(document, *, case_id=None, sequence=None):
    """聚合已解析的审计报告。无筛选时保留原批次顺序和失败记录。"""
    _check_json_values(document)
    entries = list(read_audit_cases(document))
    failures = _array(document.get("failures", []), "failures")
    _validate_sequences(document, entries, failures)

    selected = [select_case(entries, case_id, sequence)] if case_id is not None or sequence is not None else entries
    cases = []
    for entry in selected:
        location, explanations = _archive_queries(entry, _check_codes(entry))
        cases.append({
            "case_id": location["case_id"],
            "input_sequence": location["input_sequence"],
            "case_hash": location["case_hash"],
            "report": entry["report"],
            **({EXECUTION_ARCHIVE_FIELD: location[EXECUTION_ARCHIVE_FIELD]} if EXECUTION_ARCHIVE_FIELD in location else {}),
            "locate": location,
            "explain": explanations,
        })
    return {"kind": "mdca.query-bundle", "version": "1.0", "cases": cases, "failures": failures}


def load_query_bundle(path, *, case_id=None, sequence=None):
    """从显式路径读取一次报告。本函数无需打开报告中的来源文件。"""
    document = read_report_json(Path(path))
    return build_query_bundle(document, case_id=case_id, sequence=sequence)

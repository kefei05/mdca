"""Motor-CAD 原生 CSV 的离线预览和结果来源声明。"""

import argparse
import csv
import io
import json
import re
from hashlib import sha256
from pathlib import Path

from .motorcad_mapping import _has_declared_value


ORIGIN_FIELDS = ("result_origin", "recalculation_run_id", "recalculation_evidence_ref")
_THERMAL_SECTIONS = {
    "Node Temperatures": ("node_number", "node_name", "value", "unit"),
    "Node to Node Thermal Resistances": (
        "from_node_number", "from_node_name", "to_node_number", "to_node_name", "value", "unit",
    ),
    "Node to Node Heat Flow": (
        "from_node_number", "from_node_name", "to_node_number", "to_node_name", "value", "unit",
    ),
}

_RESULT_SIGNATURES = {
    "SteadyState": ("温度", frozenset(_THERMAL_SECTIONS)),
    "EMagnetic": ("驱动", frozenset(("电磁", "矢量图", "等效电路"))),
}


def describe_result_origin(declarations):
    """记录声明和补件，来源声明及证据引用本身不授予审计资格。"""
    declared = declarations.get("result_origin", "")
    run_id = _has_declared_value(declarations.get("recalculation_run_id", ""))
    evidence_ref = _has_declared_value(declarations.get("recalculation_evidence_ref", ""))
    reasons = []
    missing = []
    if declared not in ("", "unknown", "existing_solution", "export_recalculation"):
        reasons.append("result_origin_invalid")
        missing.append("valid_result_origin")
    if declared == "export_recalculation" or evidence_ref:
        status = "export_recalculation"
        reasons.append("export_recalculation_isolated")
        if declared == "existing_solution":
            reasons.append("result_origin_conflict")
            missing.append("result_origin_conflict_resolution")
        if not run_id:
            missing.append("recalculation_run_id")
        if not evidence_ref:
            missing.append("recalculation_evidence_ref")
    elif run_id:
        status = "unknown"
        reasons.append("recalculation_unconfirmed")
        missing.append("recalculation_evidence_ref")
    elif declared == "existing_solution":
        status = "existing_solution_declared"
        reasons.append("existing_solution_unverified")
        missing.append("existing_solution_evidence")
    else:
        status = "unknown"
        reasons.append("result_origin_unknown")
        missing.append("result_origin_evidence")
    return {
        "status": status,
        "declarations": dict(declarations),
        "reasons": reasons,
        "missing": missing,
        "recalculation_record_complete": status == "export_recalculation" and not missing,
    }


class NativeCSVHashMismatch(ValueError):
    """原生 CSV 的字节摘要与声明不一致。"""


def preview_native_csv(path, *, expected_sha256, result_type, result_origin="unknown",
                       recalculation_run_id="", recalculation_evidence_ref=""):
    """按字节摘要读取现有分号 CSV，返回带物理行、列位置的原始记录。"""
    try:
        raw = Path(path).read_bytes()
    except (OSError, ValueError, TypeError):
        raise ValueError("无法读取 Motor-CAD 原生 CSV") from None
    return preview_native_csv_bytes(
        raw, expected_sha256=expected_sha256, result_type=result_type, result_origin=result_origin,
        recalculation_run_id=recalculation_run_id, recalculation_evidence_ref=recalculation_evidence_ref,
    )


def preview_native_csv_bytes(raw, *, expected_sha256, result_type, result_origin="unknown",
                             recalculation_run_id="", recalculation_evidence_ref=""):
    """直接预览原生 CSV 字节，解析期间不接触文件或 Motor-CAD。"""
    if result_type not in ("SteadyState", "EMagnetic"):
        raise ValueError("不支持的 Motor-CAD 原生 CSV 类型")
    if not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha256):
        raise ValueError("需要原生 CSV 的 SHA-256 摘要")
    declarations = dict(zip(ORIGIN_FIELDS, (result_origin, recalculation_run_id, recalculation_evidence_ref)))
    if any(type(value) is not str for value in declarations.values()):
        raise ValueError("结果来源声明必须为字符串")
    digest = sha256(raw).hexdigest()
    if digest != expected_sha256.lower():
        raise NativeCSVHashMismatch("Motor-CAD 原生 CSV 的 SHA-256 摘要不符")
    try:
        content = raw.decode("utf-8-sig")
        if "\ufeff" in content:
            raise ValueError("Motor-CAD CSV 包含内部 BOM")
        rows = _read_rows(content, result_type)
    except UnicodeDecodeError:
        raise ValueError("Motor-CAD 原生 CSV 不是 UTF-8") from None
    except csv.Error:
        raise ValueError("Motor-CAD 原生 CSV 的引号或列结构无效") from None
    return {"result_type": result_type, "sha256": digest, "rows": rows,
            "result_origin": describe_result_origin(declarations)}


def _result_table_restart_line(rows, result_type, *, same_type_only=False):
    """定位首表签名齐备或已有非空数据后出现的首区块，行号从 1 起。"""
    first, required = _RESULT_SIGNATURES[result_type]
    starts = {label for label, _ in _RESULT_SIGNATURES.values()}
    seen = set()
    seen_data = False
    for row in rows:
        is_section = row["kind"] == "section"
        if same_type_only:
            # 原生预览仍按签名和精确区名识别完整同类双表。
            if is_section and row["section"] == first and required <= seen:
                return row["line"]
        else:
            # 空填充首区块是标记，本身不算已有数据。此处只判非空，不判数值有效性。
            cells = row["cells"]
            marker = cells and cells[0].strip() in starts and not any(cell.strip() for cell in cells[1:])
            if marker and (seen_data or required <= seen):
                return row["line"]
            if not seen_data and row["kind"] == "data" and not marker and any(cell.strip() for cell in cells):
                seen_data = True
        if is_section:
            seen.add(row["section"])
    return None


_EM_SECTIONS = {"驱动", "电磁", "矢量图", "等效电路", "损耗", "绕组"}


def _em_scoped_rows(rows):
    """给计算端标记电磁字段所属的物理分区与歧义，不修改原生预览。"""
    restart = _result_table_restart_line(rows, "EMagnetic")
    first, _ = _RESULT_SIGNATURES["EMagnetic"]
    seen = set()
    active = None
    ambiguous = populated = False
    for row in rows:
        cells = row["cells"]
        title = cells[0].strip() if cells else ""
        restarted = restart is not None and row["line"] >= restart
        if title in _EM_SECTIONS and not any(cell.strip() for cell in cells[1:]):
            exact = cells == [title]
            if title == first and not restarted and not exact:
                # 首批数据前的空驱动标记不赋予取数资格，仍保留预览的分区归属。
                if row["kind"] == "section":
                    active = None
                continue
            # 首区块由全表重启门控；其他同名段在已填数据或离开后重新出现时隔离。
            continuation = active == title and not (ambiguous or populated)
            ambiguous = not exact or title != first and title in seen and not continuation
            if exact:
                seen.add(title)
            active = title
            section_line = row["section_line"] if exact else row["line"]
            populated = False
        elif row["kind"] == "section":
            active = None
        elif active is not None and row["kind"] == "data":
            if any(cell.strip() for cell in cells):
                populated = True
                # 异常表头下已有数据，后续标准表头不能把同名段恢复为首段。
                seen.add(active)
            yield row, active, section_line, ambiguous or restarted


def _read_rows(content, result_type):
    reader = csv.reader(io.StringIO(content, newline=""), delimiter=";", strict=True)
    rows = []
    section = None
    section_line = None
    start = 1
    section_headers = []
    data_count = 0
    for cells in reader:
        row = {"line": start, "end_line": reader.line_num, "cells": cells}
        start = reader.line_num + 1
        if len(cells) == 1 and cells[0].strip():
            section = cells[0]
            section_line = row["line"]
            section_headers.append(section)
            kind = "section"
        elif not cells or cells == [""]:
            kind = "blank"
        else:
            if section is None:
                raise ValueError("Motor-CAD 原生 CSV 的数据缺少分区")
            fields = _THERMAL_SECTIONS.get(section, ("field", "value", "unit"))
            if (len(cells) != len(fields)
                    and not (fields[0] == "field" and len(cells) == 4 and cells[-1] == "")):
                raise ValueError("Motor-CAD 原生 CSV 数据列数与分区结构不符")
            row["fields"] = {name: {"column": index, "value": cells[index - 1]}
                             for index, name in enumerate(fields, 1)}
            data_count += 1
            kind = "data"
        row.update(kind=kind, section=section, section_line=section_line)
        rows.append(row)
    first, required = _RESULT_SIGNATURES[result_type]
    sections = set(section_headers)
    first_section = next(iter(section_headers), None)
    other = "EMagnetic" if result_type == "SteadyState" else "SteadyState"
    other_first, other_required = _RESULT_SIGNATURES[other]
    mixed = other_first in sections and other_required <= sections
    if (not data_count or first_section != first or not required <= sections or mixed
            or (result_type == "EMagnetic" and sections & _THERMAL_SECTIONS.keys())):
        raise ValueError("Motor-CAD 原生 CSV 与声明类型不符或缺少可识别分区")
    restart = _result_table_restart_line(rows, result_type, same_type_only=True)
    if restart is not None:
        tail_sections = {row["section"] for row in rows if row["kind"] == "section" and row["line"] >= restart}
        if required <= tail_sections:
            raise ValueError("Motor-CAD 原生 CSV 包含多份同类型结果表")
    return rows


def main():
    """在终端查看来源和记录条数，显式请求时输出全部原值。"""
    parser = argparse.ArgumentParser(description="离线预览 Motor-CAD 原生 CSV")
    parser.add_argument("file")
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--result-type", required=True, choices=("SteadyState", "EMagnetic"))
    parser.add_argument("--result-origin", default="unknown",
                        choices=("existing_solution", "export_recalculation", "unknown"))
    parser.add_argument("--recalculation-run-id", default="")
    parser.add_argument("--recalculation-evidence-ref", default="")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        report = preview_native_csv(
            args.file, expected_sha256=args.sha256, result_type=args.result_type,
            result_origin=args.result_origin, recalculation_run_id=args.recalculation_run_id,
            recalculation_evidence_ref=args.recalculation_evidence_ref,
        )
    except ValueError as error:
        parser.exit(2, f"{error}\n")
    if not args.json:
        origin = report["result_origin"]
        report = {"result_type": report["result_type"],
                  "data_rows": sum(row["kind"] == "data" for row in report["rows"]),
                  "result_origin": {key: value for key, value in origin.items() if key != "declarations"}}
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()

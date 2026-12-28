#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
MDCA 批量审查外部候选（A 路）
==============================

用途：
    输入：外部给的一批候选（AI / 优化器 / 论文表格）
    输出：每条的自洽性判断 + 矛盾点

review.py   审查外部候选：没有标签、来源混杂、字段可能不全，产出人可读报告

核心不是「再跑一遍 audit」，而是**把一堆审计结果变成可行动的分类**：

    格式不对      输入本身不合契约（P0 / V1 / V5 / V6 / P1 / P2）→ 让对方按契约重交
    模型内矛盾    核对输入、适用条件和计算过程后重跑
    数据没来源    未验证且未声明保守方向（V2）→ 找来源，不是找错
    待人工确认    超域 / 外推 / 基准豁免（REVIEW）→ 人看一眼
    已审项通过    检查未审项和适用范围

用法：
    python -m mdca review docs/预审模板.csv --out-dir out/demo --md out/demo.md
    python -m mdca review docs/预审模板.csv --out-dir out/demo --tasks out/demo/补件.csv
    python -m mdca.review cases_ai/                  # 控制台报告 + out/review.json
    python -m mdca.review cases_ai/ --md out/r.md    # 额外写 Markdown 报告
    python -m mdca.review cases_ai/ --out-dir out/before --md out/before/review.md
    python -m mdca.review cases_ai/ --compare out/before/review.json --out-dir out/after
    python -m mdca.review cases/ cases_ai/ --plugins thermal,scaling
    python -m mdca.review 某个候选.jsonl             # 单文件（支持 JSONL）
"""

from __future__ import annotations

import json
import html
import logging
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

from . import run_diagnostics as diag
from .case_io import collect_candidates, publish_reports, run_cases_serial, split_batch_plugins, split_paths
from .audit_core import OPTIONAL, REQUIRED_A, audit, load_case, parse_case_doc
from .audit_result import PURPOSES, report_issues  # noqa: E402
from .engineering_display import (coverage_text, engineering_state, external_review,
                                  thermal_interval_lines, unreviewed_lines, winding_limit_note)
from .grading import grade, load_config  # noqa: E402
from .thermal_receipt import thermal_receipt_warning
from .inverter import kcl_diagnostic_notes
from .provenance import LEDGER_NAME, sha256_bytes
from .review_compare import (compare_reports, comparison_lines, duplicate_ids, failure_ids,
                             finding_field_groups, finding_parameter_paths, finding_point_evidence, finding_unit_sources,
                             point_evidence_digest,
                             read_reference, review_archive_warning, unit_source_path, unit_sources_digest,
                             trace_entry)
from .review_tasks import render_tasks
from .plugins import PluginError  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

OUT_DIR = ROOT / "out"

# 自洽性判据的码前缀：命中即「物理上不可能」，不是「格式问题」也不是「缺来源」
SELF_CONSISTENCY_PREFIXES = ("C1_", "C2_", "C3_", "I1_", "I2_", "I3_", "I4_")

# 分类标签与显示名
CLASSES: List[Tuple[str, str]] = [
    ("physically_impossible", "物理不可能"),
    ("format_error", "格式不对"),
    ("unverifiable", "数据没来源"),
    ("needs_review", "待人工确认"),
    ("clean", "全干净"),
    ("error", "读取或审计失败"),
]
CLASS_LABEL = dict(CLASSES)
DISPLAY_CLASS = dict(CLASS_LABEL, physically_impossible="模型内矛盾", clean="无旧版阻断记录")
DISPLAY_TIER = {"淘汰": "退回核对", "送外部": "送外部（旧档）"}
ACTIONS = {
    "physically_impossible": "核对输入、模型前提和计算过程后重跑",
    "format_error": "按契约更正输入或来源后重交",
    "unverifiable": "核对申报值、核实证据和保守方向依据",
    "needs_review": "补充适用工况和支持证据后复核",
    "clean": "核对未审范围，确认本轮需要的判据是否已执行",
    "error": "排查读取或审计失败原因",
}


def _kcl_evidence(detail):
    """用引擎留存的数值标明模型前提，不把复算称为实测真值。"""
    parts = []
    for node, label in (("Tw", "绕组"), ("Tr", "转子")):
        reported = detail.get(f"{node}_reported_C")
        computed = detail.get(f"{node}_kcl_true_C")
        residual = detail.get(f"{node}_residual_K")
        if None in (reported, computed, residual):
            continue
        parts.append(f"{label}申报 {reported} °C，模型复算 {computed} °C，申报减复算 {residual} K")
    if parts:
        parts.extend(kcl_diagnostic_notes(detail))
        return "按给定稳态热路核对。" + "；".join(parts)
    return ""


_CSV_DECLARATION_COLUMNS = {
    "Kt.palette.current_basis": "Kt.current_basis",
    "R_phase.palette.winding_constraint": "R_phase.winding_constraint",
}


_CSV_NUMERIC_UNITS = {**REQUIRED_A, **OPTIONAL}
_CSV_NUMERIC_COLUMN = re.compile(
    r"(?<![A-Za-z0-9_])(" + "|".join(re.escape(f"{field}[{unit}]") for field, unit in _CSV_NUMERIC_UNITS.items())
    + r")(?![A-Za-z0-9_])"
)
_CSV_ALTERNATIVES = {
    "I_rms | I_peak": ("I_rms", "I_peak"),
    "N_series | N_coil": ("N_series", "N_coil"),
    "A_cu_net | A_cu_enamel": ("A_cu_net", "A_cu_enamel"),
    "A_env | A_slot": ("A_env", "A_slot"),
}


_CSV_ACTION_LABELS = {
    "add": "缺列可加", "fill": "已有列补原格", "check_unit": "核对已有值和单位",
    "check_reason": "已有值，核对未审原因", None: "先核对原表",
}
_CSV_ALTERNATIVE_SCOPES = (
    ("I_rms | I_peak", "C2a", "C2a 按电流口径选择"),
    ("N_series | N_coil", "C2b", "C2b 按匝数口径选择"),
    ("A_cu_net | A_cu_enamel", "C2c_numerator", "C2c 槽满率分子备选"),
    ("A_env | A_slot", "C2c_denominator", "C2c 槽满率分母备选"),
)


class _CsvNumericGuidance(str):
    """把受控列名文案和由同一判定生成的计划留在本机报告流程。"""

    def __new__(cls, text, plan):
        guidance = super().__new__(cls, text)
        guidance.plan = plan
        return guidance

    def __getnewargs__(self):
        return str(self), self.plan


def _csv_numeric_guidance(case, fields, columns, skipped):
    """给出列例及原表操作，不把逻辑备选项当成表头。"""
    def describe(field):
        name = f"{field}[{_CSV_NUMERIC_UNITS[field]}]"
        if columns is None:
            return [name, None]
        if field not in columns:
            return [name, "add"]
        if not columns[field]:
            return [name, "check_unit"]
        return [name, "check_reason" if field in case.params else "fill"]

    direct = [describe(field) for field in fields if field in _CSV_NUMERIC_UNITS]
    alternatives = {key: [describe(field) for field in _CSV_ALTERNATIVES[group]]
                    for group, key, _ in _CSV_ALTERNATIVE_SCOPES if group in fields}
    if not direct and not alternatives:
        return ""
    series_for_c1a = any(item["check"] == "C1a_flux_linkage" and "N_series" in item["missing"] for item in skipped)
    grouped = defaultdict(list)
    for name, action in direct:
        grouped[action].append(name)
    notes = ["CSV 数值列"]
    notes.extend(f"{_CSV_ACTION_LABELS[action]} {'、'.join(names)}" for action, names in grouped.items())
    for _, key, description in _CSV_ALTERNATIVE_SCOPES:
        if key in alternatives:
            (left, left_action), (right, right_action) = alternatives[key]
            left_label, right_label = _CSV_ACTION_LABELS[left_action], _CSV_ACTION_LABELS[right_action]
            options = (f"{left} 或 {right}（{left_label}）" if left_action == right_action
                       else f"{left}（{left_label}）或 {right}（{right_label}）")
            notes.append(f"{description} {options}")
    if "C2c_numerator" in alternatives or "C2c_denominator" in alternatives:
        notes.append("分子与分母须按实际槽满率口径配对")
    if series_for_c1a:
        notes.append("C1a 需要每相串联匝数 N_series[turns]，不可用 N_coil[turns] 代填")
    if any(action == "check_unit" for _, action in direct) or any(
            action == "check_unit" for pair in alternatives.values() for _, action in pair):
        notes.append("单位不符时不能直接改表头或重复加列")
    if columns is None:
        notes.append("已有列先核对单位，再填原格")
    plan = None if columns is None else {"version": 1, "direct": direct, "alternatives": alternatives,
                                         "series_for_c1a": series_for_c1a}
    return _CsvNumericGuidance("。".join(notes) + "。", plan)


def _review_json_row(row, report_id):
    """只在 JSON 投影时绑定列指引，缺少核验资料时保留原报告行。"""
    review_archive_warning(row)
    compact = {key: value for key, value in row.items()
               if key not in ("guidance", "versions", "trace", "thermal_notes", "tasks")}
    plan = next((line.plan for line in row["guidance"] if isinstance(line, _CsvNumericGuidance)), None)
    if plan is None:
        return compact
    try:
        trace = row["trace"]
        binding = [report_id, row["case_id"], row["input_sequence"], row["source"],
                   trace["case_hash_version"], trace["case_hash"],
                   row["engineering_audit"]["original_input"]["params"], plan]
        data = json.dumps(binding, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                          allow_nan=False).encode("utf-8")
    except (KeyError, TypeError, ValueError, RecursionError):
        return compact
    return {**compact, "csv_numeric_plan": plan, "csv_numeric_plan_sha256": sha256_bytes(data)}


# 本地查看页按磁盘上的文件字节数判断能否载入。
_REVIEW_VIEWER_MAX_BYTES = 16 * 1024 * 1024


def _render_review_json(payload):
    pretty = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
    if not any("csv_numeric_plan" in row for row in payload["rows"]):
        return pretty
    # publish_reports 使用 UTF-8 文本模式，Windows 会把格式化换行写为 CRLF。
    size = len(pretty.encode("utf-8")) + pretty.count("\n") * (len(os.linesep) - 1)
    if size <= _REVIEW_VIEWER_MAX_BYTES:
        return pretty
    compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(compact.encode("utf-8")) > _REVIEW_VIEWER_MAX_BYTES:
        print("预审 JSON 即使紧凑写入仍超过查看页的 16 MiB 上限，请拆分批次。")
    return compact


def _number_label(value):
    return repr(value).removesuffix(".0") if isinstance(value, float) else repr(value)


def review_guidance(case, issues, coverage, default_action, *, csv_source=False, csv_numeric_columns=None,
                    parameter_paths=None):
    """用原始审计证据生成工程师可复核的补件清单。"""
    columns = _CSV_DECLARATION_COLUMNS if csv_source else {}
    notes, tasks = [], []
    for index, issue in enumerate(issues):
        code = issue["code"]
        severity = issue["severity"]
        conservative_notice = code == "V2_conservative" and severity == "INFO"
        if severity not in ("BLOCK", "REVIEW") and code != "C2_slot_fill_basis_note" and not conservative_notice:
            continue
        detail = issue.get("detail") or {}
        message = issue["message"]
        action = default_action
        if code == "V1_unit":
            path = unit_source_path(issue, case.original_input)
            if path is not None and not message.startswith(path + " "):
                message = f"{path} · {message}"
        elif code == "D1_out_of_domain":
            key = issue["params"][0]
            parameter = case.params[key]
            unit = parameter.unit
            basis = parameter.palette.temp_basis
            low, high = map(_number_label, detail["target"])
            lower, upper = map(_number_label, detail["domain"])
            message = f"{key} 申报 {low}–{high} {unit}，校准域 {lower}–{upper} {unit}"
            if basis:
                message += f"，共同温度基准 {basis}"
            action = "提供覆盖该工况的校准记录，证据不足时保留复核"
        elif code == "I1_kcl_violation":
            message = _kcl_evidence(detail) or message
            action = "核对节点连接、各支路损耗与测温位置"
        elif conservative_notice:
            message = "、".join(issue["params"]) + " 未核实，已按保守方向申报"
            action = "回查申报依据、数据来源和核实记录，核对保守方向是否适用于本工况"
            if not csv_source:
                paths = [f"params.{name}" for name in issue["params"]
                         if name in _CSV_NUMERIC_UNITS and name in case.params]
                if paths:
                    action += "。回查参数申报 " + "、".join(paths)
        elif code.startswith("V2_"):
            action = ACTIONS["unverifiable"]
            if code in ("V2_unverified", "V2_optimistic"):
                message = ("申报值未核实，且未声明保守方向" if code == "V2_unverified"
                           else "申报值未核实，且已声明为乐观方向")
                message += "，本案预审拦截"
                action = ("先查原始来源与核实证据，没有核实证据就保持未核实。"
                          "保守方向须有工程依据并如实填写。具体执行查判据记录。")
                if csv_source:
                    names = dict.fromkeys(name for name in issue["params"]
                                          if name in _CSV_NUMERIC_UNITS and name in case.params)
                    if names:
                        declaration_columns = "；".join(f"核实状态 {name}.verified、来源 {name}.source、"
                                           f"保守方向 {name}.conservatism" for name in names)
                        action += f"CSV 已有列填原格，缺列时可用 {declaration_columns}。"
            values = []
            for name in issue["params"]:
                if name in case.params:
                    value = case.params[name].value
                    label = _number_label(value)
                    values.append(f"{name}={label} {case.params[name].unit}")
            if values:
                message = "、".join(values) + " · " + message
        elif code.startswith("C2_turn_scaling_"):
            action = "提供线规、平均匝长、并联支路和同温电阻记录，核实总净铜面积"
            field = "R_phase.palette.winding_constraint"
            prefix = f"请声明 {field} 为 "
            if csv_source and code == "C2_turn_scaling_mismatch" and message.startswith(prefix):
                message = f"请声明 {columns[field]} 为 " + message.removeprefix(prefix)
        elif code == "C1_bus_voltage_tight":
            action = "提供最低带载母线电压与控制器限流记录"
        elif code == "P1_source_hash":
            action = "核对原始证据文件的相对路径、可读性与申报的 SHA-256"
        if parameter_paths and (path := parameter_paths[index]):
            action = action.rstrip("。") + f"。回查参数申报 {path}。"
        notes.append(f"{code} · {message}" + (f" · {action}" if action != default_action else ""))
        tasks.append({"kind": issue["severity"], "code": code, "fields": "、".join(issue["params"]),
                      "observation": message, "action": action})
    notes.append(f"自洽性覆盖 {coverage['audited_count']}/{coverage['total']}，已审 "
                 + ("、".join(coverage["audited"]) or "无"))
    for item in coverage["skipped"]:
        missing = "、".join(columns.get(field, field) for field in item["missing"])
        reason = "；".join(filter(None, (item.get("reason"), missing))) or "请核对适用条件"
        notes.append(f"未审 {item['check']} · {reason}")
    if coverage["skipped"]:
        fields = sorted({columns.get(field, field) for item in coverage["skipped"]
                         for field in item["missing"] + item.get("invalid_units", [])})
        action = "按用途确认适用判据，补齐所需字段或记录不适用理由"
        if csv_source and (hint := _csv_numeric_guidance(case, fields, csv_numeric_columns, coverage["skipped"])):
            notes.append(hint)
            action += "。" + hint
        tasks.append({"kind": "SCOPE", "fields": "、".join(fields),
                      "observation": "未审 " + "、".join(item["check"] for item in coverage["skipped"]),
                      "action": action})
    return notes, tasks


def _display_state(row):
    return engineering_state(row.get("engineering_audit"), row["status"], case_id=row.get("case_id"),
                             blocked=bool(row.get("block_codes")))


def _display_state_counts(rows):
    counts = Counter(_display_state(row)[0] for row in rows)
    return ((state, counts[state]) for state in ("PASS", "BLOCK", "INCOMPLETE", "UNKNOWN") if counts[state])


def review_lines(row):
    from .execution_archive import EXECUTION_HOLD, review_execution_conflicts

    warning = review_archive_warning(row)
    conflicts = review_execution_conflicts(row)
    legacy_grade = row.get("legacy_grade") if conflicts and isinstance(row.get("legacy_grade"), dict) else row
    result = row.get("engineering_audit")
    state, reasons = _display_state(row)
    purpose = result.get("purpose") if isinstance(result, dict) else None
    state_text = f"工程状态 {state}"
    review = external_review(state, row.get("tier"))
    if warning or conflicts:
        saved_status = result.get("status") if isinstance(result, dict) else None
        if saved_status in ("PASS", "BLOCK", "INCOMPLETE"):
            state_text = f"原记录工程状态 {saved_status}"
            if saved_status != state:
                state_text = f"读档工程状态 {state} · {state_text}"
        if warning and state == "PASS":
            review = "暂缓送审，核对存档热证据"
    if conflicts:
        review = EXECUTION_HOLD
    yield (f"{row['case_id']} · {state_text} · {review}"
           f" · 用途 {purpose or '未指定'} · {coverage_text(result)} · {row['source']}")
    for conflict in conflicts:
        yield f"执行凭据冲突 · {conflict['path']} · {conflict['check'] or '整案'}"
    if warning:
        yield (f"存档热证据存在矛盾或缺损（{warning}）。"
               "热插件温度和裕量暂不可用，请核对原报告。")
    if reasons:
        yield "工程原因 " + "、".join(reasons)
    yield from unreviewed_lines(result)
    yield from thermal_interval_lines(result, hide_temperatures=warning is not None)
    limit_note = winding_limit_note(result)
    if limit_note:
        yield limit_note
    yield (f"旧版兼容 {row['case_id']} · {row['status']} · {DISPLAY_CLASS[row['class']]}"
           f" · 旧版分级 {legacy_grade.get('tier_label', '未记录')}（兼容记录）")
    yield "启用插件 " + ("、".join(row["plugins"]) or "无（A 路）")
    if not warning:
        yield from row.get("thermal_notes", [])
    for item in row.get("trace", {}).get("sources", []):
        digest = (item["actual"] or "")[:12] or "未取得"
        yield f"证据 {item['name']} · {item['reason']} · SHA-256 摘要 {digest}"
    yield from row.get("guidance", [])
    yield from row["warnings"]


def _thermal_notes(result):
    """区分插件启用、因输入拦截跳过和已有热模型结果。"""
    if "thermal" not in result["plugins"]["active"]:
        return []
    notes = []
    temperature = result.get("temperature") or {}
    fields = (("winding_point_C", "绕组点值"), ("winding_corrected_C", "修正值"),
              ("rotor_point_C", "转子点值"))
    values = [f"{label} {temperature[key]} °C" for key, label in fields if temperature.get(key) is not None]
    if values:
        notes.append("热模型 · " + "，".join(values))
    else:
        notes.append("未取得热模型温度，请核对输入拦截或求解状态。")
    if result["audit"].get("reasons"):
        prefix = "旧版审计原因" if winding_limit_note(result.get("engineering_audit")) else "审计原因"
        notes.append(prefix + " · " + "、".join(result["audit"]["reasons"]))
    return notes


# --------------------------------------------------------------------------
# 收集
# --------------------------------------------------------------------------


def collect_cases(paths: Sequence[str]) -> Tuple[List[Tuple[str, Any]], List[Dict[str, str]]]:
    """展开审查输入，保留原有的标签与算例接口。"""
    found, failures = collect_candidates(paths, parse_case_doc, arrays=True)
    return [(item.label, item.case) for item in found], failures


# --------------------------------------------------------------------------
# 单条审查
# --------------------------------------------------------------------------


def classify(block_codes: Iterable[str], review_codes: Iterable[str],
             status: str) -> str:
    """把一条候选归入五类之一。顺序即优先级。

    优先级的设计依据：
        物理不可能 > 格式不对 > 数据没来源 > 待人工确认 > 全干净
    理由：「物理上不成立」是终局，「连比较都做不了（格式/口径）」比
    「数据能用但不知真伪」更根本——前者要先修，后者才轮到找来源。
    所以只要存在任何非 V2 的 BLOCK，就不能归入「数据没来源」。
    """
    blocks = [c for c in block_codes if c]
    if any(c.startswith(SELF_CONSISTENCY_PREFIXES) for c in blocks):
        return "physically_impossible"
    if any(not c.startswith("V2_") for c in blocks):
        return "format_error"
    if blocks:                      # 剩下的全是 V2_*：数据能用，只是没来源
        return "unverifiable"
    if status == "AUDIT_PASS":
        return "clean"
    if review_codes or status in ("AUDIT_REVIEW", "MODEL_REVIEW", "SOLVER_UNKNOWN"):
        return "needs_review"
    return "needs_review"


def _issue_codes(issues, severity):
    return sorted({item["code"] for item in issues if item.get("severity") == severity})


def review_one(label: str, case: Any, cfg: Dict[str, Any],
               plugins: Optional[str], *, purpose=None, csv_source=False, csv_numeric_columns=None) -> Dict[str, Any]:
    o = audit(case, plugins=plugins, purpose=purpose)
    archive_warning = thermal_receipt_warning(o)
    issues = report_issues(o)
    blocks = _issue_codes(issues, "BLOCK")
    reviews = _issue_codes(issues, "REVIEW")
    status = str((o.get("audit") or {}).get("overall_status"))

    # 指纹：判据可能把指纹放在 detail.fingerprint，也可能放在 Tw_fingerprint /
    # Tr_fingerprint 这类分节点字段里（I1 就是这样）。两种都要抓，否则
    # 「错在哪一步」这个最有价值的信息会在汇总层丢掉。
    fingerprints: List[str] = []
    for i in issues:
        det = i.get("detail") or {}
        code = i.get("code", "")
        got: List[str] = []
        if det.get("fingerprint"):
            got.append(str(det["fingerprint"]))
        for k, v in det.items():
            if k.endswith("_fingerprint") and v:
                node = k[: -len("_fingerprint")]
                item = f"{node}={v}"
                if item not in got:
                    got.append(item)
        # 多解按整个候选集汇总，避免重复计数或把任一线索当作已确认的错法。
        candidates = det.get("Tw_fingerprint_candidates") or []
        if len(candidates) > 1:
            got.append("Tw候选={" + ", ".join(c["fingerprint"] for c in candidates) + "}")
        if got:
            fingerprints.append(f"{code}[{', '.join(got)}]")

    g = grade(o, cfg)
    from .execution_archive import EXECUTION_ARCHIVE_FIELD
    legacy_issues = (o.get("validation") or {}).get("issues") or []
    cls = classify(_issue_codes(legacy_issues, "BLOCK"), _issue_codes(legacy_issues, "REVIEW"), status)
    active = list((o.get("plugins") or {}).get("active") or [])
    consistency = o.get("consistency") or {}
    raw_checks = consistency.get("checks_run")
    checks_run = (list(raw_checks) if isinstance(raw_checks, list)
                  and all(isinstance(check, str) and check for check in raw_checks) else None)

    # 盲区提示：A 路看不见的东西，必须在报告里说出来，
    # 否则「全干净」会被读成「没问题」，而实际只是「没审」。
    warns: List[str] = []
    if getattr(case, "scaling", None) and "scaling" not in active:
        warns.append("有 scaling 段但缩放插件未启用：几何外推未审，结论可能偏乐观")
    if getattr(case, "operating_points", None) and checks_run is not None and "I3" not in " ".join(checks_run):
        warns.append("有 operating_points 但多工况判据未运行")
    cov = (o.get("consistency") or {}).get("coverage") or {}
    if cls == "clean" and cov.get("audited_count", 0) == 0:
        warns.append(f"自洽性判据覆盖 0/{cov.get('total', '?')}，请按本次用途核对缺件")
    elif cls == "clean" and cov.get("skipped_count", 0) > 0:
        warns.append(f"仍有 {cov['skipped_count']} 条自洽性判据未审，请核对字段和适用条件")

    # 一句可读的主要矛盾
    why = "—"
    if fingerprints:
        why = fingerprints[0]
    elif blocks:
        why = blocks[0]
    elif reviews:
        why = reviews[0]

    engineering = o["engineering_audit"]
    parameter_paths = (finding_parameter_paths(issues, case.original_input, engineering, active)
                       if not csv_source else None)
    paths_by_finding = defaultdict(list)
    for issue, path in zip(issues, parameter_paths or ()):
        if path is not None:
            paths_by_finding[f"{issue['severity']}:{issue['code']}"].append(path)
    guidance, tasks = review_guidance(case, issues, cov, ACTIONS[cls], csv_source=csv_source,
                                      csv_numeric_columns=csv_numeric_columns, parameter_paths=parameter_paths)
    point_evidence = finding_point_evidence(issues, engineering)
    point_digest = point_evidence_digest(case.case_id, engineering, point_evidence)
    unit_sources = finding_unit_sources(issues, engineering)
    unit_digest = unit_sources_digest(case.case_id, engineering, unit_sources)
    for check in engineering["checks"]:
        for node, record in check.get("nodes", {}).items():
            if record["required"] and record["status"] != "EXECUTED":
                tasks.append({"kind": "NODE_SCOPE", "code": check["check"],
                              "fields": "、".join([node, *record["missing_fields"], *record["rejected_fields"]]),
                              "observation": record["reason"],
                              "action": "补齐节点证据或核对复算依据后重跑"})
    return {
        "source": label,
        "case_id": getattr(case, "case_id", label),
        "source_type": getattr(case, "source_type", "") or "(未声明)",
        "status": status,
        "engineering_audit": engineering,
        "legacy_display": {"status": status, "class": cls, "class_label": DISPLAY_CLASS[cls]},
        "tier": g["tier"],
        "tier_label": g["tier_label"],
        "rule": g["rule"],
        **({EXECUTION_ARCHIVE_FIELD: g[EXECUTION_ARCHIVE_FIELD], "legacy_grade": g["legacy_grade"]}
           if EXECUTION_ARCHIVE_FIELD in g else {}),
        "class": cls,
        "class_label": CLASS_LABEL[cls],
        "block_codes": blocks,
        "review_codes": reviews,
        "fingerprints": fingerprints,
        "why": why,
        "plugins": active,
        **({"checks_run": checks_run} if checks_run is not None else {}),
        "warnings": warns,
        "guidance": guidance,
        "tasks": tasks,
        "finding_fields": finding_field_groups(issues),
        **({"finding_parameter_paths": dict(paths_by_finding)} if paths_by_finding else {}),
        "finding_point_evidence": point_evidence,
        "finding_unit_sources": unit_sources,
        **({"finding_unit_sources_sha256": unit_digest} if unit_digest is not None else {}),
        **({"finding_point_evidence_sha256": point_digest} if point_digest is not None else {}),
        "thermal_notes": [] if archive_warning else _thermal_notes(o),
        **({"archive_warning": archive_warning} if archive_warning else {}),
        "trace": trace_entry(label, case.case_id, o["provenance"]),
        "versions": {key: o["provenance"][key] for key in ("code_digest", "constraint_version")},
    }


# --------------------------------------------------------------------------
# 聚合
# --------------------------------------------------------------------------


def aggregate(rows: List[Dict[str, Any]], failures: List[Dict[str, str]]) -> Dict[str, Any]:
    n = len(rows)
    class_cnt = Counter(r["class"] for r in rows)
    status_cnt = Counter(r["status"] for r in rows)
    engineering_cnt = Counter((r.get("engineering_audit") or {}).get("status", "UNKNOWN") for r in rows)
    tier_cnt = Counter(r["tier_label"] for r in rows)

    # 矛盾码 / 指纹频次（含 BLOCK 与 REVIEW）
    code_cnt: Counter = Counter()
    fp_cnt: Counter = Counter()
    for r in rows:
        for c in r["block_codes"] + r["review_codes"]:
            code_cnt[c] += 1
        for fp in r["fingerprints"]:
            fp_cnt[fp] += 1

    # 按来源交叉
    by_src: Dict[str, Counter] = defaultdict(Counter)
    for r in rows:
        by_src[r["source_type"]][r["tier_label"]] += 1
        by_src[r["source_type"]]["__total__"] += 1

    # 判据触发次数（A 路自洽性）
    check_cnt: Counter = Counter()
    for r in rows:
        for c in r.get("checks_run", ()):
            check_cnt[c] += 1

    # 盲区提示（同一句话可能命中多条候选，只报「哪句话 + 命中几条」）
    warn_cnt: Counter = Counter()
    for r in rows:
        for w in r.get("warnings") or []:
            warn_cnt[w] += 1

    return {
        "total": n,
        "failed": len(failures),
        "warnings": [{"message": k, "count": v} for k, v in warn_cnt.most_common()],
        "classes": [{"key": k, "label": v, "count": class_cnt.get(k, 0),
                     "pct": round(100.0 * class_cnt.get(k, 0) / n, 1) if n else 0.0}
                    for k, v in CLASSES],
        "status": [{"key": k, "count": v} for k, v in status_cnt.most_common()],
        "engineering_status": [{"key": key, "count": engineering_cnt[key]}
                               for key in ("PASS", "BLOCK", "INCOMPLETE", "UNKNOWN") if engineering_cnt[key]],
        "legacy_summary_fields": ["status", "classes", "tiers"],
        "tiers": [{"key": k, "count": v} for k, v in tier_cnt.most_common()],
        "top_codes": [{"code": k, "count": v} for k, v in code_cnt.most_common(12)],
        "top_fingerprints": [{"fingerprint": k, "count": v}
                             for k, v in fp_cnt.most_common(12)],
        "by_source_type": {
            s: {"total": c.get("__total__", 0),
                "tiers": {k: v for k, v in c.items() if k != "__total__"}}
            for s, c in sorted(by_src.items())
        },
        "checks_run": [{"check": k, "count": v} for k, v in check_cnt.most_common()],
    }


# --------------------------------------------------------------------------
# 输出
# --------------------------------------------------------------------------


def print_console(stats: Dict[str, Any], rows: List[Dict[str, Any]],
                  failures: List[Dict[str, str]], title: str) -> None:
    print("=" * 78)
    print(f"MDCA 批量审查：{title}")
    print("=" * 78)
    print(f"候选 {stats['total']} 条，读取或审计失败 {stats['failed']} 条")
    if stats["total"] == 0:
        print("\n没有可审查的候选。")
        for f in failures:
            print(f"  [失败] {f['source']}: {f['reason']}")
        return

    print("\n【工程状态】")
    for state, count in _display_state_counts(rows):
        print(f"  {state:<16}{count:>4}")
    print("\n【旧版兼容分类】")
    for c in stats["classes"]:
        if c["count"] == 0:
            continue
        bar = "█" * max(1, round(c["pct"] / 4))
        print(f"  {DISPLAY_CLASS[c['key']]:<12}{c['count']:>4}  {c['pct']:>5.1f}%  {bar}")

    print("\n【旧版兼容状态】")
    for s in stats["status"]:
        print(f"  {s['key']:<16}{s['count']:>4}")

    print("\n【旧版兼容四档（兼容记录）】")
    for t in stats["tiers"]:
        print(f"  {DISPLAY_TIER.get(t['key'], t['key']):<10}{t['count']:>4}")

    if stats["checks_run"]:
        print("\n【A 路自洽性判据触发次数】")
        for c in stats["checks_run"]:
            print(f"  {c['check']:<28}{c['count']:>4}")

    if stats["top_fingerprints"]:
        print("\n【候选指纹（待核对）】")
        for f in stats["top_fingerprints"]:
            mark = "  ← 重复出现，请核对共用来源" if f["count"] >= 3 else ""
            print(f"  {f['fingerprint']:<52}{f['count']:>4}{mark}")

    print("\n【矛盾码频次】")
    for c in stats["top_codes"]:
        print(f"  {c['code']:<28}{c['count']:>4}")

    print("\n【按来源交叉（旧版档位）】")
    if True:
        tiers = ["淘汰", "人工复核", "继续优化", "送外部"]
        hdr = f"  {'来源':<14}{'条数':>5}" + "".join(f"{DISPLAY_TIER.get(t, t):>10}" for t in tiers)
        print(hdr)
        for s, d in stats["by_source_type"].items():
            line = f"  {s:<14}{d['total']:>5}" + "".join(
                f"{d['tiers'].get(t, 0):>10}" for t in tiers)
            print(line)

    if stats.get("warnings"):
        print("\n【未审范围与复核提示】")
        for w in stats["warnings"]:
            print(f"  {w['count']:>3} 条  {w['message']}")

    print("\n【逐条明细】")
    for r in rows:
        for line in review_lines(r):
            print("  " + line)
        print()

    if failures:
        print("\n【读取或审计失败】")
        for f in failures:
            print(f"  {f['source']}: {f['reason']}")


def _md(value):
    """外部字段只作为单行文字呈现，避免干扰表格或生成链接。"""
    text = html.escape(" ".join(str(value).splitlines()), quote=False)
    for char in "\\`[]|*~":
        text = text.replace(char, "\\" + char)
    return text


def render_markdown(stats: Dict[str, Any], rows: List[Dict[str, Any]],
                    failures: List[Dict[str, str]], title: str,
                    plugins: Optional[str], comparison=None, report_id=None) -> str:
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    L: List[str] = []
    L.append("# MDCA 批量审查报告")
    L.append("")
    L.append(f"> 目标：{_md(title)}")
    L.append(f"> 生成时间：{now}")
    if report_id:
        L.append(f"> 报告编号：{report_id}")
    modes = sorted({"、".join(row["plugins"]) or "无（A 路）" for row in rows})
    L.append(f"> 实际启用的插件组合：{_md(' / '.join(modes))}")
    L.append(f"> 候选 {stats['total']} 条，读取或审计失败 {stats['failed']} 条")
    L.append("")
    L.append("> 以工程状态及其未审原因安排复核。旧版分类和档位仅作兼容记录。")
    L.append("")

    if comparison:
        L.extend(["## 补件对比", ""])
        for line in comparison_lines(comparison):
            L.append("- " + _md(line))
        L.append("")
    L.extend(["## 工程状态", "", "| 工程状态 | 条数 |", "|---|---:|"])
    for state, count in _display_state_counts(rows):
        L.append(f"| {state} | {count} |")
    L.append("")
    L.append("## 一、旧版兼容分类")
    L.append("")
    L.append("| 旧版分类 | 条数 | 占比 |")
    L.append("|---|---:|---:|")
    for c in stats["classes"]:
        if c["count"] == 0:
            continue
        L.append(f"| {DISPLAY_CLASS[c['key']]} | {c['count']} | {c['pct']}% |")
    L.append("")

    L.append("## 二、旧版兼容状态与档位")
    L.append("")
    L.append("| 状态 | 条数 |")
    L.append("|---|---:|")
    for s in stats["status"]:
        L.append(f"| `{s['key']}` | {s['count']} |")
    L.append("")
    L.append("| 旧版档位（兼容记录） | 条数 |")
    L.append("|---|---:|")
    for t in stats["tiers"]:
        L.append(f"| {DISPLAY_TIER.get(t['key'], t['key'])} | {t['count']} |")
    L.append("")

    if stats["checks_run"]:
        L.append("## 三、A 路自洽性判据触发情况")
        L.append("")
        L.append("| 判据 | 触发次数 |")
        L.append("|---|---:|")
        for c in stats["checks_run"]:
            L.append(f"| `{c['check']}` | {c['count']} |")
        L.append("")

    if stats["top_fingerprints"]:
        L.append("## 四、候选指纹（待核对）")
        L.append("")
        L.append("同一指纹出现至少 3 次时标为重复出现。请检查重复提交和共用数据源，再核实成因。")
        L.append("")
        L.append("| 指纹 | 出现次数 | 判读 |")
        L.append("|---|---:|---|")
        for f in stats["top_fingerprints"]:
            tag = "**重复出现**" if f["count"] >= 3 else "个别"
            L.append(f"| {_md(f['fingerprint'])} | {f['count']} | {tag} |")
        L.append("")

    if stats["by_source_type"]:
        L.append("## 五、按来源交叉（旧版档位）")
        L.append("")
        tiers = ["淘汰", "人工复核", "继续优化", "送外部"]
        L.append("| 来源 | 条数 | " + " | ".join(DISPLAY_TIER.get(t, t) for t in tiers) + " |")
        L.append("|---|---:|" + "---:|" * len(tiers))
        for s, d in stats["by_source_type"].items():
            L.append(f"| {_md(s)} | {d['total']} | "
                     + " | ".join(str(d["tiers"].get(t, 0)) for t in tiers) + " |")
        L.append("")

    if stats.get("warnings"):
        L.append("## 六、盲区提示")
        L.append("")
        L.append("已审项的结果仍然有效。请结合本次用途核对以下未审范围。")
        L.append("")
        L.append("| 提示 | 命中条数 |")
        L.append("|---|---:|")
        for w in stats["warnings"]:
            L.append(f"| {w['message']} | {w['count']} |")
        L.append("")

    L.append("## 七、逐条明细")
    L.append("")
    for row in rows:
        for index, line in enumerate(review_lines(row)):
            if isinstance(line, _CsvNumericGuidance):
                safe = "".join(f"`{part}`" if position % 2 else _md(part)
                               for position, part in enumerate(_CSV_NUMERIC_COLUMN.split(line)))
            else:
                safe = _md(line)
            L.append(("### " if index == 0 else "- ") + safe)
        L.append("")

    if failures:
        L.append("## 八、读取或审计失败")
        L.append("")
        duplicates = duplicate_ids(rows, failure_ids({"failures": failures}))
        for f in failures:
            case_id = f.get("case_id")
            label = f["source"]
            if case_id:
                label += f" · {case_id}"
                if case_id in duplicates:
                    label += "（ID 重复）"
            L.append(f"- {_md(label)}：{_md(f['reason'])}")
        L.append("")

    return "\n".join(L)


# --------------------------------------------------------------------------
# 自测
# --------------------------------------------------------------------------


def selftest() -> bool:
    ok = True

    def check(label: str, good: bool, detail: str = "") -> None:
        nonlocal ok
        print(f"  {label:<48}{'PASS' if good else 'FAIL'}"
              + (f"  {detail}" if detail and not good else ""))
        ok = ok and good

    print("=== review.py 自测 ===")

    # 1) 分类优先级：物理不可能 > 格式问题 > 缺来源
    check("物理不可能优先于格式问题",
          classify(["P0_contract", "I1_kcl_violation"], [], "AUDIT_BLOCKED")
          == "physically_impossible")
    check("只有 V2 → 数据没来源",
          classify(["V2_optimistic"], [], "AUDIT_BLOCKED") == "unverifiable")
    check("其他 BLOCK → 格式不对",
          classify(["V1_missing"], [], "AUDIT_BLOCKED") == "format_error")
    check("口径错 + 缺来源 → 先修口径（格式不对）",
          classify(["P2_temp_basis", "V2_unverified"], [], "AUDIT_BLOCKED")
          == "format_error")
    check("AUDIT_PASS → 全干净",
          classify([], [], "AUDIT_PASS") == "clean")
    check("AUDIT_REVIEW → 待人工确认",
          classify([], ["D1_out_of_domain"], "AUDIT_REVIEW") == "needs_review")

    # 2) 端到端：AI 目录能被展开，且分类与指纹都对
    ai_dir = ROOT / "cases_ai"
    if ai_dir.exists():
        found, failures = collect_cases([str(ai_dir)])
        check("收集 cases_ai/ 得到 10 条且无失败",
              len(found) == 10 and not failures, f"{len(found)}/{len(failures)}")
        if found:
            cfg = load_config()
            r = review_one(found[0][0], found[0][1], cfg, None)
            check("AI01 归入物理不可能", r["class"] == "physically_impossible", r["class"])
            check("指纹抓到 Tw= 与 Tr= 两个分节点字段",
                  any("Tw=" in f and "Tr=" in f for f in r["fingerprints"]),
                  str(r["fingerprints"]))
    else:
        check("cases_ai/ 存在", False, "目录不存在")

    # 3) 盲区提示：带 scaling 段但未启用缩放插件时要提醒
    sc_case = (ROOT / "cases" / "joint_C_stretched_45mm.json")
    if sc_case.exists():
        cfg = load_config()
        r = review_one("joint_C", load_case(sc_case), cfg, None)
        check("joint_C 未启用 scaling 时给出盲区提示",
              any("scaling" in w for w in r["warnings"]), str(r["warnings"]))
    else:
        check("joint_C 算例存在", False, "文件不存在")

    print(f"自测结果：{'全部通过' if ok else '有失败项'}")
    return ok


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------


def main(argv: List[str]) -> int:
    if argv and argv[0] == "selftest":
        return 0 if selftest() else 1
    if argv and argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0

    return diag.run_command("review", _run_review, argv)


def _run_review(argv: List[str]) -> int:
    if not argv:
        diag.zero_results("input_scan")
        print(__doc__)
        return 2
    try:
        targets, plugins = split_batch_plugins(argv)
    except PluginError as e:
        diag.event("plugin_request_invalid", logging.WARNING, stage="input_scan",
                   exception_type=type(e).__name__, message="插件参数无效")
        print(f"参数错误：{e}")
        return 2

    diag.plugin_request(plugins)
    try:
        targets, options = split_paths(targets, "--md", "--out-dir", "--compare", "--tasks", "--scope")
    except ValueError as exc:
        diag.event("output_argument_invalid", logging.WARNING, stage="output_prepare", message=str(exc))
        print(f"参数错误：{exc}")
        return 2
    purpose = str(options["--scope"]) if "--scope" in options else None
    if purpose is not None and purpose not in PURPOSES:
        print(f"未知审计用途：{purpose}")
        return 2
    output_dir = options.get("--out-dir", OUT_DIR)
    reference_path = options.get("--compare")
    mpath = options.get("--md")
    sheet = options.get("--tasks")
    if sheet is not None and sheet.suffix.lower() != ".csv":
        print("--tasks 需要一个新的 .csv 文件路径")
        return 2
    if not targets:
        diag.zero_results("input_scan")
        print("请给出要审查的目录或文件")
        return 2

    try:
        with diag.stage("config_read", source="grading.json"):
            cfg = load_config()
    except Exception as e:  # noqa: BLE001
        print(f"分级配置读取失败：{e}")
        return 2

    reference = None
    if reference_path is not None:
        try:
            with diag.stage("input_read", source="参照报告"):
                reference = read_reference(reference_path)
        except (ValueError, OSError) as exc:
            print(f"参照报告读取失败 · {exc}", file=sys.stderr)
            return 2
    protected = {ROOT / "grading.json", ROOT / "mdca_schema.json"}
    found, failures = collect_candidates(targets, parse_case_doc, arrays=True, protected=protected)
    rows: List[Dict[str, Any]] = []
    def invoke(candidate):
        return review_one(candidate.label, candidate.case, cfg, plugins, purpose=purpose,
                          csv_source=candidate.path.suffix.lower() == ".csv",
                          csv_numeric_columns=candidate.csv_numeric_columns)

    for candidate, row in run_cases_serial(found, invoke, failures, keep_failure_ids=True):
        row["input_sequence"] = candidate.sequence
        rows.append(row)
        diag.count("audited")
        if row["status"] == "AUDIT_BLOCKED":
            diag.count("blocked")

    if not rows:
        diag.zero_results("case" if found else "input_read")
        for failure in failures:
            print(f"[跳过] {failure['source']}：{failure['reason']}")
        print("没有有效的审查结果")
        return 2
    jpath = output_dir / "review.json"
    output_paths = [path for path in (jpath, mpath, sheet) if path is not None]
    exclusive = (sheet,) if sheet is not None else ()
    if mpath is not None and mpath.name.casefold() in (LEDGER_NAME, "audit.json", "review.json"):
        protected.add(mpath)
    if reference_path is not None:
        protected.add(reference_path)
    if not diag.preflight_outputs(*output_paths, inputs=protected, exclusive=exclusive):
        print("输出路径冲突，未写入报告")
        if sheet is not None:
            print("补件清单须使用新路径，以保留已有回复。")
        return 2
    duplicates = duplicate_ids(rows, failure_ids({"failures": failures}))
    for row in rows:
        if row["case_id"] in duplicates:
            note = "ID 重复，无法逐例匹配。请核实重复提交或分配独立 ID 后重跑。"
            row["guidance"].insert(0, note)
            row["tasks"].insert(0, {"kind": "DUPLICATE", "fields": "case_id",
                                    "observation": "ID 重复", "action": note})
    stats = aggregate(rows, failures)
    title = "、".join(targets)

    with diag.stage("output_prepare", source=output_dir.name):
        output_dir.mkdir(parents=True, exist_ok=True)
    report_id = "R-" + uuid4().hex
    payload = {
        "schema": "1.0",
        "title": title,
        "generated_by": "review.py",
        "report_id": report_id,
        "duplicate_ids": sorted(duplicates),
        "plugins": plugins,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "stats": stats,
        "batch_summary": {
            "input_records": len(found) + sum(f["stage"] == "input" and "sequence" in f for f in failures),
            "audited": len(rows),
            "execution_errors": sum(f["stage"] == "execution" for f in failures),
            "input_errors": sum(f["stage"] == "input" and "sequence" in f for f in failures),
            "input_file_errors": sum(f["stage"] == "input" and "sequence" not in f for f in failures),
        },
        "versions": {**rows[0]["versions"], "grading": cfg.get("version"),
                     "grading_digest": sha256_bytes(json.dumps(cfg, sort_keys=True).encode("utf-8"))},
        "trace": [row["trace"] for row in rows],
        "rows": [_review_json_row(row, report_id) for row in rows],
        "failures": failures,
    }
    if reference is not None:
        payload["comparison"] = compare_reports(reference, payload)
        print("【补件对比】")
        for line in comparison_lines(payload["comparison"]):
            print(line)
    print(f"报告编号 {payload['report_id']}")
    print_console(stats, rows, failures, title)
    reports = [(jpath, "json", lambda: _render_review_json(payload))]
    if mpath is not None:
        with diag.stage("output_prepare", source=mpath.parent.name):
            mpath.parent.mkdir(parents=True, exist_ok=True)
        reports.append((mpath, "markdown", lambda: render_markdown(
            stats, rows, failures, title, plugins, payload.get("comparison"), payload["report_id"])))
    if sheet is not None:
        with diag.stage("output_prepare", source=sheet.parent.name):
            sheet.parent.mkdir(parents=True, exist_ok=True)
        reports.append((sheet, "tasks", lambda: render_tasks(rows, failures, payload["report_id"])))
    publish_reports(*reports, exclusive=exclusive)
    print(f"\nJSON：{jpath}")
    if mpath is not None:
        print(f"Markdown：{mpath}")
    if sheet is not None:
        print(f"补件清单：{sheet}")

    # 退出码只表示「审查本身是否完成」：0 = 完成，2 = 有读取/审计失败。
    # 「发现了物理不可能」是审查的正常产出，不该让管道报错——
    # 需要按结果门禁时请读 out/review.json 的 stats.classes。
    return 0 if not failures else 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

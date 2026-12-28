"""读取已生成的 audit.json，定位线索和解释留存证据。"""
from __future__ import annotations

from collections import Counter
import math
import ntpath
import re
from pathlib import Path

from .audit_result import read_audit_cases, read_report_json, report_issues
from .case_io import _check_json_values
from .check_catalog import finding_check as _finding_check
from .thermal_receipt import thermal_receipt_warning


UNRECORDED = "报告未记录"
THERMAL_LEGACY = {"I1_thermal_kcl": "I1_kcl", "I2_implied_resistance": "I2_implied"}
REQUESTS = {
    "kcl_missing_pcu_in_rsa": "定子到环境支路热流记录与铜损分配",
    "unconverged_cold": "冷态及热态铜损和铜损温度修正记录",
    "unconverged_1step": "每轮温度与更新后铜损的迭代记录",
    "kcl_pfe_through_rws": "绕组和定子损耗注入点及各支路热流记录",
    "kcl_missing_peddy": "涡流去向、损耗分项和定子热流记录",
    "topo_rotor_on_winding": "转子热阻连接图、转子涡流及节点测温位置",
}
FORMULAS = {
    "I1_thermal_kcl": {"basis": "被动稳态热网络的节点热流守恒与铜损温度反馈",
                       "residual_direction": "申报温度减模型复算温度"},
    "I2_implied_resistance": {"basis": "由节点温差与相应支路损耗反推隐含热阻"},
}
CONTEXT_FIELDS = ("load_case", "node", "unit", "temp_basis")


def load_report(path):
    """只读取显式提供的报告，不读取其中的来源路径。"""
    document = read_report_json(Path(path))
    _check_json_values(document)
    entries = list(read_audit_cases(document))
    if not entries:
        raise ValueError("审计报告没有案例")
    for entry in entries:
        case_id = entry["report"].get("case_id")
        if not isinstance(case_id, str) or not case_id.strip():
            raise ValueError("审计报告缺少有效的 case_id")
    return entries


def select_case(entries, case_id=None, sequence=None):
    matches = [e for e in entries
               if (case_id is None or e["report"].get("case_id") == case_id)
               and (sequence is None or e["report"].get("input_sequence") == sequence)]
    if not matches:
        raise ValueError("没有匹配的案例。请核对 --case 或报告记录的 --sequence")
    if len(matches) != 1:
        choices = "、".join(f"{e['report'].get('case_id')} / {e['report'].get('input_sequence', UNRECORDED)}"
                            for e in matches)
        raise ValueError(f"匹配多个案例。请按 --case 或报告记录的 --sequence 选择（{choices}）")
    return matches[0]


def _context(entry):
    from .execution_archive import EXECUTION_ARCHIVE_FIELD, execution_archive_conflicts

    report, engineering = entry["report"], entry["engineering_audit"] or {}
    original = engineering.get("original_input")
    provenance = report.get("provenance") or {}
    result = {
        "case_id": report.get("case_id"), "input_sequence": report.get("input_sequence"),
        "status": engineering.get("status"), "legacy_status": entry["legacy_status"],
        "purpose": engineering.get("purpose"), "coverage": engineering.get("coverage"),
        "result_version": engineering.get("version"), "required_configuration": engineering.get("required_configuration"),
        "status_reasons": engineering.get("status_reasons"),
        "source_file": report.get("source_file"), "execution": engineering.get("execution"),
        "case_hash": provenance.get("case_hash"), "code_digest": provenance.get("code_digest"),
        "sources": provenance.get("sources"),
        "inputs": original if isinstance(original, dict) else {
            key: report.get(key) for key in ("params", "reported", "limits", "meta", "operating_points")
        },
        "original_inputs_available": isinstance(original, dict),
        "effective_params": report.get("params"),
        "params_overwritten": report.get("params_overwritten"),
        "declarations": engineering.get("declarations"),
    }
    warning = thermal_receipt_warning(report)
    if warning:
        result["archive_warning"] = warning
    conflicts = execution_archive_conflicts(report)
    if conflicts:
        result[EXECUTION_ARCHIVE_FIELD] = conflicts
    return result


def _legacy_check(report, check):
    consistency = report.get("consistency") or {}
    coverage = consistency.get("coverage") or {}
    ran = consistency.get("checks_run", coverage.get("audited", []))
    skipped = next((row for row in coverage.get("skipped", []) if row.get("check") == check), None)
    detail = (consistency.get("electromagnetic") or {}).get(check)
    if check in THERMAL_LEGACY:
        detail = (consistency.get("thermal_single") or {}).get(THERMAL_LEGACY[check])
    if check not in ran and skipped is None and detail is None:
        raise ValueError(f"报告未记录该判据 {check}")
    executed = True if check in ran else False if skipped is not None else None
    return {"check": check, "executed": executed, "status": "EXECUTED" if executed else
            "SKIPPED" if executed is False else None,
            "reason": (skipped or {}).get("reason"), "missing_fields": (skipped or {}).get("missing"),
            "invalid_units": (skipped or {}).get("invalid_units"), "nodes": None, "required": None,
            "evidence": detail if executed else None}


def _comparison_view(row, details=None, check=None):
    """分列报告原文、配置和报告实际留存的比较量。"""
    row = row or {}
    evidence = row.get("evidence") or {}
    raw = evidence.get("comparison", (details or {}).get("comparison"))
    actual = None if row.get("executed") is False else raw
    configuration = None
    if isinstance(raw, dict) and (row.get("check") or check) == "I1_thermal_kcl":
        configured = {
            "gain_threshold", "gain_operator", "residual_operator", "candidate_operator",
            "Tw_limit_K", "Tw_window_K", "Tr_limit_K", "Tr_window_K",
        }
        configuration = {key: raw[key] for key in raw if key in configured} or None
        if actual is not None:
            actual = dict(raw)
            for node in ("Tw", "Tr"):
                if f"{node}_residual_K" not in raw:
                    actual = {key: value for key, value in actual.items() if not key.startswith(f"{node}_")}
            if not any(f"{node}_residual_K" in raw for node in ("Tw", "Tr")):
                actual.pop("residual_operator", None)
                actual.pop("candidate_operator", None)
    return {"comparison": actual, "comparison_raw": raw, "comparison_configuration": configuration}


def explain(entry, check):
    """展示记录中的执行条件、原始输入、问题和比较量。"""
    return _explain(entry, check, _context(entry))


def _explain(entry, check, context):
    report = entry["report"]
    records = (entry["engineering_audit"] or {}).get("checks") or []
    row = next((item for item in records if item["check"] == check), None)
    if row is None:
        row = _legacy_check(report, check)
    found = report_issues(report)
    dependencies = set(row.get("depends_on") or row.get("required_fields") or row.get("missing_fields") or ())
    dependencies.update(row.get("invalid_units") or ())
    codes = set(row.get("finding_codes") or ())
    physical_codes = {item["code"] for item in (report.get("consistency") or {}).get("issues", [])}
    linked = [item for item in found if (item["code"] in codes and _finding_check(item["code"]) == check)
              or (not row.get("executed") and dependencies.intersection(item.get("params", []))
                  and (item["code"] not in physical_codes or item["code"] == "V6_positive"))]
    formulas = FORMULAS.get(check)
    if formulas or check.startswith(("C1", "C2", "C3", "I3", "I4")):
        formulas = {**(formulas or {}), "reference": "docs/公式依据.md",
                    "constraint_version": (report.get("provenance") or {}).get("constraint_version")}
    return {**context, "mode": "explain", "check": row, "findings": linked,
            **_comparison_view(row), "formula": formulas, "other_checks": [
                item for item in records if item["check"] != check
            ], "missing_note": UNRECORDED}


def _saved_candidates(detail):
    candidates = []
    for node in ("Tw", "Tr"):
        modern = detail.get(f"{node}_fingerprint_candidates")
        if isinstance(modern, list):
            candidates.extend((node, row) for row in modern)
        elif detail.get(f"{node}_fingerprint"):
            candidates.append((node, {"fingerprint": detail[f"{node}_fingerprint"],
                                      "value_C": detail.get(f"{node}_fingerprint_value_C"),
                                      "diff_K": detail.get(f"{node}_fingerprint_diff_K")}))
    if detail.get("fingerprint"):
        candidates.append((None, {"fingerprint": detail["fingerprint"]}))
    return candidates


def _candidate_context(inputs, node):
    record = (inputs.get("reported") or inputs.get("_ai_reported") or {}).get(node)
    if record is None:
        record = (inputs.get("params") or {}).get(node)
    tags = (record.get("palette") or {}) if isinstance(record, dict) else {}
    unit = record.get("unit") if isinstance(record, dict) else "C" if record is not None else None
    if unit in ("°C", "℃", "c", "°c"):
        unit = "C"
    return {"node": node, "unit": unit, "temp_basis": tags.get("temp_basis"),
            "load_case": tags.get("load_case") or (inputs.get("meta") or {}).get("load_case")}


def _origin_identity(value, *, case_id=None):
    """按声明类型识别来源，普通业务 ID 保留原拼写和大小写。"""
    value = value.strip()
    prefix, separator, payload = value.partition(":")
    if separator and prefix.lower() == "case":
        return "id", payload.strip()
    # 合法案例 ID 也可能由 64 个十六进制字符组成。只消歧与本案完全匹配的裸标识。
    if not separator and value == case_id:
        return "id", value
    digest = payload.strip() if separator and prefix.lower() == "sha256" else value
    if re.fullmatch(r"[a-fA-F0-9]{64}", digest):
        return "sha256", digest.lower()
    if separator and prefix.lower() == "path":
        return "path", ntpath.normcase(ntpath.normpath(payload.strip()))
    if "/" in value or "\\" in value:
        return "path", ntpath.normcase(ntpath.normpath(value))
    return "id", value


def _origin_label(identity):
    kind, value = identity
    return value if kind == "id" else f"{kind}:{value}"


def _report_origin_keys(report):
    provenance = report.get("provenance") or {}
    source_path = report.get("source_file")
    case_id = report.get("case_id")
    origins = {_origin_identity("case:" + case_id)} if isinstance(case_id, str) and case_id.strip() else set()
    paths = [source_path]
    hashes = [provenance.get("case_hash"), provenance.get("legacy_case_hash")]
    for source in provenance.get("sources") or []:
        path = source.get("path")
        paths.append(path)
        hashes.extend((source.get("actual"), source.get("expected")))
        if source_path and path and not ntpath.isabs(path):
            paths.append(ntpath.join(ntpath.dirname(source_path), path))
    for path in paths:
        if isinstance(path, str) and path.strip():
            origins.update((_origin_identity(path), _origin_identity("path:" + path)))
    for digest in hashes:
        if isinstance(digest, str) and re.fullmatch(r"[a-fA-F0-9]{64}", digest.strip()):
            origins.add(_origin_identity(digest))
    return origins


def _evidence_status(item, expected, report):
    actual = item.get("context") or {}
    conflicts = ["scope_conflict:" + key for key in CONTEXT_FIELDS if expected.get(key) is not None and
                 actual.get(key) is not None and expected[key] != actual[key]]
    missing = ["scope_unrecorded:" + key for key in CONTEXT_FIELDS
               if expected.get(key) is None or actual.get(key) is None]
    source = item.get("source") or {}
    roots = source.get("roots")
    if (not isinstance(roots, list) or not roots or
            not all(isinstance(root, str) and root.strip() for root in roots)
            or source.get("verified") is not True or not item.get("observation")):
        return "pending", ["independent_verified_origin_unrecorded", *conflicts, *missing], []

    bounds = item.get("range")
    range_source = bounds.get("source") if isinstance(bounds, dict) else None
    origins = _report_origin_keys(report)
    references = roots + ([range_source] if isinstance(range_source, str) and range_source.strip() else [])
    if any(_origin_identity(reference, case_id=report.get("case_id")) in origins for reference in references):
        # 合并陈述含有本案输入时，不能把其中的其他根单独算作反证或支持。
        return "pending", ["derived_from_audit_input", *conflicts, *missing], []

    if conflicts:
        return "counterevidence", conflicts, []
    if bounds is not None:
        if not isinstance(range_source, str) or not range_source.strip() or bounds.get("status") not in (
            "inside", "outside"
        ):
            missing.append("range_basis_unrecorded")
        elif bounds["status"] == "outside" and not missing:
            return "counterevidence", ["outside_documented_range"], sorted(set(roots))
    if missing:
        return "pending", missing, []
    relation = item.get("relation")
    if relation not in ("supports", "contradicts"):
        return "pending", ["relation_unrecorded"], []
    return ("supports" if relation == "supports" else "counterevidence"), [], sorted(set(roots))


def _unique_comparison(record, expected):
    """仅显示报告明确给出的同口径、唯一可反推差量。"""
    comparison = record.get("unique_comparison")
    if not isinstance(comparison, dict) or comparison.get("unique") is not True:
        return None
    left, right = comparison.get("declared"), comparison.get("reference")
    if not isinstance(left, dict) or not isinstance(right, dict):
        return None
    fields = ("field", "unit", "temp_basis", "load_case", "node")
    if not all(left.get(key) and left[key] == right.get(key) for key in fields):
        return None
    if any(left[key] != expected[key] for key in ("node", "load_case", "temp_basis")):
        return None
    values = (left.get("value"), right.get("value"))
    if not all(type(value) in (int, float) and math.isfinite(value) for value in values):
        return None
    delta = values[1] - values[0]
    if not math.isfinite(delta):
        return None
    return {**{key: left[key] for key in fields}, "declared": values[0], "reference": values[1],
            "reference_minus_declared": delta}


def _rank_candidates(report, inputs, finding):
    candidates = []
    extra = report.get("candidate_evidence") or []
    for node, saved in _saved_candidates(finding.get("detail") or {}):
        candidate_id = saved["fingerprint"]
        expected = _candidate_context(inputs, node)
        result = {"id": candidate_id, "node": node, "match": saved,
                  "support": [], "counterevidence": [], "pending": [], "requests": [
                      REQUESTS.get(candidate_id, saved.get("check") or "提供可独立区分该线索的原始证据"),
                  ]}
        roots, differences = set(), []
        for item in extra:
            if item.get("finding") != finding["code"] or item.get("candidate") != candidate_id:
                continue
            kind, reasons, origins = _evidence_status(item, expected, report)
            result["support" if kind == "supports" else kind].append(
                {"record": item, "reasons": reasons, "original_sources": origins})
            if kind == "supports":
                roots.update(_origin_identity(origin) for origin in origins)
                difference = _unique_comparison(item, expected)
                if difference is not None and difference not in differences:
                    differences.append(difference)
        result["independent_support"] = sorted(roots)
        result["difference"] = differences[0] if len(differences) == 1 else None
        if not result["support"] and not result["counterevidence"]:
            result["pending"].append({"reasons": ["independent_evidence_unrecorded"]})
        candidates.append(result)

    shared = Counter(root for candidate in candidates for root in candidate["independent_support"])
    for candidate in candidates:
        candidate["distinguishing_support"] = [root for root in candidate["independent_support"] if shared[root] == 1]
        candidate["group"] = ("counterevidence" if candidate["counterevidence"] else
                              "supported" if candidate["support"] else "pending")
        candidate["priority"] = None
    # 反证先展示；待核证据不计票。命中温差不参与排序。
    group_order = {"counterevidence": 0, "supported": 1, "pending": 1}
    candidates.sort(key=lambda c: (group_order[c["group"]], -len(c["distinguishing_support"]), c["id"],
                                   c["node"] or ""))
    scored = sorted({len(c["distinguishing_support"]) for c in candidates if c["group"] != "counterevidence"},
                    reverse=True)
    for candidate in candidates:
        if candidate["group"] != "counterevidence":
            candidate["priority"] = scored.index(len(candidate["distinguishing_support"])) + 1
        else:
            candidate["difference"] = None
    # 只在有可比较同组同字段记录时并列展示差量。
    for priority in range(1, len(scored) + 1):
        peers = [c for c in candidates if c["priority"] == priority]
        keys = ("field", "unit", "temp_basis", "load_case", "node")
        for candidate in peers:
            difference = candidate["difference"]
            if difference is not None and not any(
                other is not candidate and other["difference"]
                and other["independent_support"] == candidate["independent_support"]
                and all(difference[key] == other["difference"][key] for key in keys) for other in peers
            ):
                candidate["difference"] = None
    for candidate in candidates:
        for field in ("independent_support", "distinguishing_support"):
            candidate[field] = sorted(_origin_label(identity) for identity in candidate[field])
    return candidates


def locate(entry, finding_code=None):
    """保留异常和所有原命中，仅对核对线索排序。"""
    return _locate(entry, finding_code, _context(entry))


def _locate(entry, finding_code, context):
    report = entry["report"]
    findings = []
    for finding in report_issues(report):
        if finding_code is not None and finding["code"] != finding_code:
            continue
        if finding_code is None and finding.get("severity") not in ("BLOCK", "REVIEW"):
            continue
        details = finding.get("detail") or {}
        owner = _finding_check(finding["code"])
        check = None if owner is None else next(
            (row for row in (entry["engineering_audit"] or {}).get("checks", [])
             if row.get("check") == owner and finding["code"] in row.get("finding_codes", [])), None)
        comparison = _comparison_view(check, details, owner)
        candidates = _rank_candidates(report, context["inputs"], finding)
        findings.append({**finding, **comparison, "candidates": candidates,
                         "candidates_recorded": bool(candidates) or any(
                             key.endswith("_fingerprint_candidates") for key in details)})
    if finding_code is not None and not findings:
        raise ValueError(f"没有匹配的异常 {finding_code}")
    unreviewed = [row["check"] for row in (entry["engineering_audit"] or {}).get("checks", [])
                  if row.get("required") and row.get("status") in ("SKIPPED", "PARTIAL")]
    return {**context, "mode": "locate", "findings": findings, "missing_note": UNRECORDED,
            "unreviewed_checks": unreviewed,
            "next_action": "explain" if context["status"] == "INCOMPLETE" and not findings else None}


def _archive_queries(entry, checks):
    """单案聚合共用一次核对后的上下文。"""
    context = _context(entry)
    return _locate(entry, None, context), {check: _explain(entry, check, context) for check in checks}

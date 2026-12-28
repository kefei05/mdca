#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
MDCA 四档分级（配置驱动，规则不写死）
=====================================

四档（纠偏基线 6.5 节 C1）：

    淘汰      模型层明确违规、耦合失稳、或硬拦截属明确违规 → 不值得再看
    继续优化  通过但有改进空间（裕度小、贴边）→ 值得再跑一轮设计
    人工复核  结论不确定（REVIEW/UNKNOWN）、缺校准、外推、超域、翻转 → 人必须看
    送外部    通过 + 校准有效 + 在域内 + 裕度充足 → 值得送 Motor-CAD / Maxwell

硬约束（C2）：**分级只能比原状态更保守。MODEL_REVIEW 与 SOLVER_UNKNOWN 永不能升到「送外部」。**

规则来源：`grading.json`，带 version 与 changelog。改规则必须升版本并写理由。

用法：
    python -m mdca.grading selftest
    python -m mdca.grading out/audit.json        # 对已有审计结果分级
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from math import isfinite
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from .audit_result import ReportReadError, WINDING_LIMIT_BASIS_REASON, read_report_json
from .precision import shortest_fraction
from .engineering_display import (coverage_text, engineering_state, external_review,
                                  thermal_interval_lines, unreviewed_lines, winding_limit_note)
from .thermal_receipt import INVALID_THERMAL_EQUILIBRIUM, read_thermal_receipt, thermal_receipt_conflict

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "grading.json"

TIER_ORDER = {"eliminate": 0, "manual": 1, "refine": 2, "external": 3}
# 冲突时取更保守（序号小）的一方
TIER_LABEL = {"eliminate": "淘汰", "manual": "人工复核",
              "refine": "继续优化", "external": "送外部"}


def load_config(path: Optional[Path] = None) -> Dict[str, Any]:
    p = path or CONFIG_PATH
    return json.loads(p.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------
# 从审计报告提取特征
# --------------------------------------------------------------------------


def _extract_features(report: Dict[str, Any], cfg: Dict[str, Any]):
    audit = report.get("audit")
    audit = audit if isinstance(audit, dict) else {}
    status = audit.get("overall_status")
    raw_reasons = audit.get("reasons")
    reasons = [str(r) for r in raw_reasons] if isinstance(raw_reasons, (list, tuple)) else []

    validation = report.get("validation") or {}
    codes: Set[str] = {i.get("code") for i in (validation.get("issues") or [])
                       if i.get("severity") == "BLOCK"}

    kinds = cfg.get("block_kinds") or {}
    hard = set(kinds.get("hard_violation") or [])
    soft = set(kinds.get("data_issue") or [])

    block_kind = None
    if validation.get("blocked"):
        block_kind = "hard_violation" if (codes & hard) else (
            "data_issue" if (codes & soft) else "data_issue")

    receipt = read_thermal_receipt(report)
    limit_unavailable = receipt.source == WINDING_LIMIT_BASIS_REASON
    flags: Set[str] = set()
    joined = " ".join(reasons)
    if "D1_out_of_domain" in joined:
        flags.add("out_of_domain")
    if "S2_extrapolation" in joined:
        flags.add("extrapolation")
    if not limit_unavailable:
        if (report.get("stress_tests") or {}).get("decision_flipped"):
            flags.add("stress_flipped")
        if "linear_model_out_of_validity" in joined:
            flags.add("model_invalid")

    margin = receipt.margin_K
    raw_recorded = receipt.has_unrounded_margin
    cal = report.get("calibration") or {}
    return {
        "overall_status": status,
        "block_kind": block_kind,
        "blocked": bool(validation.get("blocked")),
        "block_codes": sorted(c for c in codes if c),
        "flags": sorted(flags),
        "margin_K": None if margin is None else round(margin, 3),
        "distance_to_limit_K": None if margin is None else round(abs(margin), 3),
        "margin_unrounded_K": margin if raw_recorded else None,
        "distance_to_limit_unrounded_K": abs(margin) if raw_recorded else None,
        "margin_source": receipt.source,
        "calibration_present": bool(cal.get("present")),
        "delta_cal_K": float(cal.get("delta_cal_K") or 0.0),
    }, receipt.exact_margin_K


def extract_features(report: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    return _extract_features(report, cfg)[0]


# --------------------------------------------------------------------------
# 规则匹配
# --------------------------------------------------------------------------


def _match(when: Dict[str, Any], feat: Dict[str, Any], cfg: Dict[str, Any], *, exact_margin=None) -> bool:
    th = cfg.get("thresholds") or {}

    for key, allowed in when.items():
        if key == "overall_status":
            if feat["overall_status"] not in allowed:
                return False
        elif key == "block_kind":
            if feat["block_kind"] not in allowed:
                return False
        elif key == "calibration_present":
            if feat["calibration_present"] not in allowed:
                return False
        elif key == "flags":
            if not all(f in feat["flags"] for f in allowed):
                return False
        elif key in ("margin_below", "distance_to_limit_below"):
            distance = key == "distance_to_limit_below"
            limit = float(th.get(allowed, 5.0 if distance else 10.0))
            if exact_margin is not None:
                value = abs(exact_margin) if distance else exact_margin
                limit = shortest_fraction(limit)
            else:
                feature = "distance_to_limit" if distance else "margin"
                value = feat.get(feature + "_unrounded_K")
                if value is None:
                    value = feat[feature + "_K"]
            if value is None or value >= limit:
                return False
        else:
            return False
    return True


def grade(report: Dict[str, Any], cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    from .execution_archive import (EXECUTION_ARCHIVE_FIELD, EXECUTION_HOLD, EXECUTION_RECEIPT_CONFLICT,
                                    execution_archive_conflicts)

    cfg = cfg or load_config()
    feat, exact_margin = _extract_features(report, cfg)

    limit_unavailable = feat["margin_source"] == WINDING_LIMIT_BASIS_REASON
    hit = None
    for rule in cfg.get("rules", []):
        if (limit_unavailable or feat["margin_source"] == INVALID_THERMAL_EQUILIBRIUM) and rule["tier"] == "external":
            continue
        if _match(rule.get("when") or {}, feat, cfg, exact_margin=exact_margin):
            hit = {"tier": rule["tier"], "rule": rule["id"], "reason": rule["reason"]}
            break

    if hit is None:
        hit = {"tier": "manual", "rule": "fallback",
               "reason": "无规则命中，保守归入人工复核"}

    if limit_unavailable and hit["rule"] in ("fallback", "E1_model_fail"):
        hit["reason"] = (winding_limit_note(report.get("engineering_audit"))
                         or "绕组温度申报与限值类型不同，温度裕量停用。")
        if "rotor_over_magnet_limit" in (report.get("verdict_point") or {}).get("reasons", ()):
            hit["reason"] = "转子点值超过磁钢上限。" + hit["reason"]

    # C2 硬约束：REVIEW / UNKNOWN 永不能升到「送外部」
    if feat["overall_status"] in ("MODEL_REVIEW", "SOLVER_UNKNOWN") \
            and hit["tier"] == "external":
        hit = {"tier": "manual", "rule": "C2_forced",
               "reason": "原状态为 REVIEW/UNKNOWN，按 C2 强制降为人工复核"}

    grading = {
        "tier": hit["tier"],
        "tier_label": TIER_LABEL[hit["tier"]],
        "rule": hit["rule"],
        "reason": hit["reason"],
        "grading_version": cfg.get("version"),
        "features": feat,
    }
    conflicts = execution_archive_conflicts(report)
    if conflicts:
        grading[EXECUTION_ARCHIVE_FIELD] = conflicts
        grading["legacy_grade"] = {key: grading[key] for key in ("tier", "tier_label", "rule", "reason")}
        if grading["tier"] == "external":
            grading.update(tier="manual", tier_label=TIER_LABEL["manual"], rule=EXECUTION_RECEIPT_CONFLICT,
                           reason=EXECUTION_HOLD)
    return grading


# --------------------------------------------------------------------------
# 自测
# --------------------------------------------------------------------------


def _mk(status: str, *, blocked=False, codes=(), margin=None, cal=True,
        reasons=(), flipped=False, interval=None) -> Dict[str, Any]:
    rep = {
        "audit": {"overall_status": status, "reasons": list(reasons)},
        "validation": {
            "blocked": blocked,
            "issues": [{"code": c, "severity": "BLOCK"} for c in codes],
        },
        "calibration": {"present": cal, "delta_cal_K": 33.0},
        "limits": {"Tw_max": 155.0},
        "stress_tests": {"decision_flipped": flipped},
        "temperature": {"winding_corrected_C": None if margin is None else 155.0 - margin,
                        "winding_corrected_interval_C": interval},
    }
    return rep


def selftest() -> bool:
    cfg = load_config()
    ok = True
    print(f"=== 分级自测（配置版本 {cfg.get('version')}）===")

    def check(label: str, rep: Dict[str, Any], expect: str) -> None:
        nonlocal ok
        got = grade(rep, cfg)["tier"]
        good = got == expect
        print(f"  {label:<40}{TIER_LABEL.get(got, got):>8}"
              f"  期望 {TIER_LABEL.get(expect, expect):<8}{'PASS' if good else 'FAIL'}")
        ok = ok and good

    check("MODEL_FAIL → 淘汰", _mk("MODEL_FAIL"), "eliminate")
    check("COUPLING_FAILED → 淘汰", _mk("COUPLING_FAILED"), "eliminate")
    check("口径冲突（hard）→ 淘汰",
          _mk("SOLVER_UNKNOWN", blocked=True, codes=("V3_palette_mix",)), "eliminate")
    check("未验证数据（soft）→ 人工复核",
          _mk("SOLVER_UNKNOWN", blocked=True, codes=("V2_unverified",)), "manual")
    check("MODEL_REVIEW → 人工复核", _mk("MODEL_REVIEW"), "manual")
    check("POINT_PASS 但缺校准 → 人工复核",
          _mk("POINT_PASS", margin=40, cal=False), "manual")
    check("POINT_PASS 超适用域 → 人工复核",
          _mk("POINT_PASS", margin=40, reasons=["D1_out_of_domain"]), "manual")
    check("POINT_PASS 压力翻转 → 人工复核",
          _mk("POINT_PASS", margin=40, flipped=True), "manual")
    check("POINT_PASS 裕度 5K → 继续优化",
          _mk("POINT_PASS", margin=5, cal=True), "refine")
    check("POINT_PASS 裕度 40K → 送外部",
          _mk("POINT_PASS", margin=40, cal=True), "external")
    check("C2：REVIEW 不得升到送外部",
          _mk("MODEL_REVIEW", margin=100, cal=True), "manual")

    # C2 的正面用例：区间上界裕度充足但状态是 BOX_PASS
    check("BOX_PASS 裕度 30K → 送外部",
          _mk("BOX_PASS", margin=30, cal=True), "external")

    # grading-1.3：A 路三状态（无温度结论）
    check("AUDIT_PASS → 继续优化（不送外部）",
          _mk("AUDIT_PASS"), "refine")
    check("AUDIT_PASS 但无校准 → 人工复核",
          _mk("AUDIT_PASS", cal=False), "manual")
    check("AUDIT_REVIEW → 人工复核",
          _mk("AUDIT_REVIEW"), "manual")
    check("AUDIT_BLOCKED + 硬违规 → 淘汰",
          _mk("AUDIT_BLOCKED", blocked=True, codes=("V3_palette_mix",)), "eliminate")
    check("AUDIT_BLOCKED + 数据问题 → 人工复核",
          _mk("AUDIT_BLOCKED", blocked=True, codes=("V2_unverified",)), "manual")

    print(f"自测结果：{'全部通过' if ok else '有失败项'}")
    return ok


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


_INVALID_GRADING_REPORT = "分级报告结构无效"


def _read_grading_reports(raw):
    if isinstance(raw, dict):
        reports = raw["reports"] if "reports" in raw else [raw]
    else:
        reports = raw
    if not isinstance(reports, list) or any(not isinstance(report, dict) for report in reports):
        raise ReportReadError(_INVALID_GRADING_REPORT)
    return reports


def _validate_grading_report(report):
    # 缺省的旧字段仍可读取，显式提供的校验和一致性记录须有可用结构。
    for key in ("validation", "consistency"):
        section = report.get(key, {})
        if not isinstance(section, dict):
            raise ReportReadError(_INVALID_GRADING_REPORT)
        issues = section.get("issues", [])
        if not isinstance(issues, list) or any(
                not isinstance(issue, dict)
                or not isinstance(issue.get("code"), str) or not issue["code"].strip()
                or issue.get("severity") not in ("INFO", "WARN", "REVIEW", "BLOCK")
                for issue in issues):
            raise ReportReadError(_INVALID_GRADING_REPORT)

    for key in ("audit", "calibration", "model", "stress_tests", "temperature", "verdict_point", "verdict_box"):
        if report.get(key) is not None and not isinstance(report[key], dict):
            raise ReportReadError(_INVALID_GRADING_REPORT)
    for section, key in (("audit", "reasons"), ("consistency", "checks_run"),
                         ("verdict_point", "reasons"), ("verdict_box", "reasons")):
        items = (report.get(section) or {}).get(key, [])
        if not isinstance(items, list) or any(not isinstance(item, str) or not item.strip() for item in items):
            raise ReportReadError(_INVALID_GRADING_REPORT)
    for section, key in (("validation", "blocked"), ("consistency", "ran"),
                         ("calibration", "present"), ("stress_tests", "decision_flipped")):
        values = report.get(section) or {}
        if key in values and type(values[key]) is not bool:
            raise ReportReadError(_INVALID_GRADING_REPORT)

    status = (report.get("audit") or {}).get("overall_status")
    if status is not None and not isinstance(status, str):
        raise ReportReadError(_INVALID_GRADING_REPORT)
    delta = (report.get("calibration") or {}).get("delta_cal_K")
    if delta is not None and (type(delta) not in (int, float, str) or not isfinite(float(delta))):
        raise ReportReadError(_INVALID_GRADING_REPORT)


def _grading_lines(reports, cfg):
    from .execution_archive import EXECUTION_ARCHIVE_FIELD, EXECUTION_HOLD
    from .thermal_receipt import thermal_receipt_warning

    yield "=" * 78
    yield f"工程状态与旧版四档（配置 {cfg.get('version')}）"
    yield "=" * 78
    yield "旧版状态、档位和规则仅作兼容记录。"
    states, tiers = Counter(), Counter()
    for rep in reports:
        graded = grade(rep, cfg)
        conflicts = graded.get(EXECUTION_ARCHIVE_FIELD, ())
        legacy_grade = graded.get("legacy_grade", graded)
        legacy = graded["features"]["overall_status"]
        result = rep.get("engineering_audit")
        state, reasons = engineering_state(
            result, legacy, case_id=rep.get("case_id"), consistency=rep.get("consistency"),
            blocked=graded["features"]["blocked"] or bool(graded["features"]["block_codes"]))
        states[state] += 1
        tiers[legacy_grade["tier"]] += 1
        warning = thermal_receipt_warning(rep)
        state_text = f"工程状态 {state}"
        review = external_review(state, graded["tier"])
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
        yield (f"{str(rep.get('case_id'))[:32]} · {state_text} · {review}"
               f" · 旧版状态 {legacy} · 旧版分级 {legacy_grade['tier_label']} · 旧版规则 {legacy_grade['rule']}")
        if reasons:
            yield "  工程原因 " + "、".join(reasons)
        if warning:
            yield f"  存档热证据存在矛盾或缺损（{warning}），请核对原报告"
        for conflict in conflicts:
            yield f"  执行凭据冲突 · {conflict['path']} · {conflict['check'] or '整案'}"
        features = graded["features"]
        note = winding_limit_note(result)
        if note:
            yield "  " + note
        elif not warning:
            if features["margin_unrounded_K"] is not None:
                yield f"  分级裕量 {features['margin_unrounded_K']} K（未舍入，{features['margin_source']}）"
            elif features["margin_K"] is not None:
                yield "  分级裕量原始精度未记录，沿用旧报告展示值"
        yield "  " + coverage_text(result)
        for detail in unreviewed_lines(result):
            yield "  " + detail
        for detail in thermal_interval_lines(result, hide_temperatures=bool(warning)):
            yield "  " + detail
    yield ""
    yield "工程状态汇总：" + "  ".join(f"{state} {states[state]}" for state in ("PASS", "BLOCK", "INCOMPLETE", "UNKNOWN"))
    yield "旧版档位汇总（兼容记录）：" + "  ".join(
        f"{TIER_LABEL[t]} {tiers[t]}" for t in ("eliminate", "refine", "manual", "external"))


def print_grades(path: Path) -> int:
    cfg = load_config()
    try:
        reports = _read_grading_reports(read_report_json(path))
        for report in reports:
            _validate_grading_report(report)
        text = "\n".join(_grading_lines(reports, cfg))
        text.encode("utf-8")
    except ReportReadError as exc:
        print(f"报告分级失败 · {exc}", file=sys.stderr)
        return 2
    except (ArithmeticError, AttributeError, KeyError, RecursionError, TypeError, ValueError):
        print(f"报告分级失败 · {_INVALID_GRADING_REPORT}", file=sys.stderr)
        return 2
    print(text)
    return 0


def main(argv: List[str]) -> int:
    if not argv or argv[0] == "selftest":
        return 0 if selftest() else 1
    return print_grades(Path(argv[0]))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

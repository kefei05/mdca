#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
MDCA 统一入口：A 路审计（默认）+ B 路插件（可选）
=================================================

定位：

    A 路（主线）  不产生数据，只判断别人给的数据能不能用
    B 路（插件）  自己算温度，需要独立热阻与实测，**默认关闭**

本文件只做编排，不写物理：

    palette.py          口径层（字段定义、冲突规则、Markdown 扫描）
    schema.py           契约层（结构校验）
    provenance.py       溯源层（sha256、代码指纹、append-only 账本）
    grading.py          分级层（六状态 → 四档）
    plugins.py          插件注册表与开关（无业务逻辑）
    plugin_thermal.py   B 路：两热阻 / 三节点 / 区间 / 压力测试
    plugin_scaling.py   B 路：几何缩放律 → Rws/Rsa/Rrs
    mdca.py                  编排（校验 → 拦截 → 计算 → 判定 → 报告）  ← 本文件

A 路的结论词汇（与温度无关）：

    AUDIT_PASS     口径、契约、溯源全部过审
    AUDIT_REVIEW   有需人工确认项（超域 / 外推 / 未验证但声明保守 / 基准数据）
    AUDIT_BLOCKED  有硬拦截（契约 / 单位 / 口径冲突 / 哈希 / 负值 / 区间）

**AUDIT_PASS 只表示「这批数据没有明显口径毛病」，不表示「数据可信」，
更不表示「这台电机合格」。** 请同时核对自洽性判据的执行范围和未审项目。

用法：

    python -m mdca audit cases/ --scope thermal          # I1、I2 必审
    python -m mdca audit docs/预审模板.csv --out-dir out/trial   # 独立报告和账本
    python -m mdca review docs/预审模板.csv --out-dir out/trial --md out/trial/review.md
    python -m mdca review --help                         # 补件重跑说明
    python -m mdca audit cases/ --plugins thermal,scaling  # B 路：叠加温度计算
    python -m mdca query-bundle audit.json              # 只读聚合，输出 JSON
    python -m mdca locate audit.json --case CASE_ID
    python -m mdca explain audit.json --case CASE_ID --check I1_thermal_kcl
    python -m mdca validate cases/joint_A_body_conduction.json
    python -m mdca palette <md文件或目录>                  # 口径审计（转发）
    python -m mdca plugins                               # 列插件与开关状态
    python -m mdca selftest                              # A 路冒烟
    python -m mdca selftest --plugins thermal            # A 路 + B 路冒烟
    python -m mdca check 300                             # A 路边界算例
    python -m mdca check 300 --plugins thermal,scaling   # A + B 路全量自检
"""


from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List

from . import run_diagnostics as diag
from .audit_core import (
    AUDIT_BLOCKED, AUDIT_PASS, AUDIT_REVIEW, CONSTRAINT_VERSION, INTERVAL_CAPABLE,
    OPTIONAL, OUT_DIR, REQUIRED_A, ROOT, SCHEMA_VERSION, STATUS_RANK, Case, Issue, Param,
    audit as _audit, check_domain, load_case, parse_case_doc, validate, _mk_param,
)
from .audit_result import PURPOSES, report_issues, winding_limit_unavailable
from .case_io import collect_candidates, publish_reports, run_cases_serial, split_batch_plugins, split_paths
from .engineering_display import (archived_winding_limit_evidence, coverage_text, external_review,
                                  thermal_interval_gap_recorded, thermal_interval_lines, unreviewed_lines,
                                  winding_limit_note)
from .check_catalog import finding_check as _finding_check
from .palette import Palette
from .plugins import (DEFAULT_PLUGINS, PluginError, all_names as plugin_names,
                      describe as describe_plugins, resolve as resolve_plugins,
                      run as run_plugin, split_plugin_args)
from .provenance import LEDGER_NAME, Ledger, LedgerEntry, check_sources, compare_input, sha256_file


try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass


def audit(case: Case, plugins: Any = None, *, purpose=None) -> Dict[str, Any]:
    """保留旧 Python 调用入口，工程审计委托给内核。"""
    return _audit(case, plugins, purpose=purpose, _invoke=run_plugin, _check_sources=check_sources)


# --------------------------------------------------------------------------
# 输出
# --------------------------------------------------------------------------


def _audit_issue_scope(issue, checks):
    """显示原因所属判据及该次执行留下的停审依据。"""
    owner = _finding_check(issue["code"])
    check = checks.get(owner)
    if check is None or issue["code"] not in check["finding_codes"]:
        return None
    scope = f"判据 {owner}"
    if check["status"] != "SKIPPED":
        return scope
    scope += " · 未执行"
    basis = (issue.get("detail") or {}).get("reference_basis")
    if (owner == "C2b_turn_scaling_R" and isinstance(basis, dict)
            and basis.get("temperature_bases_match") is False):
        scope += " · 相电阻与参考电阻的申报温标不同"
        reference = basis.get("R_ref_path")
        if basis.get("R_phase_path") == "params.R_phase" and reference in ("params.R_ref", "meta.R_ref"):
            scope += f" · 申报路径 params.R_phase.palette.temp_basis、{reference}.palette.temp_basis"
    return scope


def print_report(o: Dict[str, Any]) -> None:
    engineering = o["engineering_audit"]
    print(f"工程状态 {engineering['status']} · 用途 {engineering['purpose'] or '未指定'} · "
          f"{coverage_text(engineering)}")
    for detail in (*unreviewed_lines(engineering), *thermal_interval_lines(engineering)):
        print("  " + detail)
    limit_note = winding_limit_note(engineering)
    if limit_note:
        print("  " + limit_note)
    c = o.get("coupling") or {}
    t = o.get("temperature") or {}
    a = o.get("audit") or {}
    v = o.get("validation") or {}
    p = o.get("plugins") or {}
    print("-" * 78)
    print(f"算例：{o['case_id']}   {o.get('description', '')}")
    act = p.get("active") or []
    print(f"  插件：{', '.join(act) if act else '(无，A 路)'}"
          f"   来源={p.get('source')}")
    ow = o.get("params_overwritten") or []
    if ow:
        print("  缩放覆盖：" + "；".join(
            f"{d['param']} 手填 {d['declared']} → 缩放 {d['scaled']} {d['unit']}"
            for d in ow))
    print(f"  旧版校验：{'BLOCKED' if v.get('blocked') else 'OK'}"
          f"（block {v.get('block_count', 0)} / review {v.get('review_count', 0)}）")
    cons = o.get("consistency") or {}
    cov = cons.get("coverage") or {}
    if cov:
        print(f"  审计覆盖率：{cov.get('note')}")
        if not cov.get("audited_count"):
            print("    覆盖不足：未执行任何单项自洽性检查，不能据此认定热平衡通过。")
        if cov.get("skipped_count"):
            names = "、".join(s["check"] for s in (cov.get("skipped") or [])[:4])
            more = "…" if cov["skipped_count"] > 4 else ""
            print(f"    未审：{names}{more}")
    visible_issues = [issue for issue in report_issues(o) if issue["severity"] in ("BLOCK", "REVIEW")]
    if visible_issues:
        print("  原因记录（含自洽性检查）：")
        checks = {row["check"]: row for row in engineering["checks"]}
        for issue in visible_issues:
            message = "".join(char if char.isprintable() else " " for char in issue["message"])
            print(f"    [{issue['severity']}] {issue['code']}: {message}")
            if scope := _audit_issue_scope(issue, checks):
                print(f"      {scope}")
    if c.get("status") == "NOT_RUN":
        print(f"  耦合：未运行（{c.get('reason')}）")
        print(f"  旧版兼容状态：{a.get('overall_status')}  {a.get('reasons')}")
        return
    if c.get("status") == "DISABLED":
        print("  温度：未计算（A 路不产生温度）")
        print(f"  旧版兼容状态：{a.get('overall_status')}  {a.get('reasons')}")
        return
    print(f"  耦合：{c.get('status')}  g={c.get('g')}  iters={c.get('iterations')}")
    if t.get("winding_point_C") is not None:
        label = "校正点值" if limit_note else "加裕度"
        print(f"  温度：点值 {t['winding_point_C']}℃"
              f"  {label} {t.get('winding_corrected_C')}℃", end="")
        iv = t.get("winding_corrected_interval_C")
        if iv:
            winding_scope = engineering.get("thermal_interval_coverage", {}).get("winding", {}).get("status")
            label = "已算子区间" if winding_scope == "PARTIAL_INTERVAL" else "已算绕组区间"
            print(f"  {label} [{iv[0]}, {iv[1]}]℃")
        else:
            print()
    st = o.get("stress_tests") or {}
    if st.get("results"):
        if limit_note:
            print(f"  旧版压力测试记录：{len(st['results'])} 项")
        else:
            from .thermal import format_stress_results

            print("  " + format_stress_results(st))
    vp = o.get("verdict_point") or {}
    if vp.get("note") and not limit_note:
        print(f"  注：{vp['note']}")
    if t.get("rotor_point_C") is not None:
        print(f"  转子：{t['rotor_point_C']}℃（磁钢上限 "
              f"{(o.get('model') or {}).get('Tr_max_C', 150)}℃）")
        if limit_note and "rotor_over_magnet_limit" in vp.get("reasons", ()):
            print("  转子点值超过磁钢上限")
    print(f"  旧版兼容状态：{a.get('overall_status')}  {a.get('reasons')}")


# --------------------------------------------------------------------------
# 命令
# --------------------------------------------------------------------------


def cmd_audit(paths: List[str], plugins: Any = None) -> int:
    diag.plugin_request(plugins)
    try:
        paths, options = split_paths(paths, "--out-dir", "--scope")
    except ValueError as exc:
        diag.event("output_argument_invalid", logging.WARNING, stage="output_prepare", message=str(exc))
        print(f"参数错误：{exc}")
        return 2
    purpose = str(options["--scope"]) if "--scope" in options else None
    if purpose is not None and purpose not in PURPOSES:
        print(f"未知审计用途：{purpose}")
        return 2
    output_dir = options.get("--out-dir", OUT_DIR)
    if not paths:
        paths = ["cases"]
    protected = {ROOT / "grading.json", ROOT / "mdca_schema.json"}
    found, failures = collect_candidates(paths, parse_case_doc, protected=protected)
    for failure in failures:
        print(f"[跳过] {failure['source']}：{failure['reason']}")
    if not found:
        diag.zero_results("input_read")
        print("没有有效的算例")
        return 2

    out = output_dir / "audit.json"
    ledger_path = output_dir / LEDGER_NAME
    if not diag.preflight_outputs(out, ledger_path, inputs=protected):
        print("输出路径冲突，未写入报告或账本")
        return 2
    with diag.stage("output_prepare", source=output_dir.name):
        output_dir.mkdir(parents=True, exist_ok=True)
        ledger = Ledger(ledger_path)
    reports = []
    print("=" * 78)
    print("MDCA 工程审计报告")
    print("=" * 78)
    input_errors = sum("sequence" in failure for failure in failures)
    file_errors = len(failures) - input_errors

    def invoke(candidate):
        return audit(candidate.case, plugins=plugins, purpose=purpose)

    for candidate, o in run_cases_serial(found, invoke, failures, propagate_single=True):
        o["input_sequence"] = candidate.sequence
        diag.count("audited")
        if o["audit"]["overall_status"] == AUDIT_BLOCKED:
            diag.count("blocked")

        # 账本：只追加，改过的输入会留下"变更"痕迹（方案 7.2）
        prov = o["provenance"]
        with diag.stage("ledger_transaction", logging.DEBUG, source=ledger.path.name), ledger.transaction() as stream:
            with diag.stage("ledger_read", logging.DEBUG, source=ledger.path.name):
                prev = ledger.last(o["case_id"], stream=stream)
                comparison = compare_input(prev, prov)
                prov["comparison"] = comparison
            with diag.stage("ledger_append", source=ledger.path.name):
                ledger.append(LedgerEntry(
                    ts=prov["audited_at"], case_id=o["case_id"], case_hash=prov["case_hash"],
                    status=o["audit"]["overall_status"], code_digest=prov["code_digest"],
                    constraint_version=CONSTRAINT_VERSION,
                    delta_cal_K=float((o.get("calibration") or {}).get("delta_cal_K") or 0.0),
                    extra={"case_hash_version": prov["case_hash_version"], "comparison": comparison},
                ), stream=stream)
        if comparison.startswith("legacy_"):
            print(f"  [旧账本] {o['case_id']} 仅比较旧版已记录字段，新增字段从本次开始追踪")
        if comparison == "incompatible":
            print(f"  [需复核] {o['case_id']} 上一条指纹版本未知或缺失摘要，无法比较")
        if comparison in ("changed", "legacy_changed"):
            compared = prov["legacy_case_hash"] if comparison == "legacy_changed" else prov["case_hash"]
            print(f"  [变更] {o['case_id']}：输入哈希与上次不同"
                  f"（上次 {str(prev.get('case_hash'))[:12]} → 本次 {compared[:12]}），"
                  f"旧记录已保留")
            o["audit"]["reasons"] = sorted(
                set(o["audit"]["reasons"]) | {"input_changed_since_last_audit"}, key=str)

        diag.count("ledger_appended")
        print_report(o)
        reports.append(o)

    execution_errors = sum(failure["stage"] == "execution" for failure in failures)
    summary = {"input_records": len(found) + input_errors, "audited": len(reports),
               "input_errors": input_errors, "execution_errors": execution_errors,
               "input_file_errors": file_errors,
               "engineering_statuses": {status: sum(
                   o["engineering_audit"]["status"] == status for o in reports)
                   for status in ("PASS", "BLOCK", "INCOMPLETE")}}
    if len(reports) == 1:
        payload = {**reports[0], "batch_summary": summary, "failures": failures}
    else:
        payload = {"schema": SCHEMA_VERSION, "reports": reports,
                   "batch_summary": summary, "failures": failures}
    publish_reports((out, "json", lambda: json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)))
    print("-" * 78)
    if reports:
        print("汇总：")
        for o in reports:
            print(f"  {o['case_id']:<28}{o['engineering_audit']['status']} · 旧版兼容 {o['audit']['overall_status']}")
    print(f"JSON：{out}")
    bad = [o for o in reports
           if o["audit"]["overall_status"] in ("MODEL_FAIL", "COUPLING_FAILED")]
    if bad:
        diag.event("business_result_nonzero", message="B 路业务结论触发原退出码",
                   results=len(bad))
    return 2 if not reports else 0 if not bad else 1


def cmd_validate(paths: List[str]) -> int:
    files = [Path(p) for p in paths]
    rc = 0
    for f in files:
        case = load_case(f)
        issues = validate(case) + check_domain(case)
        blocks = [i for i in issues if i.severity == "BLOCK"]
        print("=" * 78)
        print(f"校验：{f.name}  ->  {'BLOCKED' if blocks else 'PASS'}")
        for i in issues:
            print(f"  [{i.severity}] {i.code}: {i.message}")
        if blocks:
            rc = 1
    return rc


def cmd_palette(args: List[str]) -> int:
    import subprocess
    here = Path(__file__).resolve().parent
    return subprocess.call([sys.executable, "-m", "mdca.palette", "--scan"] + args)


def cmd_plugins() -> int:
    print("=" * 78)
    print("MDCA 插件")
    print("=" * 78)
    for d in describe_plugins():
        print(f"  {d['name']:<10}{d['road']} 路  默认{'开' if d['default_enabled'] else '关'}"
              f"  {d['module']:<24}{d['summary']}")
    print()
    print(f"默认启用：{list(DEFAULT_PLUGINS) or '(无，即 A 路)'}")
    print("启用方式：--plugins thermal,scaling  或 case 里 \"plugins\": [\"thermal\"]")
    print("        或环境变量 MDCA_PLUGINS=thermal,scaling")
    return 0


def cmd_selftest(plugins: Any = None) -> int:
    """A 路冒烟；带 --plugins 时追加 B 路冒烟。"""
    ok = True
    try:
        active, psource = resolve_plugins(explicit=plugins)
    except PluginError as e:
        print(f"插件参数错误：{e}")
        return 2

    def base_case(cid: str, *, keep=("Rws", "Rsa", "Pcu", "Pfe", "Ta")) -> Case:
        vals = {"Rws": (1.16, "K/W"), "Rsa": (2.03, "K/W"), "Pcu": (13.6, "W"),
                "Pfe": (5.33, "W"), "Ta": (40.0, "C")}
        ps = {k: Param(k, vals[k][0], vals[k][1], Palette(method="analytic"))
              for k in keep}
        return Case(cid, "", ps, {"Tw_max": 155.0}, {}, {})

    print("=== mdca.py 冒烟测试（A 路）===")

    # 输入被判死统一报 AUDIT_BLOCKED（A 路与 B 路一致）：
    # AUDIT_BLOCKED = 数据不可用；SOLVER_UNKNOWN = 求解器没给出结论（插件失败/缺参）。
    expect_block = AUDIT_BLOCKED

    # 1) 缺必需参数 → BLOCK
    c = Case("t1", "", {k: Param(k, 1.0, u, Palette(method="analytic"))
                        for k, u in list(REQUIRED_A.items())[:-1]},
             {}, {}, {})
    o = audit(c, plugins=plugins)
    r = o["audit"]["overall_status"] == expect_block
    print(f"  ① 缺必需参数(Pfe/Ta) → 拦截        {'PASS' if r else 'FAIL'}"
          f"（{o['audit']['overall_status']}）")
    ok &= r

    # 2) 未验证且无声明 → BLOCK
    ps = {k: Param(k, v, u, Palette(method="analytic"))
          for k, (v, u) in {"Rws": (1.16, "K/W"), "Rsa": (2.03, "K/W"),
                            "Pcu": (13.6, "W"), "Pfe": (5.33, "W"), "Ta": (40.0, "C")}.items()}
    ps["Pcu"].verified = False
    o = audit(Case("t2", "", ps, {"Tw_max": 155.0}, {}, {}), plugins=plugins)
    r = o["audit"]["overall_status"] == expect_block
    print(f"  ② 未验证数据无声明 → 拦截          {'PASS' if r else 'FAIL'}"
          f"（{o['audit']['overall_status']}）")
    ok &= r

    # 3) 未验证但声明保守 → A 路放行（不再要求算温度）
    ps2 = {k: Param(k, v, u, Palette(method="analytic"))
           for k, (v, u) in {"Rws": (1.16, "K/W"), "Rsa": (2.03, "K/W"),
                             "Pcu": (13.6, "W"), "Pfe": (5.33, "W"), "Ta": (40.0, "C")}.items()}
    ps2["Pfe"].verified = False
    ps2["Pfe"].conservatism = "conservative"
    o = audit(Case("t3", "", ps2, {"Tw_max": 155.0}, {}, {}), plugins=plugins)
    if "thermal" in active:
        r = o["coupling"]["status"] == "CONVERGED"
        label = "未验证但声明保守 → 放行(算温度)"
    else:
        r = o["audit"]["overall_status"] == AUDIT_PASS
        label = "未验证但声明保守 → 放行(仅审计)"
    print(f"  ③ {label:<28}{'PASS' if r else 'FAIL'}"
          f"（{o['audit']['overall_status']}）")
    ok &= r

    # 4) 口径冲突 → BLOCK
    ps3 = {k: Param(k, v, u, Palette(method="analytic"))
           for k, (v, u) in {"Rws": (1.16, "K/W"), "Rsa": (2.03, "K/W"),
                             "Pcu": (13.6, "W"), "Pfe": (5.33, "W"), "Ta": (40.0, "C")}.items()}
    ps3["Pcu"].palette = Palette(turns="6")
    ps3["Pfe"].palette = Palette(turns="8")
    o = audit(Case("t4", "", ps3, {"Tw_max": 155.0}, {}, {}), plugins=plugins)
    r = o["validation"]["blocked"]
    print(f"  ④ 口径冲突（6匝 vs 8匝）→ 拦截     {'PASS' if r else 'FAIL'}")
    ok &= r

    # 5) 超适用域 → REVIEW
    ps4 = {k: Param(k, v, u, Palette(method="analytic"))
           for k, (v, u) in {"Rws": (1.16, "K/W"), "Rsa": (2.03, "K/W"),
                             "Pcu": (13.6, "W"), "Pfe": (5.33, "W"), "Ta": (40.0, "C")}.items()}
    o = audit(Case("t5", "", ps4, {"Tw_max": 155.0},
                   {"delta_cal_K": 10.0, "source_type": "external_model_mismatch"},
                   {"Ta": [20.0, 30.0]}), plugins=plugins)
    r = "D1_out_of_domain" in o["audit"]["reasons"]
    print(f"  ⑤ 环境温度超适用域 → REVIEW        {'PASS' if r else 'FAIL'}"
          f"（{o['audit']['overall_status']}）")
    ok &= r

    # 6) A 路核心：没有热阻也能审（走真实 JSON 路径，会过契约校验）
    raw_no_r = {
        "schema": "1.0", "case_id": "t6",
        "params": {k: {"value": v, "unit": u, "palette": {"method": "analytic"}}
                   for k, (v, u) in {"Pcu": (13.6, "W"), "Pfe": (5.33, "W"),
                                     "Ta": (40.0, "C")}.items()},
        "limits": {"Tw_max": 155.0},
    }
    o = audit(parse_case_doc(raw_no_r, "t6"), plugins=plugins)
    if "thermal" in active:
        r = o["validation"]["blocked"] is True
        label = "缺 Rws/Rsa：B 路必须拦"
    else:
        r = (o["audit"]["overall_status"] == AUDIT_PASS
             and o["temperature"] is None
             and not o["validation"]["blocked"])
        label = "无热阻也能过契约 → A 路通"
    print(f"  ⑥ {label:<28}{'PASS' if r else 'FAIL'}"
          f"（{o['audit']['overall_status']}）")
    ok &= r

    # 7) A 路不产生温度
    o = audit(base_case("t7"), plugins=plugins)
    if "thermal" in active:
        r = o["temperature"] is not None
        label = "B 路：确实产出了温度"
    else:
        r = o["temperature"] is None and o["coupling"]["status"] == "DISABLED"
        label = "A 路：temperature 为 None"
    print(f"  ⑦ {label:<28}{'PASS' if r else 'FAIL'}")
    ok &= r

    if "thermal" in active:
        print()
        print("=== mdca.py 冒烟测试（B 路）===")
        # 8) 正常算例（有校准）→ 给出判定
        o = audit(base_case("t8"), plugins=plugins)
        r = o["audit"]["overall_status"] in ("POINT_PASS", "MODEL_FAIL", "MODEL_REVIEW")
        print(f"  ⑧ 有温度结论但缺校准 → 不给 PASS    {'PASS' if r else 'FAIL'}"
              f"（{o['audit']['overall_status']}）")
        ok &= r

        # 9) 带校准 + 三节点 → 节点数 3
        ps5 = {k: Param(k, v, u, Palette(method="analytic"))
               for k, (v, u) in {"Rws": (1.16, "K/W"), "Rsa": (2.03, "K/W"),
                                 "Pcu": (13.6, "W"), "Pfe": (5.33, "W"), "Ta": (40.0, "C")}.items()}
        ps5["Peddy"] = Param("Peddy", 15.24, "W", Palette(method="fem"))
        ps5["Rrs"] = Param("Rrs", 3.0, "K/W", Palette(method="analytic"))
        o = audit(Case("t9", "", ps5, {"Tw_max": 155.0, "Tr_max": 150.0},
                       {"delta_cal_K": 5.0, "source_type": "external_model_mismatch"},
                       {}), plugins=plugins)
        r = (o.get("model") or {}).get("nodes") == 3
        print(f"  ⑨ 带 Peddy → 自动走三节点         {'PASS' if r else 'FAIL'}"
              f"（nodes={(o.get('model') or {}).get('nodes')}）")
        ok &= r

        # 10) 插件被显式要求但缺参数 → 不许静默降级成 A 路
        o = audit(base_case("t10", keep=("Rws", "Pcu", "Pfe", "Ta")), plugins=plugins)
        r = o["validation"]["blocked"] and o["temperature"] is None
        print(f"  ⑩ 插件缺参数 → 拦截而非静默降级     {'PASS' if r else 'FAIL'}"
              f"（{o['audit']['overall_status']}）")
        ok &= r

    print(f"冒烟测试：{'全部通过' if ok else '有失败项'}")
    return 0 if ok else 1


def cmd_check(args: List[str], plugins: Any = None) -> int:
    """自检：随机数值回代（仅 B 路）+ 边界算例（A/B 各自的期望值）。"""
    try:
        active, _src = resolve_plugins(explicit=plugins)
    except PluginError as e:
        print(f"插件参数错误：{e}")
        return 2

    here = ROOT
    n = 500
    if args:
        try:
            n = int(args[0])
        except ValueError:
            print(f"样本数无效：{args[0]}")
            return 2

    ok_all = True

    # 随机数值回代验证的是 thermal/scaling 的实现，属于 B 路自检
    if "thermal" in active:
        from . import checks as _checks
        rep = _checks.run(n)
        _checks.print_report(rep)
        ok_all = rep["ok"]
    else:
        print("=" * 78)
        print("A 路自检：跳过随机回代（它验证的是温度与缩放实现，属 B 路）")
        print("=" * 78)

    print()
    print("=" * 78)
    print("边界算例：输入层负例 + 结论层边界，每一条都必须命中预期")
    print(f"期望值来源：{'B 路 _expect' if 'thermal' in active else 'A 路 _expect_a'}")
    print("=" * 78)
    dirs = [here / "cases_negative", here / "cases_edge"]
    files: List[Path] = []
    for d in dirs:
        if d.exists():
            files.extend(sorted(d.glob("*.json")))
    if not files:
        print(f"未找到算例目录：{dirs}")
        return 1

    key = "_expect" if "thermal" in active else "_expect_a"
    hdr = f"{'文件':<34}{'期望':>17}{'实际':>16}{'结果':>7}"
    print(hdr)
    print("-" * len(hdr))
    missing_expect = 0
    for f in files:
        raw = json.loads(f.read_text(encoding="utf-8-sig"))
        expect = raw.get(key) or {}
        case = load_case(f)
        o = audit(case, plugins=plugins)
        status = o["audit"]["overall_status"]
        reasons = " ".join(o["audit"].get("reasons") or [])
        issues = " ".join(i["code"] for i in (o.get("validation") or {}).get("issues", []))
        blob = reasons + " " + issues

        want_status = expect.get("status")
        want_reason = expect.get("reason_contains")
        if want_status is None:
            missing_expect += 1
            hit = False
            print(f"{f.stem[:32]:<34}{'(-不在 ' + key + '-)':>17}{status:>16}{'MISS':>7}")
        else:
            hit = (status == want_status)
            if want_reason:
                hit = hit and (want_reason in blob)
            print(f"{f.stem[:32]:<34}{want_status:>17}{status:>16}"
                  f"{'PASS' if hit else 'FAIL':>7}")
        ok_all = ok_all and hit

    if missing_expect:
        print(f"\n有 {missing_expect} 个算例缺少 {key} 字段：无法判定")
        ok_all = False

    print()
    print(f"自检总体：{'全部通过' if ok_all else '有失败项（存在漏报）'}")
    return 0 if ok_all else 1


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------


def _audit_argument_error(exc: PluginError) -> int:
    diag.event("plugin_request_invalid", logging.WARNING, stage="input_scan",
               exception_type=type(exc).__name__, message="插件参数无效")
    print(f"参数错误：{exc}")
    return 2


def _query_record(value):
    return value if isinstance(value, dict) else {}


def _query_codes(values):
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list):
        return []
    return list(dict.fromkeys(code for code in values if isinstance(code, str) and code.isidentifier()))


def _query_engineering_lines(entry, *, archive_warning=None):
    """展示存档中的工程缺口，不把范围或限值口径映射成未执行的判据。"""
    engineering = _query_record(entry["engineering_audit"])
    status = engineering.get("status")
    pending = _query_codes(_query_record(engineering.get("evidence")).get("unresolved"))
    reasons = _query_codes(engineering.get("status_reasons"))
    limit_unavailable = winding_limit_unavailable(engineering)
    uncovered = thermal_interval_gap_recorded(engineering)
    if status in ("BLOCK", "INCOMPLETE") or pending or limit_unavailable or uncovered:
        other = [code for code in reasons if code not in pending and code != "required_checks_executed_without_anomaly"]
        if other:
            yield "工程状态原因 · " + "、".join(other)
        if pending:
            yield "未解决证据 · " + "、".join(pending)
        yield external_review(status if status in ("BLOCK", "INCOMPLETE") else "UNKNOWN", None)
    if limit_unavailable:
        limit_evidence = archived_winding_limit_evidence(entry["report"], engineering)
        yield winding_limit_note(engineering, evidence_verified=limit_evidence is not None)
        if limit_evidence is not None:
            winding, = limit_evidence["winding"]
            limit = limit_evidence["limit"]
            yield (f"原申报口径 {winding['path']}={winding['temperature_type']} · "
                   f"{limit['path']}={limit['temperature_type']}")
    if uncovered:
        yield from thermal_interval_lines(engineering, hide_temperatures=bool(archive_warning))


_COPPER_CHECK = "C2a_copper_loss_ohm"
_EFFICIENCY_CHECK = "C3b_efficiency_closure"
_ELECTRICAL_CHECKS = {_COPPER_CHECK: "C2a", _EFFICIENCY_CHECK: "C3b"}
_ELECTRICAL_FINDING_TEXT = {
    "C2_copper_loss_mismatch": "报告记录铜损比较超差",
    "C3_efficiency_denom_bug": "报告记录效率分母口径复核项",
    "C3_efficiency_mismatch": "报告记录效率闭合比较超差",
}
_CURRENT_METHODS = {
    "analytic": "解析", "analytic_scaled": "解析折算", "fem": "有限元", "fem_transient": "瞬态有限元",
    "measured": "实测", "design_target": "设计目标", "literature": "文献", "convention": "约定",
}


def _query_check_row(rows, check):
    if not isinstance(rows, list):
        return {}
    matches = [row for row in rows if isinstance(row, dict) and row.get("check") == check]
    return matches[0] if len(matches) == 1 else {}


def _query_electrical_findings(check, row, consistency, finding):
    from .audit_result import _same_input
    from .check_catalog import finding_check

    evidence = row["evidence"]
    comparison = evidence["comparison"]
    exceeds = comparison.get("exceeds_threshold")
    alternate = comparison.get("alternate_within_threshold")
    if type(exceeds) is not bool or (check == _EFFICIENCY_CHECK and type(alternate) is not bool):
        return False
    if check == _COPPER_CHECK:
        code, severity = "C2_copper_loss_mismatch", "BLOCK"
    elif alternate:
        code, severity = "C3_efficiency_denom_bug", "REVIEW"
    else:
        code, severity = "C3_efficiency_mismatch", "BLOCK"
    expected = [code] if exceeds else []
    issues = consistency.get("issues")
    if row.get("finding_codes") != expected or not isinstance(issues, list):
        return False
    linked = [issue for issue in issues if isinstance(issue, dict) and isinstance(issue.get("code"), str)
              and finding_check(issue["code"]) == check]
    if [issue["code"] for issue in linked] != expected:
        return False
    if finding is not None:
        if not linked or finding.get("code") != code:
            return False
        linked.append(finding)
    for issue in linked:
        params = issue.get("params")
        if (issue.get("severity") != severity or not isinstance(params, (list, tuple))
                or not all(isinstance(field, str) for field in params)
                or sorted(params) != sorted(row["depends_on"])
                or not _same_input(issue.get("detail"), evidence, json_arrays=True)):
            return False
    return True


def _query_electrical_record(result, entry, check, finding):
    """仅采纳工程判据与电磁执行凭据一致的现代存档。"""
    from .audit_result import _same_input
    from .execution_archive import EXECUTION_ARCHIVE_FIELD

    engineering = _query_record(entry["engineering_audit"])
    original = _query_record(engineering.get("original_input"))
    if (result.get("archive_warning") or any(conflict["check"] in (None, check)
                                              for conflict in result.get(EXECUTION_ARCHIVE_FIELD, ()))
            or not result.get("original_inputs_available")
            or not result.get("case_id") or original.get("case_id") != result["case_id"]):
        return {}, {}
    row = _query_check_row(engineering.get("checks"), check)
    consistency = _query_record(entry["report"].get("consistency"))
    checks_run = consistency.get("checks_run")
    coverage = _query_record(engineering.get("coverage"))
    executed, unreviewed = coverage.get("executed"), coverage.get("unreviewed")
    not_applicable, required_unreviewed = coverage.get("not_applicable"), coverage.get("required_unreviewed")
    overwritten = result.get("params_overwritten")
    evidence = _query_record(row.get("evidence"))
    if (row.get("status") != "EXECUTED" or row.get("executed") is not True or row.get("applicable") is not True
            or row.get("rejected_fields") or row.get("missing_fields") or row.get("invalid_units")
            or not _query_record(evidence.get("comparison"))
            or consistency.get("ran") is not True
            or row.get("depends_on") != _query_codes(row.get("depends_on"))
            or not isinstance(checks_run, list) or checks_run.count(check) != 1
            or not isinstance(executed, list) or executed.count(check) != 1
            or not isinstance(unreviewed, list) or check in unreviewed
            or not isinstance(not_applicable, list) or check in not_applicable
            or not isinstance(required_unreviewed, list) or check in required_unreviewed
            or (overwritten is not None and (not isinstance(overwritten, list) or any(
                not isinstance(item, dict) or not isinstance(item.get("param"), str)
                or item["param"] in row["depends_on"] for item in overwritten)))
            or not _same_input(row, _query_check_row(consistency.get("execution"), check), json_arrays=True)
            or not _same_input(evidence, _query_record(consistency.get("electromagnetic")).get(check), json_arrays=True)
            or not _query_electrical_findings(check, row, consistency, finding)):
        return {}, {}
    return row, _query_record(original.get("params"))


def _query_electrical_input(result, original, field, unit):
    from .audit_core import _norm_unit, finite_number

    raw = _query_record(original.get(field))
    effective = _query_record(_query_record(result.get("effective_params")).get(field))
    value, label = raw.get("value"), raw.get("unit")
    current = effective.get("value")
    if (type(value) not in (int, float) or not finite_number(value)
            or type(current) not in (int, float) or not finite_number(current) or float(value) != current
            or not isinstance(label, str) or not label.isprintable() or _norm_unit(label) != unit
            or _norm_unit(effective.get("unit")) != unit):
        return None
    return value, label, current


def _query_current_method(result, original, field, basis):
    """核对原申报方法与口径，未声明的方法留空。"""
    raw = _query_record(original.get(field))
    effective = _query_record(_query_record(result.get("effective_params")).get(field))
    raw_palette = _query_record(raw.get("palette"))
    saved_palette = _query_record(effective.get("palette"))
    method, declared_basis = raw_palette.get("method"), raw_palette.get("current_basis")
    if (not effective or not isinstance(raw.get("palette", {}), dict) or not isinstance(effective.get("palette"), dict)
            or method != saved_palette.get("method") or declared_basis != saved_palette.get("current_basis")
            or declared_basis not in (None, basis)):
        return None
    if method is None:
        return ""
    if isinstance(method, str) and method in _CURRENT_METHODS:
        return f" · 申报方法 {_CURRENT_METHODS[method]} ({method})"
    return None


def _query_copper_lines(result, row, original):
    from .audit_core import _norm_unit

    source = _query_record(row["evidence"].get("current_input"))
    field = source.get("field")
    if field == "I_rms":
        basis, conversion, method, other = "rms", "none", "直接使用 RMS", "I_peak"
    elif field == "I_peak":
        if "I_rms" in original or "I_rms" in _query_record(result.get("effective_params")):
            return
        basis, conversion, method, other = "peak", "sinusoidal_peak_to_rms", "峰值换算为 RMS（正弦波假设）", "I_rms"
    else:
        return
    record = _query_electrical_input(result, original, field, "A")
    declared_method = _query_current_method(result, original, field, basis)
    if (record is None or declared_method is None
            or source.get("path") != f"params.{field}" or source.get("basis") != basis
            or source.get("conversion") != conversion
            or source.get("waveform_assumption") != ("sinusoidal" if basis == "peak" else None)
            or type(source.get("value_A")) not in (int, float) or source["value_A"] != record[0]
            or set(_query_codes(row.get("depends_on"))) != {"Pcu", field, "R_phase"}):
        return
    value, unit, effective = record
    if value != effective:
        projected = source.get("effective_value_A")
        if type(projected) is not float or projected != effective:
            return
        yield f"C2a 回执投影 · {field}={projected} {unit} · 原申报 {field}={value} {unit} · 采用值待核"
        return
    if "effective_value_A" in source:
        return
    yield f"C2a 已采用 · {field}={value} {unit} · 方法 {method}{declared_method}"
    if other in original:
        unused = _query_record(original[other])
        value, unit = unused.get("value"), unused.get("unit")
        other_effective = _query_record(_query_record(result.get("effective_params")).get(other))
        saved_value, saved_unit = other_effective.get("value"), other_effective.get("unit")
        if (type(saved_value) not in (int, float) or type(value) not in (int, float) or value != saved_value
                or not isinstance(unit, str) or not isinstance(saved_unit, str)
                or _norm_unit(unit) != _norm_unit(saved_unit)):
            yield f"双报电流 · {other} 原申报待核（原始记录与有效副本不一致或缺失） · 未核实峰值与 RMS 配对"
            return
        unit_code = _norm_unit(unit) if isinstance(unit, str) and unit.isprintable() else None
        unit_label = "单位待核"
        if unit_code == "A":
            unit_label = unit
        elif unit_code in ("mA", "kA"):
            unit_label = f"{unit}（单位不可直接使用）"
        declaration = (f"{other}={value} {unit_label}"
                       if type(value) in (int, float) else f"{other}（原值未记录）")
        other_method = _query_current_method(result, original, other, "peak" if basis == "rms" else "rms")
        if other_method is None:
            other_method = " · 申报方法或口径待核"
        yield f"双报电流 · {declaration} 未参与本式{other_method} · 未核实峰值与 RMS 配对"


def _query_efficiency_lines(result, row, original):
    fields = (("P_out", "W"), ("P_loss", "W"), ("eta", "%"))
    if set(_query_codes(row.get("depends_on"))) != {field for field, _ in fields}:
        return
    records = [_query_electrical_input(result, original, field, unit) for field, unit in fields]
    if any(record is None or record[0] != record[2] for record in records):
        return
    evidence = row["evidence"]
    comparison = evidence["comparison"]
    if type(comparison.get("reported")) not in (int, float) or comparison["reported"] != float(records[-1][0]):
        return
    # 核对运行记录已有的小数摘要，展示时仍使用未经舍入的原申报值。
    for (field, _), (value, _, _) in zip(fields[:2], records[:2]):
        saved = evidence.get(f"{field}_W")
        if type(saved) not in (int, float) or saved != round(float(value), 3):
            return
    output, loss, eta = (f"{field}={value} {unit}" for (field, _), (value, unit, _) in zip(fields, records))
    values = f"{output} · {loss} · 申报效率 {eta}"
    yield f"C3b 效率依据 · 100 × P_out / (P_out + P_loss) · {values}"
    if "C3_efficiency_denom_bug" in row["finding_codes"]:
        yield "候选线索 · 可能误用 P_out 作分母，待核对原公式"


def _query_electrical_lines(result, entry, check, finding=None):
    if check not in _ELECTRICAL_CHECKS:
        return
    row, original = _query_electrical_record(result, entry, check, finding)
    render = _query_copper_lines if check == _COPPER_CHECK else _query_efficiency_lines
    lines = tuple(render(result, row, original)) if row else ()
    yield from lines or (f"{_ELECTRICAL_CHECKS[check]} 证据不足 · 无法确认本次采用的字段与口径",)


def _query_finding_text(finding):
    return _ELECTRICAL_FINDING_TEXT.get(finding["code"], finding["message"])


def _query_text(result, entry):
    """用原报告保留的值展示定位和证据。"""
    from .check_catalog import finding_check
    from .execution_archive import EXECUTION_ARCHIVE_FIELD, EXECUTION_HOLD
    from .locate import UNRECORDED

    def show(value):
        return UNRECORDED if value is None else (
            value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, allow_nan=False))

    warning = result.get("archive_warning")
    conflicts = result.get(EXECUTION_ARCHIVE_FIELD, ())
    status_label = "原记录工程状态" if warning or conflicts else "工程状态"
    yield (f"{show(result['case_id'])} · {status_label} {show(result['status'])} · "
           f"用途 {show(result['purpose'])} · 输入序号 {show(result['input_sequence'])}")
    if warning:
        yield "读档警告 · 热凭据冲突 · 暂缓送审，热裕量待核对"
    if conflicts:
        yield f"读档警告 · 执行凭据冲突 · {EXECUTION_HOLD}"
        for conflict in conflicts:
            yield f"  {conflict['path']} · {conflict['check'] or '整案'}"
    yield f"旧版兼容状态 {show(result['legacy_status'])}"
    coverage = result["coverage"]
    if coverage:
        yield (f"必审执行 {show(coverage.get('required_executed'))}/{show(coverage.get('required_total'))}"
               f" · 未审 {show(coverage.get('required_unreviewed'))}"
               f" · 未审节点 {show(coverage.get('required_nodes_unreviewed'))}")
    else:
        yield f"必审覆盖 {UNRECORDED}"
    yield f"输入来源 {show(result['source_file'])} · case hash {show(result['case_hash'])}"
    yield f"代码指纹 {show(result['code_digest'])}"
    engineering_lines = tuple(_query_engineering_lines(entry, archive_warning=warning))
    yield from engineering_lines

    if result["mode"] == "locate":
        if result["next_action"] == "explain":
            checks = "、".join(result["unreviewed_checks"])
            if checks:
                yield f"仍有未审项 {checks} · 使用 explain --check 查看停审原因"
            else:
                yield ("工程审计仍未完成 · 请核对上述工程证据" if engineering_lines or warning else
                       "工程审计仍未完成 · 使用 explain --check 核对判据覆盖及证据")
        elif not result["findings"]:
            yield ("报告未记录匹配的异常定位条目 · 请核对上述工程证据" if engineering_lines or warning else
                   "报告没有匹配的异常或复核线索")
        for finding in result["findings"]:
            yield f"{finding['severity']} · {finding['code']} · {_query_finding_text(finding)}"
            yield from _query_electrical_lines(result, entry, finding_check(finding["code"]), finding)
            yield f"比较记录 {show(finding['comparison'])}"
            if not finding["candidates"]:
                yield "零条候选线索命中" if finding["candidates_recorded"] else "报告未记录候选线索"
            for candidate in finding["candidates"]:
                priority = (f"核对优先级 {candidate['priority']}" if candidate["priority"] is not None
                            else "反证线索")
                yield f"  {priority} · {candidate['id']} · {show(candidate['match'])}"
                for group, title in (("support", "支持"), ("counterevidence", "反证"), ("pending", "待核实")):
                    for evidence in candidate[group]:
                        yield f"    {title} · {show(evidence)}"
                if candidate["difference"]:
                    yield f"    参考减申报 · {show(candidate['difference'])}"
                yield f"    待补 · {'、'.join(candidate['requests'])}"
        return

    check = result["check"]
    yield f"{check['check']} · {show(check['status'])} · 原因 {show(check.get('reason'))}"
    yield f"缺字段 {show(check.get('missing_fields'))} · 拒收 {show(check.get('rejected_fields'))}"
    for node, record in (check.get("nodes") or {}).items():
        yield (f"  节点 {node} · {show(record.get('status'))} · {show(record.get('reason'))}"
               f" · 路径 {show(record.get('source_paths'))} · 证据 {show(record.get('evidence'))}")
    yield f"公式依据 {show(result['formula'])}"
    yield f"未舍入比较记录 {show(result['comparison'])}"
    yield from _query_electrical_lines(result, entry, check["check"])
    evidence = check["evidence"] or {}
    if evidence.get("status") == "feedback_divergent_g_ge_1":
        yield "报告记录反馈增益达到失稳条件，无有限稳态"
    if evidence.get("declared_uncertainty_K") is not None:
        yield f"申报不确定度 K {show(evidence['declared_uncertainty_K'])}"
    for section in ("reported", "_ai_reported", "params", "limits", "meta", "operating_points", "topology_spec"):
        if section == "_ai_reported" and section not in result["inputs"]:
            continue
        records = result["inputs"].get(section)
        for field, value in records.items() if isinstance(records, dict) and records else ():
            yield f"  {section}.{field} · {show(value)}"
        if not isinstance(records, dict) or not records:
            yield f"  {section} · {show(records)}"
    if result["params_overwritten"]:
        yield f"派生覆盖记录 {show(result['params_overwritten'])}"
    yield f"来源核验记录 {show(result['sources'])}"
    for finding in result["findings"]:
        yield f"{finding['severity']} · {finding['code']} · {_query_finding_text(finding)}"
    for other in result["other_checks"]:
        if other.get("executed") or other.get("required"):
            yield f"其他判据 {other['check']} · {show(other['status'])} · {show(other.get('reason'))}"


def cmd_query(mode, args):
    import argparse
    from .locate import explain, load_report, locate, select_case

    parser = argparse.ArgumentParser(prog=f"python -m mdca {mode}", allow_abbrev=False,
                                     description="查询已有审计报告")
    parser.add_argument("report", help="audit.json 的路径")
    parser.add_argument("--case", dest="case_id", help="报告中的案例 ID")
    parser.add_argument("--sequence", type=int, help="报告记录的输入序号")
    if mode != "query-bundle":
        parser.add_argument("--format", choices=("text", "json"), default="text")
    if mode == "explain":
        parser.add_argument("--check", required=True, help="判据标识")
    elif mode == "locate":
        parser.add_argument("--finding", help="异常码")
    options = parser.parse_args(args)
    try:
        if mode == "query-bundle":
            from .query_bundle import load_query_bundle
            result = load_query_bundle(options.report, case_id=options.case_id, sequence=options.sequence)
            output = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        else:
            entry = select_case(load_report(options.report), options.case_id, options.sequence)
            result = explain(entry, options.check) if mode == "explain" else locate(entry, options.finding)
            output = (json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) if options.format == "json"
                      else "\n".join(_query_text(result, entry)))
    except (OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError, RecursionError) as exc:
        print(f"报告查询失败 · {exc}", file=sys.stderr)
        return 2
    print(output)
    return 0


def main(argv: List[str]) -> int:
    if argv and argv[0] in ("locate", "explain", "query-bundle"):
        return cmd_query(argv[0], argv[1:])
    if argv and argv[0] == "review":
        from .review import main as run_review
        return run_review(argv[1:])
    if argv and (argv[0] in ("-h", "--help") or
                 (argv[0] == "audit" and any(arg in ("-h", "--help") for arg in argv[1:]))):
        print(__doc__)
        return 0
    if not argv:
        print(__doc__)
        return 2

    try:
        argv, plugins = split_batch_plugins(argv) if argv[0] == "audit" else split_plugin_args(argv)
    except PluginError as e:
        if argv[0] == "audit":
            return diag.run_command("audit", _audit_argument_error, e)
        print(f"参数错误：{e}")
        return 2

    if not argv:
        print(__doc__)
        return 2

    cmd, rest = argv[0], argv[1:]
    if cmd == "audit":
        return diag.run_command("audit", cmd_audit, rest, plugins=plugins)
    if cmd == "validate":
        return cmd_validate(rest)
    if cmd == "palette":
        return cmd_palette(rest)
    if cmd == "plugins":
        return cmd_plugins()
    if cmd == "selftest":
        return cmd_selftest(plugins)
    if cmd == "check":
        return cmd_check(rest, plugins)
    print(f"未知命令：{cmd}")
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

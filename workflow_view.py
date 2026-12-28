"""将合成工作流验收结果排成可离线阅读的单页。"""
from html import escape
import json


_TRACKS = (
    ("fixed_inputs", "固定输入，核对内核", "用独立预期检查同一批输入。"),
    ("fixed_kernel", "固定内核，核对设计变化", "在相同的审计规则下，检查补件如何影响原案和判据覆盖。"),
    ("mixed_changes", "输入和构建标识同时变化", "使用两个合成构建标识验证归因限制。实际运行同一版内核。"),
    ("negative_controls", "反例检验", "给程序一条已知错误的记录，确认它能发现问题并指出位置。"),
    ("em_verification", "电磁结果与两版对照", "先看单表证据，再看对照条件。通过表示程序行为与预期相符，"
     "包括拒收、停审及不提供差值的情况。展开后仅列出本案例核验的字段。"),
    ("gui", "浏览器操作", "核对所列的界面流程。"),
)
_STATES = {"not_run": "未执行", "passed": "通过", "failed": "未通过", "error": "执行错误"}


_TITLES = {
    "T04-repair": "同口径补正温度", "T04-withdrawal": "撤回温度，原异常失去覆盖",
    "T10-recovery": "补齐测点，恢复覆盖后发现异常", "T11-partial": "反馈失稳，温差未比较",
    "T12-unit-correction": "依据记录更正单位", "source_archive_unchanged": "原归档完整性",
    "T04-input-and-build-label": "双因素变化", "T04-tampered-expectation": "篡改预期",
    "T04-anomaly-to-unreviewed": "异常变未审", "verify_gui": "表格录入与报告回查",
    "verify_em_gui": "电磁单表与两版对照",
    "verify_design_gui": "多方案对比", "verify_revision_gui": "补件重跑与离线复核",
}


def _text(value):
    return escape(str(value), quote=True)


def _evidence(value):
    text = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
    return "<pre>" + _text(text) + "</pre>"


def _state(item):
    state = item.get("status")
    if state not in _STATES:
        state = "error"
    return f'<b class="{state}">{_STATES[state]}</b>'


def _pair(left, right, labels=("独立预期", "实际记录")):
    return '<div class="pair">' + "".join(
        "<div><small>" + label + "</small>" + _evidence(value) + "</div>"
        for label, value in zip(labels, (left, right))
    ) + "</div>"


_EM_LABELS = {
    "em_inventory": "固定案例清单不一致", "stage_error": "阶段执行错误", "empty_suite": "未收到案例",
    "native-evidence": "从原行核对铜耗、轴功率和效率",
    "cross-section-decoy": "排除其他分区的同名相电阻",
    "missing-efficiency": "缺少系统效率",
    "invalid-unit": "输出功率单位错误",
    "duplicate-field": "同分区重复申报铜耗",
    "numeric-underflow": "极小正数在读取时下溢",
    "unknown-origin": "结果来源未知",
    "export-recalculation": "导出触发重算",
    "confirmation-revoked": "撤销口径确认",
    "solution-revoked": "撤销同次求解确认",
    "review-and-block": "同时出现复核和拦截",
    "digest-invalid": "原文件摘要不符",
    "after-digest-invalid": "B 侧摘要不符",
    "same-input": "两侧文件相同",
    "context-unconfirmed": "其余工况尚未确认",
    "same-current-deltas": "等电流下的脉动与效率差值",
    "same-torque": "等转矩下的相电流差值",
    "different-current": "等电流条件不满足",
    "last-digit-voltage": "母线电压末位不同",
    "last-digit-speed": "转速末位不同",
    "last-digit-temperature": "导体温度末位不同",
    "last-digit-current": "相电流末位不同",
    "last-digit-torque": "轴转矩末位不同",
    "optional-row-missing": "可选脉动项缺失",
    "review-withholds-deltas": "待复核时的差量限制",
    "anomaly-to-unreviewed": "铜耗异常变为未审",
}
_REASONS = {
    "numeric_comparison_unavailable": "无法可靠进行数值比较",
    "missing_field": "字段缺失", "invalid_unit": "单位错误", "duplicate_field": "字段重复",
    "result_origin_unknown": "来源未知", "export_recalculation_isolated": "重算结果隔离",
    "basis_confirmation_required": "未确认口径", "same_solution_confirmation_required": "未确认同次求解",
    "context_confirmation_required": "未确认其余工况", "check_has_findings": "存在异常或待复核项",
    "check_not_executed": "存在未审项", "condition_mismatch": "工况不符",
    "result_hash_mismatch": "文件摘要不符", "field_unavailable": "字段不可用",
}
_COMPARE_STATES = {"same_input": "同一输入", "needs_review": "待核对", "comparable": "可对照"}


def _dict(value):
    return value if isinstance(value, dict) else {}


def _reasons(item):
    reasons = item.get("reasons")
    if not isinstance(reasons, list):
        return ""
    return "、".join(str(_REASONS.get(str(r), r)) for r in reasons)


def _check_summary(actual):
    """只展示实际断言覆盖的判据，缺少状态时不作工程判断。"""
    parts = []
    for code, check in _dict(actual.get("checks")).items():
        check = _dict(check)
        state = {"SKIPPED": "未审", "EXECUTED": "已执行"}.get(str(check.get("status")), "状态未知")
        reasons = _reasons(check)
        findings = check.get("findings")
        if isinstance(findings, list):
            state += "".join(" " + str(_dict(f).get("severity", "")) for f in findings)
        parts.append(str(code) + " " + state + (" · " + reasons if reasons else ""))
    return "　".join(parts)


def _em_context(value):
    """用记录中的实际值解释拦截和缺项，保留十进制原串。"""
    actual = _dict(value)
    rows = []
    error = _dict(actual.get("error"))
    if error:
        code = str(error.get("code") or error.get("type") or "未知错误")
        rows.append(("返回错误", _REASONS.get(code, code)))
    if actual.get("status"):
        state = str(actual["status"])
        mode = {"same_current": "等电流", "same_torque": "等转矩"}.get(str(actual.get("mode")), "")
        reasons = "" if actual.get("reasons") == [state] else _reasons(actual)
        parts = (mode, _COMPARE_STATES.get(state, state), reasons)
        rows.append(("对照条件", " · ".join(filter(None, parts))))
    for field, values in _dict(actual.get("condition_values")).items():
        values = _dict(values)
        rows.append((field, "A　{}　→　B　{}".format(values.get("before", "—"), values.get("after", "—"))))
    for field, metric in _dict(actual.get("metrics")).items():
        metric = _dict(metric)
        delta = metric.get("delta")
        unit = metric.get("delta_unit")
        unit = "百分点" if unit == "percentage_point" else unit
        if delta is not None:
            text = f"B − A　{delta} {unit or '（未记录差值单位）'}"
            if metric.get("relative_pct") is not None:
                text += f"　相对变化 {metric['relative_pct']}%"
            rows.append((field, text))
        elif metric.get("status") == "unavailable":
            rows.append((field, "无差值　" + _reasons(metric)))
    for label, side in (("判据", actual), ("A 侧", _dict(actual.get("before"))),
                        ("B 侧", _dict(actual.get("after")))):
        checks = _check_summary(side)
        if checks:
            rows.append((label, checks))
    if actual.get("reported_repair") is False:
        rows.append(("覆盖", "未报告异常消除"))
    for field, item in _dict(actual.get("fields")).items():
        records = _dict(item).get("records")
        if not isinstance(records, list):
            continue
        for raw in records:
            raw = _dict(raw)
            rows.append((field, "第 {} 行　{} {}".format(raw.get("line", "—"), raw.get("raw_value", "—"),
                                                       raw.get("unit") or "（未保留单位）")))
    if not rows:
        return ""
    cells = "".join(f"<dt>{_text(key)}</dt><dd>{_text(text)}</dd>" for key, text in rows)
    return '<dl class="evidence">' + cells + "</dl>"


def _em_section(cases):
    groups = []
    for scope, title in (("single", "单表核对"), ("compare", "两版对照"), ("other", "阶段检查")):
        chosen = [row for row in cases if row.get("scope") == scope]
        if scope == "other":
            chosen = [row for row in cases if row.get("scope") not in ("single", "compare")]
        if chosen:
            groups.append(f'<h3>{title} · {len(chosen)} 项</h3>')
            groups.extend(_item(row, em=True) for row in chosen)
    return "".join(groups)


def _item(record, em=False):
    expanded = "" if record.get("status") == "passed" else " open"
    rows = []
    if record.get("error"):
        rows.append("<h4>执行错误</h4>" + _evidence(record["error"]))
    for change in record.get("changes", []):
        rows.append("<h4>" + _text(change.get("path", "")) + "</h4>"
                    + _pair(change.get("before"), change.get("after"), ("原值", "新值")))
    code = record.get("id", "")
    label = _TITLES.get(code, "")
    actual = record.get("actual")
    if em:
        caption = _EM_LABELS.get(str(code).split("-", 2)[-1], "验收记录")
        intro = _em_context(actual)
        details = _pair(record.get("expected"), actual)
        return (f"<details{expanded}><summary>" + _state(record)
                + '　<span class="case-name">' + _text(caption) + '</span><code>' + _text(code)
                + '</code></summary>' + "".join(rows) + intro
                + "<details><summary>逐字段核对预期与实际记录</summary>" + details + "</details></details>")
    if code == "verify_em_gui" and record.get("log") == "gui/verify_em_gui.log":
        rows.append('<a href="gui/verify_em_gui.log">查看电磁界面日志</a>')
    if isinstance(actual, dict) and isinstance(actual.get("before"), dict) and isinstance(actual.get("after"), dict):
        label += "　{} → {}".format(actual["before"].get("state", "—"), actual["after"].get("state", "—"))
    if record.get("observed_changes"):
        rows.append("<details><summary>查看差异位置与原值</summary>"
                    + _evidence(record["observed_changes"]) + "</details>")
    if record.get("events"):
        rows.append("<h4>覆盖和异常事件</h4>" + _evidence(record["events"]))
    return (f"<details{expanded}><summary>" + _state(record) + "　"
            + _text(code) + "　" + _text(label) + "</summary>" + "".join(rows)
            + _pair(record.get("expected"), record.get("actual")) + "</details>")


_STYLE = """
*{box-sizing:border-box}
body{font:15px/1.55 "Segoe UI","Microsoft YaHei",sans-serif;background:#f0f4f8;color:#19324b;
 margin:0;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
main{max-width:1070px;padding:26px 22px 50px;margin:auto}
header{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;
 padding:0 0 14px;border-bottom:2px solid #1a4162;color:#324e69}
header strong{font-size:20px;letter-spacing:.1em}header span{font-size:13px}
h1{font-size:27px;margin:18px 0 5px}h2{font-size:19px;margin:0 0 4px}h4{margin:8px 0}
p{margin:0 0 12px;color:#475e73}a{color:#135d99;text-underline-offset:3px}
nav,section{background:white;border:1px solid #d4dfe9;border-radius:8px;margin-top:16px}
nav a{display:grid;grid-template-columns:36px 1fr 100px 92px;align-items:center;gap:10px;
 color:#173654;padding:14px 19px;text-decoration:none}
nav a+a,details{border-top:1px solid #e1e8f0}nav a:hover,summary:hover{background:#f5f9fd}
small{color:#47627b;font-size:13px}b{font-weight:650}
nav b:last-child{justify-self:end}.passed{color:#0c6850}.failed,.error{color:#b52b3d}.not_run{color:#85520a}
section{padding:20px}section>a{display:inline-block;margin-bottom:14px}
summary{cursor:pointer;padding:10px 3px}
details[open]{padding-bottom:12px}
.pair{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-top:10px}
.pair>div{min-width:0}pre{white-space:pre-wrap;margin:4px 0 0;padding:12px;background:#f3f6f9;font:13px/1.6 Consolas,monospace}
footer{color:#445a70;font-size:13px;padding-top:16px}
@media(max-width:640px){main{padding:14px 10px}h1{font-size:22px}section{padding:14px}
nav a{grid-template-columns:1fr 60px 60px;padding:12px 10px;gap:5px;font-size:13px}
nav a small:first-child{display:none}.pair{grid-template-columns:1fr}pre{font-size:12px}}

h3{font-size:16px;color:#33516b;margin:20px 0 8px}
summary .case-name{font-weight:600}
summary code{display:block;margin:3px 0 0 25px;color:#4d657a;font:12px/1.5 Consolas,monospace}
details[open]>summary{background:#f1f6fb}
details details>summary{font-size:14px;color:#345670}
.evidence{display:grid;grid-template-columns:minmax(85px,auto) minmax(0,1fr);gap:1px;
 background:#dbe5ee;border:1px solid #dbe5ee;border-radius:5px;overflow:hidden;margin:10px 0}
.evidence dt,.evidence dd{padding:7px 12px;margin:0}
.evidence dt{background:#edf4fb;color:#294a67;font-weight:600}
.evidence dd{background:#fff;font-variant-numeric:tabular-nums}
summary:focus-visible,a:focus-visible{outline:3px solid #b4601a;outline-offset:2px}
section:target{border-color:#3a769e}
.toc{display:inline-block;margin:18px 0 0;font-size:13px}
@media(max-width:640px){.evidence{grid-template-columns:1fr}.evidence dt,.evidence dd{padding:5px 9px}}
@media print{body{background:white}section{break-inside:auto}summary{break-after:avoid}}
"""


def render_html(report):
    """呈现工作流自身的验收状态，不从单个工程状态推断验收结论。"""
    tracks = report["tracks"]
    nav, sections, errors = [], [], []
    for key, title, note in _TRACKS:
        if key == "em_verification" and key not in tracks:
            continue  # 旧工作流未包含这一阶段，不推定它已执行。
        n = len(nav) + 1
        track = tracks[key]
        cases = track.get("cases", [])
        auxiliary = {"baseline", "fixed_inventory", "kernel_runner", "stage_error",
                     "kernel_report_required", "gui_artifacts", "em_inventory", "empty_suite"}
        checks = [row for row in cases if row.get("id") not in auxiliary]
        passed = sum(row.get("status") == "passed" for row in checks)
        count = f"{passed} / {len(checks)}" if checks and track["status"] != "not_run" else "—"
        nav.append(f'<a href="#{key}"><small>{n:02d}</small><strong>{title}</strong>'
                   f'<small>{count}</small>{_state(track)}</a>')
        more = ""
        if key == "fixed_inputs":
            more = ('<a href="kernel/index.html">查看固定热审案例与逐项证据 →</a>'
                    if len(checks) >= 36 else "")
        if key == "gui" and track["status"] == "not_run":
            note = "本次未执行浏览器操作。使用 --with-gui 可一并验证。"
        body = ""
        if key == "fixed_inputs":
            body = "".join(_item(row) for row in cases if row.get("id") in auxiliary)
            if checks:
                body += ("<details><summary>展开固定案例的预期与实得值</summary>"
                         + "".join(map(_item, checks)) + "</details>")
        elif key == "em_verification" and track["status"] != "not_run":
            body = _em_section(cases)
        elif track["status"] != "not_run":
            body = "".join(map(_item, cases))
        sections.append(f'<section id="{key}"><h2>{title}　{_state(track)}</h2>'
                        f"<p>{note}</p>" + more + body + '<a class="toc" href="#stages">返回验收概览 ↑</a></section>')
    for error in report["failures"]:
        title = " / ".join(_text(error.get(k) or "—") for k in ("stage", "id", "path"))
        errors.append(f"<h4>{title}</h4>" + _pair(error.get("expected"), error.get("actual")))
    failures = '<section><h2>需要检查的位置</h2>' + "".join(errors) + "</section>" if errors else ""
    explicit = tracks["fixed_inputs"].get("baseline_mode") == "explicit_baseline"
    baseline = "已指定前一版基准。" if explicit else "本次核对固定预期，未指定前一版热审基准。"
    summary = tracks["fixed_inputs"].get("baseline_summary") or {}
    if explicit and (summary.get("error") or not summary):
        baseline = "前版基准未能完成核对，请查看失败位置。"
    elif explicit and summary.get("compared") is not None:
        baseline = "固定热审与前版对照 {} 案，发现 {} 项差异。".format(
            int(summary["compared"]), int(summary["difference_count"]))
    return ("""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'">
<title>MDCA · 工作流验收</title><style>""" + _STYLE
            + "</style></head><body><main><header><strong>MDCA</strong><span>本地验收　/　合成案例</span></header>"
            + "<h1>本次所选验收　" + _state(report) + "</h1>"
            + "<p>" + baseline + "　表中列出通过数 / 检查数。点选一行可查看详情。</p>"
            + '<nav id="stages">' + "".join(nav) + "</nav>" + failures
            + "<footer>验收衡量程序是否符合预期。工程上应当拦截的案例被正确拦截，也算验收通过。"
            + "合成案例不能替代真实设计和台架验证。</footer>" + "".join(sections)
            + "</main></body></html>")

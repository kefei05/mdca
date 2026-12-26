"""MDCA 固定输入、固定内核与可选浏览器合成验收入口。"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import subprocess
import sys

from mdca.em_verification import em_error_summary, run_em_verification
from mdca.verification_diff import error_record
from mdca.workflow_verification import (
    fixed_kernel, kernel_cases, mixed_changes, negative_controls, verdict, write_json,
)
from verify_mdca import main as verify_kernel


ROOT = Path(__file__).resolve().parent
_GUI_SCRIPTS = ("verify_gui.py", "verify_design_gui.py", "verify_revision_gui.py", "verify_em_gui.py")
# 与运行器分开锁定标识，防止缺失案例时按当前输出重建验收清单。
_EM_IDS = {
    *("EM-single-" + name for name in (
        "native-evidence", "cross-section-decoy", "missing-efficiency", "invalid-unit", "duplicate-field",
        "numeric-underflow", "unknown-origin", "export-recalculation", "confirmation-revoked",
        "solution-revoked", "review-and-block", "digest-invalid",
    )),
    *("EM-compare-" + name for name in (
        "after-digest-invalid", "same-input", "context-unconfirmed", "same-current-deltas", "same-torque",
        "different-current", "last-digit-voltage", "last-digit-speed", "last-digit-temperature",
        "last-digit-current", "last-digit-torque", "optional-row-missing", "review-withholds-deltas",
        "anomaly-to-unreviewed",
    )),
}
_CASE_ERROR_STAGES = ("fixture", "parse", "audit", "evidence", "baseline", "run")
_CASE_ERROR_TYPES = (
    "VerificationError", "ValueError", "TypeError", "KeyError", "IndexError", "AttributeError",
    "OverflowError", "RecursionError", "ZeroDivisionError", "ArithmeticError", "AssertionError",
    "OSError", "PermissionError", "FileNotFoundError", "RuntimeError", "UnicodeError",
    "UnicodeDecodeError", "JSONDecodeError", "INPUT_ERROR", "EXECUTION_ERROR",
)


def _track(cases, **metadata):
    if not cases:
        cases = [verdict("empty_suite", {"has_cases": True}, {"has_cases": False})]
    status = "passed" if all(row["status"] == "passed" for row in cases) else "failed"
    return {"status": status, "cases": cases, **metadata}


def _gui(out, browser, enabled):
    if not enabled:
        return {"status": "not_run", "cases": [
            {"id": Path(script).stem, "status": "not_run", "expected": None, "actual": None, "changes": []}
            for script in _GUI_SCRIPTS
        ]}
    (out / "gui").mkdir()
    rows = []
    environment = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    for script in _GUI_SCRIPTS:
        label = Path(script).stem
        command = [sys.executable, "-B", str(ROOT / script)]
        if browser:
            command.extend(("--browser", str(browser)))
        code, error, output = None, None, b""
        try:
            child = subprocess.run(command, cwd=ROOT, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, env=environment, timeout=120)
            code, output = child.returncode, child.stdout
        except subprocess.TimeoutExpired as exc:
            error, output = "timeout", exc.stdout or b""
        except OSError:
            error = "launch_failed"
        path = f"gui/{label}.log"
        with (out / path).open("xb") as stream:
            stream.write(output)
        rows.append(verdict(label, {"exit_code": 0, "error": None},
                            {"exit_code": code, "error": error}, log=path))
    return _track(rows)


def _case_error(record):
    """仅保留安全的阶段和类型，诊断文字由现有错误摘要生成。"""
    stage = record.get("stage")
    kind = record.get("type")
    specific = em_error_summary(stage, kind)
    if specific is not None:
        return specific
    summary = error_record(stage if stage in _CASE_ERROR_STAGES else "run", RuntimeError())
    summary["type"] = kind if kind in _CASE_ERROR_TYPES else "UnknownError"
    return summary


def _failures(tracks):
    for name, track in tracks.items():
        for row in track["cases"]:
            if row["status"] != "failed":
                continue
            differences = row["changes"]
            error = row.get("error")
            if isinstance(error, dict):
                yield {"stage": name, "id": row["id"], "path": "/error",
                       "expected": None, "actual": _case_error(error)}
            elif not differences:
                differences = [{"path": "/result", "before": row["expected"], "after": row["actual"]}]
            for difference in differences:
                yield {"stage": name, "id": difference.get("case_id", row["id"]),
                       "path": difference.get("path", "/result"),
                       "expected": difference.get("before", row["expected"]),
                       "actual": difference.get("after", row["actual"])}


def _stage(operation, *args, error_stage=None):
    """分别保留独立阶段的结果，故障后仍完成其他已要求阶段。"""
    try:
        return _track(operation(*args))
    except Exception as exc:
        specific = em_error_summary(error_stage, type(exc).__name__)
        if specific is not None:
            return _track([verdict("stage_error", {"error": None}, {"error": specific}, error=specific)])
        return _track([verdict("stage_error", {"error": None}, {"error": error_record("run", exc)})])


def _em_case(row):
    label = row["id"]
    scope = label.split("-", 2)[1]
    expected, actual, error = (row.get(key) for key in ("expected", "actual", "error"))
    invalid = {"case_contract": "invalid"}
    if (row.get("scope") != scope or row.get("status") not in ("passed", "failed")
            or not isinstance(row.get("changes"), list) or not isinstance(expected, dict) or not expected
            or not isinstance(actual, dict) or not actual or error is not None and not isinstance(error, dict)):
        return verdict(label, {"case_contract": "valid"}, invalid, scope=scope)
    try:
        checked = verdict(label, expected, actual, scope=scope)
        consistent = row["status"] == checked["status"] and row["changes"] == checked["changes"]
        if error is not None:
            safe = _case_error(error)
            checked = verdict(label, expected, {**actual, "error": safe}, scope=scope, error=safe)
            consistent = consistent and checked["status"] == "failed"
    except (TypeError, ValueError, RecursionError, OverflowError):
        return verdict(label, {"case_contract": "valid"}, invalid, scope=scope)
    if not consistent:
        checked["status"] = "failed"
        checked["changes"].append({"case_id": label, "path": "/reported_case",
                                   "before": "consistent", "after": "mismatch"})
    return checked


def _em_cases():
    rows = run_em_verification()
    if not isinstance(rows, list):
        return [verdict("em_inventory", {"format": "list"}, {"format": "invalid"})]
    known = [row for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)
             and row["id"] in _EM_IDS]
    counts = Counter(row["id"] for row in known)
    inventory = verdict("em_inventory", {"counts": dict.fromkeys(sorted(_EM_IDS), 1), "unrecognized": 0},
                        {"counts": dict(counts), "unrecognized": len(rows) - len(known)})
    cases = [_em_case(row) for row in known if counts[row["id"]] == 1]
    if inventory["status"] == "failed":
        cases.append(inventory)
    return cases

def _fixed_inputs(out, baseline):
    arguments = ["--out-dir", str(out / "kernel")]
    if baseline is not None:
        arguments.extend(("--baseline", str(baseline)))
    code = verify_kernel(arguments)
    mode = "explicit_baseline" if baseline else "fixed_expectations"
    if code == 2:
        return _track([verdict("kernel_runner", {"exit_code": 0}, {"exit_code": code})],
                      baseline_mode=mode), None, code
    kernel = json.loads((out / "kernel" / "report.json").read_text(encoding="utf-8"))
    rows = kernel_cases(kernel)
    for row in rows:
        if isinstance(row.get("error"), dict):
            row["error"] = _case_error(row["error"])
    comparison = kernel["baseline"]
    if baseline is not None and comparison is None:
        rows.append(verdict("baseline", {"present": True}, {"present": False}))
    elif comparison is not None and not comparison["ok"]:
        rows.append({"id": "baseline", "status": "failed",
                     "expected": {"ok": True}, "actual": {"ok": False, "error": comparison["error"]},
                     "changes": comparison["differences"]})
    if code != 0 and not any(row["status"] == "failed" for row in rows):
        rows.append(verdict("kernel_runner", {"exit_code": 0}, {"exit_code": code}))
    track = _track(rows, baseline_mode=mode, report="kernel/report.json",
                   baseline_summary=None if comparison is None else {
                       "ok": comparison["ok"], "compared": comparison["compared"],
                       "difference_count": len(comparison["differences"]), "error": comparison["error"],
                   })
    return track, kernel, code


def _export(out, report):
    from workflow_view import render_html

    html = render_html(report)
    if not isinstance(html, str) or not html.strip():
        raise ValueError("离线工作流报告没有返回页面")
    with (out / "index.html").open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(html)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", required=True, type=Path, help="新建的结果目录")
    parser.add_argument("--baseline", type=Path, help="显式只读对照现有完整 report.json")
    parser.add_argument("--browser", type=Path, help="可选的 Chromium 系浏览器路径")
    parser.add_argument("--with-gui", action="store_true", help="执行四项现有浏览器回归")
    args = parser.parse_args(argv)
    if args.browser is not None and not args.with_gui:
        parser.error("--browser 需与 --with-gui 同用")
    if args.baseline is not None and not args.baseline.is_file():
        parser.error("--baseline 必须指向已有报告文件")

    out = args.out_dir.absolute()
    try:
        out.mkdir(parents=True, exist_ok=False)
    except OSError:
        print("无法创建新输出目录，请指定可写且不存在的目录", file=sys.stderr)
        return 2

    try:
        fixed_inputs, kernel, code = _fixed_inputs(out, args.baseline)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        kernel, code = None, 2
        fixed_inputs = _track([verdict("kernel_runner", {"error": None}, {"error": error_record("run", exc)})],
                              baseline_mode="explicit_baseline" if args.baseline else "fixed_expectations")
    if kernel is None:
        controls = _track([verdict("kernel_report_required", {"available": True}, {"available": False})])
    tracks = {
        "fixed_inputs": fixed_inputs,
        "fixed_kernel": _stage(fixed_kernel, out),
        "mixed_changes": _stage(mixed_changes, out),
        "em_verification": _stage(_em_cases, error_stage="em_verification"),
        "negative_controls": _stage(negative_controls, out, kernel) if kernel is not None else controls,
    }
    try:
        tracks["gui"] = _gui(out, args.browser.absolute() if args.browser else None, args.with_gui)
    except OSError as exc:
        tracks["gui"] = _track([verdict("gui_artifacts", {"error": None}, {"error": error_record("run", exc)})])
    failures = list(_failures(tracks))
    report = {"version": 1, "status": "failed" if failures else "passed", "tracks": tracks, "failures": failures}
    try:
        _export(out, report)
    except Exception as exc:
        failures.append({"stage": "render", "id": "index", "path": "/index.html",
                         "expected": "rendered", "actual": error_record("run", exc)})
        report["status"] = "failed"
        code = 2
    try:
        write_json(out / "workflow.json", report)
    except (OSError, ValueError, TypeError):
        print("无法写入 workflow.json", file=sys.stderr)
        return 2
    print(f"工作流验收{'失败' if failures else '通过'}，结果已写入 workflow.json")
    return 2 if code == 2 else 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

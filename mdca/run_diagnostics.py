"""为 audit 与 review 命令记录诊断事件和运行摘要。"""
from __future__ import annotations

import json
import logging
import stat
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from .plugins import PluginError, parse_request

_STAGES = {
    "input_scan": "扫描输入",
    "input_read": "读取输入",
    "config_read": "读取分级配置",
    "case": "单例审计",
    "plugin": "执行插件",
    "source_check": "校验来源",
    "output_preflight": "预检输出目标",
    "output_prepare": "准备输出目录",
    "ledger_read": "读取溯源账本",
    "ledger_transaction": "锁定账本并记录审计",
    "ledger_append": "追加溯源账本",
    "report_write": "写入报告",
    "report_publish": "发布报告",
}


@dataclass
class Run:
    command: str
    logger: logging.Logger
    run_id: str = field(default_factory=lambda: uuid4().hex)
    started: float = field(default_factory=perf_counter)
    counts: dict = field(default_factory=lambda: dict.fromkeys((
        "scanned_files", "loaded", "audited", "skipped", "failed",
        "blocked", "plugin_failures", "stage_failures", "ledger_appended", "published",
        "file_failures", "record_failures", "missing_paths", "empty_directories",
    ), 0))
    last_success: str | None = None
    last_failure: str | None = None

    def emit(self, event, level, **fields):
        if self.logger.isEnabledFor(level):
            record = {"event": event, "command": self.command, "run_id": self.run_id,
                      "elapsed_ms": elapsed(self.started), **fields}
            self.logger.log(level, "%s", json.dumps(record, ensure_ascii=False))


_CURRENT: ContextVar[Run | None] = ContextVar("mdca_diagnostics", default=None)
_CASE: ContextVar[dict | None] = ContextVar("mdca_diagnostic_case", default=None)


def elapsed(start):
    return round((perf_counter() - start) * 1000, 3)


def source_label(path):
    """只保留有限长度的文件名和行号/索引。"""
    return Path(str(path)).name[:120]


def event(name, level=logging.INFO, **fields):
    run = _CURRENT.get()
    if run is not None:
        run.emit(name, level, **fields)


def count(name, amount=1):
    run = _CURRENT.get()
    if run is not None:
        run.counts[name] += amount


def run_command(command, action, *args, **kwargs):
    """在本次命令内使用独立 stderr handler，保留返回和异常语义。"""
    logger = logging.Logger(f"mdca.diagnostics.{command}", logging.INFO)
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s",
                                           datefmt="%Y-%m-%dT%H:%M:%S"))
    logger.addHandler(handler)
    run = Run(command, logger)
    token = _CURRENT.set(run)
    outcome, code, exception_type = "failed", None, None
    try:
        event("run_start", message="开始运行")
        code = action(*args, **kwargs)
        if run.counts["failed"] or run.counts["plugin_failures"]:
            outcome = "partial" if run.counts["audited"] else "failed"
        elif code not in (0, 1):
            outcome = "failed"
        else:
            outcome = "complete" if run.counts["audited"] else "empty"
        return code
    except BaseException as exc:
        exception_type = type(exc).__name__
        if run.last_success is not None and run.counts["ledger_appended"] + run.counts["published"]:
            outcome = "partial"
        raise
    finally:
        level = (logging.INFO if outcome == "complete" else
                 logging.ERROR if exception_type or outcome == "failed" else logging.WARNING)
        event("run_end", level, message="运行结束", outcome=outcome, exit_code=code,
              exception_type=exception_type, counts=run.counts, last_success=run.last_success,
              last_failure=run.last_failure)
        _CURRENT.reset(token)
        logger.removeHandler(handler)
        handler.close()


@contextmanager
def stage(name, level=logging.INFO, *, success_event=True, **fields):
    """在高风险操作前发出事件，并保留异常类型和阶段。"""
    run = _CURRENT.get()
    if run is None:
        yield
        return
    start = perf_counter()
    failures_before = run.counts["stage_failures"]
    event(f"{name}_start", level, stage=name, message=_STAGES[name], **fields)
    try:
        yield
    except BaseException as exc:
        # 外层单例范围不能盖住实际发生错误的内层阶段。
        if run.counts["stage_failures"] == failures_before:
            run.last_failure = name
            count("stage_failures")
        if name == "case":
            count("failed")
        event(f"{name}_failed", logging.ERROR, stage=name, message=_STAGES[name],
              exception_type=type(exc).__name__, duration_ms=elapsed(start), **fields)
        raise
    else:
        if success_event:
            completed(name, start, level, **fields)


def completed(name, start, level=logging.INFO, **fields):
    run = _CURRENT.get()
    if run is not None:
        run.last_success = name
    event(f"{name}_end", level, stage=name, message=_STAGES[name],
          duration_ms=elapsed(start), **fields)


def input_problem(name, path, exc=None):
    count("skipped")
    count("failed")
    count({"input_path_missing": "missing_paths", "input_file_failed": "file_failures",
           "input_record_failed": "record_failures"}[name])
    run = _CURRENT.get()
    if run is not None:
        run.last_failure = "input_read" if name != "input_path_missing" else "input_scan"
    event(name, logging.WARNING, stage=run.last_failure if run else "input_read",
          source=source_label(path), exception_type=type(exc).__name__ if exc else None,
          message="输入未能纳入批次")


def scanned(files, target, is_directory=False):
    count("scanned_files", len(files))
    if is_directory and not files:
        count("skipped")
        count("empty_directories")
        event("input_directory_empty", logging.WARNING, stage="input_scan",
              source=source_label(target), message="目录内没有匹配的算例")


def zero_results(stage_name):
    event("zero_results", logging.WARNING, stage=stage_name, message="没有有效的审计结果")


def plugin_request(raw):
    """预检显式选择，保留原有逐例解析和失败结果。"""
    if raw is not None:
        try:
            parse_request(raw)
        except PluginError as exc:
            event("plugin_request_invalid", logging.WARNING, stage="input_scan",
                  exception_type=type(exc).__name__, message="插件参数无效")


@contextmanager
def case_stage(**location):
    """在单条候选范围内共享插件事件的位置字段。"""
    token = _CASE.set(location)
    try:
        with stage("case", logging.DEBUG, **location):
            yield
    finally:
        _CASE.reset(token)


def run_plugin(name, case, invoke):
    if _CURRENT.get() is None:
        return invoke(name, case)
    start = perf_counter()
    location = _CASE.get() or {
        "case_id": case.case_id[:80], "source_file": source_label(case.source_file),
    }
    with stage("plugin", success_event=False, plugin=name, **location):
        result = invoke(name, case)
    if not result.get("ok"):
        reason = result.get("reason")
        if isinstance(reason, str) and " 导入失败：" in reason and not result.get("traceback"):
            kind = "import"
        elif result.get("issues"):
            kind = "input_or_result"
        else:
            kind = "execution_or_contract"
        count("plugin_failures")
        run = _CURRENT.get()
        run.last_failure = "plugin"
        event("plugin_failed", logging.ERROR, stage="plugin", plugin=name,
              failure_kind=kind, duration_ms=elapsed(start), message="插件未正常返回结果", **location)
    else:
        completed("plugin", start, plugin=name, **location)
    return result


def preflight_outputs(*paths, inputs=(), exclusive=()):
    """检查可确定的输出冲突，允许后续创建缺失的目录。"""
    valid = True
    prior = []

    def conflict(path, reason):
        nonlocal valid
        valid = False
        event("output_path_conflict", logging.WARNING, stage="output_preflight",
              source=source_label(path), reason=reason, message="输出路径冲突")

    with stage("output_preflight", targets=len(paths)):
        sources = set(inputs)
        for path in paths:
            if path in exclusive and (path.exists() or path.is_symlink()):
                conflict(path, "output_already_exists")
            try:
                mode = path.stat().st_mode
            except (FileNotFoundError, NotADirectoryError):
                pass
            except OSError as exc:
                event("output_path_probe_failed", logging.WARNING, stage="output_preflight",
                      source=source_label(path), exception_type=type(exc).__name__, message="输出路径检查失败")
            else:
                if not stat.S_ISREG(mode):
                    conflict(path, "target_is_directory" if stat.S_ISDIR(mode) else "target_not_regular_file")

            for parent in path.absolute().parents:
                try:
                    mode = parent.stat().st_mode
                except (FileNotFoundError, NotADirectoryError):
                    continue
                except OSError:
                    break
                if not stat.S_ISDIR(mode):
                    conflict(path, "parent_not_directory")
                break

            try:
                resolved = path.resolve()
            except (OSError, RuntimeError):
                resolved = path.absolute()
            for source in sources:
                try:
                    origin = source.resolve()
                    if resolved == origin or resolved in origin.parents or path.samefile(source):
                        conflict(path, "output_overwrites_input")
                        break
                except (OSError, RuntimeError, ValueError):
                    continue
            for other in prior:
                if resolved == other or resolved in other.parents or other in resolved.parents:
                    conflict(path, "output_targets_overlap")
                    break
                try:
                    same_file = resolved.samefile(other)
                except OSError:
                    same_file = False
                if same_file:
                    conflict(path, "output_targets_overlap")
                    break
            prior.append(resolved)
    run = _CURRENT.get()
    if run is not None and not valid:
        run.last_failure = "output_preflight"
    return valid

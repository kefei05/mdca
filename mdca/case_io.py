"""为 audit 和 review 读取候选并保留记录位置。"""
from __future__ import annotations

import json
import math
import os
from collections import defaultdict
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from . import run_diagnostics as diag
from .plugins import PluginError, split_plugin_args
from .schema import CASE_ID_RE, read_jsonl
from .csv_input import read_csv_records


def split_batch_plugins(argv):
    """先检查相邻的参数，防止剥离插件选项后把另一个输入当成输出路径。"""
    for key, following in zip(argv, argv[1:]):
        if key == "--plugins" and following.startswith("--"):
            raise PluginError(f"--plugins 缺少参数，后面是选项 {following.partition('=')[0]}")
        if key in ("--md", "--out-dir", "--compare", "--tasks") and following.partition("=")[0] == "--plugins":
            raise PluginError(f"{key} 缺少路径，后面是选项 --plugins")
    return split_plugin_args(argv)


def split_paths(argv, *allowed):
    """提取路径选项，拒绝重复、空值及被误当作文件名的选项。"""
    paths, options = [], {}
    args = iter(argv)
    for arg in args:
        key, equal, value = arg.partition("=")
        if not arg.startswith("--"):
            paths.append(arg)
            continue
        if key not in allowed:
            raise ValueError(f"未知选项 {key}")
        if key in options:
            raise ValueError(f"{key} 重复指定")
        if not equal:
            value = next(args, "")
        if not value.strip() or value.startswith("--"):
            raise ValueError(f"{key} 需要一个路径")
        options[key] = Path(value)
    return paths, options


def publish_reports(*reports, exclusive=()):
    """所有报告写入同目录临时文件后，按顺序逐个原子替换。"""
    staged = []
    with ExitStack() as cleanup:
        for path, format_name, render in reports:
            with diag.stage("report_write", source=path.name, format=format_name):
                target = path.resolve()
                with NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                        prefix=".mdca-", suffix=".tmp", delete=False) as stream:
                    pending = Path(stream.name)
                    cleanup.callback(pending.unlink, missing_ok=True)
                    stream.write(render())
                    stream.flush()
                    os.fsync(stream.fileno())
                staged.append((pending, target, format_name, path in exclusive))
        for pending, target, format_name, create_only in staged:
            with diag.stage("report_publish", source=target.name, format=format_name):
                if not create_only:
                    pending.replace(target)
                elif os.name == "nt":
                    pending.rename(target)  # Windows 遇到已经存在的目标会失败
                else:
                    os.link(pending, target)  # 同目录创建，防止覆盖预检后填入的回复
                diag.count("published")


@dataclass(frozen=True)
class Candidate:
    case: Any
    path: Path
    label: str
    line: int | None = None
    index: int | None = None
    sequence: int = 0
    csv_numeric_columns: dict[str, bool] | None = field(default=None, repr=False, compare=False)

    def diagnostic_fields(self):
        fields = {"case_id": self.case.case_id[:80], "source_file": diag.source_label(self.path)}
        if self.line is not None:
            fields["line"] = self.line
        if self.index is not None:
            fields["index"] = self.index
        return fields


def _check_json_values(value, field="$", *, number_error=ValueError):
    """拒绝 JSON 解码器放行但无法可靠计算或输出的值。"""
    if isinstance(value, dict):
        for key, item in value.items():
            key.encode("utf-8")
            _check_json_values(item, f"{field}.{key}", number_error=number_error)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _check_json_values(item, f"{field}[{index}]", number_error=number_error)
    elif isinstance(value, float) and not math.isfinite(value):
        raise number_error(f"{field} 需要有限数值")
    elif isinstance(value, str):
        value.encode("utf-8")


def _source_labels(files):
    """仅在文件名冲突时保留足以区分同名来源的末尾目录。"""
    groups = defaultdict(set)
    for path in files:
        groups[path.name.casefold()].add(path.absolute())
    labels = {}
    for paths in groups.values():
        depth = 1
        while len({path.parts[-depth:] for path in paths}) < len(paths):
            depth += 1
        for path in paths:
            labels[path] = Path(*path.parts[-depth:]).as_posix()
    return {path: labels[path.absolute()] for path in files}


def collect_candidates(targets, parse, *, arrays=False, protected=None):
    """读取共享格式；arrays 仅供原本支持 JSON 批次的 review 使用。"""
    files = []
    found = []
    failures = []
    sequence = 0
    if protected is None:
        protected = set()

    def failure(event, label, reason, exc=None, *, record=False, case_id=None):
        nonlocal sequence
        diag.input_problem(event, label, exc)
        entry = {"source": str(label), "reason": reason, "stage": "input"}
        if record or event == "input_record_failed":
            sequence += 1
            entry["sequence"] = sequence
        if arrays and isinstance(case_id, str) and CASE_ID_RE.fullmatch(case_id):
            entry["case_id"] = case_id
        failures.append(entry)

    with diag.stage("input_scan", targets=len(targets)):
        for target in targets:
            path = Path(target)
            try:
                if path.is_dir():
                    matches = sorted(path.glob("*.json")) + sorted(path.glob("*.jsonl"))
                    diag.scanned(matches, path, is_directory=True)
                    files.extend(sorted(matches) if arrays else matches)
                elif path.exists():
                    diag.scanned([path], path)
                    files.append(path)
                else:
                    protected.add(path)
                    failure("input_path_missing", target, "路径不存在")
            except OSError as exc:
                protected.add(path)
                failure("input_file_failed", target, f"{type(exc).__name__}: {exc}", exc)

    def append(doc, path, *, line=None, index=None, csv_numeric_columns=None):
        nonlocal sequence
        sources = doc.get("sources") if isinstance(doc, dict) else None
        if isinstance(sources, list):
            for item in sources:
                if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"]:
                    protected.add(path.parent / item["path"])
        label = labels[path]
        if line is not None:
            label += f":{line}"
        elif index is not None:
            label += f"#{index}"
        try:
            _check_json_values(doc)
            source = str(path) if line is None and index is None else label
            case = parse(doc, source, source_path=path.absolute())
        except Exception as exc:
            event = "input_file_failed" if line is None and index is None else "input_record_failed"
            failure(event, label, f"{type(exc).__name__}: {exc}", exc, record=True,
                    case_id=doc.get("case_id") if isinstance(doc, dict) else None)
        else:
            sequence += 1
            found.append(Candidate(case, path, label, line, index, sequence, csv_numeric_columns))
            diag.count("loaded")

    protected.update(files)
    labels = _source_labels(files)
    for path in files:
        try:
            with diag.stage("input_read", source=diag.source_label(path)):
                if path.suffix.lower() == ".csv":
                    from .audit_core import OPTIONAL, REQUIRED_A
                    numeric_columns = {}
                    records = read_csv_records(path, {**REQUIRED_A, **OPTIONAL},
                                               on_numeric_columns=numeric_columns.update)
                    for line, doc, error, case_id in records:
                        if error:
                            failure("input_record_failed", f"{labels[path]}:{line}",
                                    f"CSV 解析失败 {error}", case_id=case_id)
                        else:
                            append(doc, path, line=line, csv_numeric_columns=numeric_columns)
                elif path.suffix.lower() == ".jsonl":
                    for line, doc, error in read_jsonl(path):
                        if error:
                            failure("input_record_failed", f"{labels[path]}:{line}", f"JSONL 解析失败 {error}")
                        else:
                            append(doc, path, line=line)
                else:
                    raw = json.loads(path.read_text(encoding="utf-8-sig"))
                    if arrays and isinstance(raw, dict) and isinstance(raw.get("cases"), list):
                        raw = raw["cases"]
                    if arrays and isinstance(raw, list):
                        for index, doc in enumerate(raw):
                            append(doc, path, index=index)
                    else:
                        append(raw, path)
        except (OSError, ValueError, RecursionError) as exc:
            failure("input_file_failed", labels[path], f"{type(exc).__name__}: {exc}", exc,
                    record=not arrays and path.suffix.lower() == ".json")
    return found, failures


def run_cases_serial(candidates, invoke, failures, *, propagate_single=False, keep_failure_ids=False):
    """逐案执行并记录可恢复的异常，输出与账本由调用方处理。"""
    for candidate in candidates:
        try:
            with diag.case_stage(**candidate.diagnostic_fields()):
                result = invoke(candidate)
                _check_json_values(result, number_error=OverflowError)
        except Exception as exc:
            if propagate_single and len(candidates) == 1 and not failures and not isinstance(exc, ArithmeticError):
                raise
            failure = {"source": candidate.label, "stage": "execution",
                       "code": "numeric_error" if isinstance(exc, ArithmeticError) else "execution_error",
                       "reason": type(exc).__name__, "sequence": candidate.sequence}
            if keep_failure_ids and CASE_ID_RE.fullmatch(candidate.case.case_id):
                failure["case_id"] = candidate.case.case_id
            failures.append(failure)
            continue
        yield candidate, result

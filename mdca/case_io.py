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
from .schema import (CASE_ID_RE, COMPARISON_NUMBER_FIELDS, LIMIT_UNITS, META_NUMBER_FIELDS, POINT_UNITS,
                     REPORTED_UNITS, SCALING_OPTION_UNITS, SCALING_SECTION_UNITS, TOPOLOGY_UNITS, read_jsonl)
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


UNREPRESENTABLE_CASE_NUMBER = "unrepresentable_case_number"
_SCALAR_NUMBER_FIELDS = {"reported": REPORTED_UNITS, "_ai_reported": REPORTED_UNITS, "meta": META_NUMBER_FIELDS,
                         "limits": LIMIT_UNITS, "topology_spec": TOPOLOGY_UNITS}


class CaseInputUnderflow(ValueError):
    """正式物理数字的非零词法值无法以现有精度表示。"""


class _UnderflowedInputNumber(float):
    """解码时暂存非零变零这一事实，进入正式输入前完成核对。"""


def _input_float(token):
    value = float(token)
    if value == 0 and any(char in "123456789" for char in token.lower().partition("e")[0]):
        return _UnderflowedInputNumber(value)
    return value


_DUPLICATE_KEY_REASON = "JSON 对象含有重复键"


@dataclass(frozen=True, repr=False)
class _DuplicateKeyObject:
    """仅在分案前保留歧义对象的全部键值对，供输入文件保护使用。"""
    pairs: list[tuple[str, Any]]


def _case_object(pairs, *, defer_duplicate_check=False):
    record = dict(pairs)
    if len(record) == len(pairs):
        return record
    if defer_duplicate_check:
        return _DuplicateKeyObject(pairs)
    raise ValueError(_DUPLICATE_KEY_REASON)


def loads_case_input(text, *, object_pairs_hook=None):
    """默认拒收重复键，并保留待核对的非零下溢数字。"""
    hook = _case_object if object_pairs_hook is None else object_pairs_hook
    return json.loads(text, parse_float=_input_float, object_pairs_hook=hook)


def _loads_candidate_input(text):
    # 在候选边界拒收重复键，防止同一数组的好案被一并丢弃。
    return loads_case_input(text, object_pairs_hook=lambda pairs: _case_object(pairs, defer_duplicate_check=True))


def _has_duplicate_keys(value):
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, _DuplicateKeyObject):
            return True
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


def _field_values(record, key):
    if isinstance(record, _DuplicateKeyObject):
        for name, value in record.pairs:
            if name == key:
                yield value
    elif isinstance(record, dict) and key in record:
        yield record[key]


def _protect_declared_sources(doc, path, protected):
    for sources in _field_values(doc, "sources"):
        if isinstance(sources, list):
            for item in sources:
                for name in _field_values(item, "path"):
                    if isinstance(name, str) and name:
                        protected.add(path.parent / name)


def _scalar_slot(path, fields):
    return bool(path) and path[0] in fields and (len(path) == 1 or path[1:] == ("value",))


def _interval_bound(path):
    return (bool(path) and type(path[-1]) is int
            and (len(path) == 1 or len(path) == 2 and path[0] == "interval"))


def _comparison_number_slot(path):
    """只识别对比读取的顶层、meta、工况声明及已知工况区间。"""
    if path[:1] == ("meta",):
        path = path[1:]
    if path[:1] == ("operating_point",):
        path = path[1:]
    elif len(path) >= 2 and path[0] == "operating_points" and type(path[1]) is int:
        path = path[2:]
    if path[:1] == ("domain",):
        return len(path) >= 3 and path[1] in COMPARISON_NUMBER_FIELDS and _interval_bound(path[2:])
    return _scalar_slot(path, COMPARISON_NUMBER_FIELDS)


def _physical_numeric_slot(path):
    group, *rest = path
    slot = tuple(rest)
    if group == "params":
        return bool(slot) and (slot[1:] == ("value",) or slot[1:2] == ("interval",) and _interval_bound(slot[1:]))
    if group == "domain":
        return _interval_bound(slot[1:])
    if group == "calibration":
        return slot in (("delta_cal_K",), ("gamma",))
    if group == "scaling":
        return (_scalar_slot(slot, SCALING_OPTION_UNITS)
                or bool(slot) and _scalar_slot(slot[1:], SCALING_SECTION_UNITS.get(slot[0], ())))
    if group == "operating_points" and slot and type(slot[0]) is int and _scalar_slot(slot[1:], POINT_UNITS):
        return True
    return _scalar_slot(slot, _SCALAR_NUMBER_FIELDS.get(group, ())) or _comparison_number_slot(path)


def check_case_input_numbers(document):
    """在一个候选内拒收不能表示的物理量，清除其他字段的临时标记。"""
    pending = [(document, ())]
    while pending:
        record, path = pending.pop()
        if not isinstance(record, (dict, list)):
            continue
        entries = record.items() if isinstance(record, dict) else enumerate(record)
        for key, value in entries:
            location = (*path, key)
            if type(value) is _UnderflowedInputNumber:
                if _physical_numeric_slot(location):
                    raise CaseInputUnderflow("正式输入的物理量非零数值下溢为零")
                record[key] = float(value)
            elif isinstance(value, (dict, list)):
                pending.append((value, location))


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

    def duplicate_failure(path, suffix=""):
        event = "input_record_failed" if suffix else "input_file_failed"
        label = path.name
        if labels[path] != label:
            label += f"（输入文件 {file_sequence}）"
        failure(event, label + suffix, _DUPLICATE_KEY_REASON, record=True)

    def append(doc, path, *, line=None, index=None, csv_numeric_columns=None):
        nonlocal sequence
        _protect_declared_sources(doc, path, protected)
        suffix = ""
        if line is not None:
            suffix = f":{line}"
        elif index is not None:
            suffix = f"#{index}"
        if _has_duplicate_keys(doc):
            duplicate_failure(path, suffix)
            return
        label = labels[path] + suffix
        try:
            check_case_input_numbers(doc)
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
    for file_sequence, path in enumerate(files, start=1):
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
                    for line, doc, error in read_jsonl(path, loads=_loads_candidate_input):
                        if error:
                            failure("input_record_failed", f"{labels[path]}:{line}", f"JSONL 解析失败 {error}")
                        else:
                            append(doc, path, line=line)
                else:
                    raw = _loads_candidate_input(path.read_text(encoding="utf-8-sig"))
                    if arrays:
                        batches = [items for items in _field_values(raw, "cases") if isinstance(items, list)]
                        if batches:
                            if isinstance(raw, _DuplicateKeyObject) or _has_duplicate_keys(
                                    [value for key, value in raw.items() if key != "cases"]):
                                _protect_declared_sources(raw, path, protected)
                                for items in batches:
                                    for doc in items:
                                        _protect_declared_sources(doc, path, protected)
                                duplicate_failure(path)
                                continue
                            raw = batches[0]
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

"""Motor-CAD 已有结果的数据源及证据采集。"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Protocol

from .motorcad_native import ORIGIN_FIELDS


GROUPS = ("electromagnetic", "thermal", "losses")
_ROW_FIELDS = ("field", "value", "unit", "target", "basis", "role")
_OPTIONAL_FIELDS = ("basis_ref", "node_number", "node_name", "reference_temperature_C",
                    "design_id", "design_version", "software_version", "model_sha256",
                    "point_id", "speed_rpm", "load_case", "conditions_id", "analysis",
                    "solution_type", "solve_status", "freshness")
_API_METHODS = ("get_variable", "get_node_temperature")


@dataclass(frozen=True)
class Binding:
    """调用方对一个模型、运行点和既有求解的来源声明。"""

    design_id: str = ""
    design_version: str = ""
    software_version: str = ""
    model_sha256: str = ""
    point_id: str = ""
    speed_rpm: str = ""
    load_case: str = ""
    solution_type: str = ""
    solve_status: str = ""
    freshness: str = ""
    analysis: str = "steady_state"
    conditions_id: str = ""


@dataclass(frozen=True)
class SourceCapture:
    """同一数据源的原始快照、可定位记录和采集问题。"""

    group: str
    binding: Binding
    raw: bytes
    extension: str
    rows: tuple[dict, ...]
    issues: tuple[str, ...] = ()
    expected_sha256: str = ""
    encoding: str = ""


class SourceAdapter(Protocol):
    """采集器对 Motor-CAD 数据源所需的最小接口。"""

    source_type: str

    @property
    def capabilities(self) -> dict:
        ...

    def capture(self) -> Iterable[SourceCapture]:
        ...


@dataclass(frozen=True)
class OfflineSource:
    """显式绑定到字节摘要的一份长表 CSV 或 JSON。"""

    group: str
    binding: Binding
    path: Path | str
    sha256: str
    encoding: str = "utf-8-sig"


@dataclass(frozen=True)
class SyntheticSource:
    """仅用于测试或演示的一组声明记录。"""

    group: str
    binding: Binding
    rows: Iterable[dict]


@dataclass(frozen=True)
class ApiRead:
    """由调用方明确给出的方法、参数和物理口径。"""

    field: str
    unit: str
    target: str
    basis: str
    role: str
    method: str
    argument: str | int
    node_name: str = ""
    basis_ref: str = ""
    reference_temperature_C: str = ""


@dataclass(frozen=True)
class ApiSource:
    """声明一组同工况的只读请求。"""

    group: str
    binding: Binding
    reads: Iterable[ApiRead]


def _groups(configured: set[str]) -> dict:
    return {group: "configured" if group in configured else "not_configured" for group in GROUPS}


class _JsonNumber(str):
    """保留 JSON 数字字面量及其 JSON 类型。"""


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON 字段重复")
        result[key] = value
    return result


def _parse_record(values: dict, evidence: dict) -> dict:
    if not isinstance(values, dict) or any(key not in values for key in _ROW_FIELDS):
        raise ValueError("缺少长表字段")
    row = {}
    for key in _ROW_FIELDS + _OPTIONAL_FIELDS + ORIGIN_FIELDS:
        if key == "value" or key not in values:
            continue
        value = values[key]
        if key == "node_number" and isinstance(value, _JsonNumber):
            value = str(value)
        if type(value) is not str:
            raise ValueError("长表声明字段必须是字符串")
        row[key] = value

    value = values["value"]
    if value is None:
        raw, kind = "", "null"
    elif type(value) is bool:
        raw, kind = ("true" if value else "false"), "boolean"
    elif isinstance(value, _JsonNumber):
        raw, kind = str(value), "number"
    elif isinstance(value, str):
        raw, kind = value, "string"
    else:
        raise ValueError("长表值必须是标量")
    return {**row, "value": raw, "evidence": {**evidence, "value_kind": kind}}


def _json_rows(text: str, *, kind: str = "json") -> tuple[dict, ...]:
    values = json.loads(text, object_pairs_hook=_unique_object, parse_int=_JsonNumber,
                        parse_float=_JsonNumber, parse_constant=_JsonNumber)
    if not isinstance(values, list):
        raise ValueError("JSON 长表根节点必须是数组")
    return tuple(_parse_record(value, {"kind": kind, "pointer": f"/{index}/value"})
                 for index, value in enumerate(values))


def _csv_rows(text: str) -> tuple[dict, ...]:
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    header = next(reader, [])
    if len(header) != len(set(header)) or any(name not in header for name in _ROW_FIELDS):
        raise ValueError("CSV 长表表头无效")
    value_column = header.index("value") + 1
    rows = []
    line = reader.line_num + 1
    for values in reader:
        if values:
            if len(values) != len(header):
                raise ValueError("CSV 列数与表头不一致")
            rows.append(_parse_record(dict(zip(header, values)), {
                "kind": "csv", "line": line, "end_line": reader.line_num,
                "column": value_column, "header": "value",
            }))
        line = reader.line_num + 1
    return tuple(rows)


class OfflineAdapter:
    """逐份读取已采集长表，校验来源绑定后才解析。"""

    source_type = "offline"

    def __init__(self, sources: Iterable[OfflineSource]):
        self._sources = tuple(sources)

    @property
    def capabilities(self) -> dict:
        return {"formats": ["csv", "json"], "groups": _groups({s.group for s in self._sources})}

    def capture(self) -> Iterable[SourceCapture]:
        for source in self._sources:
            yield self._capture_file(source)

    @staticmethod
    def _capture_file(source: OfflineSource) -> SourceCapture:
        path = Path(source.path)
        extension = path.suffix.lower().removeprefix(".")
        if extension not in ("csv", "json"):
            return SourceCapture(source.group, source.binding, b"", "json", (),
                                 ("source_unsupported_format",), source.sha256, source.encoding)

        def result(raw: bytes, rows: tuple[dict, ...] = (), issue: str = "") -> SourceCapture:
            issues = (issue,) if issue else ()
            return SourceCapture(source.group, source.binding, raw, extension, rows, issues,
                                 source.sha256, source.encoding)

        try:
            raw = path.read_bytes()
        except OSError:
            return result(b"", issue="source_unreadable")
        rows, issue = _offline_payload(raw, extension, source.sha256, source.encoding)
        return result(raw, rows, issue)


def _offline_payload(raw, extension, expected_sha256, encoding):
    if sha256(raw).hexdigest() != expected_sha256:
        return (), "source_sha256_mismatch"
    try:
        decoded = raw.decode(encoding)
    except (LookupError, UnicodeError):
        return (), "source_invalid_encoding"
    parse = _csv_rows if extension == "csv" else _json_rows
    try:
        rows = parse(decoded)
    except (ValueError, csv.Error, RecursionError):
        return (), f"source_invalid_{extension}"
    return rows, "source_empty" if not rows else ""


def restore_capture(source_type, group, binding, raw, extension, encoding, expected_sha256, issues):
    """从包内原始快照恢复采集记录。读取失败和不支持格式只保存空快照。"""
    if source_type == "offline":
        capture_issue = next((code for code in issues if code in (
            "source_unreadable", "source_unsupported_format")), None)
        if capture_issue:
            if raw or (capture_issue == "source_unsupported_format" and extension != "json"):
                raise ValueError("离线失败快照与报告不一致")
            rows, issue = (), capture_issue
        else:
            rows, issue = _offline_payload(raw, extension, expected_sha256, encoding)
        return SourceCapture(group, binding, raw, extension, rows, (issue,) if issue else (),
                             expected_sha256 or "", encoding)
    if extension != "json" or encoding != "utf-8" or expected_sha256 is not None:
        raise ValueError("合成或 API 快照格式不一致")
    if source_type == "synthetic":
        rows, capture_issues = _synthetic_payload(raw)
    else:
        rows = json.loads(raw, object_pairs_hook=_unique_object)
        if not isinstance(rows, list):
            raise ValueError("API 快照必须是数组")
        codes = []
        for ordinal, row in enumerate(rows):
            if not isinstance(row, dict) or any(type(row.get(key)) is not str for key in _ROW_FIELDS):
                raise ValueError("API 快照字段无效")
            evidence = row.get("evidence")
            if (not isinstance(evidence, dict) or evidence.get("kind") != "api"
                    or evidence.get("pointer") != f"/{ordinal}/value"):
                raise ValueError("API 快照证据无效")
            issue = evidence.get("issue")
            if issue:
                if row["value"] or issue not in ("unsupported_api_read", "api_method_unavailable",
                                                  "api_read_failed", "unsupported_api_response"):
                    raise ValueError("API 失败记录无效")
                codes.append(issue)
            elif evidence.get("method") not in _API_METHODS:
                raise ValueError("API 快照方法无效")
        capture_issues = tuple(dict.fromkeys(codes)) if rows else ("api_group_not_configured",)
    return SourceCapture(group, binding, raw, extension, tuple(rows), capture_issues, encoding=encoding)


def _encoded(value) -> bytes:
    return (json.dumps(value, ensure_ascii=True, sort_keys=True, allow_nan=False, indent=2) + "\n").encode("utf-8")


def _synthetic_payload(raw):
    try:
        rows = _json_rows(raw.decode("utf-8"), kind="synthetic")
    except (ValueError, RecursionError):
        return (), ("source_invalid_json",)
    return rows, () if rows else ("source_empty",)


class SyntheticAdapter:
    """使用独立于仿真软件的合成结果测试采集。"""

    source_type = "synthetic"

    def __init__(self, sources: Iterable[SyntheticSource]):
        self._sources = tuple((source, _encoded(tuple(source.rows))) for source in sources)

    @property
    def capabilities(self) -> dict:
        return {"format": "synthetic_json", "groups": _groups({s.group for s, _ in self._sources})}

    def capture(self) -> Iterable[SourceCapture]:
        for source, raw in self._sources:
            rows, issues = _synthetic_payload(raw)
            yield SourceCapture(source.group, source.binding, raw, "json", rows, issues, encoding="utf-8")


def _api_response(connection, read: ApiRead, group: str) -> tuple[str, dict]:
    if read.method == "get_variable":
        valid = isinstance(read.argument, str) and bool(read.argument.strip())
    elif read.method == "get_node_temperature":
        valid = type(read.argument) is int and group == "thermal"
    else:
        valid = False
    if not valid:
        return "", {"issue": "unsupported_api_read"}

    try:
        getter = getattr(connection, read.method, None)
        if not callable(getter):
            return "", {"issue": "api_method_unavailable"}
        response = getter(read.argument)
    except Exception as error:
        return "", {"issue": "api_read_failed", "exception_type": type(error).__name__}

    response_type = type(response).__name__
    allowed = (int, float) if read.method == "get_node_temperature" else (int, float, str, bool)
    if type(response) not in allowed:
        return "", {"issue": "unsupported_api_response", "response_type": response_type}
    value = json.dumps(response) if type(response) is bool else str(response)
    return value, {"response_type": response_type}


class MotorCADAPIAdapter:
    """使用已有连接的标量 getter。连接创建与状态验证由调用方负责。"""

    def __init__(self, connection, sources: Iterable[ApiSource], *, synthetic: bool = False):
        self.source_type = "synthetic_api" if synthetic else "motorcad_api"
        self._connection = connection
        self._sources = tuple((source, tuple(source.reads)) for source in sources)

    @property
    def capabilities(self) -> dict:
        return {
            "groups": _groups({source.group for source, reads in self._sources if reads}),
            "allowed_methods": list(_API_METHODS),
            "unsupported": ["export_results", "save_results", "model_and_run_identity_discovery",
                            "solve_status_discovery", "result_freshness_discovery", "transient_series"],
        }

    def capture(self) -> Iterable[SourceCapture]:
        for source, reads in self._sources:
            rows = []
            issues = []
            for ordinal, read in enumerate(reads):
                value, response = _api_response(self._connection, read, source.group)
                if "issue" in response:
                    issues.append(response["issue"])
                argument = read.argument if type(read.argument) in (str, int, bool) else None
                evidence = {"kind": "api", "method": read.method, "argument": argument,
                            "pointer": f"/{ordinal}/value", **response}
                row = {"field": read.field, "value": value, "unit": read.unit,
                       "target": read.target, "basis": read.basis, "role": read.role,
                       "basis_ref": read.basis_ref,
                       "reference_temperature_C": read.reference_temperature_C, "evidence": evidence}
                if read.method == "get_node_temperature" and type(read.argument) is int:
                    row["node_number"] = read.argument
                    row["node_name"] = read.node_name
                rows.append(row)
            if not reads:
                issues.append("api_group_not_configured")
            yield SourceCapture(source.group, source.binding, _encoded(rows), "json", tuple(rows),
                                tuple(dict.fromkeys(issues)), encoding="utf-8")

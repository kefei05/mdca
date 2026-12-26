"""读取带单位的 UTF-8 设计表，每一物理行对应一个候选。"""
from __future__ import annotations

import csv
import math
import re

from .schema import CASE_ID_RE, SCHEMA_VERSION, validate_document


REQUIRED_COLUMNS = ("case_id", "Tw_max[C]", "Pcu", "Pfe", "Ta")
METADATA = {"case_id", "source_type", "description", "temperature_type", "Tw_max[C]",
            "Tr_max[C]", "source_path", "source_sha256"}
ATTRIBUTES = {"verified", "source", "conservatism", "temp_basis", "current_basis",
              "slot_fill_basis", "winding_constraint", "method", "end_winding", "turns",
              "scope", "load_case", "dim", "low", "high"}


def parse_header(columns, units):
    """区分参数、单位、可选口径和来源，拒绝重复参数及拼写错误。"""
    names = []
    parameters = {}
    for column in columns:
        match = re.fullmatch(r"([A-Za-z][A-Za-z0-9_]*)\[([^\[\]]+)\]", column)
        name = column
        if match and match[1] in units and match[1] not in ("Tw_max", "Tr_max"):
            name, unit = match.groups()
            if not unit.strip():
                raise ValueError(f"{name} 缺少单位")
            parameters[name] = unit.strip()
        elif column not in METADATA:
            key, _, attribute = column.partition(".")
            if key not in units or attribute not in ATTRIBUTES:
                raise ValueError(f"未知列 {column!r}，数值列须标注单位，如 Pcu[W]")
            if attribute == "winding_constraint" and key != "R_phase":
                raise ValueError("改匝约束应填在 R_phase.winding_constraint")
            if attribute == "slot_fill_basis" and key != "K_f":
                raise ValueError("槽满率口径应填在 K_f.slot_fill_basis")
        if name in names:
            raise ValueError(f"重复列 {name}")
        names.append(name)
    for name in names:
        if "." in name and name.split(".")[0] not in parameters:
            raise ValueError(f"{name} 缺少对应数值列")
    missing = [key for key in REQUIRED_COLUMNS if key not in names]
    if missing:
        raise ValueError("缺少表头 " + "、".join(missing))
    return names, parameters


def number(text, field):
    if "_" in text:
        raise ValueError(f"{field} 数值不能含下划线")
    try:
        value = float(text)
    except ValueError:
        raise ValueError(f"{field} 需要数字") from None
    if not math.isfinite(value):
        raise ValueError(f"{field} 需要有限数值")
    if value == 0:
        # 只用有效数字判断是否显式为零，指数位不参与。
        significand = text.lower().partition("e")[0]
        if any(int(char) for char in significand if char.isdecimal()):
            raise ValueError(f"{field} 非零数值下溢为零")
    return value


def make_document(row, parameters):
    for key in REQUIRED_COLUMNS:
        if not row.get(key):
            raise ValueError(f"{key} 缺值")
    limits = {"Tw_max": number(row["Tw_max[C]"], "Tw_max[C]")}
    if row.get("Tr_max[C]"):
        limits["Tr_max"] = number(row["Tr_max[C]"], "Tr_max[C]")
    if row.get("temperature_type"):
        limits["temperature_type"] = row["temperature_type"]
    doc = {"schema": SCHEMA_VERSION, "case_id": row["case_id"], "params": {}, "limits": limits}
    for key in ("source_type", "description"):
        if row.get(key):
            doc[key] = row[key]
    if row.get("source_path"):
        evidence = {"path": row["source_path"]}
        if row.get("source_sha256"):
            evidence["sha256"] = row["source_sha256"]
        doc["sources"] = [evidence]
    elif row.get("source_sha256"):
        raise ValueError("source_sha256 缺少 source_path")
    for key, unit in parameters.items():
        attributes = {field: row[f"{key}.{field}"] for field in ATTRIBUTES if row.get(f"{key}.{field}")}
        if not row[key]:
            if attributes:
                raise ValueError(f"{key} 只有附属信息，缺少数值")
            continue
        verified = attributes.pop("verified", "false").lower()
        if verified not in ("true", "false"):
            raise ValueError(f"{key}.verified 必须为 true 或 false")
        param = {"value": number(row[key], key), "unit": unit, "verified": verified == "true"}
        for field in ("source", "conservatism"):
            if field in attributes:
                param[field] = attributes.pop(field)
        if "low" in attributes or "high" in attributes:
            if not {"low", "high"} <= attributes.keys():
                raise ValueError(f"{key} 的 low 和 high 须同时填写")
            param["interval"] = [number(attributes.pop(field), f"{key}.{field}") for field in ("low", "high")]
        if attributes:
            param["palette"] = attributes
        doc["params"][key] = param
    errors = validate_document(doc)
    if errors:
        raise ValueError("；".join(errors))
    return doc


def read_csv_records(path, units, *, on_numeric_columns=None):
    """逐行解析以隔离未闭合引号，行号含表头与空白行。"""
    with path.open(encoding="utf-8-sig", errors="surrogateescape", newline="") as stream:
        try:
            first = stream.readline()
            first.encode("utf-8")
            header = next(csv.reader([first], strict=True))
        except UnicodeError as exc:
            raise ValueError("CSV 表头不是有效的 UTF-8 文本") from exc
        except csv.Error as exc:
            raise ValueError(f"CSV 表头错误 {exc}") from exc
        names, parameters = parse_header([name.strip() for name in header], units)
        if on_numeric_columns is not None:
            from .audit_core import _norm_unit

            on_numeric_columns({name: _norm_unit(unit) == _norm_unit(units[name])
                                for name, unit in parameters.items()})
        for line, raw in enumerate(stream, 2):
            if not raw.strip():
                continue
            case_id = None
            try:
                raw.encode("utf-8")
                cells = next(csv.reader([raw], strict=True))
                if len(cells) != len(names):
                    raise ValueError(f"应有 {len(names)} 列，实际 {len(cells)} 列")
                row = dict(zip(names, (cell.strip() for cell in cells)))
                if CASE_ID_RE.fullmatch(row["case_id"]):
                    case_id = row["case_id"]
                doc = make_document(row, parameters)
            except UnicodeError:
                yield line, None, "不是有效的 UTF-8 文本", None
            except (ValueError, csv.Error) as exc:
                yield line, None, str(exc), case_id
            else:
                yield line, doc, None, case_id


def read_csv(path, units):
    """逐行返回行号、候选文档和错误。"""
    for line, doc, error, _ in read_csv_records(path, units):
        yield line, doc, error

"""单案例热审草稿的校验、来源记录和正式输入编制。"""
from dataclasses import asdict
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from http import HTTPStatus
import json
from math import isfinite
import re
from unicodedata import category, normalize

from .audit_loop import (
    AuditLoopError, MAX_CASE_BYTES, _CONTROL, _HEX64, _IDENTIFIER,
    _IDENTITY_KEYS, _PRIVATE_REFERENCE, _decode, _matches,
)
from .inverter import ALPHA_CU_DEFAULT, TREF_DEFAULT
from .motorcad_mapping import MAPPING_RULES, MAPPING_VERSION, _has_declared_value
from .motorcad_native import ORIGIN_FIELDS, describe_result_origin
from .schema import CASE_ID_RE, PALETTE_ENUMS, SCHEMA_VERSION, TEMP_TYPES, validate_document

_OPTIONAL = {"reported.Ts", "reported.Tr"}
_DEFAULTS = {"params.Peddy": 0.0, "params.Tref": TREF_DEFAULT, "params.alpha": ALPHA_CU_DEFAULT}
_FIELDS = {
    "params.Pcu", "params.Pfe", "params.Ta", "params.Peddy", "params.Tref", "params.alpha",
    "params.Rws", "params.Rsa", "reported.Tw", "reported.Ts", "reported.Tr", "limits.Tw_max",
}
MAX_PASTE_BYTES = 64 * 1024
_PASTE_COLUMNS = ("field", "value", "unit", "method", "evidence")
_PASTE_ROW_LIMIT = 12
_PASTE_FIELDS = {path: path for path in _FIELDS}
for _path in sorted(_FIELDS):
    _name = _path.rsplit(".", 1)[1]
    if sum(path.endswith("." + _name) for path in _FIELDS) == 1:
        _PASTE_FIELDS[_name] = _path
_UNITS = {rule.target: rule.unit for rule in MAPPING_RULES if rule.target in _FIELDS}
_NUMERIC = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
# 只留独立的工程依据编号。其余原始声明通过确定性摘要匹配。
_PUBLIC_EVIDENCE_ID = re.compile(r"[A-Z][A-Z0-9]{0,15}(?:-[A-Z0-9]{1,24}){1,4}")
_POSIX_REFERENCE = re.compile(r"""(?:^|[\s'"(\[<{（【：:=])/{1,2}[^\s/]""")
_CSV_KEYS = {"result_type", "sha256", "line", "field", "value", "unit", *ORIGIN_FIELDS}
_MESSAGES = {
    "missing_field": "请提供字段值或显式接受可用的默认值。",
    "invalid_record": "字段记录的方式或属性不合法。",
    "invalid_value": "请输入可表示的有限数值字符串。",
    "invalid_unit": "单位必须与该字段的标准单位一致。",
    "invalid_method": "请选择契约允许的取值方法。",
    "missing_evidence": "请填写可回查且不含私密路径的有效依据。",
    "invalid_csv_reference": "CSV 引用字段不完整、取值非法或来源声明冲突。",
    "csv_value_mismatch": "CSV 原值和单位必须与手填项一致。",
    "model_required": "请关联当前模型会话后选择映射值。",
    "mapping_unavailable": "该字段没有当前模型已确认的选定值。",
    "mapping_conflict": "模型字段存在来源或工况冲突。",
    "mapping_point_mismatch": "请填写确认该来源时使用的工况标识。",
    "invalid_limit": "绕组限温必须为正数。",
    "invalid_formal_case": "编制结果未通过正式输入校验。",
}


def read_request(data):
    """严格校验请求信封，各字段业务问题由编制函数集中返回。"""
    try:
        request = _decode(data)
    except (ValueError, RecursionError):
        raise AuditLoopError(HTTPStatus.BAD_REQUEST, "invalid_json") from None
    if not isinstance(request, dict):
        raise AuditLoopError(HTTPStatus.BAD_REQUEST, "invalid_draft_request")
    required = {"action", "case_id", *_IDENTITY_KEYS, "temperature_type", "fields"}
    action = request.get("action")
    if action == "paste":
        if request.keys() != {"action", "text"} or not isinstance(request["text"], str):
            raise AuditLoopError(HTTPStatus.BAD_REQUEST, "invalid_draft_request")
        return request
    if action == "run":
        required.update(("confirmed", "sha256"))
    if (action not in ("preview", "run") or not required <= request.keys() <= required | {"model_sha256"}
            or not _matches(CASE_ID_RE, request["case_id"])
            or not all(_matches(_IDENTIFIER, request[key]) for key in _IDENTITY_KEYS)
            or request["temperature_type"] not in TEMP_TYPES
            or not isinstance(request["fields"], dict)
            or not request["fields"].keys() <= _FIELDS
            or ("model_sha256" in request and not _matches(_HEX64, request["model_sha256"]))
            or (action == "run" and not _matches(_HEX64, request["sha256"]))):
        raise AuditLoopError(HTTPStatus.BAD_REQUEST, "invalid_draft_request")
    if action == "run" and request["confirmed"] is not True:
        raise AuditLoopError(HTTPStatus.PRECONDITION_REQUIRED, "audit_confirmation_required")
    return request


def _text(value, limit):
    return (isinstance(value, str) and len(value) <= limit
            and not _CONTROL.search(value) and not _PRIVATE_REFERENCE.search(value)
            and not _POSIX_REFERENCE.search(value)
            and not any(char in value for char in "\r\n\t"))


_EVIDENCE_PLACEHOLDERS = frozenset({
    "unknown", "na", "none", "null", "tbd", "unspecified", "unconfirmed", "notavailable",
    "notapplicable", "pending", "missing", "placeholder",
    "无", "待补", "待补充", "待定", "未填", "未填写", "暂无", "暂无依据", "待提供", "待核对",
    "待核实", "未知", "未确认", "待确认", "需实机确认", "待实机确认", "未提供", "不详",
    "不适用", "未核实", "不确定", "未审", "待实测", "暂缺", "未提供依据", "需人工确认", "待复核",
})
_EVIDENCE_INVISIBLE = re.compile(
    r"[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180d\u180f\u2800\ufe00-\ufe0f\ufff0-\ufff8\U000e0100-\U000e01ef]"
)


def _legacy_evidence(value):
    return _text(value, 512) and _has_declared_value(value) and value.strip(" ?？-—。.") != ""


def _evidence(value):
    if not _legacy_evidence(value):
        return False
    # 检查占位时才折叠空白与不可见字符，保留申报原文。
    visible = "".join(char for char in normalize("NFKC", value).casefold()
                      if not char.isspace() and category(char) != "Cf")
    visible = _EVIDENCE_INVISIBLE.sub("", visible)
    token = visible.translate(str.maketrans("", "", "?-—–_./。"))
    return (any(not category(char).startswith("M") for char in token)
            and token not in _EVIDENCE_PLACEHOLDERS)


def _number(value):
    if not isinstance(value, str) or len(value) > 128 or not _NUMERIC.fullmatch(value):
        return None
    try:
        exact = Decimal(value)
        number = float(exact)
    except (InvalidOperation, OverflowError, ValueError):
        return None
    return exact if isfinite(number) and (number != 0 or exact.is_zero()) else None


def _csv_reference(csv, number, unit):
    if (not isinstance(csv, dict) or csv.keys() != _CSV_KEYS
            or csv["result_type"] not in ("SteadyState", "EMagnetic")
            or not _matches(_HEX64, csv["sha256"])
            or type(csv["line"]) is not int or not 1 <= csv["line"] <= 10_000
            or not _legacy_evidence(csv["field"])
            or csv["result_origin"] not in ("unknown", "existing_solution", "export_recalculation")
            or not _text(csv["recalculation_run_id"], 128)
            or not _text(csv["recalculation_evidence_ref"], 512)
            or _number(csv["value"]) is None or not isinstance(csv["unit"], str)):
        return "invalid_csv_reference", None
    origin = describe_result_origin({key: csv[key] for key in ORIGIN_FIELDS})
    if ("result_origin_conflict" in origin["reasons"]
            or (csv["result_origin"] == "existing_solution"
                and (csv["recalculation_run_id"] or csv["recalculation_evidence_ref"]))):
        return "invalid_csv_reference", None
    if _number(csv["value"]) != number or csv["unit"] != unit:
        return "csv_value_mismatch", None
    return None, {"status": "unverified", **csv, "origin": origin}


def _manual(path, record, *, target_unit=None, evidence_check=_evidence):
    required = {"mode", "value", "unit", "evidence", "method"}
    if not required <= record.keys() <= required | {"csv"}:
        return "invalid_record", None, None, None
    number = _number(record["value"])
    unit, method = record["unit"], record["method"]
    error, csv_proof = None, None
    if number is None:
        error = "invalid_value"
    elif unit != (target_unit if target_unit is not None else _UNITS[path]):
        error = "invalid_unit"
    elif method not in PALETTE_ENUMS["method"]:
        error = "invalid_method"
    elif not evidence_check(record["evidence"]):
        error = "missing_evidence"
    elif "csv" in record:
        error, csv_proof = _csv_reference(record["csv"], number, unit)
    if error:
        return error, None, None, None
    proof = dict(record)
    if csv_proof is not None:
        proof["csv"] = csv_proof
    return None, float(number), {"method": method}, proof


def _invalid_limit(path, value):
    return path == "limits.Tw_max" and value <= 0


def parse_paste(text):
    """只校验粘贴表格中给出的手填字段，保留原始数值字符串。"""
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        raise AuditLoopError(HTTPStatus.BAD_REQUEST, "invalid_paste_text") from None
    if size > MAX_PASTE_BYTES:
        raise AuditLoopError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "paste_text_too_large")

    rows = text.removeprefix("\ufeff").replace("\r\n", "\n").rstrip("\n").split("\n")
    has_header = tuple(rows[0].split("\t")) == _PASTE_COLUMNS
    start = int(has_header)
    issues, fields, seen = [], {}, set()

    def issue(line, field, code, message):
        issues.append({"line": line, "field": field, "code": code, "message": message})

    if rows == [""] or len(rows) == start:
        issue(start + 1, "", "empty_paste", "请粘贴至少一行数据。")
    elif len(rows) - start > _PASTE_ROW_LIMIT:
        issue(start + _PASTE_ROW_LIMIT + 1, "", "too_many_rows", "每次最多粘贴 12 行数据。")
    else:
        for line, row in enumerate(rows[start:], start + 1):
            cells = row.split("\t", len(_PASTE_COLUMNS))
            path = _PASTE_FIELDS.get(cells[0], "")
            if len(cells) != len(_PASTE_COLUMNS):
                issue(line, path, "invalid_columns", "每行必须有五个制表符分隔的列。")
                continue
            if not path:
                issue(line, "", "unknown_field", "字段名必须与允许的完整路径或唯一短名一致。")
                continue
            if path in seen:
                issue(line, path, "duplicate_field", "同一个字段只能在本次粘贴中出现一次。")
                continue
            seen.add(path)
            record = {"mode": "manual", **dict(zip(_PASTE_COLUMNS[1:], cells[1:]))}
            error, value, _, _ = _manual(path, record)
            if error is None and _invalid_limit(path, value):
                error = "invalid_limit"
            # 数值列由严格数字语法处理，依据列还须拒绝电子表格公式前缀。
            if error is None and normalize("NFKC", record["evidence"]).lstrip().startswith(("=", "+", "-", "@")):
                error = "missing_evidence"
            if error:
                issue(line, path, error, _MESSAGES[error])
            else:
                fields[path] = record
    return {"ready": not issues, "issues": issues, "fields": {} if issues else fields}


def _mapped(path, session, point_id):
    if session is None:
        return "model_required", None, None, None
    target = next((target for target in session.preview.targets if target.target == path), None)
    if target and target.status == "conflict":
        return "mapping_conflict", None, None, None
    if target is None or target.status != "confirmed" or target.selected is None:
        return "mapping_unavailable", None, None, None
    selected = target.selected
    evidence = selected.evidence
    entries = [session.confirmations[index - 1] for index in evidence.confirmation_indices]
    if not entries or any(entry.claim.operating_point != point_id for entry in entries):
        return "mapping_point_mismatch", None, None, None
    confirmations = [
        {"id": entry.identity, "sha256": entry.digest.hex(),
         "evidence_ids": [reference for reference in entry.claim.evidence_refs
                          if _PUBLIC_EVIDENCE_ID.fullmatch(reference)]}
        for entry in entries
    ]
    proof = {
        "mode": "mapped", "raw_value": selected.raw_value, "source": asdict(selected.source),
        "unit": evidence.source_unit, "basis": evidence.basis, "role": evidence.role,
        "evidence_refs": evidence.evidence_refs, "physical_definition_refs": evidence.physical_definition_refs,
        "confirmations": confirmations, "palette": dict(evidence.palette),
    }
    return None, selected.value, dict(evidence.palette), proof


def compile_draft(request, session=None):
    """从当前映射快照和人工补件确定性地生成正式输入。"""
    identity = {key: request[key] for key in _IDENTITY_KEYS}
    trace = {"identity": identity, "fields": {}}
    if session is not None:
        preview = session.preview
        if preview.file_sha256 != request["model_sha256"] or preview.mapping_version != MAPPING_VERSION:
            raise AuditLoopError(HTTPStatus.CONFLICT, "draft_model_mismatch")
        trace.update(model_sha256=preview.file_sha256, mapping_version=preview.mapping_version,
                     model_revision=session.revision)
    document = {
        "schema": SCHEMA_VERSION, "case_id": request["case_id"], "source_type": "human",
        "params": {}, "reported": {}, "limits": {"temperature_type": request["temperature_type"]},
        "audit_draft": trace,
    }
    issues = []
    for path in sorted(_FIELDS):
        records = request["fields"]
        if path not in records and path in _OPTIONAL:
            continue
        error, value, palette, proof = None, None, None, None
        record = records.get(path)
        if path not in records:
            error = "missing_field"
        elif not isinstance(record, dict):
            error = "invalid_record"
        elif record.get("mode") == "manual":
            error, value, palette, proof = _manual(path, record)
        elif record.get("mode") == "mapped" and record.keys() == {"mode"}:
            error, value, palette, proof = _mapped(path, session, request["point_id"])
        elif record.get("mode") == "assumption" and path in _DEFAULTS and record.keys() == {"mode", "evidence"}:
            if _evidence(record["evidence"]):
                proof = {**record, "accepted": True, "default_value": _DEFAULTS[path], "unit": _UNITS[path]}
            else:
                error = "missing_evidence"
        else:
            error = "invalid_record"
        if error is None and _invalid_limit(path, value):
            error = "invalid_limit"
        if error:
            issues.append({"field": path, "code": error, "message": _MESSAGES[error]})
            continue
        trace["fields"][path] = proof
        if value is not None:
            group, name = path.split(".")
            document[group][name] = ({"value": value, "unit": _UNITS[path], "palette": palette}
                                     if group == "params" else value)
    if not issues and validate_document(document):
        issues.append({"field": "case_id", "code": "invalid_formal_case", "message": _MESSAGES["invalid_formal_case"]})
    if issues:
        return {"ready": False, "issues": issues, "text": None, "sha256": None}
    text = json.dumps(document, ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2) + "\n"
    data = text.encode("utf-8")
    if len(data) > MAX_CASE_BYTES:
        raise AuditLoopError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "case_too_large")
    return {"ready": True, "issues": [], "text": text, "sha256": sha256(data).hexdigest()}

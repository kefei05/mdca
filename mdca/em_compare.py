"""并排核对独立电磁导出，不从申报包推断最优方案。"""
from argparse import ArgumentParser
from collections import defaultdict
from decimal import Context, Decimal, DivisionByZero, InvalidOperation, Overflow, ROUND_HALF_EVEN, localcontext
from http import HTTPStatus
import json
from math import isfinite
from pathlib import Path
import re
import sys

from .audit_draft import _NUMERIC, _number
from .em_evidence import valid_public_evidence_id
from .em_review import EMReviewError, MAX_RESULT_BYTES, _AMBIGUOUS_RESTART, _SAFE_UNITS, review_em_request
from .motorcad_native import _result_table_restart_line, preview_native_csv_bytes


_EXTRA_FIELDS = {
    "U_bus": ("驱动", "直流母线电压", "Volts", "V"),
    "T_conductor": ("绕组", "电枢导体温度", "°C", "°C"),
    "torque_ripple": ("电磁", "转矩脉动(MsVw)", "Nm", "N·m"),
    "torque_ripple_pct": ("电磁", "转矩脉动(MsVw) [%]", "%", "%"),
    "cogging_torque_ripple": ("电磁", "齿槽转矩脉动(Vw)", "Nm", "N·m"),
}
_EXTRA_LABELS = {(spec[0], spec[1]): key for key, spec in _EXTRA_FIELDS.items()}
_EXTRA_UNITS = _SAFE_UNITS | {"Volts", "°C"}
_MODE_FIELDS = {"same_current": "I_rms", "same_torque": "T_out"}
_CONTEXT_FIELDS = ("n_rpm", "U_bus", "T_conductor")
_INVALID_REQUEST = "invalid_em_compare_request"
_REQUEST_FIELDS = {"before", "after", "mode", "context_confirmed"}
_TOLERANCE_FIELDS = {"field", "kind", "value", "evidence_ref", "approved"}
_TOLERANCE_VALUE = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_ZERO = Decimal(0)
_DECIMAL_LIMIT = Decimal("-273.15")
_POINTS = {"eta", "torque_ripple_pct"}
# 有限原值的指数跨度与最长有效数字都可用 1024 位覆盖。
# 容差与指标差额的算术应独立于进程和调用线程的 Decimal 设置。
_ARITHMETIC_CONTEXT = Context(prec=1024, rounding=ROUND_HALF_EVEN, Emin=-999999, Emax=999999,
                              capitals=1, clamp=0, flags=[], traps=[InvalidOperation, DivisionByZero, Overflow])


def _extra_fields(native):
    restart_line = _result_table_restart_line(native, "EMagnetic")
    matches = defaultdict(list)
    for row in native:
        if row["kind"] != "data":
            continue
        cells = row["fields"]
        key = _EXTRA_LABELS.get((row["section"], cells["field"]["value"]))
        if key is not None:
            matches[key].append((row["line"], cells["value"]["value"], cells["unit"]["value"]))

    result = []
    for key, (section, label, unit, target) in _EXTRA_FIELDS.items():
        rows = matches[key]
        reasons = [] if rows else ["missing_field"]
        if len(rows) > 1:
            reasons.append("duplicate_field")
        records = []
        for line, text, raw_unit in rows:
            if restart_line is not None and line >= restart_line:
                reasons.append(_AMBIGUOUS_RESTART)
            value = _number(text)
            if raw_unit != unit:
                reasons.append("invalid_unit")
            if (value is None or key == "T_conductor" and value < _DECIMAL_LIMIT
                    or key != "T_conductor" and value < 0 or key == "U_bus" and value == 0):
                reasons.append("invalid_value")
            records.append({"line": line, "raw_value": text if len(text) <= 128 and _NUMERIC.fullmatch(text) else None,
                            "unit": raw_unit if raw_unit in _EXTRA_UNITS else None})
        status = "MISSING" if not rows else "REJECTED" if reasons else "VALID"
        result.append({"key": key, "label": label, "section": section, "state": status,
                       "unit": unit, "target_unit": target, "records": records, "reasons": sorted(set(reasons))})
    return result


def _side(request):
    review = review_em_request(request)
    # 基础复核已验证原字节摘要和来源。再次读取同一个内存快照只为限定的附加字段。
    rows = preview_native_csv_bytes(request["text"].encode("utf-8"),
                                    expected_sha256=review["sha256"], result_type="EMagnetic")["rows"]
    review["fields"].extend(_extra_fields(rows))
    return review


def _reason(code, *, side=None, field=None, check_id=None):
    return {"code": code, "side": side, "field": field, "check_id": check_id}


def _side_reasons(review, side):
    if not review["ready"]:
        yield _reason("source_unconfirmed", side=side)
    for check in review["checks"]:
        if check["status"] != "EXECUTED":
            yield _reason("check_not_executed", side=side, check_id=check["id"])
        elif check["findings"]:
            yield _reason("check_has_findings", side=side, check_id=check["id"])


def _declared(row):
    if row["state"] == "VALID":
        return row["records"][0]["raw_value"]
    return None


def _validate_tolerance(tolerance, field):
    if (isinstance(tolerance, dict) and tolerance.keys() == _TOLERANCE_FIELDS
            and tolerance["field"] == field and tolerance["kind"] in ("absolute", "relative_pct")
            and isinstance(tolerance["value"], str) and len(tolerance["value"]) <= 64
            and _TOLERANCE_VALUE.fullmatch(tolerance["value"])
            and tolerance["approved"] is True and valid_public_evidence_id(tolerance["evidence_ref"])):
        return dict(tolerance)
    raise EMReviewError(HTTPStatus.BAD_REQUEST, _INVALID_REQUEST)


def _differences(a, b, tolerance):
    # 将 0 的任意原始指数归一化。其他值的指数范围受原生字段的有限浮点校验限制。
    before, after = (None if value is None else Decimal(value) or _ZERO for value in (a, b))
    allowed = Decimal(tolerance["value"]) if tolerance is not None else _ZERO
    with localcontext(_ARITHMETIC_CONTEXT):
        if tolerance is not None and tolerance["kind"] == "relative_pct":
            allowed = before.copy_abs() * allowed / 100 if before is not None else None
        difference = (after - before).copy_abs() if before is not None and after is not None else None
    return difference, allowed


def _decimal_text(value):
    if value is None:
        return None
    if value.is_zero():
        return "0"
    plain = format(value, "f")
    return plain.rstrip("0").rstrip(".") if "." in plain else plain


def _conditions(left, right, field_under_test, tolerance, reasons):
    values = {field: (_declared(left[field]), _declared(right[field]))
              for field in (*_CONTEXT_FIELDS, field_under_test)}
    difference, allowed = _differences(*values[field_under_test], tolerance)
    rows = []
    for field, (a, b) in values.items():
        if a is None or b is None:
            status = "unavailable"
            if a is None:
                reasons.append(_reason("condition_unavailable", side="before", field=field))
            if b is None:
                reasons.append(_reason("condition_unavailable", side="after", field=field))
        elif Decimal(a) == Decimal(b):
            status = "equal"
        elif field == field_under_test and difference <= allowed:
            status = "equivalent"
        else:
            status = "different"
            reasons.append(_reason("condition_mismatch", field=field))
        rows.append({"field": field, "before": a, "after": b, "status": status})
    return rows, _decimal_text(difference), _decimal_text(allowed)


def _float(value):
    result = float(value)
    if not isfinite(result) or result == 0 and not value.is_zero():
        return None
    return result


def _metric(left, right, enabled):
    field = left["key"]
    a, b = (_number(_declared(row)) for row in (left, right))
    unit = left["target_unit"]
    result = {"field": field, "label": left["label"], "unit": unit,
              "before": float(a) if a is not None else None, "after": float(b) if b is not None else None,
              "delta": None, "delta_unit": "percentage_point" if field in _POINTS else unit,
              "relative_pct": None, "status": "withheld", "reasons": ["comparison_withheld"]}
    if not enabled:
        return result
    if a is None or b is None:
        result.update(status="unavailable", reasons=["field_unavailable"])
        return result
    # 先做十进制运算再向外投影。
    with localcontext(_ARITHMETIC_CONTEXT):
        difference = b - a
        percentage = difference * 100 / a if not a.is_zero() else None
    delta = _float(difference)
    relative = _float(percentage) if percentage is not None else None
    if delta is None or percentage is not None and relative is None:
        result.update(status="unavailable", reasons=["derived_number_unavailable"])
        return result
    result.update(status="compared", delta=delta, relative_pct=relative, reasons=[])
    return result


def compare_em_request(request):
    """按原 CSV 的十进制申报与逐侧确认核对 A/B，结果仅用于人工复核。"""
    if (not isinstance(request, dict) or not _REQUEST_FIELDS <= request.keys() <= _REQUEST_FIELDS | {"tolerance"}
            or request["mode"] not in tuple(_MODE_FIELDS) or type(request["context_confirmed"]) is not bool):
        raise EMReviewError(HTTPStatus.BAD_REQUEST, _INVALID_REQUEST)
    mode = request["mode"]
    field = _MODE_FIELDS[mode]
    tolerance = _validate_tolerance(request["tolerance"], field) if "tolerance" in request else None
    before, after = (_side(request[side]) for side in ("before", "after"))
    left, right = ({row["key"]: row for row in review["fields"]} for review in (before, after))
    same = before["sha256"] == after["sha256"]
    reasons = [_reason("same_input")] if same else []
    if not request["context_confirmed"]:
        reasons.append(_reason("context_confirmation_required"))
    reasons.extend(_side_reasons(before, "before"))
    reasons.extend(_side_reasons(after, "after"))
    conditions, difference, allowed = _conditions(left, right, field, tolerance, reasons)
    status = "same_input" if same else "needs_review" if reasons else "comparable"
    qualification = "NOT_COMPARABLE"
    if status == "comparable":
        qualification = "EQUIVALENT" if conditions[-1]["status"] == "equivalent" else "EXACT"
    return {"mode": mode, "context_confirmed": request["context_confirmed"], "before": before, "after": after,
            "comparability": {"status": status, "reasons": reasons, "conditions": conditions,
                              "qualification": qualification, "tolerance": tolerance,
                              "absolute_difference": difference, "allowed_difference": allowed,
                              "scope": {"basis": "exported_csv_decimal",
                                        "fields": [condition["field"] for condition in conditions],
                                        "higher_precision_checked": False, "other_conditions": "declared_only"}},
            "metrics": [_metric(row, right[key], status == "comparable") for key, row in left.items()]}


def _cli_request(options, side):
    with getattr(options, side).open("rb") as stream:
        raw = stream.read(MAX_RESULT_BYTES + 1)
    if len(raw) > MAX_RESULT_BYTES:
        raise EMReviewError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "result_upload_too_large")
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        raise EMReviewError(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_result_csv") from None
    return {"text": text, **{field: getattr(options, f"{side}_{field}") for field in (
        "sha256", "result_origin", "same_solution", "basis_confirmed",
        "recalculation_run_id", "recalculation_evidence_ref",
    )}}


class _ComparisonParser(ArgumentParser):
    def error(self, message):
        # argparse 的默认错误可能包含用户传入的原始依据或路径。
        self.exit(2, _INVALID_REQUEST + "\n")


def _cli_settings(options):
    if len(options.mode) != 1:
        raise EMReviewError(HTTPStatus.BAD_REQUEST, _INVALID_REQUEST)
    mode, = options.mode
    request = {"mode": mode, "context_confirmed": options.context_confirmed}
    declarations = {key: getattr(options, f"tolerance_{key}") for key in ("kind", "value", "evidence_ref", "approved")}
    if any(declarations.values()):
        if not all(values is not None and len(values) == 1 for values in declarations.values()):
            raise EMReviewError(HTTPStatus.BAD_REQUEST, _INVALID_REQUEST)
        request["tolerance"] = {"field": _MODE_FIELDS[mode], **{key: values[0] for key, values in declarations.items()}}
    return request


def main(argv=None):
    parser = _ComparisonParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("before", type=Path, help="本机 A 侧原生电磁 CSV")
    parser.add_argument("after", type=Path, help="本机 B 侧原生电磁 CSV")
    parser.add_argument("--mode", required=True, action="append", choices=tuple(_MODE_FIELDS),
                        help="相同相电流有效值或相同轴转矩")
    for side in ("before", "after"):
        parser.add_argument(f"--{side}-sha256", required=True, help="该侧原始字节摘要")
        parser.add_argument(f"--{side}-result-origin", default="unknown",
                            choices=("unknown", "existing_solution", "export_recalculation"),
                            help="该侧来源声明，重算结果保持隔离")
        parser.add_argument(f"--{side}-same-solution", action="store_true",
                            help="确认该侧所有量来自同一次求解")
        parser.add_argument(f"--{side}-basis-confirmed", action="store_true",
                            help="确认该侧正向三相相电流和系统功率口径")
        parser.add_argument(f"--{side}-recalculation-run-id", default="")
        parser.add_argument(f"--{side}-recalculation-evidence-ref", default="")
    parser.add_argument("--context-confirmed", action="store_true", help="人工确认其余工况与计量边界相容")
    parser.add_argument("--tolerance-kind", action="append",
                        help="选用主量容差类型 absolute 或 relative_pct，须与其他容差参数一同提供")
    parser.add_argument("--tolerance-value", action="append", help="主量容差值，最长 64 字符的非负十进制")
    parser.add_argument("--tolerance-evidence-ref", action="append", help="主量容差的公开工程依据编号")
    parser.add_argument("--tolerance-approved", action="append_const", const=True, help="明确批准采用申报的工程容差")
    options = parser.parse_args(argv)
    try:
        request = _cli_settings(options)
        request.update((side, _cli_request(options, side)) for side in ("before", "after"))
        result = compare_em_request(request)
    except OSError:
        print("result_read_failed", file=sys.stderr)
        return 2
    except EMReviewError as error:
        print(error.code, file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

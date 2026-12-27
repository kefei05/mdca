"""独立展示精度旁证，保留原生 CSV 对照的数值和资格。"""
from decimal import Context, Decimal, DivisionByZero, InvalidOperation, Overflow, ROUND_HALF_EVEN, localcontext

from .audit_draft import _number
from .audit_loop import _HEX64
from .em_compare import _MODE_FIELDS, _decimal_text, compare_em_request
from .em_evidence import valid_public_evidence_id


_SIDES = ("before", "after")
_EVIDENCE_FIELDS = {"csv_sha256", "source_sha256", "evidence_ref", "field", "value", "unit",
                    "same_operating_point", "basis_confirmed"}
_ZERO = Decimal(0)


def _digest(value):
    if isinstance(value, str):
        normalized = value.lower()
        if _HEX64.fullmatch(normalized) and normalized != "0" * 64:
            return normalized
    return None


def _side_evidence(record, field, unit, csv_sha256, csv_hashes):
    """本轮只采纳可绑定单侧导出且口径已确认的补充记录。"""
    if record is None:
        return None, None, "precision_evidence_missing"
    if not isinstance(record, dict) or record.keys() != _EVIDENCE_FIELDS:
        return None, None, "invalid_precision_evidence_record"
    if _digest(record["csv_sha256"]) != csv_sha256:
        return None, None, "precision_csv_binding_mismatch"
    source = _digest(record["source_sha256"])
    if source is None:
        return None, None, "invalid_precision_source_sha256"
    if source in csv_hashes:
        return None, None, "precision_source_is_csv"
    reference = record["evidence_ref"]
    if not valid_public_evidence_id(reference):
        return None, None, "invalid_precision_evidence_ref"
    if record["field"] != field:
        return None, None, "precision_field_mismatch"
    if record["unit"] != unit:
        return None, None, "precision_unit_mismatch"
    if record["same_operating_point"] is not True or record["basis_confirmed"] is not True:
        return None, None, "precision_context_unconfirmed"
    number = _number(record["value"])
    if number is None or number < 0:
        return None, None, "invalid_precision_value"
    return ({"csv_sha256": csv_sha256, "source_sha256": source, "evidence_ref": reference, "value": record["value"]},
            _ZERO if number.is_zero() else number, None)


def compare_em_with_precision(request, evidence=None):
    """使用已有电磁对照请求，并可提交分别绑定两侧导出的精度旁证。"""
    # 与原生字段相同的有限输入和 128 字符上限下，1024 位可完整容纳精确差值。
    context = Context(prec=1024, rounding=ROUND_HALF_EVEN, Emin=-999999, Emax=999999,
                      clamp=0, traps=[InvalidOperation, DivisionByZero, Overflow])
    with localcontext(context):
        result = compare_em_request(request)
    field = _MODE_FIELDS[result["mode"]]
    unit = next(row["target_unit"] for row in result["before"]["fields"] if row["key"] == field)
    csv_hashes = {result[side]["sha256"] for side in _SIDES}
    precision = {
        "status": "unavailable", "field": field, "unit": unit, "before": None, "after": None,
        "delta": None, "csv_equal_but_evidence_differs": None, "reasons": [],
    }
    reasons = precision["reasons"]
    values = {}
    result["precision_evidence"] = precision

    if evidence is None:
        evidence = {}
    if isinstance(evidence, dict) and evidence.keys() <= set(_SIDES):
        for side in _SIDES:
            precision[side], values[side], reason = _side_evidence(
                evidence.get(side), field, unit, result[side]["sha256"], csv_hashes)
            if reason is not None:
                reasons.append({"code": reason, "side": side})
        before, after = (precision[side] for side in _SIDES)
        if before is not None and after is not None and (
                before["source_sha256"] == after["source_sha256"] or before["evidence_ref"] == after["evidence_ref"]):
            reasons.append({"code": "precision_evidence_not_independently_located", "side": None})
    else:
        reasons.append({"code": "invalid_precision_evidence", "side": None})

    comparison = result["comparability"]
    if comparison["status"] != "comparable":
        reasons.append({"code": "csv_comparison_unavailable", "side": None})
    if not reasons:
        delta = context.subtract(values["after"], values["before"])
        csv_equal = next(row["status"] == "equal" for row in comparison["conditions"] if row["field"] == field)
        precision.update(status="compared", delta=_decimal_text(delta),
                         csv_equal_but_evidence_differs=csv_equal and not delta.is_zero())
    return result
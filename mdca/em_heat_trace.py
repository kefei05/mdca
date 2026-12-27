"""按原生导出字节核对电热账面差额及其来源，不生成热判定。"""
from collections import defaultdict
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
from http import HTTPStatus

from .audit_draft import _number
from .em_compare import _decimal_text
from .em_evidence import valid_public_evidence_id
from .em_review import EMReviewError, _OPTIONAL, _ORIGIN_FIELDS, _validate, review_em_request
from .motorcad_native import (NativeCSVHashMismatch, _em_scoped_rows, _result_table_restart_line,
                              preview_native_csv_bytes)


_EM_FIELDS = {
    "dc_copper": ("损耗", "电枢直流铜耗 （带载）", "Watts", False),
    "ac_hybrid": ("损耗", "AC Loss (Total) (Hybrid)", "Watts", True),
    "magnet": ("损耗", "永磁体损耗(额定)", "Watts", True),
    "stator_iron": ("损耗", "定子铁损[总损耗](额定)", "Watts", True),
    "rotor_iron": ("损耗", "转子铁损[总损耗](额定)", "Watts", True),
    "total": ("电磁", "总损耗(额定)", "Watts", False),
    "loss_section_total": ("损耗", "总损耗(额定)", "Watts", False),
}
_THERMAL_FIELDS = {
    "heat_generated": ("损耗", "损耗[全部]", "Watts", False),
    "heat_rejected": ("损耗", "环境总散热", "Watts", False),
    "winding_max": ("温度", "T[绕组最高]", "°C", False),
    "winding_mean": ("温度", "T[绕组平均]", "°C", False),
    "magnet_mean": ("温度", "T [Magnet Average]", "°C", False),
    "winding_min": ("温度", "T[绕组最低]", "°C", False),
    "magnet_max": ("温度", "T [Magnet Maximum]", "°C", False),
    "ambient": ("温度", "T[环境]", "°C", False),
    "mounting_plate": ("温度", "T[法兰安装板]", "°C", False),
}
_TEMPERATURE_DIFFERENCES = {
    "winding_max_minus_mean": ("winding_max", "winding_mean"),
    "magnet_max_minus_mean": ("magnet_max", "magnet_mean"),
    "winding_max_minus_mounting_plate": ("winding_max", "mounting_plate"),
    "mounting_plate_minus_ambient": ("mounting_plate", "ambient"),
}
_FIVE_FIELDS = ("dc_copper", "ac_hybrid", "magnet", "stator_iron", "rotor_iron")
_FIVE = tuple(f"em.{field}" for field in _FIVE_FIELDS)
_BINDING_FIELDS = {"em_sha256", "thermal_sha256", "evidence_ref", "same_operating_point", "same_loss_basis", "mode"}
_AMBIGUOUS_RESULT_TABLE = "ambiguous_result_table_restart"
_SIDE_ERRORS = {"invalid_em_review_request", "invalid_thermal_request", "invalid_result_sha256",
                "result_upload_too_large", "result_line_limit_exceeded", "result_hash_mismatch",
                "invalid_result_csv", "invalid_em_engine_result"}


def _native_side(request, result_type):
    """复用现有导出的请求界限、字节摘要、分区和来源门控。"""
    is_em = result_type == "EMagnetic"
    if not is_em and (not isinstance(request, dict) or not {"text", "sha256"} <= request.keys()
                      or request.keys() - {"text", "sha256"} - _OPTIONAL or not isinstance(request["text"], str)):
        raise EMReviewError(HTTPStatus.BAD_REQUEST, "invalid_thermal_request")
    review = review_em_request(request) if is_em else None
    raw = request["text"].encode("utf-8")
    origin = {key: request.get(key, "unknown" if key == "result_origin" else "") for key in _ORIGIN_FIELDS}
    same = request.get("same_solution", False)
    confirmed = request.get("basis_confirmed", False)
    if not is_em:
        _validate(raw, request["sha256"], origin, same, confirmed)
    preview = preview_native_csv_bytes(raw, expected_sha256=request["sha256"], result_type=result_type, **origin)
    source = preview["result_origin"]
    reasons = [] if source["status"] == "existing_solution_declared" else list(source["reasons"])
    if not same:
        reasons.append("same_solution_confirmation_required")
    if not confirmed:
        reasons.append("basis_confirmation_required")
    return preview, review["ready"] if is_em else not reasons, reasons, review


def _forward_motoring_review(review):
    """只转录两个共享字段及正向电动判据的执行证据。"""
    aliases = {"Pcu": "dc_copper", "P_loss": "total"}
    fields = {aliases[row["key"]]: {"review_field": row["key"], "state": row["state"], "reasons": row["reasons"]}
              for row in review["fields"] if row["key"] in aliases}
    checks = {row["id"]: {"status": row["status"], "reasons": row["reasons"]}
              for row in review["checks"] if row["id"] in ("C2a", "C3b")}
    return {"fields": fields, "checks": checks}


def _collect_fields(rows, specs, restart_line, *, electromagnetic=False):
    matches = defaultdict(list)
    allowed = {(section, label) for section, label, _, _ in specs.values()}
    scoped = _em_scoped_rows(rows) if electromagnetic else (
        (row, row["section"], row["section_line"], False) for row in rows if row["kind"] == "data"
    )
    for row, section, section_line, ambiguous in scoped:
        cells = row["fields"]
        if "field" in cells:
            location = section, cells["field"]["value"]
            if location in allowed:
                matches[location].append((row["line"], section_line, cells["value"]["value"],
                                          cells["unit"]["value"], ambiguous))

    # 既有五项拆段诊断已拒绝跨段账。另拦只从一个后段获得整组分项的情形。
    loss_instances = (
        {record[1] for name in _FIVE_FIELDS for record in matches[specs[name][:2]]} if electromagnetic else set()
    )
    fields, operands = {}, {}
    for key, (section, label, unit, allow_repeat) in specs.items():
        found = matches[section, label]
        records, numbers, reasons = [], [], set()
        for line, section_line, raw_value, raw_unit, ambiguous in found:
            if ambiguous and (key == "total" or key in _FIVE_FIELDS and len(loss_instances) == 1):
                reasons.add(_AMBIGUOUS_RESULT_TABLE)
            number = _number(raw_value)
            if raw_unit != unit:
                reasons.add("invalid_unit")
            if number is None:
                reasons.add("invalid_value")
            else:
                numbers.append(number)
            records.append({"line": line, "section_line": section_line,
                            "unit": raw_unit if raw_unit in ("Watts", "°C") else None,
                            "raw_value": raw_value if number is not None else None})
        if not found:
            reasons.add("missing_field")
        if restart_line is not None and any(record["line"] >= restart_line for record in records):
            reasons.add(_AMBIGUOUS_RESULT_TABLE)
        if len(found) > 1:
            if len({record["section_line"] for record in records}) > 1:
                reasons.add("duplicate_across_section_instances")
            elif not allow_repeat:
                reasons.add("duplicate_field")
            elif len(set(numbers)) > 1:
                reasons.add("conflicting_duplicate_values")
        state = "missing" if not found else "rejected" if reasons else "valid"
        if state == "valid":
            operands[key] = numbers[0] if not numbers[0].is_zero() else Decimal(0)
            if len(found) > 1:
                reasons.add("duplicate_records_same_value")
        elif "duplicate_across_section_instances" in reasons:
            # 字段存在于相互独立的分区实例中，供差额区分冲突与缺项。
            operands[key] = None
        fields[key] = {"section": section, "field": label, "unit": unit, "status": state,
                       "records": records, "reasons": sorted(reasons)}
    return fields, operands


def _side(request, result_type, fields):
    try:
        preview, ready, reasons, review = _native_side(request, result_type)
    except EMReviewError as error:
        reason = error.code if error.code in _SIDE_ERRORS else "result_unavailable"
    except NativeCSVHashMismatch:
        reason = "result_hash_mismatch"
    except (UnicodeEncodeError, ValueError):
        reason = "invalid_result_csv"
    else:
        restart = _result_table_restart_line(preview["rows"], result_type)
        recorded, operands = _collect_fields(preview["rows"], fields, restart, electromagnetic=review is not None)
        side = {"status": "parsed", "sha256": preview["sha256"], "ready": ready,
                "origin": preview["result_origin"]["status"], "reasons": reasons, "fields": recorded}
        if restart is not None:
            side["table_restart_line"] = restart
        if review is not None:
            side["forward_motoring_review"] = _forward_motoring_review(review)
        return side, operands
    return ({"status": "rejected", "sha256": None, "ready": False, "origin": None, "reasons": [reason],
             "fields": {}}, {})


def _binding(binding, em, thermal):
    result = {"status": "unavailable", "mode": None, "evidence_ref": None, "reasons": []}
    reasons = result["reasons"]
    if binding is None:
        reasons.append("cross_binding_missing")
    elif (not isinstance(binding, dict) or binding.keys() != _BINDING_FIELDS
          or binding["mode"] not in ("hot_em_check", "screening")):
        reasons.append("invalid_cross_binding")
    else:
        result["mode"] = binding["mode"]
        if not all(isinstance(binding[key], str) and binding[key].lower() == side["sha256"]
                   for key, side in (("em_sha256", em), ("thermal_sha256", thermal))):
            reasons.append("cross_csv_binding_mismatch")
        ref = binding["evidence_ref"]
        if not valid_public_evidence_id(ref):
            reasons.append("invalid_cross_evidence_ref")
        else:
            result["evidence_ref"] = ref
        if binding["same_operating_point"] is not True or binding["same_loss_basis"] is not True:
            reasons.append("cross_context_unconfirmed")
        if not em["ready"] or not thermal["ready"]:
            reasons.append("cross_source_unconfirmed")
        if binding["mode"] == "screening":
            reasons.append("cross_screening_only")
        if not reasons:
            result["status"] = "bound"
    return result


def _multiple_section_instances(fields, names, *, before_line=None):
    """用原生行定位分区实例，数值拒收不抹去分段依据。"""
    sections = {record["section_line"] for name in names for record in fields.get(name, {}).get("records", ())
                if before_line is None or record["line"] < before_line}
    return len(sections) > 1


def _ambiguous_table_fields(fields):
    return {key for key, field in fields.items() if _AMBIGUOUS_RESULT_TABLE in field["reasons"]}


def _balance(inputs, addends, subtrahends=(), *, ready, ambiguous_fields, cross=False, split_loss_sections=False):
    dependencies = addends + subtrahends
    missing = [field for field in dependencies if field not in inputs]
    conflicting = [field for field in dependencies if field in inputs and inputs[field] is None]
    reasons = ["dependencies_unavailable"] if missing else []
    if split_loss_sections or conflicting:
        reasons.append("loss_section_instance_mismatch")
    if not ambiguous_fields.isdisjoint(dependencies):
        reasons.append(_AMBIGUOUS_RESULT_TABLE)
    if cross and not ready:
        reasons.append("cross_binding_unavailable")
    value = None
    if not reasons:
        value = sum(inputs[field] for field in addends) - sum(inputs[field] for field in subtrahends)
    return {"status": "computed" if value is not None else "unavailable",
            "value_W": _decimal_text(value), "source_status": "declared_only" if ready else "unconfirmed",
            "addends": list(addends), "subtrahends": list(subtrahends),
            "missing_fields": missing, "conflicting_fields": conflicting, "reasons": reasons}


def _temperature_difference(thermal, values, minuend, subtrahend):
    """仅对同一已确认温度区中的有效摄氏申报作差，记录为 K。"""
    names = (minuend, subtrahend)
    ready = thermal["ready"]
    reasons = [] if ready else ["thermal_source_unconfirmed"]
    if any(values.get(name) is None for name in names):
        reasons.append("temperature_dependency_unavailable")
    if _multiple_section_instances(thermal["fields"], names):
        reasons.append("temperature_section_instance_mismatch")
    if not _ambiguous_table_fields(thermal["fields"]).isdisjoint(names):
        reasons.append(_AMBIGUOUS_RESULT_TABLE)
    value = values[minuend] - values[subtrahend] if not reasons else None
    return {"status": "computed" if value is not None else "unavailable", "unit": "K",
            "value_K": _decimal_text(value), "source_status": "declared_only" if ready else "unconfirmed",
            "minuend_path": f"thermal.fields.{minuend}", "subtrahend_path": f"thermal.fields.{subtrahend}",
            "reasons": reasons}


def trace_em_heat(em_request, thermal_request, binding=None):
    """返回原值、同区温差、区内核账和经声明绑定的跨域差额。"""
    em, em_values = _side(em_request, "EMagnetic", _EM_FIELDS)
    thermal, thermal_values = _side(thermal_request, "SteadyState", _THERMAL_FIELDS)
    inputs = {f"{side}.{field}": record for side, available in (("em", em_values), ("thermal", thermal_values))
              for field, record in available.items()}
    relationship = _binding(binding, em, thermal)
    bound = relationship["status"] == "bound"
    ambiguous_fields = {f"{name}.{key}" for name, side in (("em", em), ("thermal", thermal))
                        for key in _ambiguous_table_fields(side["fields"])}
    # 保留同一首表内的拆段检查；重启后的歧义由各余额的实际依赖检查。
    em_split = _multiple_section_instances(em["fields"], _FIVE_FIELDS, before_line=em.get("table_restart_line"))
    thermal_split = _multiple_section_instances(thermal["fields"], ("heat_generated", "heat_rejected"),
                                                before_line=thermal.get("table_restart_line"))
    context = Context(prec=1024, rounding=ROUND_HALF_EVEN, Emin=-999999, Emax=999999, clamp=0, traps=[])
    with localcontext(context):
        balances = {
            "thermal_heat_minus_rejection": _balance(
                inputs, ("thermal.heat_generated",), ("thermal.heat_rejected",),
                ready=thermal["ready"], ambiguous_fields=ambiguous_fields, split_loss_sections=thermal_split),
            "em_five_terms": _balance(inputs, _FIVE, ready=em["ready"],
                                      ambiguous_fields=ambiguous_fields, split_loss_sections=em_split),
            "em_five_terms_minus_total": _balance(
                inputs, _FIVE, ("em.total",), ready=em["ready"],
                ambiguous_fields=ambiguous_fields, split_loss_sections=em_split),
            "thermal_heat_minus_em_total": _balance(
                inputs, ("thermal.heat_generated",), ("em.total",),
                ready=bound, ambiguous_fields=ambiguous_fields, cross=True, split_loss_sections=thermal_split),
            "thermal_rejection_minus_em_five_terms": _balance(
                inputs, ("thermal.heat_rejected",), _FIVE, ready=bound, ambiguous_fields=ambiguous_fields, cross=True,
                split_loss_sections=em_split or thermal_split),
        }
        temperature_differences = {
            name: _temperature_difference(thermal, thermal_values, minuend, subtrahend)
            for name, (minuend, subtrahend) in _TEMPERATURE_DIFFERENCES.items()
        }
    return {"em": em, "thermal": thermal, "binding": relationship, "balances": balances,
            "temperature_differences": temperature_differences}
"""并列核对原生转矩申报与已声明同一运行的离线波形证据。"""
from decimal import Decimal

from .em_compare import _declared, _extra_fields
from .em_evidence import valid_public_evidence_id
from .em_heat_trace import _native_side
from .em_review import EMReviewError
from .em_waveform import _DIGEST, WaveformEvidenceError, audit_em_waveform
from .motorcad_native import _result_table_restart_line


_MODES = {
    "loaded_torque": ("TorqueVW", ("torque_ripple", "torque_ripple_pct"),
                      ("full_peak_to_peak_Nm", "half_open_mean_Nm", "full_peak_to_peak_over_half_open_mean_pct")),
    "open_circuit_cogging": ("CoggingTorqueVW", ("cogging_torque_ripple",), ("full_peak_to_peak_Nm",)),
}
_CSV_FIELDS = {"n_rpm", "torque_ripple", "torque_ripple_pct", "cogging_torque_ripple"}
_CONFIRMATIONS = ("same_run_confirmed", "same_operating_point", "basis_confirmed")
_BINDING_FIELDS = {*_CONFIRMATIONS, "csv_sha256", "waveform_sha256", "run_id", "evidence_ref", "operating_mode"}


def _csv(request):
    try:
        preview, ready, reasons, review = _native_side(request, "EMagnetic")
    except EMReviewError as error:
        reason = error.code
    except ValueError:
        reason = "invalid_result_csv"
    else:
        fields = review["fields"]
        rejected = [row["key"] for row in fields if row["state"] == "REJECTED"]
        evidence_fields = _CSV_FIELDS | set(rejected)
        return {
            "status": "parsed", "sha256": review["sha256"], "ready": ready, "reasons": reasons,
            "origin": review["origin"], "checks": review["checks"],
            "rejected_base_fields": rejected,
            "table_restart_line": _result_table_restart_line(preview["rows"], "EMagnetic"),
            "fields": {row["key"]: row for row in fields + _extra_fields(preview["rows"])
                       if row["key"] in evidence_fields},
        }
    return {"status": "rejected", "sha256": None, "ready": False, "reasons": [reason], "origin": None,
            "checks": [], "rejected_base_fields": [], "table_restart_line": None, "fields": {}}


def _waveform(side):
    if not isinstance(side, dict) or side.keys() != {"raw", "sha256", "declaration"}:
        return {"status": "rejected", "reasons": ["invalid_ripple_waveform"], "receipt": None}
    try:
        receipt = audit_em_waveform(side["raw"], side["sha256"], side["declaration"])
    except WaveformEvidenceError as error:
        return {"status": "rejected", "reasons": [error.code], "receipt": None}
    return {"status": "validated", "reasons": [], "receipt": receipt}


def _check_binding(binding, csv, waveform):
    result = {"status": "unavailable", "reasons": [], "run_id": None, "evidence_ref": None,
              "operating_mode": None, "csv_sha256": None, "waveform_sha256": None,
              "confirmations": None, "rpm": None}
    reasons = result["reasons"]
    if binding is None:
        reasons.append("ripple_binding_missing")
        return result
    if not isinstance(binding, dict) or binding.keys() != _BINDING_FIELDS:
        reasons.append("invalid_ripple_binding")
        return result

    mode = binding["operating_mode"]
    if not isinstance(mode, str) or mode not in _MODES:
        reasons.append("invalid_ripple_operating_mode")
        return result
    result["operating_mode"] = mode
    quantity, required, _ = _MODES[mode]

    if not valid_public_evidence_id(binding["run_id"]) or not valid_public_evidence_id(binding["evidence_ref"]):
        reasons.append("invalid_ripple_evidence_id")
    else:
        result.update(run_id=binding["run_id"], evidence_ref=binding["evidence_ref"])
    confirmations = {key: binding[key] if type(binding[key]) is bool else None for key in _CONFIRMATIONS}
    result["confirmations"] = confirmations
    if not all(confirmations.values()):
        reasons.append("ripple_context_unconfirmed")

    for key, digest in (("csv_sha256", csv["sha256"]), ("waveform_sha256", waveform["sha256"] if waveform else None)):
        declared = binding[key]
        if not isinstance(declared, str) or not _DIGEST.fullmatch(declared):
            reasons.append("invalid_binding_" + key)
        elif digest is None:
            # 上游未返回可用回执。源文件的拒收原因仍在对应侧。
            reasons.append(key + "_not_checked")
        elif declared.lower() != digest:
            reasons.append(key + "_mismatch")
        else:
            result[key] = digest

    if not csv["ready"]:
        reasons.append("ripple_csv_unconfirmed")
    if csv["table_restart_line"] is not None:
        reasons.append("ambiguous_result_table_restart")
    if csv["rejected_base_fields"]:
        reasons.append("ripple_csv_field_rejected")
    if any(row["findings"] for row in csv["checks"]):
        reasons.append("ripple_csv_check_has_findings")
    if any("numeric_comparison_unavailable" in row["reasons"] for row in csv["checks"]):
        reasons.append("ripple_csv_numeric_comparison_unavailable")
    if any(key not in csv["fields"] or _declared(csv["fields"][key]) is None for key in required):
        reasons.append("ripple_csv_selected_field_unavailable")

    if waveform is None:
        reasons.append("ripple_waveform_unavailable")
    else:
        declaration = waveform["declaration"]
        if declaration["quantity"] != quantity:
            reasons.append("ripple_quantity_mismatch")
        elif mode == "loaded_torque" and waveform["metrics"]["full_peak_to_peak_over_half_open_mean_pct"] is None:
            reasons.append("ripple_loaded_percentage_unavailable")
        if declaration["run_id"] != binding["run_id"]:
            reasons.append("ripple_run_mismatch")
        rpm_row = csv["fields"].get("n_rpm")
        raw = _declared(rpm_row) if rpm_row else None
        rpm = declaration["rpm"]
        equal = raw is not None and Decimal(raw) == Decimal(str(rpm))
        result["rpm"] = {"csv_raw_value": raw, "waveform_declared_value": rpm, "unit": "rpm",
                         "status": "equal" if equal else "unavailable" if raw is None else "different"}
        if not equal:
            reasons.append("ripple_rpm_unavailable" if raw is None else "ripple_rpm_mismatch")
    if not reasons:
        result["status"] = "bound"
    return result


def trace_em_ripple(em_request, waveform, binding=None):
    """保留独立证据，绑定成立时仅并列同口径字段的回查位置。"""
    # 两次原生读取、波形计算和证据配对使用本次调用的同一份声明。
    if isinstance(em_request, dict):
        em_request = dict(em_request)
    if isinstance(waveform, dict):
        waveform = dict(waveform)
        if isinstance(waveform.get("declaration"), dict):
            waveform["declaration"] = dict(waveform["declaration"])
    if isinstance(binding, dict):
        binding = dict(binding)
    csv = _csv(em_request)
    wave = _waveform(waveform)
    receipt = wave["receipt"]
    link = _check_binding(binding, csv, receipt)
    comparison = None
    if link["status"] == "bound":
        quantity, fields, metrics = _MODES[link["operating_mode"]]
        comparison = {"basis": "declared_same_run_separate_metrics", "operating_mode": link["operating_mode"],
                      "quantity": quantity, "csv_field_keys": list(fields), "waveform_metric_keys": list(metrics),
                      "endpoint_included": receipt["declaration"]["endpoint_included"]}
    return {"csv": csv, "waveform": wave, "binding": link, "comparison": comparison}

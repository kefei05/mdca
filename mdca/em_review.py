"""只读复核已导出的 Motor-CAD 单份电磁 CSV。"""
from argparse import ArgumentParser
from collections import defaultdict
from http import HTTPStatus
import json
from math import isfinite
from pathlib import Path
import re
import sys

from .audit_draft import _NUMERIC, _number
from .inverter import (C2A_COPPER_LOSS_RELATIVE_THRESHOLD, C3A_MECHANICAL_POWER_RELATIVE_THRESHOLD,
                       C3B_EFFICIENCY_DIFFERENCE_THRESHOLD_PP, _NativeEMInputs, audit_electromagnetic_chain)
from .motorcad_native import NativeCSVHashMismatch, _result_table_restart_line, preview_native_csv_bytes


MAX_RESULT_BYTES = 2 * 1024 * 1024
MAX_RESULT_LINES = 10_000
# 只认可已核实的分区、原名与单位组合。同名的矢量图和等效电路结果不是替代来源。
_FIELDS = {
    "Pcu": ("损耗", "电枢直流铜耗 （带载）", "Watts", "W"),
    "I_rms": ("驱动", "相电流有效值", "Amps", "A"),
    "R_phase": ("绕组", "相电阻", "Ohms", "Ohm"),
    "P_out": ("电磁", "输出功率", "Watts", "W"),
    "T_out": ("电磁", "轴转矩", "Nm", "N·m"),
    "n_rpm": ("驱动", "转速[RPM]", "rpm", "rpm"),
    "P_loss": ("电磁", "总损耗(额定)", "Watts", "W"),
    "eta": ("电磁", "系统效率", "%", "%"),
}
_NATIVE_LABELS = {(spec[0], spec[1]): key for key, spec in _FIELDS.items()}
_SAFE_UNITS = {spec[2] for spec in _FIELDS.values()}
# 每个判据的首个输入是内核 comparison.reported 必须回显的申报字段。
_CHECKS = (
    ("C2a", "C2a_copper_loss_ohm", ("Pcu", "I_rms", "R_phase"), C2A_COPPER_LOSS_RELATIVE_THRESHOLD),
    ("C3a", "C3a_mech_power", ("P_out", "T_out", "n_rpm"), C3A_MECHANICAL_POWER_RELATIVE_THRESHOLD),
    ("C3b", "C3b_efficiency_closure", ("eta", "P_out", "P_loss"), C3B_EFFICIENCY_DIFFERENCE_THRESHOLD_PP),
)
_BLOCK_FINDINGS = {
    "C2a": "C2_copper_loss_mismatch",
    "C3a": "C3_mech_power_mismatch",
    "C3b": "C3_efficiency_mismatch",
}
_INVALID_ENGINE_RESULT = "invalid_em_engine_result"
_AMBIGUOUS_RESTART = "ambiguous_result_table_restart"
_ORIGIN_FIELDS = {"result_origin": 32, "recalculation_run_id": 128, "recalculation_evidence_ref": 512}
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
_OPTIONAL = {*_ORIGIN_FIELDS, "same_solution", "basis_confirmed"}


class EMReviewError(ValueError):
    """可公开的固定复核错误短码。"""

    def __init__(self, status, code):
        self.status = status
        self.code = code
        super().__init__(code)


def review_em_request(request):
    """处理有效 UTF-8 CSV 文本和原字节摘要，拒绝多余的请求字段。"""
    if (not isinstance(request, dict) or not {"text", "sha256"} <= request.keys()
            or request.keys() - {"text", "sha256"} - _OPTIONAL or not isinstance(request["text"], str)):
        raise EMReviewError(HTTPStatus.BAD_REQUEST, "invalid_em_review_request")
    try:
        raw = request["text"].encode("utf-8")
    except UnicodeEncodeError:
        raise EMReviewError(HTTPStatus.BAD_REQUEST, "invalid_em_review_request") from None
    options = {key: request[key] for key in _OPTIONAL if key in request}
    return review_em_csv_bytes(raw, expected_sha256=request["sha256"], **options)


def _validate(raw, expected_sha256, declarations, same_solution, basis_confirmed):
    if not isinstance(raw, bytes):
        raise EMReviewError(HTTPStatus.BAD_REQUEST, "invalid_em_review_request")
    if not isinstance(expected_sha256, str) or re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha256) is None:
        raise EMReviewError(HTTPStatus.BAD_REQUEST, "invalid_result_sha256")
    if (type(same_solution) is not bool or type(basis_confirmed) is not bool
            or any(not isinstance(value, str) or len(value) > _ORIGIN_FIELDS[key] or _CONTROL.search(value)
                   for key, value in declarations.items())
            or declarations["result_origin"] not in ("unknown", "existing_solution", "export_recalculation")):
        raise EMReviewError(HTTPStatus.BAD_REQUEST, "invalid_em_review_request")
    if len(raw) > MAX_RESULT_BYTES:
        raise EMReviewError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "result_upload_too_large")
    lines = raw.count(b"\n") + raw.count(b"\r") - raw.count(b"\r\n")
    if raw and not raw.endswith((b"\n", b"\r")):
        lines += 1
    if lines > MAX_RESULT_LINES:
        raise EMReviewError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "result_line_limit_exceeded")


def _field_rows(native):
    restart_line = _result_table_restart_line(native, "EMagnetic")
    matches = defaultdict(list)
    for row in native:
        if row["kind"] != "data":
            continue
        cells = row["fields"]
        key = _NATIVE_LABELS.get((row["section"], cells["field"]["value"]))
        if key is not None:
            matches[key].append((row["line"], cells["value"]["value"], cells["unit"]["value"]))
    fields, values = {}, {}
    for key, (section, label, unit, target_unit) in _FIELDS.items():
        rows = matches[key]
        reasons = []
        records = []
        if not rows:
            reasons.append("missing_field")
        elif len(rows) > 1:
            reasons.append("duplicate_field")
        for line, raw_value, raw_unit in rows:
            if restart_line is not None and line >= restart_line:
                reasons.append(_AMBIGUOUS_RESTART)
            number = _number(raw_value)
            if raw_unit != unit:
                reasons.append("invalid_unit")
            # 仅复核已核实的正向电动工况。零功率的效率前置条件由 C3b 判断。
            if number is None or number < 0 or key == "R_phase" and number == 0 or key == "eta" and number > 100:
                reasons.append("invalid_value")
            records.append({"line": line, "raw_value": (
                raw_value if len(raw_value) <= 128 and _NUMERIC.fullmatch(raw_value) else None
            ), "unit": raw_unit if raw_unit in _SAFE_UNITS else None})
        state = "MISSING" if not rows else "REJECTED" if reasons else "VALID"
        fields[key] = {"key": key, "label": label, "section": section, "state": state,
                       "unit": unit, "target_unit": target_unit, "records": records,
                       "reasons": sorted(set(reasons))}
        if state == "VALID":
            values[key] = {"value": number, "unit": target_unit}
    return fields, values


def _exact_flag(detail, key, metric, threshold, *, within=False):
    # 浮点展示值恰好等于阈值时，两侧可能舍入到同一个值。
    flag = detail.get(key)
    if (type(flag) is not bool or metric < threshold and flag is not within
            or metric > threshold and flag is within):
        raise EMReviewError(HTTPStatus.INTERNAL_SERVER_ERROR, _INVALID_ENGINE_RESULT)
    return flag


def _checked_findings(check, detail, findings, declared, expected_threshold):
    """核对内核回显、比较量与实际发现是否符合当前判据契约。"""
    metric = detail.get("difference" if check == "C3b" else "relative_error")
    reported, reference, threshold = detail.get("reported"), detail.get("reference"), detail.get("threshold")
    nonnegative = (reference, metric)
    numbers = (reported, threshold)
    if check == "C3b":
        nonnegative += (detail.get("alternate_difference"),)
        numbers += (detail.get("alternate"),)
    if (detail.get("operator") != ">" or any(type(value) not in (int, float) for value in numbers + nonnegative)
            or reported != declared or threshold != expected_threshold or any(value < 0 for value in nonnegative)):
        raise EMReviewError(HTTPStatus.INTERNAL_SERVER_ERROR, _INVALID_ENGINE_RESULT)
    # 错分母算出的效率可以为负，但正确效率、绝对主偏差和错分母效率上界均为 100。
    if check == "C3b" and (reference > 100 or metric > 100 or detail["alternate"] > 100):
        raise EMReviewError(HTTPStatus.INTERNAL_SERVER_ERROR, _INVALID_ENGINE_RESULT)

    exceeds = _exact_flag(detail, "exceeds_threshold", metric, threshold)

    alternate_within = check == "C3b" and _exact_flag(
        detail, "alternate_within_threshold", detail["alternate_difference"], threshold, within=True)
    if len(findings) != int(exceeds):
        raise EMReviewError(HTTPStatus.INTERNAL_SERVER_ERROR, _INVALID_ENGINE_RESULT)
    if not exceeds:
        return []
    expected = ("C3_efficiency_denom_bug", "REVIEW") if alternate_within else (_BLOCK_FINDINGS[check], "BLOCK")
    finding, = findings
    code, severity = getattr(finding, "code", None), getattr(finding, "severity", None)
    if (code, severity) != expected:
        raise EMReviewError(HTTPStatus.INTERNAL_SERVER_ERROR, _INVALID_ENGINE_RESULT)
    return [{"code": code, "severity": severity}]


def _comparison(check, detail, values):
    relative = check != "C3b"
    reported, reference = detail["reported"], detail["reference"]
    factors = {
        "C2a": ("I_rms", "R_phase"), "C3a": ("T_out", "n_rpm"), "C3b": ("P_out",),
    }
    # 非零输入的参考值不能变为零，避免把内核浮点下溢当作闭合。
    if reference == 0 and all(values[field]["value"] != 0 for field in factors[check]):
        return None
    residual = reported - reference
    metric = detail["relative_error" if relative else "difference"]
    threshold = detail["threshold"]
    if not isfinite(residual) or any(type(value) in (int, float) and not isfinite(value)
                                     for value in detail.values()):
        return None
    return {"reported": reported, "reference": reference, "residual": residual,
            "unit": "W" if relative else "%", "residual_unit": "W" if relative else "percentage_point",
            "metric": {"kind": "relative_error" if relative else "absolute_difference",
                       "value": metric, "threshold": threshold,
                       "unit": "ratio" if relative else "percentage_point",
                       "display_factor": 100 if relative else 1, "operator": detail["operator"]}}


def _check(check, engine_id, required, threshold, fields, values, gate):
    reasons = gate + [reason for key in required for reason in fields[key]["reasons"]]
    result = {"id": check, "status": "SKIPPED", "fields": list(required), "reasons": sorted(set(reasons)),
              "findings": [], "comparison": None}
    if reasons:
        return result
    if check == "C3b" and not isfinite(float(values["P_out"]["value"]) + float(values["P_loss"]["value"])):
        result["reasons"] = ["numeric_comparison_unavailable"]
        return result
    try:
        response = audit_electromagnetic_chain(_NativeEMInputs((key, values[key]) for key in required))
    except EMReviewError:
        raise
    except (ArithmeticError, ValueError):
        result["reasons"] = ["numeric_comparison_unavailable"]
        return result

    if not isinstance(response, (list, tuple)) or len(response) != 2:
        raise EMReviewError(HTTPStatus.INTERNAL_SERVER_ERROR, _INVALID_ENGINE_RESULT)
    report, findings = response
    if not isinstance(report, dict):
        raise EMReviewError(HTTPStatus.INTERNAL_SERVER_ERROR, _INVALID_ENGINE_RESULT)
    checks_run, details = report.get("checks_run"), report.get("details")
    expected_checks = [] if check == "C3b" and values["P_out"]["value"] == 0 else [engine_id]
    if (checks_run != expected_checks or not isinstance(details, dict) or details.keys() != set(expected_checks)
            or not isinstance(findings, (list, tuple)) or not checks_run and findings):
        raise EMReviewError(HTTPStatus.INTERNAL_SERVER_ERROR, _INVALID_ENGINE_RESULT)
    if not checks_run:
        result["reasons"] = ["precondition_unmet"]
        return result

    engine_detail = details[engine_id]
    detail = engine_detail.get("comparison") if isinstance(engine_detail, dict) else None
    if not isinstance(detail, dict):
        raise EMReviewError(HTTPStatus.INTERNAL_SERVER_ERROR, _INVALID_ENGINE_RESULT)
    declared = float(values[required[0]]["value"])
    public_findings = _checked_findings(check, detail, findings, declared, threshold)
    try:
        comparison = _comparison(check, detail, values)
    except OverflowError:
        comparison = None
    if comparison is None:
        result["reasons"] = ["numeric_comparison_unavailable"]
        return result
    result.update(status="EXECUTED", comparison=comparison, findings=public_findings)
    return result


def review_em_csv_bytes(raw, *, expected_sha256, result_origin="unknown", same_solution=False,
                        basis_confirmed=False, recalculation_run_id="", recalculation_evidence_ref=""):
    """核对完整字节与原生分区，从同一次声明的求解串行核对三项工程关系。"""
    declarations = dict(result_origin=result_origin, recalculation_run_id=recalculation_run_id,
                        recalculation_evidence_ref=recalculation_evidence_ref)
    _validate(raw, expected_sha256, declarations, same_solution, basis_confirmed)
    try:
        native = preview_native_csv_bytes(raw, expected_sha256=expected_sha256,
                                          result_type="EMagnetic", **declarations)
    except NativeCSVHashMismatch:
        raise EMReviewError(HTTPStatus.UNPROCESSABLE_ENTITY, "result_hash_mismatch") from None
    except ValueError:
        raise EMReviewError(HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_result_csv") from None
    source = native["result_origin"]
    origin = {key: source[key] for key in ("status", "reasons", "missing")}
    gate = []
    if source["status"] != "existing_solution_declared":
        gate.extend(source["reasons"])
    if not same_solution:
        gate.append("same_solution_confirmation_required")
    if not basis_confirmed:
        gate.append("basis_confirmation_required")
    fields, values = _field_rows(native["rows"])
    checks = [_check(check, engine, required, threshold, fields, values, gate)
              for check, engine, required, threshold in _CHECKS]
    return {"sha256": native["sha256"], "origin": origin, "ready": not gate,
            "fields": list(fields.values()), "checks": checks}


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path, help="本机已导出的 EMagnetic.csv")
    parser.add_argument("--sha256", required=True, help="原文件字节摘要")
    parser.add_argument("--result-origin", choices=("unknown", "existing_solution", "export_recalculation"),
                        default="unknown")
    parser.add_argument("--same-solution", action="store_true", help="声明所有量来自同一次求解导出")
    parser.add_argument("--basis-confirmed", action="store_true", help="确认正向三相相电流及系统功率口径")
    args = parser.parse_args(argv)
    try:
        with args.csv.open("rb") as stream:
            raw = stream.read(MAX_RESULT_BYTES + 1)
        result = review_em_csv_bytes(raw, expected_sha256=args.sha256, result_origin=args.result_origin,
                                    same_solution=args.same_solution, basis_confirmed=args.basis_confirmed)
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

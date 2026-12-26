"""独立电磁固定预期和两表防退化验收，输入全部在内存合成。"""
from collections import Counter
from hashlib import sha256
import json

from .em_compare import compare_em_request
from .em_review import EMReviewError, review_em_request
from .workflow_verification import verdict


_CSV = "\r\n".join((
    "驱动", "相电流有效值;+2.000E+00;Amps;", "转速[RPM];60;rpm;", "直流母线电压;48.000;Volts;",
    "电磁", "输出功率;6.283185307179586;Watts;", "轴转矩;1;Nm;", "总损耗(额定);6.283185307179586;Watts;",
    "系统效率;50;%;", "转矩脉动(MsVw);0.25;Nm;", "转矩脉动(MsVw) [%];5;%;", "齿槽转矩脉动(Vw);0;Nm;",
    "矢量图", "输出功率;200;Watts;", "系统效率;99;%;", "等效电路", "相电阻;100;Ohms;",
    "损耗", "电枢直流铜耗 （带载）;3.00000e+00;Watts;", "总损耗(额定);99;Watts;",
    "绕组", "相电阻;0.25;Ohms;", "电枢导体温度;40;°C;", "",
))
_CHANGED = (
    _CSV.replace("转矩脉动(MsVw);0.25;", "转矩脉动(MsVw);0.5;")
    .replace("转矩脉动(MsVw) [%];5;", "转矩脉动(MsVw) [%];8;")
    .replace("齿槽转矩脉动(Vw);0;", "齿槽转矩脉动(Vw);0.125;")
)
_CONFIRMATIONS = {"result_origin": "existing_solution", "same_solution": True, "basis_confirmed": True}
_CHECKS = ("C2a", "C3a", "C3b")
_SINGLE_FIELDS = ("Pcu", "I_rms", "R_phase", "P_out", "T_out", "n_rpm", "P_loss", "eta")
_COMPARE_FIELDS = (*_SINGLE_FIELDS, "U_bus", "T_conductor", "torque_ripple",
                   "torque_ripple_pct", "cogging_torque_ripple")
_CODE_UNITS = {"C2a": "ratio", "C3a": "ratio", "C3b": "percentage_point"}


_EM_FAILURE_MESSAGES = {
    "em_single": "电磁单表核对执行失败",
    "em_compare": "电磁两表对照执行失败",
    "em_verification": "电磁验收轨道执行失败",
}
_EM_FAILURE_TYPES = {
    "AssertionError", "ArithmeticError", "AttributeError", "FileNotFoundError", "IndexError", "KeyError",
    "OSError", "OverflowError", "PermissionError", "RecursionError", "RuntimeError", "TypeError",
    "UnicodeDecodeError", "UnicodeError", "ValueError", "ZeroDivisionError",
}


def em_error_summary(stage, kind):
    """仅生成电磁失败的固定说明，不读取原始异常消息。"""
    if type(stage) is not str or stage not in _EM_FAILURE_MESSAGES:
        return None
    return {"stage": stage, "type": kind if type(kind) is str and kind in _EM_FAILURE_TYPES else "UnknownError",
            "message": _EM_FAILURE_MESSAGES[stage]}

def _request(text, **options):
    raw = text.encode("utf-8-sig")
    return {"text": raw.decode("utf-8"), "sha256": sha256(raw).hexdigest(), **_CONFIRMATIONS, **options}


def _round_number(value):
    return round(value, 12) if type(value) is float else value


def _single_view(result):
    checks = {}
    for item in result["checks"]:
        detail = item["comparison"]
        if detail is not None:
            detail = {**detail, **{key: _round_number(detail[key]) for key in ("reported", "reference", "residual")},
                      "metric": {**detail["metric"], "value": _round_number(detail["metric"]["value"])}}
        checks[item["id"]] = {"status": item["status"], "reasons": item["reasons"],
                              "findings": item["findings"], "comparison": detail}
    return {"sha256": result.get("sha256"), "ready": result["ready"], "origin": result["origin"],
            "field_inventory": dict(Counter(item["key"] for item in result["fields"])),
            "check_order": [item["id"] for item in result["checks"]], "checks": checks,
            "fields": {item["key"]: {key: item[key] for key in ("state", "records", "reasons")}
                       for item in result["fields"]},
            "field_count": len(result["fields"]),
            "redacted": "SYN-PRIVATE" not in json.dumps(result, ensure_ascii=False, allow_nan=False)}


def _compare_view(result):
    comparison = result["comparability"]
    metrics = {item["field"]: {key: item[key] for key in
                               ("status", "before", "after", "delta", "delta_unit", "relative_pct", "reasons")}
               for item in result["metrics"]}
    return {"status": comparison["status"], "mode": result.get("mode"),
            "context_confirmed": result.get("context_confirmed"),
            "metric_inventory": dict(Counter(item["field"] for item in result["metrics"])),
            "condition_inventory": dict(Counter(item["field"] for item in comparison["conditions"])),
            "reasons": sorted({item["code"] for item in comparison["reasons"]}),
            "conditions": {item["field"]: item["status"] for item in comparison["conditions"]},
            "condition_values": {item["field"]: {"before": item["before"], "after": item["after"]}
                                 for item in comparison["conditions"]},
            "metrics": metrics,
            "delta_fields": sorted(key for key, item in metrics.items()
                                   if item["delta"] is not None or item["relative_pct"] is not None),
            "reported_repair": any(event.get("code") == "anomaly_resolved" for event in result.get("events", [])),
            **{side: _single_view(result[side]) for side in ("before", "after")}}


def _pick(value, expected):
    """沿手写断言投影目标字段，缺项保留为缺项供 JSON Pointer 定位。"""
    if isinstance(expected, dict) and isinstance(value, dict):
        return {key: value[key] if key in ("field_inventory", "metric_inventory", "condition_inventory")
                else _pick(value[key], child) for key, child in expected.items() if key in value}
    return value


def _verify(label, scope, expected, operation, request, project):
    try:
        result = operation(request)
        actual = {"error": None} if "error" in expected else _pick(project(result), expected)
        return verdict(label, expected, actual, scope=scope)
    except EMReviewError as error:
        actual = {"error": {"code": error.code, "status": int(error.status)}}
        return verdict(label, expected, actual, scope=scope)
    except Exception as error:
        summary = em_error_summary(f"em_{scope}", type(error).__name__)
        return verdict(label, expected, {"error": summary}, scope=scope, error=summary)


def _side_expected(expected, request, fields):
    """独立绑定合成原字节和侧别的固定字段集合，不信任请求中的摘要声明。"""
    return {**expected, "sha256": sha256(request["text"].encode("utf-8")).hexdigest(),
            "field_inventory": dict.fromkeys(fields, 1), "check_order": list(_CHECKS)}


def _single(label, expected, text=_CSV, **options):
    request = _request(text, **options)
    if "error" not in expected:
        expected = _side_expected(expected, request, _SINGLE_FIELDS)
    return _verify(label, "single", expected, review_em_request, request, _single_view)


def _compare(label, expected, before=_CSV, after=_CHANGED, *, mode="same_current", confirmed=True):
    request = {"before": _request(before), "after": _request(after), "mode": mode, "context_confirmed": confirmed}
    conditions = ("n_rpm", "U_bus", "T_conductor", "I_rms" if mode == "same_current" else "T_out")
    expected = {**expected, "mode": mode, "context_confirmed": confirmed,
                "condition_inventory": dict.fromkeys(conditions, 1),
                "metric_inventory": dict.fromkeys(_COMPARE_FIELDS, 1)}
    for side in ("before", "after"):
        expected[side] = _side_expected({"ready": True, **expected.get(side, {})}, request[side], _COMPARE_FIELDS)
    return _verify(label, "compare", expected, compare_em_request, request, _compare_view)


def _executed():
    return {"status": "EXECUTED", "findings": []}


def _skipped(reason):
    return {"status": "SKIPPED", "comparison": None, "reasons": [reason], "findings": []}


def _finding(code, severity):
    return {"status": "EXECUTED", "findings": [{"code": code, "severity": severity}]}


def _single_cases():
    # 独立手算：3×2²×0.25=3 W；1 N·m 每秒一转为 2π W；输出与损耗相同则效率 50%。
    compared = {}
    for check, reference, boundary in (("C2a", 3., .03), ("C3a", 6.28318530718, .015), ("C3b", 50., .08)):
        compared[check] = {**_executed(), "comparison": {
            "reported": reference, "reference": reference, "residual": 0.0,
            "metric": {"unit": _CODE_UNITS[check], "value": 0.0, "threshold": boundary, "operator": ">"},
        }}
    yield _single("EM-single-native-evidence", {
        "ready": True, "origin": {"status": "existing_solution_declared", "reasons": ["existing_solution_unverified"]},
        "field_count": 8, "check_order": list(_CHECKS), "checks": compared,
        "fields": {"Pcu": {"state": "VALID", "records": [{"line": 19, "raw_value": "3.00000e+00", "unit": "Watts"}]},
                   "P_out": {"records": [{"line": 6, "raw_value": "6.283185307179586", "unit": "Watts"}]},
                   "R_phase": {"records": [{"line": 22, "raw_value": "0.25", "unit": "Ohms"}]}},
    })
    yield _single("EM-single-cross-section-decoy", {
        "fields": {"R_phase": {"state": "MISSING", "records": []}},
        "checks": {"C2a": _skipped("missing_field"), "C3a": _executed(), "C3b": _executed()},
    }, _CSV.replace("相电阻;0.25;Ohms;\r\n", ""))
    yield _single("EM-single-missing-efficiency", {
        "fields": {"eta": {"state": "MISSING", "records": []}},
        "checks": {"C2a": _executed(), "C3a": _executed(), "C3b": _skipped("missing_field")},
    }, _CSV.replace("系统效率;50;%;\r\n", ""))
    yield _single("EM-single-invalid-unit", {
        "redacted": True,
        "fields": {"P_out": {"state": "REJECTED", "records": [
            {"line": 6, "raw_value": "6.283185307179586", "unit": None},
        ]}},
        "checks": {"C2a": _executed(), "C3a": _skipped("invalid_unit"), "C3b": _skipped("invalid_unit")},
    }, _CSV.replace("输出功率;6.283185307179586;Watts;", "输出功率;6.283185307179586;SYN-PRIVATE;"))
    yield _single("EM-single-duplicate-field", {
        "fields": {"Pcu": {"state": "REJECTED", "reasons": ["duplicate_field"]}},
        "checks": {"C2a": _skipped("duplicate_field"), "C3a": _executed(), "C3b": _executed()},
    }, _CSV.replace("电枢直流铜耗 （带载）;3.00000e+00;Watts;",
                    "电枢直流铜耗 （带载）;3.00000e+00;Watts;\r\n电枢直流铜耗 （带载）;3;Watts;"))
    yield _single("EM-single-numeric-underflow", {
        "checks": {"C2a": _skipped("numeric_comparison_unavailable"), "C3a": _executed(), "C3b": _executed()},
    }, _CSV.replace("+2.000E+00", "2e-180").replace("3.00000e+00", "0"))
    gates = (
        ("unknown-origin", {"result_origin": "unknown"}, "unknown", "result_origin_unknown"),
        ("export-recalculation", {"result_origin": "export_recalculation"}, "export_recalculation",
         "export_recalculation_isolated"),
        ("confirmation-revoked", {"basis_confirmed": False}, "existing_solution_declared",
         "basis_confirmation_required"),
        ("solution-revoked", {"same_solution": False}, "existing_solution_declared",
         "same_solution_confirmation_required"),
    )
    for label, options, origin, reason in gates:
        yield _single(f"EM-single-{label}", {
            "ready": False, "origin": {"status": origin}, "fields": {"Pcu": {"state": "VALID"}},
            "checks": {check: _skipped(reason) for check in _CHECKS},
        }, **options)
    yield _single("EM-single-review-and-block", {
        "checks": {"C2a": _finding("C2_copper_loss_mismatch", "BLOCK"), "C3a": _executed(),
                   "C3b": _finding("C3_efficiency_denom_bug", "REVIEW")},
    }, _CSV.replace("3.00000e+00", "2.9").replace("系统效率;50;", "系统效率;0;"))
    yield _single("EM-single-digest-invalid", {"error": {"code": "result_hash_mismatch", "status": 422}},
                  sha256="0" * 64)


def _compare_cases():
    invalid = {"before": _request(_CSV), "after": _request(_CHANGED, sha256="0" * 64),
               "mode": "same_current", "context_confirmed": True}
    yield _verify("EM-compare-after-digest-invalid", "compare",
                  {"error": {"code": "result_hash_mismatch", "status": 422}},
                  compare_em_request, invalid, _compare_view)
    yield _compare("EM-compare-same-input", {
        "status": "same_input", "reasons": ["same_input"], "delta_fields": [],
    }, after=_CSV)
    yield _compare("EM-compare-context-unconfirmed", {
        "status": "needs_review", "reasons": ["context_confirmation_required"], "delta_fields": [],
    }, confirmed=False)
    yield _compare("EM-compare-same-current-deltas", {
        "status": "comparable", "reasons": [],
        "conditions": {"n_rpm": "equal", "U_bus": "equal", "T_conductor": "equal", "I_rms": "equal"},
        "metrics": {"torque_ripple": {"before": 0.25, "after": 0.5, "delta": 0.25, "delta_unit": "N·m",
                                      "relative_pct": 100.0, "status": "compared"},
                    "torque_ripple_pct": {"delta": 3.0, "delta_unit": "percentage_point", "relative_pct": 60.0},
                    "eta": {"before": 50.0, "after": 25.0, "delta": -25.0, "delta_unit": "percentage_point",
                            "relative_pct": -50.0},
                    "cogging_torque_ripple": {"delta": 0.125, "delta_unit": "N·m",
                                              "relative_pct": None, "status": "compared"}},
    }, after=_CHANGED.replace("总损耗(额定);6.283185307179586;", "总损耗(额定);18.84955592153876;")
    .replace("系统效率;50;", "系统效率;25;"))
    higher_current = _CHANGED.replace("+2.000E+00", "2.5").replace("3.00000e+00", "4.6875")
    yield _compare("EM-compare-same-torque", {
        "status": "comparable", "reasons": [],
        "conditions": {"n_rpm": "equal", "U_bus": "equal", "T_conductor": "equal", "T_out": "equal"},
        "metrics": {"I_rms": {"before": 2.0, "after": 2.5, "delta": 0.5, "delta_unit": "A", "relative_pct": 25.0}},
    }, after=higher_current, mode="same_torque")
    yield _compare("EM-compare-different-current", {
        "status": "needs_review", "reasons": ["condition_mismatch"], "delta_fields": [],
        "conditions": {"I_rms": "different"},
    }, after=higher_current)
    unequal = (
        ("voltage", "U_bus", "{};Volts", "48.000", "48.00000000000000001", "same_current"),
        ("speed", "n_rpm", "转速[RPM];{};", "60", "60.00000000000000001", "same_torque"),
        ("temperature", "T_conductor", "{};°C", "40", "40.00000000000000001", "same_current"),
        ("current", "I_rms", "{}", "+2.000E+00", "2.00000000000000001", "same_current"),
        ("torque", "T_out", "轴转矩;{};", "1", "1.00000000000000001", "same_torque"),
    )
    for label, key, pattern, original, altered, mode in unequal:
        yield _compare(f"EM-compare-last-digit-{label}", {
            "status": "needs_review", "reasons": ["condition_mismatch"], "delta_fields": [],
            "conditions": {key: "different"},
            "condition_values": {key: {"before": original, "after": altered}},
        }, after=_CHANGED.replace(pattern.format(original), pattern.format(altered)), mode=mode)
    yield _compare("EM-compare-optional-row-missing", {
        "status": "comparable", "reasons": [],
        "metrics": {"torque_ripple_pct": {"status": "unavailable", "delta": None, "relative_pct": None,
                                         "reasons": ["field_unavailable"]},
                    "cogging_torque_ripple": {"status": "compared", "delta": 0.125, "delta_unit": "N·m"}},
    }, after=_CHANGED.replace("转矩脉动(MsVw) [%];8;%;\r\n", ""))
    yield _compare("EM-compare-review-withholds-deltas", {
        "status": "needs_review", "reasons": ["check_has_findings"], "delta_fields": [],
        "after": {"checks": {"C3b": _finding("C3_efficiency_denom_bug", "REVIEW")}},
    }, after=_CHANGED.replace("系统效率;50;", "系统效率;0;"))
    yield _compare("EM-compare-anomaly-to-unreviewed", {
        "status": "needs_review", "reasons": ["check_has_findings", "check_not_executed"],
        "delta_fields": [], "reported_repair": False,
        "before": {"checks": {"C2a": _finding("C2_copper_loss_mismatch", "BLOCK")}},
        "after": {"checks": {"C2a": _skipped("missing_field")}},
    }, before=_CSV.replace("3.00000e+00", "2.9"), after=_CHANGED.replace("电枢直流铜耗 （带载）;3.00000e+00;Watts;\r\n", ""))


def run_em_verification():
    """运行固定电磁合成案例，返回 workflow_verification 兼容的逐案结果。"""
    return [*_single_cases(), *_compare_cases()]

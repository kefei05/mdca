"""只读核对归档热凭据，区分证据冲突和没有可用分级裕量。"""

from __future__ import annotations

import math
from fractions import Fraction
from functools import cache
from typing import NamedTuple, Optional

from .precision import finite_float_projection, shortest_fraction
from .thermal_interval_coverage import recorded_winding_equilibrium


class ThermalReceipt(NamedTuple):
    margin_K: Optional[float]
    source: str
    has_unrounded_margin: bool
    exact_margin_K: Optional[Fraction]
    warning: Optional[str]


@cache
def _archive_checks():
    # 历史审计模块存在导入期配置。裸读档及没有相关证据时不加载它。
    from . import audit_result

    return audit_result


def _same_input(left, right, *, json_arrays=False):
    return _archive_checks()._same_input(left, right, json_arrays=json_arrays)


def _winding_limit_source(report, temp):
    engineering = _record(report.get("engineering_audit"))
    active = _record(report.get("plugins")).get("active")
    declared = ("thermal_limit_comparison" in engineering or engineering.get("status_reasons")
                or _record(engineering.get("evidence")).get("unresolved"))
    active_point = (isinstance(active, (list, tuple)) and "thermal" in active
                    and temp.get("winding_corrected_C") is not None)
    if declared or active_point:
        archive = _archive_checks()
        if archive.report_winding_limit_unavailable(report):
            return archive.WINDING_LIMIT_BASIS_REASON
    return None


def _finite_source_value(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _ordered_temperature_bounds(value):
    return (isinstance(value, (list, tuple)) and len(value) == 2
            and all(map(_finite_source_value, value)) and value[0] <= value[1])


def _legacy_number(value):
    if _finite_source_value(value):
        return float(value)
    # 兼容既有辅助标量的有限数值文本，保留其历史浮点投影。
    if isinstance(value, str):
        try:
            parsed = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return parsed if math.isfinite(parsed) else None
    return None


def _margin_temperature(temp):
    """优先使用箱上界，旧报告只用原有展示精度参与回放。"""
    precision = temp.get("winding_precision")
    if precision is not None and not isinstance(precision, dict):
        return None, INVALID_THERMAL_EQUILIBRIUM, False
    precision = _record(precision)

    legacy_point = temp.get("winding_corrected_C")
    display = _legacy_number(legacy_point)
    if legacy_point is not None and display is None:
        return None, INVALID_THERMAL_EQUILIBRIUM, False
    point = _record(precision.get("point"))
    point_value, point_source = point.get("corrected_C"), point.get("source")
    if "point" in precision and (point_source not in ("point_solver", "three_node_solver")
                                 or not _finite_source_value(point_value)):
        return None, INVALID_THERMAL_EQUILIBRIUM, False

    if display is not None and point_source and display != round(point_value, 3):
        return None, INVALID_THERMAL_EQUILIBRIUM, False

    legacy_interval = temp.get("winding_corrected_interval_C")
    if legacy_interval is not None and not _ordered_temperature_bounds(legacy_interval):
        return None, INVALID_THERMAL_EQUILIBRIUM, False
    if "interval" in precision:
        interval = _record(precision["interval"])
        endpoints = interval.get("corrected_C")
        source = interval.get("source")
        if not _ordered_temperature_bounds(endpoints) or source not in ("box_corner_solvers", "legacy_rounded_box"):
            return None, INVALID_THERMAL_EQUILIBRIUM, False
        if legacy_interval is not None and list(legacy_interval) != [round(value, 3) for value in endpoints]:
            return None, INVALID_THERMAL_EQUILIBRIUM, False
        if source == "box_corner_solvers":
            return endpoints[1], source, True
        if legacy_interval is None:
            return None, INVALID_THERMAL_EQUILIBRIUM, False
    if legacy_interval is not None:
        return float(legacy_interval[1]), "legacy_rounded_interval", False

    if point_source:
        return point_value, point_source, True
    if display is not None:
        return display, "legacy_rounded_point", False
    return None, "not_recorded", False


INVALID_THERMAL_EQUILIBRIUM = "invalid_thermal_equilibrium"
_THERMAL_VERDICT_REASONS = {
    "temperature_exceeds_limit", "linear_model_out_of_validity", "temperature_bound_crosses_limit",
    "winding_over_insulation_limit", "rotor_over_magnet_limit",
}


def _record(value):
    return value if isinstance(value, dict) else {}


def _temperature_bounds(value):
    return list(value) if _ordered_temperature_bounds(value) else None


def _mirrors_conflict(project, *values):
    # 空值可来自旧档缺少副本。两条以上实际记录才足以核对。
    received = [project(value) for value in values if value is not None]
    return len(received) > 1 and any(value is None or value != received[0] for value in received)


def _iteration_mirror_conflict(report, temp):
    """核对同源的迭代温度副本，定点结果与独立 I1 留证不参与。"""
    engine = _record(report.get("engineering_audit"))
    coverage = _record(engine.get("thermal_interval_coverage"))
    winding = _record(coverage.get("winding"))
    rotor = _record(coverage.get("rotor"))
    point = _record(report.get("verdict_point"))
    box = _record(report.get("verdict_box"))

    if _mirrors_conflict(_legacy_number, temp.get("rotor_point_C"), point.get("Tr"), rotor.get("point_C")):
        return True

    precision = _record(temp.get("winding_precision"))
    point_copies = (_record(precision.get("point")), _record(point.get("winding_precision")))
    point_displays = [round(record["corrected_C"], 3) for record in point_copies
                      if record.get("source") in ("point_solver", "three_node_solver")
                      and _finite_source_value(record.get("corrected_C"))]
    if _mirrors_conflict(_legacy_number, temp.get("winding_corrected_C"), point.get("Tw_corrected"),
                         winding.get("corrected_point_C"), *point_displays):
        return True

    interval_copies = (_record(precision.get("interval")), _record(box.get("winding_precision")))
    corrected = [record.get("corrected_C") for record in interval_copies
                 if record.get("source") == "box_corner_solvers"]
    rounded = [record.get("corrected_C") for record in interval_copies if record.get("source") == "legacy_rounded_box"]
    interval_displays = [[round(value, 3) for value in endpoints] for endpoints in (*corrected, *rounded)
                         if _ordered_temperature_bounds(endpoints)]
    if _mirrors_conflict(_temperature_bounds, temp.get("winding_corrected_interval_C"),
                         box.get("Tw_corrected"), winding.get("corrected_interval_C"), *interval_displays):
        return True

    solved = _record(report.get("box_coupling"))
    raw = [record.get("uncorrected_C") for record in interval_copies if record.get("source") == "box_corner_solvers"]
    endpoints = [solved.get("Tw_lo_raw"), solved.get("Tw_hi_raw")]
    if solved.get("status") == "CONVERGED" and None not in endpoints:
        raw.append(endpoints)
    return (_mirrors_conflict(_temperature_bounds, winding.get("raw_interval_C"), *raw)
            or _mirrors_conflict(_temperature_bounds, winding.get("compared_interval_C"), *corrected))


def _legacy_verdicts_match(report, temp):
    """有历史副本时核对原展示，缺失的副本不用于证明超温。"""
    precision = _record(temp.get("winding_precision"))
    passed = _record(report.get("audit")).get("overall_status") in ("POINT_PASS", "BOX_PASS")

    for name, branch, display, project in (
        ("point", "point", "winding_corrected_C", _legacy_number),
        ("box", "interval", "winding_corrected_interval_C", _temperature_bounds),
    ):
        if "verdict_" + name not in report:
            continue
        verdict = report["verdict_" + name]
        if not isinstance(verdict, dict):
            return False
        if passed and "status" in verdict and verdict["status"] not in ("POINT_PASS", "BOX_PASS"):
            return False
        raw = _record(precision.get(branch))
        mirror = verdict.get("winding_precision")
        if raw and "winding_precision" in verdict and not _same_input(raw, mirror, json_arrays=True):
            return False
        if passed and "reasons" in verdict:
            reasons = verdict["reasons"]
            if (not isinstance(reasons, (list, tuple)) or any(not isinstance(value, str) for value in reasons)
                    or _THERMAL_VERDICT_REASONS.intersection(reasons)):
                return False
        wanted = project(temp.get(display))
        if raw or "winding_precision" in verdict:
            corrected = project((raw or _record(mirror)).get("corrected_C"))
            if corrected is None:
                return False
            shown = round(corrected, 3) if name == "point" else [round(value, 3) for value in corrected]
            if wanted is not None and wanted != shown:
                return False
            wanted = shown
        if "Tw_corrected" not in verdict:
            continue
        received = project(verdict["Tw_corrected"])
        if received != wanted or (received is None and verdict["Tw_corrected"] is not None):
            return False
    return True


def _legacy_margin(report, temp):
    """投影有效旧数据；坏的原依据不改从其他点位取数。"""
    raw_temp = report.get("temperature")
    invalid = None, INVALID_THERMAL_EQUILIBRIUM, False
    if raw_temp is not None and not isinstance(raw_temp, dict):
        return invalid
    corrected, source, unrounded = _margin_temperature(temp)
    if source == INVALID_THERMAL_EQUILIBRIUM or not _legacy_verdicts_match(report, temp):
        return invalid
    if corrected is None:
        return None, source, False
    limits = report.get("limits")
    if limits is not None and not isinstance(limits, dict):
        return invalid
    limit = _legacy_number(_record(limits).get("Tw_max", 155.0))
    if limit is None or limit <= 0:
        return invalid
    margin = limit - corrected
    return (margin, source, unrounded) if _finite_source_value(margin) else invalid


def _winding_precision_matches(record, expected, limit_unavailable):
    if _same_input(record, expected):
        return True
    if not limit_unavailable:
        return False
    # 既有口径停用会清空绕组裕量，定点温度与转子证据继续保留。
    suppressed = {**expected, "margin_K": None}
    if "equilibrium" in expected:
        suppressed["equilibrium"] = {**expected["equilibrium"], "margin_exact_K": None}
    return _same_input(record, suppressed)


def _point_equilibrium_matches(record, computed, limit, delta, limit_unavailable):
    """将点证据与本案有效模型的规范分数逐项核对。"""
    if computed is None:
        return False, None
    corrected = computed + delta
    margin = limit - corrected
    expected = {
        "equilibrium": {"version": 1, "uncorrected_exact_C": str(computed),
                        "corrected_exact_C": str(corrected), "limit_exact_C": str(limit), "margin_exact_K": str(margin)},
        "margin_K": finite_float_projection(margin),
    }
    compared = {key: record[key] for key in expected if key in record}
    return _winding_precision_matches(compared, expected, limit_unavailable), margin


def _equilibrium_case(report):
    # 在有新精度记录时再加载本地适配器。此处只重建已用输入，不运行审计或插件。
    from dataclasses import replace
    from .audit_core import LIMIT_UNITS, OPTIONAL, REQUIRED_A, _mk_param, _norm_unit, parse_case_doc, scalar_fields
    from .plugin_scaling import _derived_param
    from .plugin_thermal import NEED, uses_three_node

    original = _record(_record(report.get("engineering_audit")).get("original_input"))
    calibration = _record(report.get("calibration"))
    active = _record(report.get("plugins")).get("active")
    raw_limits = report.get("limits")
    if (not isinstance(active, list) or "thermal" not in active or not isinstance(raw_limits, dict)
            or not _same_input(raw_limits, original.get("limits"), json_arrays=True)):
        return None
    delta = calibration.get("delta_cal_K")
    original_delta = _record(original.get("calibration")).get("delta_cal_K")
    if original_delta is None:
        original_delta = 0.0
    if (not _finite_source_value(delta) or delta < 0 or not _finite_source_value(original_delta)
            or delta != original_delta):
        return None
    case = parse_case_doc({"schema": "1.0", "case_id": "thermal-equilibrium-grade", "limits": raw_limits,
                           "params": report.get("params"), "calibration": {"delta_cal_K": delta}}, "")
    issues = []
    limits = scalar_fields(case.limits, LIMIT_UNITS, "limits", issues, {})
    if case.contract_errors or issues or not set(NEED) <= case.params.keys():
        return None
    inputs = _record(original.get("params"))
    scaling = _record(report.get("scaling")) if "scaling" in active else {}
    units = {**REQUIRED_A, **OPTIONAL}
    rotor_fields = ("Tr_max",) if uses_three_node(case) else ()
    for key in (*NEED, "alpha", "Tref", "Peddy", "Rrs", *rotor_fields):
        effective = case.params.get(key)
        if scaling and key in ("Rws", "Rsa", "Rrs"):
            raw = _derived_param(scaling[key], *scaling["intervals"][key])
        else:
            raw = inputs.get(key)
        if raw is not None:
            interval = _record(raw).get("interval")
            if (not _finite_source_value(_record(raw).get("value"))
                    or interval is not None and not _ordered_temperature_bounds(interval)):
                return None
        declared = _mk_param(key, raw) if raw is not None else None
        if effective != declared or (effective is not None and _norm_unit(effective.unit) != units[key]):
            return None
    return replace(case, limits=limits)


def _iteration_record_matches(temp, record, name, box_solve):
    raw, corrected = record.get("uncorrected_C"), record.get("corrected_C")
    delta = record["delta_cal_K"]
    if name == "point":
        return (all(map(_finite_source_value, (raw, corrected)))
                and raw + delta == corrected
                and _same_input(temp.get("winding_point_C"), round(raw, 3))
                and _same_input(temp.get("winding_corrected_C"), round(corrected, 3)))
    return (_same_input(raw, [box_solve.get("Tw_lo_raw"), box_solve.get("Tw_hi_raw")])
            and all(map(_finite_source_value, raw))
            and _same_input(corrected, [value + delta for value in raw])
            and _same_input(temp.get("winding_corrected_interval_C"), [round(value, 3) for value in corrected]))


def _verdict_matches(saved, expected):
    return all(_same_input(saved.get(key), expected[key]) for key in ("status", "reasons", "Tw_corrected"))


def _rotor_iteration_matches(report, point, rotor_source):
    model = _record(report.get("model"))
    used = {"Tr_max_C": point.Tr_max, "Rrs_KpW": point.Rrs, "Peddy_W": point.Peddy}
    if any(not _finite_source_value(model.get(key)) or model[key] != value for key, value in used.items()):
        return False
    if "Tr_max_source" in model and model["Tr_max_source"] != rotor_source:
        return False
    shown = _record(report.get("temperature")).get("rotor_point_C")
    return _finite_source_value(shown) and _same_input(shown, report["verdict_point"].get("Tr"))


def _legacy_point_of_exact_box_matches(report, point, rotor_source, record, delta_cal, limit_unavailable):
    """只核对无定点资格的名义点已有记录，区间仍走精确箱判定。"""
    from .thermal import judge_point

    verdict = report["verdict_point"]
    expected = judge_point({"status": "CONVERGED", "Tw": record["uncorrected_C"]}, point, delta_cal)
    if rotor_source is not None:
        if not _rotor_iteration_matches(report, point, rotor_source):
            return False
        expected["winding_precision"]["source"] = "three_node_solver"
        recorded_reasons = verdict.get("reasons")
        if not isinstance(recorded_reasons, list):
            return False
        if expected["status"] != "MODEL_REVIEW":
            reasons = set(expected["reasons"])
            if "temperature_exceeds_limit" in reasons:
                reasons.add("winding_over_insulation_limit")
            # 无未舍入的转子迭代值，只核对存档的异常码、理由和汇总是否相符。
            if "rotor_over_magnet_limit" in recorded_reasons:
                reasons.update(("rotor_over_magnet_limit", "temperature_exceeds_limit"))
            if reasons:
                expected.update(status="MODEL_FAIL", reasons=sorted(reasons))
    return ("rotor_equilibrium" not in verdict and _verdict_matches(verdict, expected)
            and _winding_precision_matches(record, expected["winding_precision"], limit_unavailable))


def _point_verdict_matches(report, point, rotor_source, temperatures, delta, display):
    """按核实的定点判断是否与正式点判定一致，迭代温度只核对展示。"""
    from .thermal import _linear_limit

    verdict = _record(report.get("verdict_point"))
    winding, rotor = temperatures
    winding_limit = shortest_fraction(point.Tw_max)
    corrected = winding + delta
    if rotor_source is not None and not _rotor_iteration_matches(report, point, rotor_source):
        return False

    expected = {"Tw_corrected": display, "status": "POINT_PASS", "reasons": []}
    if corrected > _linear_limit(winding_limit):
        expected.update(status="MODEL_REVIEW", reasons=["linear_model_out_of_validity", "temperature_exceeds_limit"])
        return "rotor_equilibrium" not in verdict and _verdict_matches(verdict, expected)

    reasons = expected["reasons"]
    if corrected > winding_limit:
        reasons.append("temperature_exceeds_limit")
        if rotor_source is not None:
            reasons.append("winding_over_insulation_limit")
    if rotor_source is not None:
        limit = shortest_fraction(point.Tr_max)
        margin = limit - rotor
        record = {"version": 1, "uncorrected_exact_C": str(rotor),
                  "limit_exact_C": str(limit), "margin_exact_K": str(margin)}
        if not _same_input(verdict.get("rotor_equilibrium"), record):
            return False
        if margin < 0:
            reasons.extend(("rotor_over_magnet_limit", "temperature_exceeds_limit"))
    if reasons:
        expected.update(status="MODEL_FAIL", reasons=sorted(set(reasons)))
    return _verdict_matches(verdict, expected)


def _thermal_status_matches(report, box_status, box_reasons):
    """核对插件判定进入旧汇总时已记录的覆盖和降级依据。"""
    from .plugin_thermal import STATUS_RANK

    point = report["verdict_point"]
    status = point["status"]
    reasons = set(point["reasons"])
    if box_status is not None and STATUS_RANK[box_status] > STATUS_RANK[status]:
        status = box_status
        reasons.update(box_reasons)

    audit = report["audit"]
    recorded = audit.get("reasons")
    if not isinstance(recorded, list) or any(not isinstance(value, str) for value in recorded):
        return False

    stress = _record(report.get("stress_tests"))
    flipped = stress.get("decision_flipped", False)
    if type(flipped) is not bool or flipped != ("decision_flipped_under_stress" in recorded):
        return False
    if flipped:
        status = "MODEL_REVIEW"
        reasons.add("decision_flipped_under_stress")
    elif status in ("POINT_PASS", "BOX_PASS"):
        validation = _record(report.get("validation"))
        review_codes = {issue.get("code") for issue in validation.get("issues", [])
                        if isinstance(issue, dict) and issue.get("severity") == "REVIEW"}
        if _record(report.get("calibration")).get("present") is False:
            review_codes.add("calibration_missing")
        if review_codes:
            status = "MODEL_REVIEW"
            reasons.update(review_codes)

    engineering = _record(report.get("engineering_audit"))
    return (audit.get("overall_status") == status and reasons.issubset(recorded)
            and _THERMAL_VERDICT_REASONS.intersection(recorded) == _THERMAL_VERDICT_REASONS.intersection(reasons)
            and engineering.get("legacy_status", status) == status)


def _verified_equilibrium_margin(report, temp, limit_unavailable):
    """分别返回精确裕量、分级来源和确定的证据冲突。"""
    precision = _record(temp.get("winding_precision"))
    phases = [(name, _record(precision.get(name)),
               _record(_record(report.get("verdict_" + verdict)).get("winding_precision")))
              for name, verdict in (("point", "point"), ("interval", "box"))]
    box_solve = _record(report.get("box_coupling"))
    engineering = _record(report.get("engineering_audit"))
    branches = [name for name, record, mirror in phases if "equilibrium" in record or "equilibrium" in mirror]
    invalid = (None, INVALID_THERMAL_EQUILIBRIUM, INVALID_THERMAL_EQUILIBRIUM)
    for block in ("verdict_point", "verdict_box", "audit"):
        reasons = _record(report.get(block)).get("reasons")
        if isinstance(reasons, (list, tuple)) and "equilibrium_evidence_invalid" in reasons:
            return invalid
    if ("equilibrium_check" in box_solve and "interval" not in branches
            or "rotor_equilibrium" in _record(report.get("verdict_point")) and "point" not in branches):
        return invalid
    known, coverage = recorded_winding_equilibrium(engineering)
    if not (known or branches):
        return None, None, None
    if coverage is None or not _same_input(engineering["thermal_equilibrium"], {"version": 1, "branches": branches}):
        return invalid
    winding = engineering["thermal_interval_coverage"]["winding"]
    if not _same_input(winding.get("corrected_point_C"), temp.get("winding_corrected_C")):
        return invalid
    try:
        from .plugin_thermal import _three_node_model, has_intervals, to_boxcas, to_cas, uses_three_node
        from .precision import thermal_equilibrium
        from .thermal import judge_box

        case = _equilibrium_case(report)
        if case is None or _record(report.get("coupling")).get("status") != "CONVERGED":
            return invalid
        three = uses_three_node(case)
        if _record(report.get("model")).get("nodes") != (3 if three else 2):
            return invalid
        delta_cal = float(case.calibration["delta_cal_K"])
        delta = shortest_fraction(delta_cal)
        if three:
            point, rotor_limit_source = _three_node_model(case)
            rotor_limit_param = case.params.get("Tr_max")
            if (rotor_limit_param is not None and rotor_limit_source == "limits.Tr_max"
                    and rotor_limit_param.value != point.Tr_max):
                return invalid
        else:
            point = to_cas(case)
            rotor_limit_source = None
            if "rotor_equilibrium" in _record(report.get("verdict_point")):
                return invalid
        peddy = point.Peddy if three else 0
        tw = thermal_equilibrium(rws=point.Rws, rsa=point.Rsa, pcu=point.P0, pfe=point.Pfe,
                                 ta=point.Ta, tref=point.Tref, alpha=point.alpha,
                                 peddy=peddy, rrs=point.Rrs if three else None)
        selected = (None, None, None)
        limited = False
        box_status, box_reasons = None, ()
        limit = shortest_fraction(point.Tw_max)
        for name, record, mirror in phases:
            if name == "point":
                if "equilibrium" not in record and "equilibrium" not in mirror:
                    if (not _same_input(record, mirror)
                            or not _iteration_record_matches(temp, record, name, box_solve)
                            or not _legacy_point_of_exact_box_matches(
                                report, point, rotor_limit_source, record, delta_cal, limit_unavailable)):
                        return invalid
                    limited = tw is not None
                    continue
                source = "three_node_solver" if three else "point_solver"
                valid, margin = _point_equilibrium_matches(
                    record, tw[0] if tw is not None else None, limit, delta, limit_unavailable)
                grade_source = "point_equilibrium"
            else:
                verdict = _record(report.get("verdict_box"))
                if not has_intervals(case):
                    if record or mirror or verdict or box_solve or temp.get("winding_corrected_interval_C") is not None:
                        return invalid
                    continue
                if box_solve.get("status") != "CONVERGED":
                    box_status, reason = box_solve.get("status"), box_solve.get("reason")
                    if (record or mirror or temp.get("winding_corrected_interval_C") is not None
                            or box_status not in ("MODEL_REVIEW", "COUPLING_FAILED")
                            or not isinstance(reason, str) or not reason
                            or not _same_input(box_solve, verdict)
                            or winding.get("box_status") != box_status or winding.get("box_reason") != reason):
                        return invalid
                    box_reasons = (reason,)
                    continue
                source, grade_source = "box_corner_solvers", "box_equilibrium"
                expected = judge_box(box_solve, to_boxcas(case, peddy), delta_cal)
                checked = expected["winding_precision"]
                if not _verdict_matches(verdict, expected):
                    return invalid
                for key, value in (("corrected_interval_C", expected["Tw_corrected"]),
                                   ("raw_interval_C", checked["uncorrected_C"]),
                                   ("compared_interval_C", checked["corrected_C"])):
                    if key in winding and not _same_input(winding[key], value):
                        return invalid
                box_status, box_reasons = expected["status"], expected["reasons"]
                valid = _winding_precision_matches(record, checked, limit_unavailable)
                if "equilibrium" not in checked:
                    # 没有申报箱定点且旧区间各副本一致。分级仍不回落到点或迭代裕量。
                    if not valid or not _same_input(record, mirror) or "interval" in branches:
                        return invalid
                    limited = True
                    continue
                margin = Fraction(checked["equilibrium"]["margin_exact_K"])
            if (not valid or not _same_input(record, mirror) or record.get("source") != source
                    or not _same_input(winding[f"corrected_{name}_exact_C"], record["equilibrium"]["corrected_exact_C"])
                    or not _finite_source_value(record.get("limit_C")) or shortest_fraction(record["limit_C"]) != limit
                    or not _finite_source_value(record.get("delta_cal_K"))
                    or shortest_fraction(record["delta_cal_K"]) != delta
                    or not _iteration_record_matches(temp, record, name, box_solve)):
                return invalid
            if name == "point" and not _point_verdict_matches(
                    report, point, rotor_limit_source, tw, delta, temp["winding_corrected_C"]):
                return invalid
            selected = margin, grade_source, None
        if not _thermal_status_matches(report, box_status, box_reasons):
            return invalid
        return (None, INVALID_THERMAL_EQUILIBRIUM, None) if limited else selected
    except (ArithmeticError, AttributeError, ImportError, KeyError, TypeError, ValueError):
        return invalid


def read_thermal_receipt(report) -> ThermalReceipt:
    """从内存报告读取分级裕量和冲突信号，沿用原报告的点与箱优先级。"""
    report = _record(report)
    temp = _record(report.get("temperature"))
    disabled_source = _winding_limit_source(report, temp)
    exact, source, warning = _verified_equilibrium_margin(report, temp, disabled_source is not None)
    if warning is None and _iteration_mirror_conflict(report, temp):
        warning = INVALID_THERMAL_EQUILIBRIUM
    if source is None:
        margin, source, raw = _legacy_margin(report, temp)
        if source == INVALID_THERMAL_EQUILIBRIUM or (warning is None and _legacy_rotor_limit_conflict(report)):
            warning = INVALID_THERMAL_EQUILIBRIUM
    else:
        margin = finite_float_projection(exact) if exact is not None else None
        raw = exact is not None
    if disabled_source is not None:
        return ThermalReceipt(None, disabled_source, False, None, warning)
    return ThermalReceipt(margin, source, raw, exact, warning)


def _legacy_rotor_limit_conflict(report):
    """只有已确认的三节点及可回查原申报可用于核对旧限值。"""
    engineering = _record(report.get("engineering_audit"))
    model = _record(report.get("model"))
    if "thermal_equilibrium" in engineering or model.get("nodes") != 3:
        return False
    saved_source, saved_limit = model.get("Tr_max_source"), model.get("Tr_max_C")
    if (saved_source is None and saved_limit is None) or not _record(engineering.get("original_input")):
        return False
    try:
        from .plugin_thermal import _three_node_model, uses_three_node

        case = _equilibrium_case(report)
        if case is None or not uses_three_node(case):
            return False
        point, source = _three_node_model(case)
    except (ArithmeticError, AttributeError, ImportError, KeyError, TypeError, ValueError):
        # 旧档缺失有效原申报时，单凭显示值不能确认限值来源矛盾。
        return False
    return (saved_source is not None and saved_source != source
            or saved_limit is not None and _legacy_number(saved_limit) != point.Tr_max)


def thermal_receipt_warning(report) -> Optional[str]:
    """只提示确定的证据矛盾或明确声明的缺损。"""
    return read_thermal_receipt(report).warning


def thermal_receipt_conflict(report) -> Optional[str]:
    """兼容原分级入口，保留其区分裕量失效和口径停用的方式。"""
    return INVALID_THERMAL_EQUILIBRIUM if read_thermal_receipt(report).source == INVALID_THERMAL_EQUILIBRIUM else None

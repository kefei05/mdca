"""披露热插件实际核对的区间和固定点。"""

from collections.abc import Mapping
from fractions import Fraction
from math import isfinite
import re

from .precision import shortest_fraction


# 旧的六轴箱只求绕组上下界。
WINDING_AXES = ("Rws", "Rsa", "Pcu", "Pfe", "Ta", "alpha")
_SCALING_AXES = ("Rws", "Rsa", "Rrs")
UNCOVERED_REASON = "thermal_interval_uncovered"
NODE_COVERAGE_VERSION = 1
EQUILIBRIUM_COMPARISON = "thermal_equilibrium_v1"
_EXACT_WINDING_FIELDS = {"comparison_basis", "corrected_point_exact_C", "corrected_interval_exact_C"}
_FRACTION_TEXT = re.compile(r"(?:0|-?[1-9][0-9]*(?:/(?:[2-9]|[1-9][0-9]+))?)")


def _number(value):
    try:
        return value if type(value) in (int, float) and isfinite(value) else None
    except OverflowError:
        return None


def _endpoints(value):
    if isinstance(value, (tuple, list)) and len(value) == 2:
        ends = [_number(v) for v in value]
        if None not in ends:
            return ends
    return None


def _bounds(value):
    ends = _endpoints(value)
    return ends if ends is not None and ends[0] <= ends[1] else None


def _canonical_fraction(value):
    """只接受本次定点写出的规范有理数文本。"""
    if not isinstance(value, str) or len(value) > 4096 or _FRACTION_TEXT.fullmatch(value) is None:
        return None
    try:
        exact = Fraction(value)
        return exact if str(exact) == value else None
    except (ValueError, ZeroDivisionError):
        return None


def _exact_bounds(value):
    if isinstance(value, list) and len(value) == 2:
        lo, hi = map(_canonical_fraction, value)
        if lo is not None and hi is not None and lo <= hi:
            return lo, hi
    return None


def _solver_equilibrium(precision, verdict, branch):
    """取本次求解回执及判定副本共同留档的校正值。"""
    record = precision.get(branch)
    if not isinstance(record, dict) or record != verdict.get("winding_precision"):
        return None
    equilibrium = record.get("equilibrium")
    if not isinstance(equilibrium, dict) or type(equilibrium.get("version")) is not int or equilibrium["version"] != 1:
        return None
    corrected = equilibrium.get("corrected_exact_C")
    parse = _exact_bounds if branch == "interval" else _canonical_fraction
    return corrected if parse(corrected) is not None else None


def recorded_winding_equilibrium(result):
    """返回是否留下定点声明及其经结构核对的精确温度。"""
    scope = result.get("thermal_interval_coverage")
    winding = scope.get("winding") if isinstance(scope, dict) else None
    marked = "thermal_equilibrium" in result
    fields = winding.keys() & _EXACT_WINDING_FIELDS if isinstance(winding, dict) else set()
    if not (marked or fields):
        return False, None
    marker = result.get("thermal_equilibrium")
    if (fields != _EXACT_WINDING_FIELDS or winding["comparison_basis"] != EQUILIBRIUM_COMPARISON
            or winding.get("status") not in ("POINT_ONLY", "INTERVAL", "PARTIAL_INTERVAL")
            or not isinstance(marker, dict) or type(marker.get("version")) is not int):
        return True, None
    point_text = winding["corrected_point_exact_C"]
    interval_text = winding["corrected_interval_exact_C"]
    point = _canonical_fraction(point_text)
    interval = _exact_bounds(interval_text)
    if (point is None and interval is None or point_text is not None and point is None
            or _number(winding.get("corrected_point_C")) is None
            or interval_text is not None and (interval is None or winding.get("status") == "POINT_ONLY"
                                              or winding.get("box_status") != "CONVERGED"
                                              or _bounds(winding.get("compared_interval_C")) is None)):
        return True, None
    branches = [name for name, value in (("point", point), ("interval", interval)) if value is not None]
    if marker != {"version": 1, "branches": branches}:
        return True, None
    return True, (point, interval)


def valid_pass_winding_equilibrium(result, limit):
    """新回执须支持通过时记录的点、箱比较方向。"""
    known, equilibrium = recorded_winding_equilibrium(result)
    if not known:
        return True
    if equilibrium is None or _number(limit) is None:
        return False
    point, interval = equilibrium
    exact_limit = shortest_fraction(limit)
    winding = result["thermal_interval_coverage"]["winding"]
    # 无定点的旧分支只核对已留存的比较值。点位只留三位展示，不能反推未舍入温度。
    point_ok = point <= exact_limit if point is not None else winding["corrected_point_C"] <= round(limit, 3)
    compared = _bounds(winding.get("compared_interval_C"))
    upper = interval[1] if interval is not None else shortest_fraction(compared[1]) if compared else None
    return point_ok and (upper is None or upper <= exact_limit)


def _same_point(interval, point):
    return interval is not None and interval[0] == interval[1] == point


def _always_zero(params, invalid, field):
    param = params.get(field)
    return (param is not None and field not in invalid and param.value == 0
            and (param.interval is None or _same_point(_bounds(param.interval), 0)))


def _affects(field, three, feedback, *, node_coverage=False, copper=True):
    if field in WINDING_AXES or (field == "Tref" and feedback):
        if node_coverage and not copper and field in ("Rws", "alpha"):
            return []
        # Tr = Ta + Rsa · (Pcu_hot + Pfe + Peddy) + Rrs · Peddy。
        # Rws 通过温修后的铜损影响 Tr，恒无反馈时仅影响绕组。
        if node_coverage and three and (field != "Rws" or feedback):
            return ["Tw", "Tr"]
        return ["Tw"]
    if field == "Peddy":
        return ["Tw", "Tr"] if three else ["Tw"]
    if field == "Rrs" and three:
        return ["Tr"]
    return []


def _outside_reason(key, node_coverage):
    if node_coverage and key in ("Rws", "alpha"):
        return "no_copper_loss"
    return {"Rrs": "rotor_not_used", "Tref": "no_temperature_feedback"}.get(key, "outside_temperature_model")


def _fixed_reason(key, endpoints, point):
    if key == "Peddy" and min(endpoints[0], point) <= 0 < max(endpoints[1], point):
        return "peddy_crosses_zero_branch"
    if endpoints[0] == endpoints[1] and endpoints[0] != point:
        return "fixed_at_different_point"
    return "rotor_point_only" if key == "Rrs" else "fixed_at_nominal"


def build_thermal_interval_coverage(report, original_input, params, scaling_fields, invalid,
                                    calibration_rejected, plugin_failure, fixed):
    """输入区间与实际求解证据逐轴对比，保留旧温度输出。"""
    if "thermal" not in report["plugins"]["active"]:
        return {"node_coverage_version": NODE_COVERAGE_VERSION,
                "status": "NOT_ENABLED", "reason": "thermal_disabled", "axes": {},
                "expanded_axes": [], "uncovered_axes": [], "fixed_values": {},
                "winding": {"status": "NOT_EVALUATED"}, "rotor": {"status": "NOT_EVALUATED"}}

    temperature = report.get("temperature") or {}
    box = report.get("box_coupling") or {}
    coupling = report.get("coupling") or {}
    model = report.get("model") or {}
    temperature_point = _number(temperature.get("winding_corrected_C"))
    rotor_point = _number(temperature.get("rotor_point_C"))
    box_bounds = _bounds(temperature.get("winding_corrected_interval_C"))
    raw_bounds = _bounds([box.get("Tw_lo_raw"), box.get("Tw_hi_raw")])
    precision = temperature.get("winding_precision") or {}
    compared_bounds = _bounds((precision.get("interval") or {}).get("corrected_C"))
    if box.get("status") != "CONVERGED" or raw_bounds is None or compared_bounds is None:
        box_bounds = raw_bounds = compared_bounds = None
    peddy = params.get("Peddy")
    three = (model.get("nodes") == 3 if model else
             bool(peddy and "Peddy" not in invalid and peddy.value > 0))
    if calibration_rejected:
        run_reason = "calibration_rejected"
    elif coupling.get("status") == "NOT_RUN":
        run_reason = plugin_failure if plugin_failure in ("scaling_failed", "scaling_invalid_output") else coupling.get("reason")
    elif coupling.get("status") != "CONVERGED":
        run_reason = "point_solver_no_solution"
    else:
        run_reason = None

    copper = not _always_zero(params, invalid, "Pcu")
    feedback = copper and not _always_zero(params, invalid, "alpha")
    axes, expanded, uncovered = {}, [], []
    original = original_input.get("params")
    original = original if isinstance(original, Mapping) else {}
    for key in sorted(set(original) | set(params)):
        declared = original.get(key)
        declared_range = declared.get("interval") if isinstance(declared, Mapping) else None
        param = params.get(key)
        if not key.isidentifier() or (declared_range is None and (param is None or param.interval is None)):
            continue
        declared_interval = _endpoints(declared_range)
        effective_interval = _bounds(param.interval) if param and key not in invalid else None
        point = _number(param.value) if param and key not in invalid else None
        used_point = _number(fixed.get(key))
        temperatures = _affects(key, three, feedback, node_coverage=True, copper=copper)
        source = "scaling" if key in scaling_fields else "declared"
        row = {"declared_interval": declared_interval, "effective_interval": effective_interval,
               "source": source, "temperatures": temperatures, "fixed_value": used_point,
               "covered_temperatures": [], "uncovered_temperatures": []}
        if key in invalid:
            row.update(status="REJECTED", reason="input_rejected", rejections=sorted(invalid[key]))
        elif effective_interval is None:
            status = "SUPERSEDED" if source == "scaling" and param.interval is None else "REJECTED"
            row.update(status=status, reason="scaling_replaced_interval" if status == "SUPERSEDED" else "invalid_interval")
        elif not temperatures:
            row.update(status="NOT_APPLICABLE", reason=_outside_reason(key, node_coverage=True))
        elif _same_point(effective_interval, point):
            row.update(status="POINT", reason="same_as_nominal")
        elif run_reason:
            row.update(status="NOT_EVALUATED", reason=run_reason)
        elif key in WINDING_AXES and box_bounds is not None:
            missing_nodes = [node for node in temperatures if node != "Tw"]
            row.update(status="PARTIAL" if missing_nodes else "EXPANDED",
                       reason="rotor_point_only" if missing_nodes else "winding_box_axis",
                       fixed_value=None, covered_temperatures=["Tw"], uncovered_temperatures=missing_nodes)
        else:
            reason = ("box_solver_no_bounds" if key in WINDING_AXES else
                      _fixed_reason(key, effective_interval, point))
            row.update(status="UNCOVERED", reason=reason, uncovered_temperatures=temperatures)
        if row["covered_temperatures"]:
            expanded.append(key)
        if row["uncovered_temperatures"]:
            uncovered.append(key)
        axes[key] = row

    status = ("NOT_EVALUATED" if run_reason else "INCOMPLETE" if uncovered
              else "COVERED" if box_bounds is not None else "POINT_ONLY")
    winding_gap = any("Tw" in axes[key]["uncovered_temperatures"] for key in uncovered)
    winding_status = ("PARTIAL_INTERVAL" if winding_gap else "INTERVAL") if box_bounds else (
        "POINT_ONLY" if temperature_point is not None else "NOT_EVALUATED")
    rotor_status = "POINT_ONLY" if rotor_point is not None else (
        "NOT_APPLICABLE" if model.get("nodes") == 2 else "NOT_EVALUATED")
    exact_winding = {}
    if run_reason is None and temperature_point is not None:
        point = _solver_equilibrium(precision, report.get("verdict_point") or {}, "point")
        interval = (_solver_equilibrium(precision, report.get("verdict_box") or {}, "interval")
                    if box_bounds is not None else None)
        if point is not None or interval is not None:
            exact_winding = {"comparison_basis": EQUILIBRIUM_COMPARISON, "corrected_point_exact_C": point,
                             "corrected_interval_exact_C": interval.copy() if interval is not None else None}
    return {
        "node_coverage_version": NODE_COVERAGE_VERSION,
        "status": status, "reason": run_reason or (UNCOVERED_REASON if uncovered else None),
        "axes": axes, "expanded_axes": expanded, "uncovered_axes": uncovered,
        "fixed_values": {key: value for key, value in fixed.items() if key not in expanded},
        "winding": {"status": winding_status, "corrected_point_C": temperature_point,
                    "corrected_interval_C": box_bounds, "raw_interval_C": raw_bounds,
                    "compared_interval_C": compared_bounds, "box_status": box.get("status"),
                    "box_reason": box.get("reason"), **exact_winding},
        "rotor": {"status": rotor_status, "point_C": rotor_point},
    }



def _axis_names(names):
    if isinstance(names, list) and all(isinstance(name, str) and name.isidentifier() for name in names):
        unique = set(names)
        if len(unique) == len(names):
            return unique
    return None


def _valid_pass_winding(winding, covered, legacy_status, calibration):
    ranges = ("corrected_interval_C", "raw_interval_C", "compared_interval_C")
    if (winding.get("status") != ("INTERVAL" if covered else "POINT_ONLY")
            or _number(winding.get("corrected_point_C")) is None
            or not {*ranges, "box_status", "box_reason"} <= winding.keys()
            or winding["box_reason"] is not None):
        return False
    if not covered:
        return legacy_status == "POINT_PASS" and all(winding[key] is None for key in (*ranges, "box_status"))
    display, raw, compared = (_bounds(winding[key]) for key in ranges)
    delta = calibration.get("delta_cal_K") if isinstance(calibration, Mapping) else None
    delta = 0 if delta is None else _number(delta)
    # 同一组上下角先加校正量，再从比较量生成三位小数展示。
    return (winding["box_status"] == "CONVERGED" and None not in (display, raw, compared)
            and delta is not None and compared == [value + delta for value in raw]
            and display == [round(value, 3) for value in compared])


def _valid_pass_axis(key, row, declared, scaled, fixed, temperatures, node_coverage):
    declared = declared if isinstance(declared, Mapping) else {}
    declared_range = _bounds(declared.get("interval"))
    data = {"status", "reason", "source", "temperatures", "declared_interval", "effective_interval", "fixed_value"}
    if not isinstance(row, dict) or not data <= row.keys() or row["temperatures"] != temperatures:
        return False
    recorded_range = row["declared_interval"]
    if recorded_range != declared_range or (recorded_range is not None and _bounds(recorded_range) is None):
        return False
    effective = _bounds(row["effective_interval"])
    source = row["source"]
    if source == "declared":
        if declared_range is None or effective != declared_range:
            return False
        nominal = _number(declared.get("value"))
    elif source == "scaling" and scaled and key in _SCALING_AXES:
        nominal = fixed
    else:
        return False
    recorded_fixed = row["fixed_value"]
    if recorded_fixed != fixed or (fixed is not None and (_number(recorded_fixed) is None or fixed != nominal)):
        return False
    status = row["status"]
    if node_coverage:
        covered = ["Tw"] if status == "EXPANDED" else []
        if row.get("covered_temperatures") != covered or row.get("uncovered_temperatures") != []:
            return False
        if status == "EXPANDED" and temperatures != covered:
            return False
    elif "covered_temperatures" in row or "uncovered_temperatures" in row:
        return False
    if effective is None:
        return (source == "scaling" and declared_range is not None and row["effective_interval"] is None
                and status == "SUPERSEDED" and row["reason"] == "scaling_replaced_interval")
    if not temperatures:
        return status == "NOT_APPLICABLE" and row["reason"] == _outside_reason(key, node_coverage)
    if _same_point(effective, nominal):
        return status == "POINT" and row["reason"] == "same_as_nominal" and fixed is not None
    return (key in WINDING_AXES and status == "EXPANDED"
            and row["reason"] == "winding_box_axis" and fixed is None)


def valid_pass_interval_evidence(scope, original, legacy_status):
    """核对现行区间证据内部及原申报的一致性，供人读报告判断可信度。"""
    if not isinstance(scope, dict) or not isinstance(original, Mapping):
        return False
    axes, fixed, winding, rotor = (scope.get(key) for key in ("axes", "fixed_values", "winding", "rotor"))
    if not all(isinstance(item, dict) for item in (axes, fixed, winding, rotor)):
        return False
    node_coverage = "node_coverage_version" in scope
    if node_coverage and (type(scope["node_coverage_version"]) is not int
                          or scope["node_coverage_version"] != NODE_COVERAGE_VERSION):
        return False
    expanded = _axis_names(scope.get("expanded_axes"))
    if expanded is None or _axis_names(scope.get("uncovered_axes")) != set():
        return False
    status = scope.get("status")
    if status == "NOT_ENABLED":
        return (legacy_status == "AUDIT_PASS" and scope.get("reason") == "thermal_disabled"
                and not (axes or fixed or expanded)
                and winding == rotor == {"status": "NOT_EVALUATED"})
    if (status not in ("COVERED", "POINT_ONLY") or legacy_status not in ("POINT_PASS", "BOX_PASS")
            or "reason" not in scope or scope["reason"] is not None):
        return False

    covered = status == "COVERED"
    if not _valid_pass_winding(winding, covered, legacy_status, original.get("calibration")):
        return False
    three = rotor.get("status") == "POINT_ONLY"
    rotor_valid = ("point_C" in rotor and (_number(rotor["point_C"]) is not None if three else
                   rotor.get("status") == "NOT_APPLICABLE" and rotor["point_C"] is None))
    if not rotor_valid or not expanded <= set(WINDING_AXES):
        return False
    fixed_names = set((*WINDING_AXES, "Tref", "Peddy", *(("Rrs",) if three else ()))) - expanded
    if fixed.keys() != fixed_names or any(_number(value) is None for value in fixed.values()):
        return False

    params = original.get("params")
    if not isinstance(params, Mapping) or not all(isinstance(key, str) and key.isidentifier() for key in axes):
        return False
    declared_axes = {key for key, param in params.items() if isinstance(key, str) and key.isidentifier()
                     and isinstance(param, Mapping) and param.get("interval") is not None}
    if not declared_axes <= axes.keys() or three != (fixed["Peddy"] > 0):
        return False
    scaling = original.get("scaling")
    scaled = isinstance(scaling, Mapping) and bool(scaling)
    zero_drivers = {key for key in ("Pcu", "alpha") if fixed.get(key) == 0
                    and (key not in axes or isinstance(axes[key], dict)
                         and _same_point(_bounds(axes[key].get("effective_interval")), 0))}
    copper, feedback = "Pcu" not in zero_drivers, not zero_drivers
    for key, row in axes.items():
        temperatures = _affects(key, three, feedback, node_coverage=node_coverage, copper=copper)
        if not _valid_pass_axis(key, row, params.get(key), scaled, fixed.get(key), temperatures, node_coverage):
            return False
    actual_expanded = {key for key, row in axes.items() if row["status"] == "EXPANDED"}
    box_axis_states = ("POINT", "EXPANDED", "NOT_APPLICABLE") if node_coverage else ("POINT", "EXPANDED")
    used_box = any(key in WINDING_AXES and row["status"] in box_axis_states for key, row in axes.items())
    return expanded == actual_expanded and covered == used_box

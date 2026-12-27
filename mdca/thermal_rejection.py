"""按已声明的热表核对明列的表面及轴向散热项。"""
from decimal import Context, ROUND_HALF_EVEN, localcontext

from .em_compare import _decimal_text
from .em_heat_trace import _AMBIGUOUS_RESULT_TABLE, _ambiguous_table_fields, _multiple_section_instances, _side


_SURFACES = {
    "stator_lamination": "定子叠片",
    "front_overhang": "前端盖悬垂",
    "rear_overhang": "后端盖悬垂",
    "front_endcap": "前端盖",
    "rear_endcap": "后端盖",
}
_SURFACE_LABELS = {
    f"{location}_{mechanism}": f"耗散 - {label} [{suffix}]"
    for location, label in _SURFACES.items()
    for mechanism, suffix in (("convection", "对流"), ("radiation", "辐射"))
}
_FLANGE_LABELS = {
    "flange_convection": "Dissipation - Flange Plate [Con]",
    "flange_radiation": "Dissipation - Flange Plate [Rad]",
}
_SHAFT_LABELS = {"shaft_front": "轴[前]->环境", "shaft_rear": "轴[后]->环境"}
_FIELDS = {
    "environment_total": ("损耗", "环境总散热", "Watts", False),
    **{key: ("损耗", label, "Watts", False) for key, label in (_SURFACE_LABELS | _FLANGE_LABELS).items()},
    **{key: ("端部", label, "Watts", False) for key, label in _SHAFT_LABELS.items()},
}
_FLANGE = tuple(_FLANGE_LABELS)
_SURFACE = (*_SURFACE_LABELS, *_FLANGE)
_SHAFT = tuple(_SHAFT_LABELS)
_FOURTEEN = _SURFACE + _SHAFT
_BALANCES = {
    "flange_two_terms": (_FLANGE, ()),
    "surface_twelve_terms": (_SURFACE, ()),
    "shaft_two_terms": (_SHAFT, ()),
    "fourteen_terms": (_FOURTEEN, ()),
    "fourteen_terms_minus_environment_total": (_FOURTEEN, ("environment_total",)),
}
# 容纳已接纳的有限原始十进制，包括指数跨度较大的记录，且独立于调用方的设置。
_CONTEXT = Context(prec=1024, rounding=ROUND_HALF_EVEN, Emin=-999999, Emax=999999, clamp=0, traps=[])


def _field_paths(names):
    return [f"thermal.fields.{name}" for name in names]


def _account(thermal, values, addends, subtrahends):
    dependencies = addends + subtrahends
    unavailable = [name for name in dependencies if values.get(name) is None]
    # 核对同名分区的物理起始行；被拒收的数值也保留其分区归属。
    conflicting_sections = [
        section for section in ("损耗", "端部")
        if _multiple_section_instances(thermal["fields"], (name for name in dependencies if _FIELDS[name][0] == section))
    ]
    reasons = []
    if not thermal["ready"]:
        reasons.append("thermal_source_unconfirmed")
    if unavailable:
        reasons.append("thermal_dependency_unavailable")
    if conflicting_sections:
        reasons.append("thermal_section_instance_mismatch")
    if not _ambiguous_table_fields(thermal["fields"]).isdisjoint(dependencies):
        reasons.append(_AMBIGUOUS_RESULT_TABLE)
    result = None
    if not reasons:
        result = sum(values[name] for name in addends) - sum(values[name] for name in subtrahends)
    return {
        "status": "computed" if result is not None else "unavailable",
        "unit": "W", "value_W": _decimal_text(result),
        "source_status": "declared_only" if thermal["ready"] else "unconfirmed",
        "addends": _field_paths(addends), "subtrahends": _field_paths(subtrahends),
        "unavailable_fields": _field_paths(unavailable),
        "conflicting_sections": conflicting_sections, "reasons": reasons,
    }


def trace_thermal_rejection(thermal_request):
    """按现有 SteadyState 请求核对指定分项，数值按原符号用十进制相加。

    12 项表面和已包含两项法兰。14 项和只在其基础上加入两项轴向散热。
    环境总散热仅作为残差的独立减数。
    """
    thermal, values = _side(thermal_request, "SteadyState", _FIELDS)
    with localcontext(_CONTEXT):
        balances = {name: _account(thermal, values, addends, subtrahends)
                    for name, (addends, subtrahends) in _BALANCES.items()}
    return {
        "thermal": thermal, "balances": balances,
        "scope": {"basis": "selected_exported_terms", "all_rejection_paths_established": False,
                  "cross_domain_binding_checked": False, "convergence_assessed": False},
    }

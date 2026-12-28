"""基于已核验的热审归档比较明确选择的工程方案。"""

from collections import defaultdict
from itertools import chain, combinations
from math import fsum, isfinite
import re
from unicodedata import normalize

from .audit_core import _norm_unit, finite_number
from .audit_result import (THERMAL_INPUT_UNITS, THERMAL_REQUIRED, WINDING_LIMIT_BASIS_REASON,
                           declared_winding_limit_conflict, winding_limit_comparison_evidence,
                           report_winding_limit_unavailable)
from .comparison_resistance import (
    I2_RWS_FINDING, i2_finding_codes, i2_rws_missing_check_finding, i2_rws_resolution_reason,
)
from .execution_archive import unavailable_archive_structure
from .motorcad_mapping import _has_declared_value
from .palette import MIX_BLOCKING
from .schema import COMPARISON_CONDITIONS as _CONDITIONS
from .schema import COMPARISON_NUMBER_FIELDS, PALETTE_ENUMS, REPORTED_UNITS, TEMP_TYPES


_I1, _I2 = THERMAL_REQUIRED
_SCORE_METRICS = {"margin_K", "abs_residual_K"}
_METRIC_UNITS = {"tw_C": "C", "model_C": "C", "limit_C": "C", "residual_K": "K",
                 "Pcu_W": "W", "margin_K": "K", "abs_residual_K": "K"}
_UNITS = {"Pcu": "W", "Pfe": "W", "Ta": "C", "Peddy": "W", "Tref": "C", "alpha": "1/K",
          "Rws": "K/W", "Rsa": "K/W", "Rrs": "K/W", "n_rpm": "rpm", "T_out": "N.m",
          "I_rms": "A", "I_peak": "A",
          "Tw": "C", "Ts": "C", "Tr": "C", "Tw_unc": "K", "Tr_unc": "K",
          "Tw_uncertainty": "K", "Tr_uncertainty": "K"}
_BASIS_TAGS = (set(MIX_BLOCKING) - {"turns", "load_case", "temp_basis"}) | {"method"}
_DRAFT_FIELDS = {f"params.{key}": _UNITS[key] for key in
                 ("Pcu", "Pfe", "Ta", "Peddy", "Tref", "alpha", "Rws", "Rsa")}
_DRAFT_FIELDS.update({"reported.Tw": "C", "reported.Ts": "C", "reported.Tr": "C", "limits.Tw_max": "C"})
_LEVEL = {"EXECUTED": 2, "PARTIAL": 1}
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
_EVIDENCE_ID = re.compile(r"[\w.-][\w .#-]{0,127}")
_PRIVATE_REFERENCE = re.compile(r"(?:[a-z][a-z0-9+.-]*://|[a-z]:[\\/]|\\\\|(?:^|\s)/(?!/))", re.I)
_POSIX_REFERENCE = re.compile(r"""(?:^|[\s'"(\[<{（【：:=])/{1,2}[^\s/]""")
_UNCONFIRMED_TEXT = {"pending", "not sure", "to be confirmed"}
_POINT_IDS = ("id", "point_id", "operating_point_id")
_COOLING = ("cooling", "cooling_boundary", "cooling_type")
_STEADY = ("steady", "steady_state")


def _record(value):
    return value if isinstance(value, dict) else {}


def _number(value):
    if type(value) not in (int, float):
        return None
    try:
        return value if isfinite(value) else None
    except OverflowError:
        return None


def _reason(code, path=None):
    return {"code": code, **({"path": path} if path else {})}


def _text(value):
    if not _has_declared_value(value) or _CONTROL.search(value):
        return False
    normalized = normalize("NFKC", value)
    return (" ".join(normalized.casefold().split()).rstrip(" .。") not in _UNCONFIRMED_TEXT
            and not (_PRIVATE_REFERENCE.search(normalized) or _POSIX_REFERENCE.search(normalized)))


def _context(raw):
    value = None
    if (isinstance(raw, dict) and raw.keys() == {"speed_rpm", "torque_Nm", "cooling", "evidence", "steady"}
            and all(_number(raw[key]) is not None for key in ("speed_rpm", "torque_Nm"))
            and _text(raw["cooling"]) and _text(raw["evidence"])
            and _EVIDENCE_ID.fullmatch(raw["evidence"].strip()) and raw["steady"] is True):
        value = {**raw, "cooling": raw["cooling"].strip(), "evidence": raw["evidence"].strip()}
    status = "confirmed" if value else "missing" if raw is None else "invalid"
    return {"status": status, "value": value,
            "reasons": [] if value else [_reason("context_" + status, "/context")]}


def _scoring(raw):
    result = {"status": "not_requested", "version": None, "rules": [], "reasons": []}
    if raw is None:
        return result
    result["status"] = "invalid"
    if (not isinstance(raw, dict) or raw.keys() != {"version", "rules"} or not _text(raw["version"])
            or not isinstance(raw["rules"], list) or not 1 <= len(raw["rules"]) <= 2):
        result["reasons"] = [_reason("score_config_invalid", "/scoring")]
        return result
    result["version"] = raw["version"].strip()
    seen, rules = set(), []
    for index, rule in enumerate(raw["rules"]):
        path = f"/scoring/rules/{index}"
        if (not isinstance(rule, dict) or rule.keys() != {"metric", "direction", "low", "high", "weight"}
                or not isinstance(rule["metric"], str) or rule["metric"] not in _SCORE_METRICS
                or rule["metric"] in seen or rule["direction"] not in ("higher", "lower")
                or any(_number(rule[key]) is None for key in ("low", "high", "weight"))
                or not rule["low"] < rule["high"] or not 0 <= rule["weight"] <= 1):
            result["reasons"].append(_reason("score_rules_invalid", path))
            continue
        seen.add(rule["metric"])
        rules.append(rule)
    if not result["reasons"] and fsum(rule["weight"] for rule in rules) != 1:
        result["reasons"].append(_reason("score_rules_invalid", "/scoring/rules"))
    if not result["reasons"]:
        result.update(status="configured", rules=rules)
    return result


def _thermal_checks(report):
    result = {}
    for index, check in enumerate(_record(report.get("engineering_audit")).get("checks", [])):
        if check["check"] in THERMAL_REQUIRED:
            result[check["check"]] = check, f"/report/engineering_audit/checks/{index}"
    return result


def _raw_value(raw, unit):
    tagged = isinstance(raw, dict)
    value = raw.get("value") if tagged else raw
    number = float(value) if isinstance(value, str) and finite_number(value) else _number(value)
    return number, not tagged or _norm_unit(raw.get("unit")) == unit


def _declarations(document, sections, keys):
    for section in sections:
        values = document if section is None else _record(document.get(section))
        for key in keys:
            if values.get(key) is not None:
                path = "/input" + (f"/{section}" if section else "") + f"/{key}"
                yield path, values[key]


def _metric(name, value, path, *, source, reason=None, paths=(), defaults=(), raw=None):
    number = _number(value)
    return {"value": number, "unit": _METRIC_UNITS[name], "path": path,
            "basis": {"source": source, "paths": [{"path": item} for item in (paths or (path,))],
                      "defaults": list(defaults), **({"declared": raw} if raw is not None else {})},
            "reason": None if number is not None else reason or "metric_unavailable"}


def _declared_metric(name, document, sections, key, *, rejected=False):
    unit = _METRIC_UNITS[name]
    found = list(_declarations(document, sections, (key,)))
    default_path = f"/input/{sections[0]}/{key}"
    value, valid, raw = None, bool(found) and not rejected, None
    for path, datum in found:
        declared, correct_unit = _raw_value(datum, unit)
        if raw is None:
            raw = {"value": datum.get("value") if isinstance(datum, dict) else datum,
                   "unit": datum.get("unit") if isinstance(datum, dict) else unit}
            value = declared
        valid &= correct_unit and declared is not None and declared == value
    if name == "limit_C":
        valid &= value is not None and value > 0
    elif name == "Pcu_W":
        valid &= value is not None and value >= 0
    return _metric(name, value if valid else None, found[0][0] if found else default_path,
                   source="declared_input", paths=[path for path, _ in found],
                   reason="invalid_declaration" if found else "missing_declaration", raw=raw)


def _metrics(document, checks, basis, temperature_known, *, limit_unavailable=False):
    check, check_path = checks.get(_I1, ({}, "/report/engineering_audit/checks"))
    calculation_path = check_path + "/evidence/comparison"
    node = _record(_record(check.get("nodes")).get("Tw"))
    comparison = _record(_record(check.get("evidence")).get("comparison"))
    winding_executed = check.get("executed") is True and node.get("status") == "EXECUTED"
    rejected = set(check.get("rejected_fields", {})) | set(checks.get(_I2, ({}, None))[0].get("rejected_fields", {}))
    defaults = [row for row in basis or [] if row.get("check") == _I1 and row.get("source") == "default"]
    metrics = {
        "tw_C": _declared_metric("tw_C", document, ("reported", "_ai_reported", "params"), "Tw",
                                 rejected="Tw" in rejected),
        "limit_C": _declared_metric("limit_C", document, ("limits",), "Tw_max", rejected="Tw_max" in rejected),
        "Pcu_W": _declared_metric("Pcu_W", document, ("params",), "Pcu", rejected="Pcu" in rejected),
    }
    for name, report_key in (("model_C", "Tw_model_C"), ("residual_K", "Tw_residual_K")):
        metrics[name] = _metric(name, comparison.get(report_key) if winding_executed else None,
                                f"{calculation_path}/{report_key}", source="I1_comparison", defaults=defaults)
    limit, model, residual = (metrics[key]["value"] for key in ("limit_C", "model_C", "residual_K"))
    margin = limit - model if temperature_known and not limit_unavailable and None not in (limit, model) else None
    reason = (WINDING_LIMIT_BASIS_REASON if limit_unavailable else
              "node_basis_unavailable" if not temperature_known else None)
    metrics["margin_K"] = _metric("margin_K", margin, metrics["limit_C"]["path"], source="limit_minus_I1_model",
                                  paths=(metrics["limit_C"]["path"], metrics["model_C"]["path"]),
                                  defaults=defaults, reason=reason)
    metrics["abs_residual_K"] = _metric("abs_residual_K", abs(residual) if residual is not None else None,
                                        metrics["residual_K"]["path"], source="absolute_I1_residual", defaults=defaults)
    return metrics


def _point_records(document, point_id, issues):
    """识别已明确属于所选快照工况的单点和多点声明。"""
    points = []
    for path, value in _declarations(document, (None, "meta"), ("point_id", "operating_point_id", "operating_point")):
        if isinstance(value, dict) and path.endswith("/operating_point"):
            identifiers = [value[key] for key in _POINT_IDS if key in value]
            if not identifiers:
                issues.append(_reason("basis_unavailable", path))
            elif any(identifier != point_id for identifier in identifiers):
                issues.append(_reason("point_id_conflict", path))
            points.append((path, value))
        elif value != point_id:
            issues.append(_reason("point_id_conflict", path))

    for path, values in _declarations(document, (None, "meta"), ("operating_points",)):
        if values == []:
            continue
        named = [(f"{path}/{index}", row) for index, row in enumerate(values)
                 if isinstance(row, dict) and any(key in row for key in _POINT_IDS)] if isinstance(values, list) else []
        selected = [(row_path, row) for row_path, row in named if any(row.get(key) == point_id for key in _POINT_IDS)]
        if len(selected) == 1:
            selected_path, row = selected[0]
            if any(key in row and row[key] != point_id for key in _POINT_IDS):
                issues.append(_reason("point_id_conflict", selected_path))
            points.append((selected_path, row))
        else:
            issues.append(_reason("point_id_conflict" if named else "basis_unavailable", path))
    return points


def _case_basis(document, point_id, context):
    """核对报告输入中出现的现场声明，保留待跨案核对的工程口径。"""
    facts, issues, risks = defaultdict(dict), [], []
    if not document:
        return facts, issues, set(), risks

    def add(group, path, value):
        facts[group][path] = value

    def add_palette(field, path, palette):
        if palette.get("load_case") is not None:
            add("load_case_conflict", path + "/load_case", palette["load_case"])
        if palette.get("temp_basis") is not None:
            group = "node_conflict" if field in ("Tw", "Ts", "Tr", "Tw_max") else f"method_conflict:{field}:temp_basis"
            add(group, path + "/temp_basis", palette["temp_basis"])
        for tag in sorted(_BASIS_TAGS & palette.keys()):
            value = palette[tag]
            if value is None:
                continue
            if tag == "method" and value not in PALETTE_ENUMS["method"]:
                issues.append(_reason("basis_unavailable", path + "/method"))
            else:
                add(f"method_conflict:{field}:{tag}", path + f"/{tag}", value)
        if palette.get("verified") is False:
            risks.append(_reason("unverified_input", path + "/verified"))
        if palette.get("convergence") == "not_converged":
            risks.append(_reason("input_not_converged", path + "/convergence"))

    def add_quality(path, raw):
        if "verified" in raw and raw["verified"] is not True:
            risks.append(_reason("unverified_input", path + "/verified"))

    temperature_type = _record(document.get("limits")).get("temperature_type")
    node_path = "/input/limits/temperature_type"
    if temperature_type not in TEMP_TYPES:
        issues.append(_reason("basis_unavailable", node_path))
    else:
        add("node_conflict", node_path, temperature_type)
    limit = _record(document.get("limits")).get("Tw_max")
    if not _raw_value(limit, "C")[1]:
        issues.append(_reason("unit_conflict", "/input/limits/Tw_max"))
    add_quality("/input/limits/Tw_max", _record(limit))
    add_palette("Tw_max", "/input/limits/Tw_max/palette", _record(_record(limit).get("palette")))

    draft = _record(document.get("audit_draft"))
    if "audit_draft" in document:
        draft_point = _record(draft.get("identity")).get("point_id")
        identity_path = "/input/audit_draft/identity/point_id"
        if not _text(draft_point):
            issues.append(_reason("basis_unavailable", identity_path))
        elif draft_point != point_id:
            issues.append(_reason("point_id_conflict", identity_path))

    points = _point_records(document, point_id, issues)
    supported = COMPARISON_NUMBER_FIELDS | set(_POINT_IDS + _COOLING + _STEADY + (
        "load_case", "temperature_type", "Tw", "Ts", "Tr", "Pcu", "Pfe", "Peddy", "Ptot", "P_kW", "R", "x",
        "Tw_calc", "Tw_exp", "domain",
    ))
    for path, point in points:
        if point.keys() - supported:
            issues.append(_reason("basis_unavailable", path))

    def declared(keys, *, include_params=False):
        sections = (None, "meta", "params") if include_params else (None, "meta")
        yield from _declarations(document, sections, keys)
        for path, point in points:
            for key in keys:
                if key in point:
                    yield f"{path}/{key}", point[key]

    for aliases, field, code, unit in _CONDITIONS:
        for path, raw in declared(aliases, include_params=True):
            value, correct_unit = _raw_value(raw, unit)
            if not correct_unit:
                issues.append(_reason("unit_conflict", path))
            elif value is None or field and context and value != context[field]:
                issues.append(_reason(code.split(":")[0], path))
            else:
                add(code, path, value)

    for path, raw in declared(_COOLING):
        if not _text(raw) or context and raw.strip() != context["cooling"]:
            issues.append(_reason("cooling_conflict", path))
        else:
            add("cooling_conflict", path, raw.strip())
    for path, raw in declared(_STEADY):
        if raw is not True:
            issues.append(_reason("steady_conflict", path))
    for path, raw in declared(("temperature_type",)):
        add("node_conflict", path, raw)
    for path, raw in declared(("load_case",)):
        add("load_case_conflict", path, raw)

    for path, domain in declared(("domain",)):
        if not isinstance(domain, dict):
            issues.append(_reason("basis_unavailable", path))
            continue
        for aliases, field, code, _ in _CONDITIONS:
            declared_values = facts.get(code, {})
            value = context[field] if context and field else next(iter(declared_values.values()), None)
            for key in sorted(domain.keys() & set(aliases)):
                raw = domain[key]
                interval = raw.get("interval") if isinstance(raw, dict) else raw
                if (not isinstance(interval, list) or len(interval) != 2
                        or any(_number(bound) is None for bound in interval) or interval[0] > interval[1]):
                    issues.append(_reason("basis_unavailable", f"{path}/{key}"))
                elif value is not None and not interval[0] <= value <= interval[1]:
                    issues.append(_reason(code.split(":")[0], f"{path}/{key}"))

    fields = {"Tw_max"} if limit is not None else set()
    declarations = chain(_declarations(document, ("params",), _UNITS),
                         _declarations(document, ("reported", "_ai_reported"), REPORTED_UNITS))
    for path, raw in declarations:
        field = path.rsplit("/", 1)[-1]
        fields.add(field)
        unit = _UNITS[field] if path.startswith("/input/params/") else REPORTED_UNITS[field]
        if not _raw_value(raw, unit)[1]:
            issues.append(_reason("unit_conflict", path))
        add_quality(path, _record(raw))
        add_palette(field, path + "/palette", _record(_record(raw).get("palette")))
        for tag in ("node", "node_id", "temperature_node"):
            if field in ("Tw", "Ts", "Tr") and _record(raw).get(tag) is not None:
                add(f"node_conflict:{field}:identity", path + f"/{tag}", raw[tag])

    for target, raw_proof in _record(draft.get("fields")).items():
        if target not in _DRAFT_FIELDS:
            continue
        path = f"/input/audit_draft/fields/{target}"
        section, field = target.split(".")
        raw = _record(document.get(section)).get(field)
        proof = _record(raw_proof)
        mode, unit = proof.get("mode"), _DRAFT_FIELDS[target]
        if mode == "assumption" and raw is None and field in THERMAL_INPUT_UNITS:
            continue
        if mode not in ("manual", "mapped"):
            issues.append(_reason("basis_unavailable", path))
            continue
        value, correct_unit = _raw_value(raw, unit)
        recorded, recorded_unit = _raw_value({"value": proof.get("value" if mode == "manual" else "raw_value"),
                                             "unit": proof.get("unit")}, unit)
        if not correct_unit or not recorded_unit:
            issues.append(_reason("unit_conflict", path + "/unit"))
        elif value is None or value != recorded:
            issues.append(_reason("basis_unavailable", path))
        elif mode == "manual":
            if proof.get("method") not in PALETTE_ENUMS["method"]:
                issues.append(_reason("basis_unavailable", path + "/method"))
            else:
                add(f"method_conflict:{field}:method", path + "/method", proof["method"])
            if not _text(proof.get("evidence")):
                risks.append(_reason("unverified_input", path + "/evidence"))
        else:
            add_palette(field, path + "/palette", _record(proof.get("palette")))
            for name in ("basis", "role"):
                if _text(proof.get(name)):
                    add(f"method_conflict:{field}:mapped_{name}", path + f"/{name}", proof[name])
                else:
                    issues.append(_reason("basis_unavailable", path + f"/{name}"))

    for group, claims in facts.items():
        first = next(iter(claims.values()))
        for path, value in claims.items():
            if value != first:
                issues.append(_reason(group.split(":")[0], path))
    if not facts["ambient_conflict"]:
        issues.append(_reason("basis_unavailable", "/input/params/Ta"))
    return facts, issues, fields, _unique_reasons(risks)


def _verified_winding_limit_evidence(report, engineering, document):
    """只有报告与独立归档输入一致时，才把停用裕量的申报路径带到比较结果。"""
    evidence = winding_limit_comparison_evidence(engineering)
    active = _record(report.get("plugins")).get("active")
    if evidence is None or not isinstance(active, list) or "thermal" not in active:
        return None
    if (_number(_record(report.get("temperature")).get("winding_corrected_C")) is None
            or evidence != declared_winding_limit_conflict(document)):
        return None
    source = evidence["winding"][0]["path"].split(".", 1)[0]
    actual = _record(_record(document.get(source)).get("Tw"))
    archived = _record(_record(engineering["original_input"].get(source)).get("Tw"))
    value = actual.get("value")
    valid_value = _number(value) is not None if source == "params" else finite_number(value)
    if (not valid_value or _norm_unit(actual.get("unit")) != "C" or actual != archived
            or type(value) is not type(archived.get("value"))):
        return None
    return evidence


def _snapshot(run, sequence, context):
    from .execution_archive import EXECUTION_ARCHIVE_FIELD, EXECUTION_RECEIPT_CONFLICT
    from .thermal_receipt import thermal_receipt_warning

    summary = run["summary"]
    case = summary["cases"][sequence - 1]
    index = case["entry"]
    entry = run["manifest"]["entries"][index - 1] if index else {}
    document, report = run["inputs"].get(index, {}), run["reports"].get(index, {})
    engineering = _record(report.get("engineering_audit"))
    checks = _thermal_checks(report)
    basis = engineering.get("input_basis")
    facts, reasons, fields, risks = _case_basis(document, summary["point_id"], context)
    tref = next((row["effective"] for row in basis or [] if row["field"] == "Tref"
                 and _number(row["effective"]) is not None), None)
    if tref is None:
        tref, _ = _raw_value(_record(document.get("params")).get("Tref"), "C")
    if tref is not None:
        facts["method_conflict:Tref:effective"]["/input/params/Tref"] = tref
    if not engineering or case["execution_status"] != "COMPLETED":
        reasons.append(_reason("archive_unavailable"))
    if case.get(EXECUTION_ARCHIVE_FIELD):
        reasons.extend(_reason(EXECUTION_RECEIPT_CONFLICT, item["path"]) for item in case[EXECUTION_ARCHIVE_FIELD])
    reasons.extend(_reason(item["code"], item["path"]) for item in unavailable_archive_structure(case))
    if _record(case["failure"]).get("code") == "duplicate_case_id":
        reasons.append(_reason("duplicate_case_identity"))
    temperature_known = bool(facts["node_conflict"]) and not any(
        reason["code"] == "node_conflict" for reason in reasons)
    limit_unavailable = report_winding_limit_unavailable(report)
    metrics = _metrics(document, checks, basis, temperature_known, limit_unavailable=limit_unavailable)
    if metrics["margin_K"]["value"] is not None and metrics["margin_K"]["value"] < 0:
        risks.append(_reason("negative_margin", "/metrics/margin_K"))
    if warning := thermal_receipt_warning(report):
        risks.append(_reason(warning, "/report"))
    reported_methods = set(facts.get("method_conflict:Tw:method", {}).values())
    result = {**case, "ref": summary["ref"], "design_id": summary["design_id"], "design_version": summary["version"],
              "point_id": summary["point_id"], "checks": [row for row, _ in checks.values()], "metrics": metrics,
              "evidence": engineering.get("evidence") or {"complete": False, "unresolved": []},
              "input_basis": basis, "anomalies": engineering.get("anomalies", []), "risks": risks,
              "temperature_type": _record(document.get("limits")).get("temperature_type"),
              "reported_method": next(iter(reported_methods)) if len(reported_methods) == 1 else None}
    limit_evidence = _verified_winding_limit_evidence(report, engineering, document)
    if limit_evidence is not None:
        result["thermal_limit_comparison"] = limit_evidence
    return result, {"checks": checks, "reasons": reasons, "facts": facts, "fields": fields,
                    "configuration": entry.get("configuration"),
                    "build": run["manifest"]["build"], "version": engineering.get("version"),
                    "code_digest": entry.get("audit_code_digest"), "config_digest": entry.get("configuration_sha256")}


def _pair_reasons(reference, target, left, right):
    reasons = []
    if reference["point_id"] != target["point_id"]:
        reasons.append(_reason("point_id_conflict", "/point_id"))
    if ("Pcu" in left["fields"] & right["fields"] and
            any("method_conflict:Tref:effective" not in trace["facts"] for trace in (left, right))):
        reasons.append(_reason("basis_unavailable", "/input/params/Tref"))
    if all(item["execution_status"] == "COMPLETED" for item in (reference, target)):
        for key, code, path in (("code_digest", "audit_build_conflict", "/manifest/audit_code_digest"),
                                ("version", "audit_build_conflict", "/report/engineering_audit/version"),
                                ("configuration", "audit_config_conflict", "/manifest/configuration"),
                                ("config_digest", "audit_config_conflict", "/manifest/configuration_sha256")):
            if not left[key] or not right[key]:
                reasons.append(_reason("basis_unavailable", path))
            elif left[key] != right[key]:
                reasons.append(_reason(code, path))
        if (left["build"]["code_sha256"] != right["build"]["code_sha256"] or
                all(item["build"].get("commit") for item in (left, right))
                and left["build"]["commit"] != right["build"]["commit"]):
            reasons.append(_reason("audit_build_conflict", "/manifest/build"))
    for group in sorted(left["facts"].keys() | right["facts"].keys()):
        first, second = left["facts"].get(group, {}), right["facts"].get(group, {})
        code, *tags = group.split(":")
        if first and second:
            if next(iter(first.values())) != next(iter(second.values())):
                reasons.append(_reason(code, next(iter(second))))
        elif (first or second) and (tags and tags[0] in left["fields"] & right["fields"]
                                   or code == "load_case_conflict"):
            reasons.append(_reason("basis_unavailable", next(iter(first or second))))
    for name in THERMAL_REQUIRED:
        before = _record(left["checks"].get(name, ({}, None))[0].get("evidence"))
        after = _record(right["checks"].get(name, ({}, None))[0].get("evidence"))
        if (before.get("declared_uncertainty_K") is not None and after.get("declared_uncertainty_K") is not None
                and before["declared_uncertainty_K"] != after["declared_uncertainty_K"]):
            path = right["checks"][name][1] + "/evidence/declared_uncertainty_K"
            reasons.append(_reason("method_conflict", path))
    return reasons


def _unique_reasons(reasons):
    return [dict(items) for items in dict.fromkeys(tuple(row.items()) for row in reasons)]


def _events(reference, target, comparable):
    """分别记录判据和节点覆盖，依据变弱时不确认异常消除。"""
    from .execution_archive import EXECUTION_ARCHIVE_FIELD

    if any(case.get(EXECUTION_ARCHIVE_FIELD) or unavailable_archive_structure(case)
           for case in (reference, target)):
        return []
    events = []

    def add(code, check_id, before, after, path, **extra):
        events.append({"code": code, "check_id": check_id, "path": path, "before": before, "after": after,
                       "review_required": True, **extra})

    def level(row):
        return _LEVEL.get(row.get("status"), 0)

    def coverage(check_id, before, after, path, **extra):
        old, new = level(before), level(after)
        if new != old:
            add("coverage_lost" if new < old else "coverage_gained", check_id,
                before.get("status"), after.get("status"), path, **extra)
        return new < old

    def evidence_map(case):
        return {(row["check"], row["field"]): row for row in case["input_basis"] or []}

    bases = [evidence_map(case) for case in (reference, target)]
    check_maps = [{row["check"]: row for row in case["checks"]} for case in (reference, target)]
    unconfirmed = [risk for risk in target["risks"] if risk["code"] in ("unverified_input", "input_not_converged")]
    for check_id in THERMAL_REQUIRED:
        before, after = (checks.get(check_id, {}) for checks in check_maps)
        path = f"/checks/{check_id}"
        lost = coverage(check_id, before, after, path)
        for node in sorted(before.get("nodes", {}).keys() | after.get("nodes", {}).keys()):
            lost |= coverage(check_id, before.get("nodes", {}).get(node, {}),
                             after.get("nodes", {}).get(node, {}), path + f"/nodes/{node}", node=node)
        weakened = False
        for field in THERMAL_INPUT_UNITS:
            old, new = (rows.get((check_id, field), {}) for rows in bases)
            if old.get("source") == "explicit" and new.get("source") != "explicit" and level(after):
                weakened = True
                add("basis_weakened", check_id, old.get("source"), new.get("source"),
                    f"/input/params/{field}", field=field)
        if not comparable or not level(before) or not level(after):
            continue
        old_raw, new_raw = (row.get("finding_codes", []) for row in (before, after))
        old_codes, new_codes = old_raw, new_raw
        if check_id == _I2:
            old_codes, new_codes = (i2_finding_codes(raw) for raw in (old_raw, new_raw))
            if old_codes is None or new_codes is None:
                continue
        old_anomalies, new_anomalies = (set(case["anomalies"]) for case in (reference, target))
        old, new = set(old_codes) & old_anomalies, set(new_codes) & new_anomalies
        added, removed = new - old, old - new
        if check_id == _I2:
            # 已由工程清单确认的异常不能因行码丢失而变成新增或消除。
            added -= old_anomalies
            removed -= new_anomalies
        from_archive = check_id == _I2 and i2_rws_missing_check_finding(before, reference["anomalies"])
        if from_archive:
            added.discard(I2_RWS_FINDING)
            if I2_RWS_FINDING not in target["anomalies"] and I2_RWS_FINDING not in new_codes:
                removed.add(I2_RWS_FINDING)
        for code in sorted(added):
            add("anomaly_added", check_id, False, True, path, finding_code=code)
        for code in sorted(removed):
            if code in old:
                for risk in unconfirmed:
                    add("basis_weakened", check_id, None, risk["code"], risk["path"], finding_code=code)
            if (level(after) < 2 or lost or weakened
                    or unconfirmed or any((check_id, field) not in bases[1] for field in THERMAL_INPUT_UNITS)):
                continue
            if check_id == _I2 and code == I2_RWS_FINDING:
                if code in new_codes or code in target["anomalies"]:
                    continue
                reason = i2_rws_resolution_reason(before, after)
                if reason is not None:
                    origin = {"original_code": "anomaly_resolved"} if code in old else {}
                    add("anomaly_resolution_needs_review", check_id, True, False, path, finding_code=code,
                        reason=reason, **origin)
                    continue
                if code not in old:
                    continue
            add("anomaly_resolved", check_id, True, False, path, finding_code=code)
    return events


def _score(case, comparable, scoring):
    score = {"status": "not_requested", "reasons": [], "total": None, "contributions": []}
    if scoring["status"] == "not_requested":
        return score
    score["status"] = "paused"
    reasons = score["reasons"]
    if scoring["status"] == "invalid":
        reasons.extend(scoring["reasons"])
    if not comparable:
        reasons.extend(case["comparability"]["reasons"])
    if case["engineering_status"] != "PASS":
        reasons.append(_reason("case_not_pass", "/engineering_status"))
    checks = case["checks"]
    basis = case["input_basis"]
    if (case["evidence"].get("complete") is not True or len(checks) != len(THERMAL_REQUIRED)
            or any(check["status"] != "EXECUTED" for check in checks)
            or not isinstance(basis, list) or {(row["check"], row["field"]) for row in basis}
            != {(check, field) for check in THERMAL_REQUIRED for field in THERMAL_INPUT_UNITS}
            or any(row["source"] not in ("explicit", "default") or _number(row["effective"]) is None for row in basis)):
        reasons.append(_reason("evidence_gap", "/input_basis"))
    if any(row["source"] == "default" for row in basis or []):
        reasons.append(_reason("default_assumption", "/input_basis"))
    reasons.extend(case["risks"])
    contributions = []
    for rule in scoring["rules"]:
        metric, low, high = rule["metric"], rule["low"], rule["high"]
        value = case["metrics"][metric]["value"]
        if value is None or not low <= value <= high:
            reasons.append(_reason("metric_unavailable" if value is None else "metric_out_of_scale",
                                   f"/metrics/{metric}"))
            continue
        gain = value - low if rule["direction"] == "higher" else high - value
        spread = high - low
        if _number(spread) is None:
            gain = value / 2 - low / 2 if rule["direction"] == "higher" else high / 2 - value / 2
            spread = high / 2 - low / 2
        standard = 100 * (gain / spread)
        contributions.append({"metric": metric, "value": value, "standard_score": standard,
                              "weight": rule["weight"], "contribution": standard * rule["weight"]})
    if not reasons:
        score.update(status="scored", total=fsum(row["contribution"] for row in contributions),
                     contributions=contributions)
    return score


def compare_designs(selections, context, scoring):
    """按请求顺序保留方案，只在现场与归档口径一致时计算差值。"""
    context, scoring = _context(context), _scoring(scoring)
    snapshots = [_snapshot(run, sequence, context["value"]) for run, sequence in selections]
    reference, baseline = snapshots[0]
    reference_reasons = context["reasons"] + baseline["reasons"]
    for index, (case, trace) in enumerate(snapshots):
        reasons = list(reference_reasons)
        if index:
            reasons.extend(trace["reasons"] + _pair_reasons(reference, case, baseline, trace))
        comparable = not reasons
        case["comparability"] = {"status": ("comparable" if comparable else "incomparable") if index else "reference",
                                 "reasons": _unique_reasons(reasons)}
        case["deltas"] = dict.fromkeys(_METRIC_UNITS)
        case["events"] = _events(reference, case, comparable) if index else []
        if index and comparable:
            for metric, row in case["metrics"].items():
                old, new = reference["metrics"][metric]["value"], row["value"]
                if None not in (old, new):
                    case["deltas"][metric] = _number(new - old)
        case["score"] = _score(case, comparable, scoring)

    eligible = [(case, trace) for case, trace in snapshots if case["score"]["status"] == "scored"]
    for (left, first), (right, second) in combinations(eligible[1:], 2):
        if _pair_reasons(left, right, first, second):
            for case in (left, right):
                score = case["score"]
                score.update(status="paused", total=None, contributions=[])
                score["reasons"].append(_reason("peer_context_conflict"))
    if scoring["status"] == "configured" and (reference["score"]["status"] != "scored"
            or sum(case["score"]["status"] == "scored" for case, _ in snapshots) < 2):
        scoring["reasons"].append(_reason("insufficient_eligible_cases"))
        for case, _ in snapshots:
            score = case["score"]
            score.update(status="paused", total=None, contributions=[])
            score["reasons"].append(_reason("insufficient_eligible_cases"))
    return {"baseline_index": 0, "context": context, "scoring": scoring,
            "cases": [case for case, _ in snapshots]}

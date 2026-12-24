"""回放的稳定证据视图与历史差异，不读取输入文件也不运行审计。"""
from __future__ import annotations

from collections import Counter, defaultdict
from hashlib import sha256
import json

from .palette import MIX_BLOCKING


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _identifier(value) -> str:
    return sha256(_canonical(value).encode("utf-8")).hexdigest()


def _unique(values) -> list:
    return [json.loads(key) for key in sorted({_canonical(value) for value in values})]


def mapping_view(report: dict, declarations: list[dict]) -> dict:
    """把临时工况代号和确认序号换回声明摘要，原始指针仍可从原报告反查。"""
    declaration_ids = [_identifier(claim) for claim in declarations]
    verified = True

    def claim_at(index):
        nonlocal verified
        if type(index) is int and 0 < index <= len(declarations):
            return declarations[index - 1]
        verified = False
        return {}

    def proof_view(proof):
        nonlocal verified
        selected_indices = proof.get("confirmation_indices") or (proof["confirmation_index"],)
        bound = [claim_at(i) for i in selected_indices]
        refs = []
        for pointer in proof["evidence_refs"]:
            try:
                prefix, index, field, position = pointer.split("/")
                if prefix != "confirmation" or field != "evidence_refs" or int(position) < 1:
                    raise ValueError
                refs.append(_identifier(claim_at(int(index))[field][int(position) - 1]))
            except (IndexError, KeyError, TypeError, ValueError):
                verified = False
        return {"role": proof["role"], "source_unit": proof["source_unit"], "basis": proof["basis"],
                "operating_points": sorted({_identifier(c["operating_point"]) for c in bound
                                            if proof["operating_point"] is not None and "operating_point" in c}),
                "physical_definitions": sorted({_identifier(c["physical_definition"]) for c in bound
                                                if proof["physical_definition_ref"] and "physical_definition" in c}),
                "evidence": sorted(set(refs)), "disambiguates": sorted(proof["disambiguates"]),
                "palette": sorted(proof["palette"]), "invalid_palette": bool(proof["invalid_palette_refs"])}

    def candidate_view(candidate):
        return {key: candidate[key] for key in ("source", "raw_value", "value_restricted")} | {
            "proofs": _unique(proof_view(proof) for proof in candidate["confirmations"]),
            "reason_codes": sorted(candidate["reason_codes"]),
        }

    targets = {}
    for target in report["targets"]:
        selected = target["selected"]
        resolved = None if selected is None else {k: v for k, v in selected.items() if k != "evidence"} | {
            "proof": proof_view(selected["evidence"]),
        }
        targets[target["target"]] = {key: target[key] for key in ("status", "unit", "required_basis", "schema_required")} | {
            "candidates": [candidate_view(c) for c in target["candidates"]],
            "references": [candidate_view(c) for c in target["references"]],
            "selected": resolved, "reason_codes": sorted(target["reason_codes"]),
        }
    issues = []
    for issue in report["confirmation_issues"]:
        claim = claim_at(issue["confirmation_index"])
        issues.append({**{k: v for k, v in issue.items() if k != "confirmation_index"}, "claim": _identifier(claim)})
    return {"kind": "mapping", "status": None, "confirmation_set": sorted(declaration_ids),
            "equivalence_verified": verified, "confirmation_issues": _unique(issues),
            "targets": targets, "diagnostics": report["diagnostics"]}


def audit_view(report: dict) -> dict:
    """保留原生证据对象和数值；旧报告缺少工程状态或完整精度时显式标记。"""
    engineering = report.get("engineering_audit")
    has_engineering = isinstance(engineering, dict) and engineering.get("status") in ("PASS", "BLOCK", "INCOMPLETE")
    result = engineering if isinstance(engineering, dict) else {}
    checks = {row["check"]: row for row in result.get("checks", [])}
    precision = "native_report" if has_engineering and result.get("version") and checks else "precision_limited"
    physical = report.get("consistency") or {}
    return {"kind": "audit", "status": result["status"] if has_engineering else "UNKNOWN",
            "execution_status": (result.get("execution") or {}).get("status", "UNKNOWN"), "precision": precision,
            "checks": checks, "coverage": result.get("coverage"),
            "engineering": {k: v for k, v in result.items()
                            if k not in ("source", "case_hash", "code_digest", "original_input",
                                         "coverage", "checks", "input_basis")},
            "consistency": {k: v for k, v in physical.items() if k != "execution"},
            "report": {k: v for k, v in report.items()
                       if k not in ("case_id", "source_file", "description", "provenance", "engineering_audit", "consistency")}}


def _trace(manifest, row, problem=None):
    if row is None:
        return None
    return {"run_id": manifest["run_id"], "sequence": row["sequence"], "key_sha256": row.get("key_sha256"),
            "archive_status": row["archive_status"], "engineering_status": row.get("engineering_status"),
            "execution_status": row.get("execution_status"), "input_sha256": row.get("input_sha256"),
            "case_hash": row.get("case_hash"), "case_hash_version": row.get("case_hash_version"),
            "source_sha256": row.get("source_sha256"), "configuration_sha256": row.get("configuration_sha256"),
            "confirmations_sha256": row.get("confirmations_sha256"),
            "input": row.get("input") if problem is None else None,
            "confirmations": row.get("confirmations") if problem is None else None,
            "report": row.get("report") if problem is None else None,
            "view": row.get("view") if problem is None else None, "failure": problem or row.get("failure")}


def _path(root: str, key: str) -> str:
    return root + "/" + key.replace("~", "~0").replace("/", "~1")


_ABSENT = object()


def _diff(before, after, path=""):
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(before.keys() | after.keys()):
            yield from _diff(before.get(key, _ABSENT), after.get(key, _ABSENT), _path(path, key))
    elif before is _ABSENT or after is _ABSENT or _canonical(before) != _canonical(after):
        yield {"path": path or "/", "before": None if before is _ABSENT else before,
               "after": None if after is _ABSENT else after,
               "before_present": before is not _ABSENT, "after_present": after is not _ABSENT}


def _coverage_events(before, after, *, comparable=True) -> list:
    events = []

    def inspect(left, right, path):
        state = (right or {}).get("status")
        previously_executed = left.get("executed") is True or left.get("status") == "EXECUTED"
        fully_executed = state == "EXECUTED" and (right or {}).get("executed", True) is True
        if previously_executed and (not fully_executed) and (state != "PARTIAL" or left.get("status") == "EXECUTED"):
            events.append({"code": "coverage_lost", "path": path, "before": left, "after": right})
        elif comparable and left.get("anomaly") is True and fully_executed and right.get("anomaly") is False:
            events.append({"code": "anomaly_resolved", "path": path, "before": left, "after": right})

    for key, left in sorted(before.get("checks", {}).items()):
        right = after.get("checks", {}).get(key)
        path = _path("/checks", key)
        inspect(left, right, path)
        for node, node_left in sorted(left.get("nodes", {}).items()):
            node_right = ((right or {}).get("nodes") or {}).get(node)
            inspect(node_left, node_right, _path(path + "/nodes", node))
    return events


_VERSION_KEYS = {"parser_version", "mapping_version", "preview_version", "schema", "report_version"}
_OPERATING_FIELDS = ("operating_point", "operating_point_id", "operating_points", "load_case", "domain", "meta")
_OPERATING_PARAMS = ("Ta", "n_rpm", "I_rms", "I_peak", "T_out")
_EXECUTION_FIELDS = ("status", "executed", "required", "declared", "applicable", "reason", "applicability_reason",
                     "missing_fields", "rejected_fields", "invalid_units", "anomaly", "finding_codes")
_VIEW_METADATA = {"confirmation_set", "equivalence_verified", "_declared_input", "_input_basis"}
_BASIS_CHECKS = ("I1_thermal_kcl", "I2_implied_resistance")
_BASIS_FIELDS = ("Peddy", "Tref", "alpha")
_BASIS_SOURCES = ("explicit", "default", "rejected", "not_used", "unknown")


def _record(value) -> dict:
    return value if isinstance(value, dict) else {}


def _audit_comparability(before, after, left, right, *, scope_change, version_change) -> str:
    if scope_change:
        return "configuration_changed"
    if version_change:
        return "version_changed"
    if not before.get("audit_case_id_sha256") or before["audit_case_id_sha256"] != after.get("audit_case_id_sha256"):
        return "pairing_not_verified"
    a, b = (view.get("_declared_input") for view in (left, right))
    if not isinstance(a, dict) or not isinstance(b, dict) or "UNKNOWN" in (left["status"], right["status"]):
        return "context_unavailable"
    if (any(a.get(key) != b.get(key) for key in _OPERATING_FIELDS)
            or _record(a.get("limits")).get("temperature_type") != _record(b.get("limits")).get("temperature_type")):
        return "operating_context_changed"
    a_params, b_params = _record(a.get("params")), _record(b.get("params"))
    for key in _OPERATING_PARAMS:
        old_value = _record(a_params.get(key)).get("value")
        new_value = _record(b_params.get(key)).get("value")
        if old_value != new_value:
            return "context_unavailable" if old_value is None or new_value is None else "operating_context_changed"
    for key in a_params.keys() & b_params.keys():
        first, second = _record(a_params[key]), _record(b_params[key])
        palettes = (_record(first.get("palette")), _record(second.get("palette")))
        if first.get("unit") != second.get("unit") or any(palettes[0].get(tag) != palettes[1].get(tag) for tag in MIX_BLOCKING):
            return "measurement_basis_changed"
    return "comparable"


def _execution_view(view: dict) -> dict:
    """只投影可直接观察的执行事实，省略残差、阈值及工程证据数值。"""
    def fields(record):
        return {key: record[key] for key in _EXECUTION_FIELDS if key in record}

    checks = {}
    for name, check in view["checks"].items():
        checks[name] = fields(check)
        if "nodes" in check:
            checks[name]["nodes"] = {node: fields(record) for node, record in check["nodes"].items()}
    return {"status": view["status"], "execution_status": view["execution_status"],
            "coverage": view.get("coverage"), "checks": checks}


def _engineering_view(view: dict) -> dict:
    return {key: value for key, value in view.items() if key not in _VIEW_METADATA}


def _basis_changes(left, right):
    """已配对且工况可比时比较实际取值来源，缺少历史证据时返回未知。"""
    groups = [view.get("_input_basis") for view in (left, right)]
    if not all(isinstance(group, list) for group in groups):
        return None
    changes = []
    for check, field in ((check, field) for check in _BASIS_CHECKS for field in _BASIS_FIELDS):
        matches = [[row for row in group if isinstance(row, dict)
                    and row.get("check") == check and row.get("field") == field] for group in groups]
        before, after = (items[0] if len(items) == 1 and items[0].get("source") in _BASIS_SOURCES
                         else None for items in matches)
        old, new = ((row or {}).get("source", "unknown") for row in (before, after))
        if old == new and old != "unknown":
            continue
        if "unknown" in (old, new):
            kind = "unknown"
        elif (old, new) == ("explicit", "default"):
            kind = "weakened"
        elif (old, new) == ("default", "explicit"):
            kind = "strengthened"
        else:
            kind = "changed"
        changes.append({"check": check, "field": field, "before": before, "after": after, "kind": kind})
    return changes


def _qualify_thermal_resolution(events, basis_changes):
    for event in events:
        if event["code"] != "anomaly_resolved":
            continue
        check = event["path"].split("/")[2]
        if check not in _BASIS_CHECKS:
            continue
        kinds = {change["kind"] for change in basis_changes or [] if change["check"] == check}
        reason = ("input_basis_weakened" if "weakened" in kinds else
                  "input_basis_unknown" if basis_changes is None or "unknown" in kinds else None)
        if reason:
            event.update(code="anomaly_resolution_needs_review", original_code="anomaly_resolved", reason=reason)
    return events


def _compare_pair(left_manifest, right_manifest, before, after, left_view, right_view):
    left, left_problem = left_view
    right, right_problem = right_view
    result = {"before": _trace(left_manifest, before, left_problem), "after": _trace(right_manifest, after, right_problem),
              "factors": [], "changes": [], "coverage_events": []}
    if before["kind"] == "audit":
        result["basis_changes"] = None
    if left_problem or right_problem or not left or not right:
        return {**result, "comparison": "unavailable"}
    if before.get("execution_status") in ("EXECUTION_ERROR", "INPUT_ERROR") or after.get("execution_status") in (
        "EXECUTION_ERROR", "INPUT_ERROR"
    ):
        return {**result, "comparison": "execution_unavailable"}

    inputs = ("input_sha256", "source_sha256")
    input_change = any(before.get(k) != after.get(k) for k in inputs)
    config_a, config_b = before["configuration"], after["configuration"]
    scope_a, scope_b = ({k: v for k, v in cfg.items() if k not in _VERSION_KEYS} for cfg in (config_a, config_b))
    scope_change = scope_a != scope_b
    build_a, build_b = left_manifest["build"], right_manifest["build"]
    version_change = (build_a["code_sha256"] != build_b["code_sha256"]
                      or (build_a.get("commit") and build_b.get("commit") and build_a["commit"] != build_b["commit"])
                      or (before.get("audit_code_digest") and after.get("audit_code_digest")
                          and before["audit_code_digest"] != after["audit_code_digest"])
                      or any(config_a.get(k) != config_b.get(k) for k in _VERSION_KEYS))
    mapping = before["kind"] == "mapping"
    confirm_change = mapping and left.get("confirmation_set") != right.get("confirmation_set")
    order_change = mapping and not confirm_change and before.get("confirmations_sha256") != after.get("confirmations_sha256")
    result["factors"] = factors = [name for name, changed in (("input_changed", input_change),
                                  ("configuration_changed", scope_change), ("version_changed", version_change),
                                  ("confirmations_changed", confirm_change)) if changed]
    result["confirmation_order_changed"] = bool(order_change)
    result["precision"] = {"before": left.get("precision", "original_strings"),
                           "after": right.get("precision", "original_strings")}
    if not mapping:
        comparability = _audit_comparability(before, after, left, right, scope_change=scope_change,
                                             version_change=version_change)
        comparable = comparability == "comparable"
        result["engineering_comparability"] = comparability
        if comparable:
            result["basis_changes"] = _basis_changes(left, right)
    if input_change or scope_change:
        changes = list(_diff({k: before.get(k) for k in inputs}, {k: after.get(k) for k in inputs}, "/input"))
        changes.extend(_diff(config_a, config_b, "/configuration"))
        if not mapping:
            if comparable:
                changes.extend(_diff(left["_declared_input"], right["_declared_input"], "/input/fields"))
            project = _engineering_view if comparable else _execution_view
            prior, current = project(left), project(right)
            changes.extend(_diff(prior, current))
            if "UNKNOWN" not in (left["status"], right["status"]):
                events = _coverage_events(prior, current, comparable=comparable)
                result["coverage_events"] = _qualify_thermal_resolution(events, result["basis_changes"])
        return {**result, "comparison": "multifactor" if len(factors) > 1 else factors[0], "changes": changes}
    if (mapping and (not left.get("equivalence_verified") or not right.get("equivalence_verified"))) or (
        not mapping and "UNKNOWN" in (left.get("status"), right.get("status"))
    ):
        return {**result, "comparison": "needs_review"}
    changes = list(_diff(_engineering_view(left), _engineering_view(right)))
    if len(factors) > 1:
        classification = "multifactor"
    elif order_change and changes:
        classification = "needs_review"
    elif factors:
        classification = factors[0]
    else:
        classification = "engineering_changed" if changes else "same_engineering"
    if not mapping:
        result["coverage_events"] = _qualify_thermal_resolution(_coverage_events(left, right), result["basis_changes"])
    return {**result, "comparison": classification, "changes": changes}


def compare_entries(before: dict, after: dict, before_views: dict, after_views: dict) -> dict:
    """只按两侧唯一稳定标识配对，重复正式 case_id 也留作待复核。"""
    def group(manifest, views):
        grouped = defaultdict(list)
        audit_ids = Counter(row.get("audit_case_id_sha256") for row in manifest["entries"]
                            if row.get("audit_case_id_sha256"))
        orphans = []
        for row in manifest["entries"]:
            if row.get("key_sha256"):
                grouped[row["kind"], row["key_sha256"]].append(row)
            else:
                orphans.append(_trace(manifest, row, views[row["sequence"]][1]))
        return grouped, audit_ids, orphans

    first, first_audit, first_orphans = group(before, before_views)
    second, second_audit, second_orphans = group(after, after_views)
    rows = []
    for key in dict.fromkeys((*first, *second)):
        left, right = first[key], second[key]
        duplicate = len(left) > 1 or len(right) > 1 or any(
            counts[row.get("audit_case_id_sha256")] > 1 for items, counts in ((left, first_audit), (right, second_audit))
            for row in items)
        if duplicate or not left or not right:
            rows.append({"comparison": "duplicate_identity" if duplicate else "unpaired",
                         "before": [_trace(before, row, before_views[row["sequence"]][1]) for row in left],
                         "after": [_trace(after, row, after_views[row["sequence"]][1]) for row in right]})
        else:
            a, b = left[0], right[0]
            rows.append(_compare_pair(before, after, a, b, before_views[a["sequence"]], after_views[b["sequence"]]))
    rows.extend({"comparison": "missing_pairing_identity", "before": item, "after": None} for item in first_orphans)
    rows.extend({"comparison": "missing_pairing_identity", "before": None, "after": item} for item in second_orphans)
    return {"comparison_version": 1, "before_run": before["run_id"], "after_run": after["run_id"],
            "before_build": before["build"], "after_build": after["build"],
            "counts": dict(Counter(row["comparison"] for row in rows)), "entries": rows}

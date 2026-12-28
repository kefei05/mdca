"""回放的稳定证据视图与历史差异，不读取输入文件也不运行审计。"""
from __future__ import annotations

from collections import Counter, defaultdict
from hashlib import sha256
import json

from .audit_core import OPTIONAL, REQUIRED_A
from .design_compare import _CONDITIONS, _COOLING, _STEADY, _case_basis, _text
from .check_catalog import CHECK_REQUIREMENTS, OPTIONAL_CHECK_REQUIREMENTS
from .comparison_resistance import (
    I2_RWS_FINDING, i2_finding_codes, i2_rws_missing_check_finding, i2_rws_resolution_reason,
)
from .execution_archive import (
    ARCHIVE_STRUCTURE_FIELD, archive_structure_issues, unavailable_archive_structure,
)
from .palette import MIX_BLOCKING
from .schema import PALETTE_ENUMS, TEMP_TYPES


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


def archive_report_states(report):
    """只取原报告明确记录的工程与执行状态。"""
    engineering = _record(report.get("engineering_audit"))
    status = engineering.get("status")
    execution = _record(engineering.get("execution")).get("status")
    states = {}
    if status in ("PASS", "BLOCK", "INCOMPLETE"):
        states["engineering_status"] = status
    if execution in ("COMPLETED", "EXECUTION_ERROR", "INPUT_ERROR"):
        states["execution_status"] = execution
    return states


def archive_manifest_state_conflict(row, states):
    return any(row.get(key) is not None and row[key] != value for key, value in states.items())


def _archive_check_table(engineering):
    rows = engineering.get("checks")
    if not isinstance(rows, list) or not rows or any(
            not isinstance(row, dict) or not isinstance(row.get("check"), str) for row in rows):
        return None
    checks = {row["check"]: row for row in rows}
    return checks if len(checks) == len(rows) else None


def audit_view(report: dict) -> dict:
    """保留原生证据对象和数值；旧报告缺少工程状态或完整精度时显式标记。"""
    result = _record(report.get("engineering_audit"))
    state = archive_report_states(report)
    checks = _archive_check_table(result) or {}
    precision = "native_report" if "engineering_status" in state and result.get("version") and checks else "precision_limited"
    physical = _record(report.get("consistency"))
    return {"kind": "audit", "status": state.get("engineering_status", "UNKNOWN"),
            "execution_status": state.get("execution_status", "UNKNOWN"), "precision": precision,
            "checks": checks, "coverage": result.get("coverage"),
            "engineering": {k: v for k, v in result.items()
                            if k not in ("source", "case_hash", "code_digest", "original_input",
                                         "coverage", "checks", "input_basis")},
            "consistency": {k: v for k, v in physical.items() if k != "execution"},
            "report": {k: v for k, v in report.items()
                       if k not in ("case_id", "source_file", "description", "provenance", "engineering_audit", "consistency")}}


def _shared_values_match(saved, reference):
    """核对两份记录重叠的内容。旧快照缺少可选字典字段时没有相反声明。"""
    pending = [(saved, reference)]
    while pending:
        left, right = pending.pop()
        if type(left) is not type(right):
            return False
        if isinstance(left, dict):
            pending.extend((left[key], right[key]) for key in left.keys() & right.keys())
        elif isinstance(left, list):
            if len(left) != len(right):
                return False
            pending.extend(zip(left, right))
        elif left != right:
            return False
    return True


def _check_projection_conflicts(saved, reference, path, *, with_nodes=False):
    conflicts = set()
    for name in saved.keys() | reference.keys():
        row_path = _path(path, name)
        old, raw = saved.get(name), reference.get(name)
        if not isinstance(raw, dict) or not isinstance(old, dict):
            conflicts.add(row_path)
            continue
        if any(not _shared_values_match(old[key], raw[key])
               for key in old.keys() & raw.keys() if not (with_nodes and key == "nodes")):
            conflicts.add(row_path)
        if with_nodes:
            old_nodes, raw_nodes = old.get("nodes"), raw.get("nodes")
            if isinstance(old_nodes, dict) and isinstance(raw_nodes, dict):
                conflicts.update(_check_projection_conflicts(old_nodes, raw_nodes, row_path + "/nodes"))
            elif "nodes" in old and "nodes" in raw and not _shared_values_match(old_nodes, raw_nodes):
                conflicts.add(row_path)
    return conflicts


def bind_archive_audit_view(view, report, archive_warning, *, manifest=None):
    """比较工作视图取自校验过的原报告，稳定视图仅用来定位明确冲突。"""
    from .execution_archive import EXECUTION_ARCHIVE_FIELD, execution_archive_conflicts

    bound = audit_view(report)
    engineering = _record(report.get("engineering_audit"))
    bound["_declared_input"] = engineering.get("original_input")
    bound["_input_basis"] = engineering.get("input_basis")
    states = archive_report_states(report)
    bound["_archive_states"] = states
    if archive_warning:
        bound["_archive_warning"] = archive_warning
    execution_conflicts = execution_archive_conflicts(report)
    if execution_conflicts:
        bound[EXECUTION_ARCHIVE_FIELD] = execution_conflicts
    structure_issues = archive_structure_issues(report)
    if structure_issues:
        bound[ARCHIVE_STRUCTURE_FIELD] = structure_issues
    common = (view.keys() & bound.keys()) - {"checks", "precision"}
    # 旧报告的空覆盖和 UNKNOWN 来自视图默认值，不能当作原有声明。
    for key, present in (("status", "engineering_status" in states), ("execution_status", "execution_status" in states),
                         ("coverage", "coverage" in engineering), ("engineering", isinstance(report.get("engineering_audit"), dict)),
                         ("consistency", isinstance(report.get("consistency"), dict))):
        if not present:
            common.discard(key)
    conflicts = set()
    if (archive_manifest_state_conflict(_record(manifest), states)
            or any(not _shared_values_match(view[key], bound[key]) for key in common if not key.startswith("_"))):
        conflicts.add("/report")

    saved_report = _record(view.get("report"))
    saved_scope = _record(view.get("engineering"))
    if (any(not _shared_values_match(saved_report[key], bound["report"][key])
            for key in _THERMAL_REPORT_FIELDS & saved_report.keys() & bound["report"].keys())
            or ("thermal_interval_coverage" in engineering and "thermal_interval_coverage" in saved_scope
                and not _shared_values_match(saved_scope["thermal_interval_coverage"],
                                             engineering["thermal_interval_coverage"]))):
        bound["_thermal_copy_conflict"] = True
    if bound["checks"]:
        conflicts.update(_check_projection_conflicts(view["checks"], bound["checks"], "/checks", with_nodes=True))
    else:
        bound["_archive_checks_unknown"] = True
    if conflicts:
        bound["_view_conflicts"] = sorted(conflicts)
    return bound


def _archive_pair_warnings(left, right):
    from .execution_archive import EXECUTION_ARCHIVE_FIELD

    warnings = []
    for side, view in (("before", _record(left)), ("after", _record(right))):
        if view.get("_archive_warning"):
            warnings.append({"side": side, "code": view["_archive_warning"], "path": "/report"})
        warnings.extend({"side": side, **conflict} for conflict in view.get(EXECUTION_ARCHIVE_FIELD, ()))
        paths = set()
        for path in view.get("_view_conflicts", ()):
            _, group, *parts = path.split("/")
            if group == "report":
                paths.add("/report")
                continue
            if not parts or parts[0] not in _PUBLIC_ARCHIVE_CHECKS:
                paths.add("/checks")
                continue
            if len(parts) == 3 and parts[1] == "nodes" and parts[2] in ("Tw", "Ts", "Tr"):
                paths.add(path)
            else:
                paths.add(f"/checks/{parts[0]}")
        warnings.extend({"side": side, "code": AUDIT_VIEW_EVIDENCE_CONFLICT, "path": path}
                        for path in sorted(paths))
    return warnings


def _trace(manifest, row, problem=None, *, view=None):
    if row is None:
        return None
    from .execution_archive import EXECUTION_ARCHIVE_FIELD

    notices = {field: view[field] for field in (EXECUTION_ARCHIVE_FIELD, ARCHIVE_STRUCTURE_FIELD)
               if _record(view).get(field)}
    states = _record(view).get("_archive_states") if row["kind"] == "audit" else None
    status, execution = row.get("engineering_status"), row.get("execution_status")
    if isinstance(states, dict):
        status = states.get("engineering_status", "UNKNOWN")
        execution = states.get("execution_status", execution)
    return {"run_id": manifest["run_id"], "sequence": row["sequence"], "key_sha256": row.get("key_sha256"),
            "archive_status": row["archive_status"],
            "engineering_status": status, "execution_status": execution,
            "input_sha256": row.get("input_sha256"),
            "case_hash": row.get("case_hash"), "case_hash_version": row.get("case_hash_version"),
            "source_sha256": row.get("source_sha256"), "configuration_sha256": row.get("configuration_sha256"),
            "confirmations_sha256": row.get("confirmations_sha256"),
            "input": row.get("input") if problem is None else None,
            "confirmations": row.get("confirmations") if problem is None else None,
            "report": row.get("report") if problem is None else None,
            "view": row.get("view") if problem is None else None, "failure": problem or row.get("failure"),
            **notices}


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


def _coverage_events(before, after, *, comparable, archive_views=None) -> list:
    events = []
    left, right = archive_views or (before, after)
    if left.get("_archive_checks_unknown") or right.get("_archive_checks_unknown"):
        return events
    conflicts = set(left.get("_view_conflicts", ())) | set(right.get("_view_conflicts", ()))
    old_anomalies, new_anomalies = (_record(view.get("engineering")).get("anomalies") for view in (left, right))

    def inspect(left, right, path, *, check=None):
        state = (right or {}).get("status")
        previously_executed = left.get("executed") is True or left.get("status") == "EXECUTED"
        fully_executed = state == "EXECUTED" and (right or {}).get("executed", True) is True
        if previously_executed and (not fully_executed) and (state != "PARTIAL" or left.get("status") == "EXECUTED"):
            events.append({"code": "coverage_lost", "path": path, "before": left, "after": right})
        elif (comparable and left.get("anomaly") is True and fully_executed
              and not any(conflict == path or conflict.startswith(path + "/nodes/") for conflict in conflicts)):
            event = {"code": "anomaly_resolved", "path": path, "before": left, "after": right}
            if check == "I2_implied_resistance":
                old_raw, new_raw = (row.get("finding_codes", []) for row in (left, right))
                old_codes, new_codes = (i2_finding_codes(raw) for raw in (old_raw, new_raw))
                old_damaged, new_damaged = (codes is None or len(codes) != len(raw)
                                            for raw, codes in ((old_raw, old_codes), (new_raw, new_codes)))
                old_report_codes = i2_finding_codes(old_anomalies)
                new_report_codes = i2_finding_codes(new_anomalies)
                archived_rws = I2_RWS_FINDING in (old_report_codes or ())
                known_rws = ((I2_RWS_FINDING in (old_codes or ())
                              and (old_report_codes is None or archived_rws))
                             or i2_rws_missing_check_finding(left, old_anomalies))
                if not known_rws and not archived_rws:
                    # 工程清单仍有 I2 异常，或者行码与清单矛盾时，不报通用消除。
                    unknown = old_report_codes is not None and (
                        (old_damaged and not old_codes) or new_damaged
                        or not set(old_report_codes).intersection(old_codes or ())
                    )
                    if not unknown and not new_report_codes and right.get("anomaly") is False:
                        events.append(event)
                    return
                if (I2_RWS_FINDING in (new_codes or ())
                        or I2_RWS_FINDING in (new_report_codes or ())):
                    return
                reason = i2_rws_resolution_reason(left, right)
                if reason is not None:
                    if right.get("anomaly") is False:
                        event["original_code"] = event["code"]
                    events.append({**event, "code": "anomaly_resolution_needs_review",
                                   "reason": reason, "finding_code": I2_RWS_FINDING})
                    return
                # 损坏字段无法证明原行命中或新行已无该异常。
                if not known_rws or new_damaged or new_report_codes or "finding_codes" not in right:
                    return
            if right.get("anomaly") is False:
                events.append(event)

    for key, left in sorted(before.get("checks", {}).items()):
        right = after.get("checks", {}).get(key)
        path = _path("/checks", key)
        inspect(left, right, path, check=key)
        for node, node_left in sorted(_record(left.get("nodes")).items()):
            node_right = _record(_record(right).get("nodes")).get(node)
            if isinstance(node_left, dict) and (isinstance(node_right, dict) or node_right is None):
                inspect(node_left, node_right, _path(path + "/nodes", node))
    return events


_VERSION_KEYS = {"parser_version", "mapping_version", "preview_version", "schema", "report_version"}
_OPERATING_FIELDS = ("operating_point", "operating_point_id", "operating_points", "load_case", "domain", "meta")
_OPERATING_PARAMS = ("Ta", "n_rpm", "I_rms", "I_peak", "T_out")
# 仅供比较使用。补件历史回执继续使用原有 _OPERATING_FIELDS。
_CONTEXT_PARAMS = frozenset(key for aliases, _, _, _ in _CONDITIONS for key in aliases)
_POINT_ID_FIELDS = ("point_id", "operating_point_id", "operating_point")
_CONTEXT_FIELDS = _CONTEXT_PARAMS | frozenset((*_COOLING, *_STEADY, *_POINT_ID_FIELDS, "temperature_type"))
_CONTEXT_CONFLICTS = frozenset(code.split(":")[0] for _, _, code, _ in _CONDITIONS) | {
    "cooling_conflict", "steady_conflict",
}
_PUBLIC_PARAMS = frozenset((*REQUIRED_A, *OPTIONAL))
_LOAD_CASE_PATHS = {
    f"/{section}/{field}/palette/load_case"
    for section, fields in (("params", _PUBLIC_PARAMS), ("reported", ("Tw", "Ts", "Tr")),
                            ("_ai_reported", ("Tw", "Ts", "Tr")), ("limits", ("Tw_max",)))
    for field in fields
}
PUBLIC_LOAD_CASE_PATHS = frozenset({*_LOAD_CASE_PATHS, "/load_case", "/meta"})
PUBLIC_COMPARABILITY_PATHS = frozenset({
    *PUBLIC_LOAD_CASE_PATHS,
    *(f"/{field}" for field in (*_OPERATING_FIELDS, *_CONTEXT_FIELDS)),
    *(f"/meta/{field}" for field in _CONTEXT_FIELDS),
    "/limits/temperature_type",
    *(f"/params/{param}/value" for param in (*_OPERATING_PARAMS, *_CONTEXT_PARAMS)),
    *(f"/params/{param}/{field}" for param in _PUBLIC_PARAMS
      for field in ("unit", *(f"palette/{tag}" for tag in MIX_BLOCKING))),
})
_EXECUTION_FIELDS = ("status", "executed", "required", "declared", "applicable", "reason", "applicability_reason",
                     "missing_fields", "rejected_fields", "invalid_units", "anomaly", "finding_codes")
_VIEW_METADATA = {"confirmation_set", "equivalence_verified", "_declared_input", "_input_basis", "_archive_states",
                  "_archive_warning", "_archive_checks_unknown", "_view_conflicts", "_thermal_copy_conflict",
                  ARCHIVE_STRUCTURE_FIELD}
ARCHIVE_EVIDENCE_CONFLICT = "archive_evidence_conflict"
AUDIT_VIEW_EVIDENCE_CONFLICT = "audit_view_evidence_conflict"
DECLARATION_EVIDENCE_MISSING = "declaration_evidence_missing"
DECLARATION_EVIDENCE_INVALID = "declaration_evidence_invalid"
_PUBLIC_ARCHIVE_CHECKS = CHECK_REQUIREMENTS.keys() | OPTIONAL_CHECK_REQUIREMENTS.keys()
_THERMAL_REPORT_FIELDS = {"model", "coupling", "temperature", "verdict_point", "verdict_box",
                          "box_coupling", "stress_tests"}
_BASIS_CHECKS = ("I1_thermal_kcl", "I2_implied_resistance")
_BASIS_FIELDS = ("Peddy", "Tref", "alpha")
_THERMAL_FIELDS = {
    check: set(CHECK_REQUIREMENTS[check]) | set(_BASIS_FIELDS) | {"Ts", "Tr", "Tw_max"}
    for check in _BASIS_CHECKS
}
_THERMAL_FIELDS["I1_thermal_kcl"].update(("Rrs", "Tw_unc", "Tr_unc", "Tw_uncertainty", "Tr_uncertainty"))
_THERMAL_FIELDS["I2_implied_resistance"].update(("A_case", "Rsa"))
_BASIS_SOURCES = ("explicit", "default", "rejected", "not_used", "unknown")


def _record(value) -> dict:
    return value if isinstance(value, dict) else {}


def load_case_claims(document: dict) -> dict:
    """只读取已知案内路径和明确的工况枚举。"""
    claims = {"/load_case": document.get("load_case"),
              "/meta": _record(document.get("meta")).get("load_case")}
    for path in _LOAD_CASE_PATHS:
        _, section, field, _, _ = path.split("/")
        record = _record(_record(document.get(section)).get(field))
        claims[path] = _record(record.get("palette")).get("load_case")
    return {path: value for path, value in claims.items() if value in PALETTE_ENUMS["load_case"]}


def load_case_conflict_paths(claims: dict) -> list[str]:
    """返回互斥声明的位置。"""
    return sorted(claims) if len(set(claims.values())) > 1 else []


def _context_path(path):
    parts = path.split("/")
    section = parts[2]
    if section == "params":
        return f"/params/{parts[3]}/value"
    if section == "meta" and len(parts) > 3:
        if parts[3] == "operating_point" or len(parts) == 4 and parts[3] in _CONTEXT_FIELDS:
            return "/meta/" + parts[3]
    return "/" + section


def _declared_context_changes(before, after):
    """复用设计对比的工况别名、单位及轮内冲突检查。"""
    def basis(document):
        meta = _record(document.get("meta"))
        point = _record(document.get("operating_point"))
        draft = _record(_record(document.get("audit_draft")).get("identity"))
        point_id = next((value for value in (
            document.get("point_id"), document.get("operating_point_id"), document.get("operating_point"),
            meta.get("point_id"), meta.get("operating_point_id"), meta.get("operating_point"),
            point.get("id"), point.get("point_id"), point.get("operating_point_id"), draft.get("point_id"),
        ) if isinstance(value, str) and value), None)
        facts, issues, _, _ = _case_basis(document, point_id, None)
        for prefix, records in (("/input", document), ("/input/meta", meta)):
            for name in _STEADY:
                if records.get(name) is True:
                    facts["steady_conflict"][prefix + "/" + name] = True
        invalid = set()
        for issue in issues:
            path = issue.get("path", "")
            if issue["code"] != "unit_conflict" or path.rsplit("/", 1)[-1] not in _CONTEXT_PARAMS:
                continue
            record = document
            for part in path.split("/")[2:]:
                record = record[int(part)] if isinstance(record, list) else _record(record).get(part)
            legacy_unitless = (path.startswith("/input/params/") and path.rsplit("/", 1)[-1] in _OPERATING_PARAMS
                               and _record(record).get("unit") is None)
            if not legacy_unitless:
                invalid.add(_context_path(path))
        return facts, issues, invalid

    (old, old_issues, old_invalid), (new, new_issues, new_invalid) = (
        basis(document) for document in (before, after)
    )
    changed = {_context_path(issue["path"]) for issue in (*old_issues, *new_issues)
               if issue["code"] in _CONTEXT_CONFLICTS}
    unavailable = old_invalid | new_invalid
    for group in old.keys() | new.keys():
        if group.split(":")[0] not in _CONTEXT_CONFLICTS:
            continue
        prior, current = old.get(group, {}), new.get(group, {})
        old_values, new_values = set(prior.values()), set(current.values())
        if len(old_values) > 1 or len(new_values) > 1 or old_values and new_values and old_values != new_values:
            changed.update(_context_path(path) for path in prior.keys() | current.keys())
        elif bool(prior) != bool(current):
            unavailable.update(_context_path(path) for path in prior.keys() | current.keys())
    return changed & PUBLIC_COMPARABILITY_PATHS, unavailable & PUBLIC_COMPARABILITY_PATHS


def _point_identity_claims(document):
    """仅取所属案例顶层和 meta 中明确申报的标量工况标识。"""
    return {prefix + "/" + field: records[field]
            for prefix, records in (("", document), ("/meta", _record(document.get("meta"))))
            for field in _POINT_ID_FIELDS if _text(records.get(field))}


def _explicit_context_changes(before, after):
    """比较明确温度类型和工况标识，忽略非目标行和回放设置。"""
    def temperatures(document):
        keys = (("", document), ("/meta", _record(document.get("meta"))),
                ("/limits", _record(document.get("limits"))))
        return {prefix + "/temperature_type": records["temperature_type"]
                for prefix, records in keys if "temperature_type" in records}

    old_types, new_types = (temperatures(document) for document in (before, after))
    known_types = tuple({path: value for path, value in values.items()
                         if isinstance(value, str) and value in TEMP_TYPES}
                        for values in (old_types, new_types))
    old_known, new_known = known_types
    unavailable = {path for recorded, known, other in ((old_types, old_known, new_known),
                                                       (new_types, new_known, old_known))
                   for path, value in recorded.items() if path not in known and (value is not None or path in other)}
    if old_known and not new_known:
        unavailable.update(old_known)
    old_ids, new_ids = (_point_identity_claims(document) for document in (before, after))
    if old_ids and not new_ids:
        unavailable.update(old_ids)
    changed = set()
    for old, new in (known_types, (old_ids, new_ids)):
        old_values, new_values = set(old.values()), set(new.values())
        if len(old_values) > 1 or len(new_values) > 1 or old_values and new_values and old_values != new_values:
            changed.update(old.keys() | new.keys())
    return changed, unavailable


def _audit_comparability(before, after, left, right, *, scope_change, version_change) -> tuple[str, list[str]]:
    if scope_change:
        return "configuration_changed", []
    if version_change:
        return "version_changed", []
    if not before.get("audit_case_id_sha256") or before["audit_case_id_sha256"] != after.get("audit_case_id_sha256"):
        return "pairing_not_verified", []
    a, b = (view.get("_declared_input") for view in (left, right))
    if not isinstance(a, dict) or not isinstance(b, dict) or "UNKNOWN" in (left["status"], right["status"]):
        return "context_unavailable", []

    context_paths = [f"/{key}" for key in _OPERATING_FIELDS
                     if key not in ("meta", *_POINT_ID_FIELDS) and a.get(key) != b.get(key)]
    for prefix, old, new in (("", a, b), ("/meta", _record(a.get("meta")), _record(b.get("meta")))):
        old_point, new_point = old.get("operating_point"), new.get("operating_point")
        if (isinstance(old_point, dict) or isinstance(new_point, dict)) and old_point != new_point:
            context_paths.append(prefix + "/operating_point")
    other_meta = [{key: value for key, value in _record(document.get("meta")).items()
                   if key not in _CONTEXT_FIELDS} for document in (a, b)]
    if other_meta[0] != other_meta[1]:
        context_paths.append("/meta")
    declared_changes, unavailable = _declared_context_changes(a, b)
    context_paths.extend(declared_changes)
    explicit_changes, explicit_unavailable = _explicit_context_changes(a, b)
    context_paths.extend(explicit_changes)
    unavailable.update(explicit_unavailable)
    old_load, new_load = load_case_claims(a), load_case_claims(b)
    context_paths.extend(load_case_conflict_paths(old_load))
    context_paths.extend(load_case_conflict_paths(new_load))
    load_paths = old_load.keys() | new_load.keys()
    # 同一参数的 palette 变化继续沿用已有测量口径分类。
    same_parameter = all(path.startswith("/params/") for path in load_paths) and any(
        old_load[path] != new_load[path] for path in old_load.keys() & new_load.keys()
    )
    if (old_load and new_load and set(old_load.values()) != set(new_load.values()) and not same_parameter):
        context_paths.extend(load_paths)
    reason = "operating_context_changed" if context_paths else None
    if old_load and not new_load and not reason:
        context_paths.extend(old_load)
        reason = "context_unavailable"
    if not reason and unavailable:
        reason = "context_unavailable"
        context_paths.extend(unavailable)
    a_params, b_params = _record(a.get("params")), _record(b.get("params"))
    for key in _OPERATING_PARAMS:
        old_value = _record(a_params.get(key)).get("value")
        new_value = _record(b_params.get(key)).get("value")
        if old_value != new_value:
            param_reason = "context_unavailable" if old_value is None or new_value is None else "operating_context_changed"
            # 首项仍决定原因，后续只收集触发同一原因的位置。
            reason = reason or param_reason
            if reason == param_reason:
                context_paths.append(f"/params/{key}/value")
    if reason:
        return reason, sorted(set(context_paths))

    basis_changed = False
    basis_paths = set()
    for key in a_params.keys() & b_params.keys():
        first, second = _record(a_params[key]), _record(b_params[key])
        palettes = (_record(first.get("palette")), _record(second.get("palette")))
        fields = [f"palette/{tag}" for tag in MIX_BLOCKING if palettes[0].get(tag) != palettes[1].get(tag)]
        if first.get("unit") != second.get("unit"):
            fields.append("unit")
        basis_changed |= bool(fields)
        if key in _PUBLIC_PARAMS:
            basis_paths.update(f"/params/{key}/{field}" for field in fields)
    return ("measurement_basis_changed" if basis_changed else "comparable"), sorted(basis_paths)

def _execution_view(view: dict, *, omit_checks=False) -> dict:
    """只投影可直接观察的执行事实，省略残差、阈值及工程证据数值。"""
    def fields(record):
        return {key: record[key] for key in _EXECUTION_FIELDS if key in record}

    if omit_checks:
        return {key: view.get(key) for key in ("status", "execution_status")}
    checks = {}
    for name, check in view["checks"].items():
        checks[name] = fields(check)
        if "nodes" in check:
            checks[name]["nodes"] = {node: fields(record) for node, record in _record(check["nodes"]).items()
                                     if isinstance(record, dict)}
    return {"status": view["status"], "execution_status": view["execution_status"],
            "coverage": view.get("coverage"), "checks": checks}


def _engineering_view(view: dict, *, omit_thermal=False, omit_checks=False) -> dict:
    result = {key: value for key, value in view.items() if key not in _VIEW_METADATA}
    if omit_checks:
        result.pop("checks", None)
        result.pop("coverage", None)
    if omit_thermal:
        result["report"] = {key: value for key, value in _record(result.get("report")).items()
                            if key not in _THERMAL_REPORT_FIELDS}
        engineering = {key: value for key, value in _record(result.get("engineering")).items()
                       if key != "thermal_equilibrium"}
        if "thermal_interval_coverage" in engineering:
            engineering["thermal_interval_coverage"] = {
                key: value for key, value in _record(engineering["thermal_interval_coverage"]).items()
                if key not in ("winding", "rotor")
            }
        result["engineering"] = engineering
    return result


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


def _qualify_thermal_resolution(events, basis_changes, left, right):
    """按判据依赖核对两轮声明，仅修饰比较事件。"""
    before, after = (view.get("_declared_input") for view in (left, right))
    if (left.get("_archive_checks_unknown") or right.get("_archive_checks_unknown")
            or not isinstance(before, dict) or not isinstance(after, dict)):
        return events
    old_facts, _, _, _ = _case_basis(before, None, None)
    new_facts, _, _, risks = _case_basis(after, None, None)

    for check in _BASIS_CHECKS:
        path = "/checks/" + check
        old_check, new_check = (view["checks"].get(check, {}) for view in (left, right))
        old_nodes, new_nodes = _record(old_check.get("nodes")), _record(new_check.get("nodes"))
        for node, prior in sorted(old_nodes.items()):
            current = new_nodes.get(node, {})
            node_path = path + "/nodes/" + node
            if not (_record(prior).get("declared") and isinstance(current, dict) and not current.get("declared")):
                continue
            loss = next((event for event in events if event["code"] == "coverage_lost" and event["path"] == node_path),
                        None)
            if loss is None:
                loss = {"code": "coverage_lost", "path": node_path, "before": prior, "after": current or None}
                if (check == "I2_implied_resistance" and node == "Tw"
                        and "declared" in current and current["declared"] is None):
                    loss["reason"] = DECLARATION_EVIDENCE_INVALID
                elif node != "Tw" or "declared" in current:
                    loss["reason"] = "declaration_withdrawn"
                events.append(loss)
            # Tw 的声明缺省只表示归档缺证。已有明确未执行时保留原覆盖事实。
            if (node == "Tw" and "declared" not in current and current.get("executed") is not False
                    and current.get("status") not in ("SKIPPED", "NOT_APPLICABLE", "NOT_EXECUTED")):
                loss["reason"] = DECLARATION_EVIDENCE_MISSING
        resolved = [event for event in events
                    if (event["code"] == "anomaly_resolved" or event.get("finding_code") == I2_RWS_FINDING)
                    and (event["path"] == path or event["path"].startswith(path + "/nodes/"))]
        if not resolved:
            continue
        fields = _THERMAL_FIELDS[check]

        def relevant(claim_path):
            return any(part.rsplit(".", 1)[-1] in fields for part in claim_path.split("/"))

        changes = []
        withdrawn_method = False
        previous_basis = left.get("_input_basis")
        unused_methods = {
            f"method_conflict:{row['field']}:method" for row in previous_basis or []
            if isinstance(row, dict) and row.get("check") == check and row.get("source") == "not_used"
            and row.get("field") in _BASIS_FIELDS
        } if isinstance(previous_basis, list) else set()
        for group in sorted(old_facts.keys() | new_facts.keys()):
            old, new = ({p: v for p, v in facts.get(group, {}).items() if relevant(p)}
                        for facts in (old_facts, new_facts))
            if group.split(":")[0] not in ("method_conflict", "node_conflict"):
                continue
            if group == "node_conflict":
                limit_path = "/input/limits/temperature_type"
                old, new = ({p: v for p, v in facts.get(group, {}).items()
                             if (p == limit_path or relevant(p)) and v in TEMP_TYPES}
                            for facts in (old_facts, new_facts))
            method_removed = group.endswith(":method") and bool(old) and not new and group not in unused_methods
            withdrawn_method |= method_removed
            old_claims, new_claims = ({_canonical(value) for value in claims.values()} for claims in (old, new))
            if method_removed or len(new_claims) > 1 or old_claims and new_claims and old_claims != new_claims:
                changes.append({
                    "before": [{"path": p, "value": old[p]} for p in sorted(old)],
                    "after": [{"path": p, "value": new[p]} for p in sorted(new)],
                })

        old_unc, new_unc = (_record(_record(row.get("evidence")).get("declared_uncertainty_K"))
                            for row in (old_check, new_check))
        widened = check == "I1_thermal_kcl" and any(
            (new_unc.get(node) or 0) > (old_unc.get(node) or 0) for node in ("Tw", "Tr")
        )
        proof = _record(_record(after.get("audit_draft")).get("fields"))
        unconfirmed = (
            any(risk["code"] in ("unverified_input", "input_not_converged") and relevant(risk["path"])
                for risk in risks)
            or any(relevant(target) and "csv" in _record(record) for target, record in proof.items())
            or any("fem_transient" in new_facts.get(f"method_conflict:{node}:method", {}).values()
                   for node in ("Tw", "Ts", "Tr") if node in fields)
        )
        node_loss = any(event["code"] == "coverage_lost" and event["path"].startswith(path + "/nodes/")
                        for event in events)
        kinds = {change["kind"] for change in basis_changes or [] if change["check"] == check}
        reason = ("node_coverage_lost" if node_loss else
                  "input_basis_weakened" if widened or unconfirmed or withdrawn_method or "weakened" in kinds else
                  "input_basis_unknown" if basis_changes is None or "unknown" in kinds else
                  "measurement_basis_changed" if changes else None)
        if reason:
            for event in resolved:
                if event["code"] == "anomaly_resolved":
                    event["original_code"] = event["code"]
                event.update(code="anomaly_resolution_needs_review", reason=reason)
                if event["after"].get("anomaly") is False:
                    event.pop("finding_code", None)
                if changes:
                    event["measurement_basis_changes"] = changes
    return events


def _compare_pair(left_manifest, right_manifest, before, after, left_view, right_view):
    from .execution_archive import EXECUTION_RECEIPT_CONFLICT

    left, left_problem = left_view
    right, right_problem = right_view
    result = {"before": _trace(left_manifest, before, left_problem, view=left),
              "after": _trace(right_manifest, after, right_problem, view=right),
              "factors": [], "changes": [], "coverage_events": []}
    warnings = []
    if before["kind"] == "audit":
        result["basis_changes"] = None
        warnings = _archive_pair_warnings(left, right)
        if warnings:
            result["archive_warnings"] = warnings
    if left_problem or right_problem or not left or not right:
        return {**result, "comparison": "unavailable"}
    if any(result[side]["execution_status"] in ("EXECUTION_ERROR", "INPUT_ERROR") for side in ("before", "after")):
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
    if any(warning["code"] == EXECUTION_RECEIPT_CONFLICT for warning in warnings):
        return {**result, "comparison": "needs_review", "engineering_comparability": ARCHIVE_EVIDENCE_CONFLICT}
    if unavailable_archive_structure(left) or unavailable_archive_structure(right):
        return {**result, "comparison": "unavailable", "engineering_comparability": "context_unavailable"}
    omit_thermal = not mapping and any(view.get("_archive_warning") or view.get("_thermal_copy_conflict")
                                       for view in (left, right))
    omit_checks = not mapping and any(view.get("_archive_checks_unknown") for view in (left, right))
    if not mapping:
        comparability, paths = _audit_comparability(before, after, left, right, scope_change=scope_change,
                                                    version_change=version_change)
        if paths:
            result["comparability_paths"] = paths
        if omit_checks and comparability == "comparable":
            comparability = "context_unavailable"
        comparable = comparability == "comparable"
        result["engineering_comparability"] = ARCHIVE_EVIDENCE_CONFLICT if comparable and warnings else comparability
        if comparable:
            result["basis_changes"] = _basis_changes(left, right)
    if input_change or scope_change:
        changes = list(_diff({k: before.get(k) for k in inputs}, {k: after.get(k) for k in inputs}, "/input"))
        changes.extend(_diff(config_a, config_b, "/configuration"))
        if not mapping:
            if comparable:
                changes.extend(_diff(left["_declared_input"], right["_declared_input"], "/input/fields"))
            if comparable:
                prior, current = (_engineering_view(view, omit_thermal=omit_thermal) for view in (left, right))
            else:
                prior, current = (_execution_view(view, omit_checks=omit_checks) for view in (left, right))
            changes.extend(_diff(prior, current))
            if "UNKNOWN" not in (left["status"], right["status"]):
                events = _coverage_events(prior, current, comparable=comparable, archive_views=(left, right))
                result["coverage_events"] = _qualify_thermal_resolution(events, result["basis_changes"], left, right)
        return {**result, "comparison": "multifactor" if len(factors) > 1 else factors[0], "changes": changes}
    if (mapping and (not left.get("equivalence_verified") or not right.get("equivalence_verified"))) or (
        not mapping and "UNKNOWN" in (left.get("status"), right.get("status"))
    ):
        return {**result, "comparison": "needs_review"}
    changes = list(_diff(*(_engineering_view(view, omit_thermal=omit_thermal, omit_checks=omit_checks)
                           for view in (left, right))))
    if len(factors) > 1:
        classification = "multifactor"
    elif order_change and changes:
        classification = "needs_review"
    elif factors:
        classification = factors[0]
    elif warnings and not changes:
        classification = "needs_review"
    else:
        classification = "engineering_changed" if changes else "same_engineering"
    if not mapping:
        result["coverage_events"] = _qualify_thermal_resolution(
            _coverage_events(left, right, comparable=comparable), result["basis_changes"], left, right)
    return {**result, "comparison": classification, "changes": changes}


def compare_entries(before: dict, after: dict, before_views: dict, after_views: dict) -> dict:
    """只按两侧唯一稳定标识配对，重复正式 case_id 也留作待复核。"""
    def trace(manifest, row, views):
        view, problem = views[row["sequence"]]
        return _trace(manifest, row, problem, view=view)

    def group(manifest, views):
        grouped = defaultdict(list)
        audit_ids = Counter(row.get("audit_case_id_sha256") for row in manifest["entries"]
                            if row.get("audit_case_id_sha256"))
        orphans = []
        for row in manifest["entries"]:
            if row.get("key_sha256"):
                grouped[row["kind"], row["key_sha256"]].append(row)
            else:
                orphans.append(trace(manifest, row, views))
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
            entry = {"comparison": "duplicate_identity" if duplicate else "unpaired",
                     "before": [trace(before, row, before_views) for row in left],
                     "after": [trace(after, row, after_views) for row in right]}
            if not duplicate and any(unavailable_archive_structure(item) for item in (*entry["before"], *entry["after"])):
                entry.update(comparison="unavailable", engineering_comparability="context_unavailable")
            rows.append(entry)
        else:
            a, b = left[0], right[0]
            rows.append(_compare_pair(before, after, a, b, before_views[a["sequence"]], after_views[b["sequence"]]))
    rows.extend({"comparison": "missing_pairing_identity", "before": item, "after": None} for item in first_orphans)
    rows.extend({"comparison": "missing_pairing_identity", "before": None, "after": item} for item in second_orphans)
    return {"comparison_version": 1, "before_run": before["run_id"], "after_run": after["run_id"],
            "before_build": before["build"], "after_build": after["build"],
            "counts": dict(Counter(row["comparison"] for row in rows)), "entries": rows}

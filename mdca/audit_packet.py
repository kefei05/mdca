"""投影已经核验的两轮热审资料，只向离线包发布白名单字段。"""
from collections import Counter
from http import HTTPStatus
from math import isfinite

from .audit_loop import (
    AuditLoopError, _archive_root, _comparison, _digest, _invalid, _load, _mismatch, _ref,
    _require_archive_structure, _revision_input,
)
from .audit_core import _norm_unit
from .audit_result import THERMAL_REQUIRED
from .audit_revision import _FIELDS, _catalog, _interval_unit_change, _prepare
from .comparison_resistance import I2_RWS_FINDING, I2_RWS_REVIEW_REASONS, i2_finding_codes
from .execution_archive import EXECUTION_ARCHIVE_FIELD, EXECUTION_RECEIPT_CONFLICT
from .replay import ReplayError
from .replay_compare import (
    ARCHIVE_EVIDENCE_CONFLICT, AUDIT_VIEW_EVIDENCE_CONFLICT, DECLARATION_EVIDENCE_INVALID,
    DECLARATION_EVIDENCE_MISSING, _canonical,
)
from .thermal_receipt import INVALID_THERMAL_EQUILIBRIUM


_STATES = {"PASS", "BLOCK", "INCOMPLETE"}
_STATUS = {"EXECUTED", "PARTIAL", "SKIPPED", "NOT_EXECUTED", "NOT_APPLICABLE"}
_NODES = {"Tw", "Ts", "Tr"}
_FIELDS_AND_UNITS = {**_FIELDS, "params.A_case": "m2", "reported.Tr_unc": "K"}
_UNIT = set(_FIELDS_AND_UNITS.values()) | {"kW"}
_VALUE_STATE = {"retained", "modified", "default", "missing", "rejected"}
_REASONS = {
    "missing_fields", "dependency_rejected", "precondition_unmet", "thermal_nodes_unreviewed",
    "node_not_declared", "no_steady_state", "not_applicable", "inversion_precondition_unmet",
    "stator_comparison_tolerance_not_approved", "invalid_unit", "invalid_value",
    "upstream_rejected", "conflicting_declarations", "unsupported_uncertainty_source",
    "unit_missing", "non_finite_value", "non_positive_value", "node_coverage_lost",
    "declaration_withdrawn", "input_basis_weakened", "input_basis_unknown", "measurement_basis_changed",
    "required_checks_not_executed", "required_nodes_not_executed",
    "required_checks_executed_without_anomaly", "missing_evidence", "source_evidence_rejected",
}
_WINDING_COVERAGE_REASONS = _REASONS | {DECLARATION_EVIDENCE_MISSING}
_I2_WINDING_COVERAGE_REASONS = _WINDING_COVERAGE_REASONS | {DECLARATION_EVIDENCE_INVALID}
_ANOMALIES = {
    "I1_feedback_unstable", "I1_kcl_violation", "I2_non_positive_temp_rise",
    "I2_negative_implied_R", "I2_negative_implied_Rrs", "I2_negative_implied_Rws",
    "I2_cooling_regime_mismatch", "V1_unit", "V1_missing", "V1_plugin_missing",
    "V2_unverified", "V2_optimistic", "V3_palette_mix", "V5_interval", "V6_positive",
    "P0_contract", "P1_source_hash", "P2_temp_basis", "S0_scaling_input",
}
_CANDIDATES = {"kcl_missing_pcu_in_rsa", "unconverged_cold", "unconverged_1step",
               "kcl_pfe_through_rws", "kcl_missing_peddy"}
_EVENTS = {"coverage_lost", "coverage_gained", "anomaly_resolved",
           "anomaly_persists", "anomaly_resolution_needs_review"}
_COMPARABILITY = {"comparable", "measurement_basis_changed", "operating_context_changed",
                  "configuration_changed", "version_changed", "context_unavailable",
                  "pairing_not_verified", "design_changed"}
_ARCHIVE_CONFLICT_CODES = (INVALID_THERMAL_EQUILIBRIUM, AUDIT_VIEW_EVIDENCE_CONFLICT, EXECUTION_RECEIPT_CONFLICT)
_FIELD_BY_NAME = {field.split(".")[1]: field for field in _FIELDS_AND_UNITS}
_FIELD_BY_NAME.update(Tw_uncertainty="reported.Tw_unc", Tr_uncertainty="reported.Tr_unc")


class _Projection:
    """从单个包内分配证据代号，不复制证据内容或摘要。"""

    def __init__(self):
        self.aliases = {}
        self.notices = set()

    def choose(self, value, allowed):
        if value is None or isinstance(value, str) and value in allowed:
            return value
        self.notices.add("details_omitted")
        return None

    def number(self, value):
        if type(value) in (float, int):
            try:
                if isfinite(value):
                    return value
            except OverflowError:
                pass
        if value is not None:
            self.notices.add("details_omitted")
        return None

    def codes(self, values, allowed):
        return sorted({code for value in values
                       if (code := self.choose(value, allowed)) is not None})

    def alias(self, value, side):
        if value is None or value == "":
            return None
        # 两轮的代号分区。相同文字跨轮出现时也不暗示依据等价。
        aliases = self.aliases.setdefault(side, {})
        key = _canonical(value)
        if key not in aliases:
            aliases[key] = f"E-{side}-{len(aliases) + 1:02d}"
        return aliases[key]

    def declaration(self, row, side):
        evidence = row.get("evidence")
        if evidence is None:
            evidence = row.get("source")
        return {"state": self.choose(row.get("state"), _VALUE_STATE),
                "value": self.number(row.get("value")),
                "unit": self.choose(row.get("unit"), _UNIT),
                "evidence_alias": self.alias(evidence, side)}

    def requests(self, side, check_id, node, record):
        required = record.get("required") is True
        for name in record.get("missing_fields", []):
            yield self.request(side, check_id, node, name, "missing_fields", required)
        for name, reasons in record.get("rejected_fields", {}).items():
            for reason in reasons:
                yield self.request(side, check_id, node, name, reason, required)

    def request(self, side, check_id, node, name, reason, required):
        field = _FIELD_BY_NAME.get(name)
        if field is None:
            self.notices.add("details_omitted")
        return {"side": side, "field": field, "check_id": check_id, "node": node, "required": required,
                "reason": self.choose(reason, _REASONS),
                "target_unit": _FIELDS_AND_UNITS.get(field)}

    def temperatures(self, evidence, node):
        residual = self.number(evidence.get(node + "_residual_K"))
        if residual is None:
            return None
        return {"declared_C": self.number(evidence.get(node + "_reported_C")),
                "reference_C": self.number(evidence.get(node + "_model_C")),
                "residual_K": residual, "threshold_K": self.number(evidence.get(node + "_limit_K"))}

    def round(self, catalog, side, requests):
        checks = []
        anomalies = self.codes(catalog["events"], _ANOMALIES)
        for check in catalog["checks"]:
            check_id = check["check"]
            nodes = []
            for node, item in sorted(check.get("nodes", {}).items()):
                if self.choose(node, _NODES) is None:
                    continue
                if "status" not in item:
                    raise _mismatch()
                nodes.append({"node": node, "status": self.choose(item["status"], _STATUS),
                              "required": item.get("required") is True,
                              "reason": self.choose(item.get("reason"), _REASONS),
                              "comparison": self.temperatures(item.get("evidence") or {}, node)})
                if item.get("declared") is True:
                    requests.extend(self.requests(side, check_id, node, item))
            if check.get("required") is True:
                requests.extend(self.requests(side, check_id, None, check))
            evidence = check.get("evidence") or {}
            measured = evidence.get("comparison") or {}
            feedback = None
            resistance = None
            if check_id == "I1_thermal_kcl" and "gain" in measured:
                feedback = {"gain": self.number(measured["gain"]),
                            "threshold": self.number(measured.get("gain_threshold"))}
            rws = measured.get("Rws_given_Rsa", measured.get("Rws"))
            if check_id == "I2_implied_resistance" and rws is not None:
                resistance = {"value_K_per_W": self.number(rws),
                              "threshold_K_per_W": self.number(measured.get("threshold"))}
            if "status" not in check:
                raise _mismatch()
            finding_codes = check.get("finding_codes", [])
            if check_id == "I2_implied_resistance":
                i2_codes = i2_finding_codes(finding_codes)
                # 冷却量级提示为 REVIEW，原本不进入工程异常清单。
                allowed = set(anomalies) | {"I2_cooling_regime_mismatch"}
                projected = tuple(code for code in (i2_codes or ()) if code in allowed)
                if i2_codes is None or len(projected) != len(finding_codes):
                    self.notices.add("details_omitted")
                finding_codes = projected
            checks.append({"check_id": check_id, "status": self.choose(check["status"], _STATUS),
                           "required": check.get("required") is True,
                           "reason": self.choose(check.get("reason"), _REASONS),
                           "anomalies": self.codes(finding_codes, _ANOMALIES),
                           "nodes": nodes, "comparison": self.temperatures(measured, "Tw"),
                           "feedback": feedback, "resistance": resistance})
        coverage = Counter(check["status"] for check in checks if check["required"])
        candidates = []
        for candidate in catalog["candidates"]:
            code = self.choose(candidate.get("fingerprint"), _CANDIDATES)
            if code is not None:
                candidates.append({"code": code, "value_C": self.number(candidate.get("value_C")),
                                   "difference_K": self.number(candidate.get("diff_K"))})
        required = sum(coverage.values())
        return {"state": self.choose(catalog["status"], _STATES), "checks": checks,
                "status_reasons": self.codes(catalog["status_reasons"], _REASONS | _ANOMALIES),
                "coverage": {"required_total": required, "required_executed": coverage["EXECUTED"],
                             "required_partial": coverage["PARTIAL"],
                             "required_unreviewed": required - coverage["EXECUTED"] - coverage["PARTIAL"]},
                "anomalies": anomalies, "candidates": candidates}

    def events(self, entry):
        result = []
        for event in entry.get("coverage_events", []):
            parts = event["path"].split("/")
            if (len(parts) not in (3, 5) or parts[:2] != ["", "checks"]
                    or parts[2] not in THERMAL_REQUIRED or len(parts) == 5
                    and (parts[3] != "nodes" or parts[4] not in _NODES)):
                self.notices.add("details_omitted")
                continue
            code = self.choose(event["code"], _EVENTS)
            if code is not None:
                reasons = _REASONS
                if code == "coverage_lost" and parts[-2:] == ["nodes", "Tw"]:
                    reasons = (_I2_WINDING_COVERAGE_REASONS if parts[2] == "I2_implied_resistance"
                               else _WINDING_COVERAGE_REASONS)
                scoped = (code == "anomaly_resolution_needs_review" and parts == ["", "checks", "I2_implied_resistance"]
                          and event.get("finding_code") == I2_RWS_FINDING)
                if scoped:
                    reasons = reasons | I2_RWS_REVIEW_REASONS
                projected = {"code": code, "check_id": parts[2],
                             "node": parts[4] if len(parts) == 5 else None,
                             "reason": self.choose(event.get("reason"), reasons)}
                if scoped:
                    projected["finding_code"] = I2_RWS_FINDING
                result.append(projected)
        return result


def _verified_edge(old, new, sequence, *, compare=True):
    """按原案和修订记录重建预期输入以核对归档，避免依赖回执自述。"""
    revision = new["metadata"].get("revision")
    if revision is None or revision["source"]["ref"] != old["summary"]["ref"] or revision["source"]["sequence"] != sequence:
        raise _mismatch()
    if compare:
        before_cases = old["summary"]["cases"][sequence - 1:sequence]
        after_cases = new["summary"]["cases"][:1]
        if any(case.get(EXECUTION_ARCHIVE_FIELD) for case in (*before_cases, *after_cases)):
            for side, cases in (("before", before_cases), ("after", after_cases)):
                for case in cases:
                    _require_archive_structure(case, side=side, code="audit_packet_archive_conflict")
    document, before = _catalog(old, sequence)
    input_document, after = _catalog(new, 1, side="after")
    bound = "revision_sha256" in input_document.get("audit_draft", {})
    try:
        edits = {change["field"]: change["after"]["evidence"] for change in revision["changes"]}
        if len(edits) != len(revision["changes"]):
            raise _mismatch()
        data, preview = _prepare({"reason": revision["reason"], "edits": edits}, document, before,
                                 archived=True)
        if not preview["ready"]:
            raise _mismatch()
        if bound:
            data = _revision_input(data, revision)
        if (_digest(data) != after["source"]["sha256"]
                or any(_canonical(revision[key]) != _canonical(preview[key])
                       for key in ("source", "changes", "reason"))):
            raise _mismatch()
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise _mismatch() from None
    if not compare:
        return before, after, preview["changes"], None, bound
    comparison = _comparison(old, new)
    entries = comparison["entries"]
    if len(entries) != 1:
        raise _mismatch()
    entry = entries[0]
    if ((entry.get("before") or {}).get("case_sequence") != sequence
            or (entry.get("after") or {}).get("case_sequence") != 1):
        raise _mismatch()
    return before, after, preview["changes"], entry, bound


def _interval_declarations(run, catalog):
    document, _ = _case_artifacts(run, catalog)
    intervals = {}
    for field in _FIELDS_AND_UNITS:
        section, name = field.split(".")
        records = document.get(section)
        raw = records.get(name) if isinstance(records, dict) else None
        if isinstance(raw, dict) and raw.get("interval") is not None:
            intervals[field] = raw
    return intervals


def _interval_edge(before, after, changes, bound):
    """只沿已核验且原区间持续保留的字段追查来源。"""
    edited = {row["field"] for row in changes if row["after"]["evidence"]["mode"] == "manual"}
    for field, raw in after.items():
        prior = before.get(field)
        if prior is None or _canonical(prior["interval"]) != _canonical(raw["interval"]):
            yield field, "none"
        elif not bound:
            yield field, "unresolved"
        elif field in edited and field in _FIELDS and _interval_unit_change(field, prior):
            unit = prior.get("unit")
            yield field, "unit_change" if isinstance(unit, str) and unit.strip() else "unresolved"
        else:
            yield field, None


def _case_artifacts(run, catalog):
    entry = run["summary"]["cases"][catalog["source"]["sequence"] - 1]["entry"]
    return run["inputs"][entry], run["reports"][entry]


def _interval_history(root, run, catalog, pending, seen):
    """整个包共用一次回溯，最多读取三份额外归档。"""
    origins = {}
    for depth in range(4):
        if not pending:
            break
        revision = run["metadata"].get("revision")
        if revision is None:
            document, _ = _case_artifacts(run, catalog)
            draft = document.get("audit_draft")
            if not isinstance(draft, dict) or "revision_sha256" not in draft:
                origins.update(dict.fromkeys(pending, "none"))
            break
        if depth == 3:
            break
        try:
            source = revision["source"]
            ref = _ref(source["ref"])
            if ref["run_id"] in seen:
                break
            seen.add(ref["run_id"])
            parent = _load(root, ref, retain_inputs=True)
            parent_catalog, _, changes, _, bound = _verified_edge(parent, run, source["sequence"], compare=False)
        except (AuditLoopError, ReplayError, OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            break
        if not bound:
            break
        parent_intervals = _interval_declarations(parent, parent_catalog)
        remaining = {}
        for field, origin in _interval_edge(parent_intervals, pending, changes, bound):
            if origin is None:
                remaining[field] = parent_intervals[field]
            else:
                origins[field] = "inherited" if origin == "unit_change" else origin
        run, catalog, pending = parent, parent_catalog, remaining
    for field in pending:
        origins.setdefault(field, "unresolved")
    return origins


def _packet_declarations(projector, run, catalog, side, intervals, origins):
    rows = {row["field"]: row for row in catalog["rows"] if row["field"] in _FIELDS_AND_UNITS
            and (row["present"] or row["state"] == "default" or row["required"])}
    # 区间只读字段可能不在补件目录，从已核验的原案补齐导出视图。
    for field in sorted(intervals.keys() - rows.keys()):
        raw = intervals[field]
        rows[field] = {"state": "retained", "value": raw.get("value"), "unit": raw.get("unit"),
                       "source": raw.get("source")}

    v5 = {}
    if intervals:
        _, report = _case_artifacts(run, catalog)
        for issue in report.get("validation", {}).get("issues", []):
            if issue.get("code") == "V5_interval" and issue.get("severity") in ("WARN", "BLOCK"):
                for name in issue.get("params", ()):
                    field = "params." + name
                    if v5.get(field) != "BLOCK":
                        v5[field] = issue["severity"]

    declarations = []
    for field, row in rows.items():
        review = {}
        if field in intervals:
            raw = intervals[field]
            original = raw["interval"]
            bounds = [projector.number(value) for value in original] if isinstance(original, list) and len(original) == 2 else None
            bounds = bounds if bounds and None not in bounds else None
            target = _FIELDS_AND_UNITS[field]
            unit = raw.get("unit")
            if bounds is not None and isinstance(unit, str) and _norm_unit(unit) == _norm_unit(target):
                row = {**row, "unit": target}
            review["interval_review"] = {"bounds": bounds, "v5": v5.get(field), "origin": origins[field]}
        declarations.append({"field": field, **projector.declaration(row, side), **review})
    return declarations


def revision_interval_reviews(root, run, catalog):
    """仅返回当前原案经有界核验后可公开的区间证据。"""
    intervals = _interval_declarations(run, catalog)
    if not intervals:
        return []
    origins = _interval_history(root, run, catalog, intervals, {run["summary"]["ref"]["run_id"]})
    rows = _packet_declarations(_Projection(), run, catalog, "before", intervals, origins)
    return [{key: row[key] for key in ("field", "value", "unit", "interval_review")}
            for row in rows if "interval_review" in row]


def _has_archive_conflict(record):
    return (bool(record.get(EXECUTION_ARCHIVE_FIELD)) or record.get("archive_warning") in _ARCHIVE_CONFLICT_CODES
            or record.get("engineering_comparability") == ARCHIVE_EVIDENCE_CONFLICT
            or any(warning.get("code") in _ARCHIVE_CONFLICT_CODES for warning in record.get("archive_warnings", ())))


def review_packet(root, request):
    """验证双轮绑定并返回本机回执与独立可导出的包。"""
    sequence = request.get("sequence")
    if (request.keys() != {"action", "ref", "source_ref", "sequence"}
            or type(sequence) is not int or not 1 <= sequence <= 20):
        raise _invalid()
    ref, source_ref = (_ref(request[key]) for key in ("ref", "source_ref"))
    root = _archive_root(root, create=False)
    old, new = (_load(root, bound, retain_inputs=True) for bound in (source_ref, ref))
    before, after, changes, comparison, bound = _verified_edge(old, new, sequence)
    # v1 不能保留归档冲突。只对已核验的本案两轮与比较边暂停生成。
    selected = old["summary"]["cases"][sequence - 1], new["summary"]["cases"][0]
    if any(_has_archive_conflict(record) for record in (*selected, comparison)):
        raise AuditLoopError(HTTPStatus.CONFLICT, "audit_packet_archive_conflict")
    projector = _Projection()
    requests = []
    rounds = {side: projector.round(catalog, side, requests)
              for side, catalog in (("before", before), ("after", after))}
    before_intervals = _interval_declarations(old, before)
    after_intervals = _interval_declarations(new, after)
    before_origins = _interval_history(root, old, before, before_intervals, {source_ref["run_id"], ref["run_id"]})
    after_origins = {field: before_origins[field] if origin is None else origin
                     for field, origin in _interval_edge(before_intervals, after_intervals, changes, bound)}
    for side, run, catalog, intervals, origins in (
        ("before", old, before, before_intervals, before_origins),
        ("after", new, after, after_intervals, after_origins),
    ):
        rounds[side]["declarations"] = _packet_declarations(projector, run, catalog, side, intervals, origins)
    rows = [{"field": row["field"], **{side: projector.declaration(row[side], side)
                                     for side in ("before", "after")}}
            for row in changes]
    for change, projection in zip(changes, rows):
        evidence = change["after"]["evidence"]
        if not bound and evidence["mode"] == "remove":
            projection["after"]["evidence_alias"] = None
            projector.notices.add("unbound_revision_evidence")
        old_raw = change["before"]["raw"]
        if (change["field"].startswith("params.") and evidence["mode"] == "manual"
                and isinstance(old_raw, dict) and old_raw.get("verified") is True):
            decision = evidence.get("verified")
            new_raw = change["after"]["raw"]
            # 历史记录保留的 true 不代表本轮作出了验证声明。
            if bound and type(decision) is bool and isinstance(new_raw, dict) and new_raw.get("verified") is decision:
                projection["verification"] = "declared_verified" if decision else "declared_unverified"
            else:
                projection["verification"] = "legacy_unrecorded"
                if not bound:
                    projector.notices.add("unbound_revision_evidence")
    packet = {"version": 1, "scope": "thermal", "case_alias": "CASE-01", **rounds, "changes": rows,
              "events": projector.events(comparison),
              "comparability": projector.choose(comparison.get("engineering_comparability"), _COMPARABILITY),
              "requests": list({_canonical(row): row for row in requests}.values())}
    packet["notices"] = sorted(projector.notices)
    return {"binding": {"ref": ref, "source_ref": source_ref, "sequence": sequence}, "packet": packet}

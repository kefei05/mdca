"""从核验过的本地归档编制修订副本。"""
from collections import Counter, OrderedDict
from copy import deepcopy
from http import HTTPStatus
from threading import Lock
from time import monotonic
from unicodedata import category
from uuid import uuid4

from .audit_core import _norm_unit
from .audit_draft import _DEFAULTS, _UNITS, _evidence, _legacy_evidence, _manual
from .audit_loop import (
    AuditLoopError, MAX_CASE_BYTES, _IDENTITY_KEYS, _archive_root, _comparison,
    _HEX64, _digest, _encode, _invalid, _load, _matches, _mismatch, _pairs, _read, _ref,
    _require_archive_structure, _safe_comparison_response, _safe_value, _start,
)
from .audit_result import THERMAL_REQUIRED
from .case_io import CaseInputUnderflow, check_case_input_numbers, loads_case_input
from .design_compare import _case_basis
from .comparison_resistance import i2_finding_codes
from .replay_compare import _OPERATING_FIELDS, _canonical
from .schema import PALETTE_ENUMS, TEMP_TYPES, validate_document

_FIELDS = {**_UNITS, "params.Rrs": "K/W", "reported.Tw_unc": "K"}
_REMOVABLE = {*_DEFAULTS, "reported.Tw_unc", "reported.Tw", "reported.Ts", "reported.Tr"}
_INTERVAL_UNIT_CHANGE = "interval_unit_change_requires_reentry"
_COMMON = {"action", "ref", "sequence"}
_PREVIEW = _COMMON | {"edits", "reason"}
_ACTIONS = {
    "revision": _COMMON, "preview_revision": _PREVIEW,
    "run_revision": _PREVIEW | {"preview_token", "confirmed"},
}
_PREVIEW_TTL = 900
_PREVIEWS = OrderedDict()
_COMPLETED = OrderedDict()
_LOCK = Lock()


def _error(code):
    return AuditLoopError(HTTPStatus.CONFLICT, code)


def _catalog(run, sequence, *, side="before"):
    cases = run["summary"]["cases"]
    if sequence > len(cases):
        raise _invalid()
    case = cases[sequence - 1]
    index = case["entry"]
    report = run["reports"].get(index)
    document = run["inputs"].get(index)
    if report is None or document is None:
        raise AuditLoopError(HTTPStatus.NOT_FOUND, "audit_report_not_found")
    _require_archive_structure(case, side=side)
    engineering = report["engineering_audit"]
    source = {
        "ref": run["summary"]["ref"], "sequence": sequence, "sha256": case["input_sha256"],
        "case_name": case["case_id"], "case_id": case["case_id"],
        **run["metadata"]["identity"],
        "operating_condition": {key: document[key] for key in _OPERATING_FIELDS if key in document},
        "temperature_type": document["limits"].get("temperature_type"),
    }
    draft = document.get("audit_draft", {})
    draft_fields = draft.get("fields", {}) if isinstance(draft, dict) else None
    model = draft.get("model_sha256") if isinstance(draft, dict) else None
    evidence = run["summary"].get("evidence") or {}
    previous = run["metadata"].get("revision", {}).get("source", {})
    source["model_sha256"] = model or evidence.get("model_sha256") or previous.get("model_sha256")
    draft_identity = draft.get("identity", {}) if isinstance(draft, dict) else None
    _, basis_issues, _, _ = _case_basis(document, source["point_id"], None)
    identity_conflict = (
        any(issue["code"] == "point_id_conflict" for issue in basis_issues)
        or any(section[key] != source["point_id" if key == "operating_point_id" else key]
               for section in (document, document.get("meta"))
               if isinstance(section, dict)
               for key in ("design_id", "point_id", "operating_point_id")
               if key in section)
        or model is not None and evidence.get("model_sha256", model) != model
        or source["model_sha256"] is not None and not _matches(_HEX64, source["model_sha256"])
    )
    compatible = (
        not identity_conflict
        and isinstance(draft_identity, dict)
        and all(draft_identity.get(key, source[key]) == source[key] for key in _IDENTITY_KEYS)
        and isinstance(document.get("reported", {}), dict) and isinstance(draft_fields, dict)
        and source["temperature_type"] in TEMP_TYPES
    )
    checks = [check for check in engineering["checks"] if check["check"] in THERMAL_REQUIRED]
    declarations = engineering.get("declarations", {})
    fields = set(_FIELDS)
    for entries in declarations.values():
        fields.update(entry["path"] for entry in entries)
    rows = []
    for path in sorted(fields):
        group, name = path.rsplit(".", 1)
        records = document if group == "$" else document.get(group, {})
        present = isinstance(records, dict) and name in records
        raw = records[name] if present else None
        basis = [row for row in engineering.get("input_basis") or [] if row["path"] == path]
        reasons = []
        for check in checks:
            rejected = check["rejected_fields"].get(name, [])
            missing = name in check["missing_fields"]
            if rejected or missing or check["status"] != "EXECUTED" and name in check["depends_on"]:
                reasons.append({"check_id": check["check"], "reason": check["reason"],
                                "missing": missing, "rejected": rejected})
            for node_name, node in check.get("nodes", {}).items():
                rejected = node.get("rejected_fields", {}).get(name, [])
                missing = name in node.get("missing_fields", [])
                if node.get("declared") and (rejected or missing):
                    reasons.append({"check_id": check["check"], "node": node_name,
                                    "reason": node["reason"], "missing": missing, "rejected": rejected})
        old = draft_fields.get(path) if compatible else None
        default = (any(row["source"] == "default" for row in basis)
                   or isinstance(old, dict) and old.get("mode") == "assumption")
        state = ("rejected" if any(row["rejected"] for row in reasons) else
                 "retained" if present else "default" if default else "missing")
        value = raw.get("value") if isinstance(raw, dict) else raw
        unit = raw.get("unit") if isinstance(raw, dict) else _FIELDS.get(path)
        aliases = set()
        for key, entries in declarations.items():
            if key == name or any(entry["path"] == path for entry in entries):
                aliases.update(entry["path"] for entry in entries if entry["path"] != path)
        editable = (
            compatible and path in _FIELDS and path != "params.Ta" and not aliases
            and (not present or isinstance(raw, dict) or type(raw) in (int, float))
            and (not isinstance(raw, dict) or raw.get("palette") is None or isinstance(raw["palette"], dict))
        )
        rows.append({
            "field": path, "state": state, "value": value, "raw": raw, "unit": unit,
            "target_unit": _FIELDS.get(path), "basis": basis,
            "source": raw.get("source") if isinstance(raw, dict) else None,
            "evidence": old, "present": present, "editable": editable, "reasons": reasons,
            "alternate_declarations": sorted(aliases),
            "required": any(row["missing"] or row["rejected"] for row in reasons),
            "evidence_required": "提供原始申报依据、单位和取值方法" if editable else None,
        })
    candidates = [candidate for check in checks for candidate in
                  (check.get("evidence") or {}).get("Tw_fingerprint_candidates", [])]
    return document, {
        "source": source, "rows": rows, "checks": checks, "candidates": candidates,
        "events": engineering["anomalies"], "status": engineering["status"],
        "status_reasons": engineering["status_reasons"],
        "can_revise": compatible, "revision": run["summary"].get("revision"),
    }


def _check_revision_source_numbers(run, source):
    """新修订从已绑定原件核对物理数值，避免继承旧解码阶段吞掉的非零值。"""
    index = run["summary"]["cases"][source["sequence"] - 1]["entry"]
    entry = run["manifest"]["entries"][index - 1]
    try:
        raw = _read(run["directory"], entry["input"]["file"])
        if _digest(raw) != source["sha256"]:
            raise _mismatch()
        document = loads_case_input(raw.decode("utf-8-sig"), object_pairs_hook=_pairs)
        check_case_input_numbers(document)
    except CaseInputUnderflow:
        raise _error("audit_revision_unrepresentable_source") from None
    except (OSError, ValueError, RecursionError):
        raise _mismatch() from None


def _interval_unit_change(path, raw):
    """没有区间或仅统一同义单位拼写时，无需重新申报区间。"""
    if not isinstance(raw, dict) or raw.get("interval") is None:
        return False
    unit = raw.get("unit")
    return not isinstance(unit, str) or _norm_unit(unit) != _norm_unit(_FIELDS[path])


def _edit_record(path, record, before, evidence_check, *, archived):
    if not before["editable"] or not isinstance(record, dict):
        return "field_not_editable", None
    raw = before["raw"]
    if record.get("mode") == "remove":
        if (path not in _REMOVABLE or not before["present"]
                or record.keys() != {"mode", "evidence"} or not evidence_check(record["evidence"])):
            return "invalid_removal", None
        if isinstance(raw, dict) and (raw.keys() - {"value", "unit", "source", "palette"}
                                     or (raw.get("palette") or {}).keys() - {"method"}):
            return "lossy_removal", None
        return None, None
    convergence = record.get("convergence")
    if record.get("mode") != "manual" or "convergence" in record and (
        not path.startswith("params.") or convergence not in PALETTE_ENUMS["convergence"]
    ):
        return "invalid_record", None
    if not archived and _interval_unit_change(path, raw):
        return _INTERVAL_UNIT_CHANGE, None
    was_verified = path.startswith("params.") and isinstance(raw, dict) and raw.get("verified") is True
    if "verified" in record:
        if not was_verified or type(record["verified"]) is not bool:
            return "invalid_record", None
    elif was_verified and not archived:
        return "verification_required", None
    error, value, palette, _ = _manual(
        path, {key: item for key, item in record.items() if key not in {"convergence", "verified"}},
        target_unit=_FIELDS[path], evidence_check=evidence_check,
    )
    if error:
        return error, None
    if (path == "limits.Tw_max" and value <= 0) or (path == "reported.Tw_unc" and value < 0):
        return "invalid_value", None
    if not isinstance(raw, dict) and not path.startswith("params."):
        return None, value
    updated = dict(raw) if isinstance(raw, dict) else {}
    palette = {**(updated.get("palette") or {}), **palette}
    if convergence is not None:
        palette["convergence"] = convergence
    updated.update(value=value, unit=_FIELDS[path], palette=palette, source=record["evidence"])
    if "verified" in record:
        updated["verified"] = record["verified"]
        if not record["verified"]:
            # 原来已验证时，旧保守性声明没有参与验证门控。
            updated.pop("conservatism", None)
    return None, updated


def _evidence_identity(value):
    if isinstance(value, str):
        return "".join(char for char in value if category(char) != "Cf").strip()
    return None


def _prepare(request, document, catalog, *, archived=False):
    # 复核包重验兼容旧证据和未明确重申验证状态的历史补件。
    evidence_check = _legacy_evidence if archived else _evidence
    edits, reason = request["edits"], request["reason"]
    if not isinstance(edits, dict) or not edits or not edits.keys() <= _FIELDS.keys() or not evidence_check(reason):
        raise _invalid()
    draft = deepcopy(document)
    rows = {row["field"]: row for row in catalog["rows"]}
    changes, issues = [], []
    for path, record in sorted(edits.items()):
        before = rows[path]
        error, raw = _edit_record(path, record, before, evidence_check, archived=archived)
        if error:
            issues.append({"field": path, "code": error})
            continue
        old = before["evidence"]
        evidence = record["evidence"]
        prior_evidence = (before["source"], old.get("evidence") if isinstance(old, dict) else None)
        if "verified" in record and not archived:
            evidence = _evidence_identity(evidence)
            prior_evidence = tuple(map(_evidence_identity, prior_evidence))
        if evidence in prior_evidence:
            issues.append({"field": path, "code": "new_evidence_required"})
            continue
        group, name = path.split(".")
        records = draft.setdefault(group, {})
        if record["mode"] == "remove":
            del records[name]
        else:
            records[name] = raw
        draft_trace = draft.setdefault("audit_draft", {})
        if catalog["source"]["model_sha256"] is not None:
            draft_trace.setdefault("model_sha256", catalog["source"]["model_sha256"])
        identity = draft_trace.setdefault("identity", {})
        for key in _IDENTITY_KEYS:
            identity.setdefault(key, catalog["source"][key])
        field_trace = draft_trace.setdefault("fields", {})
        if record["mode"] == "remove":
            field_trace.pop(path, None)
        else:
            field_trace[path] = record
        changes.append({"field": path, "before": before, "after": {
            "raw": raw, "value": raw.get("value") if isinstance(raw, dict) else raw,
            "unit": _FIELDS[path], "evidence": record, "present": raw is not None,
            "state": "modified" if raw is not None else "default" if path in _DEFAULTS else "missing",
        }})
    if not issues and validate_document(draft):
        issues.append({"field": "case_id", "code": "invalid_formal_case"})
    preview = {"ready": not issues, "issues": issues, "source": catalog["source"],
               "changes": changes if not issues else [], "reason": reason}
    if issues:
        return None, preview
    data = _encode(draft)
    if len(data) > MAX_CASE_BYTES:
        raise AuditLoopError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "case_too_large")
    revision = {key: preview[key] for key in ("source", "changes", "reason")}
    if len(_encode(revision)) > 384 * 1024:
        raise AuditLoopError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "audit_revision_too_large")
    return data, preview


def enrich_comparison(old, new, comparison):
    """沿新回执绑定的旧案例比较覆盖，不跨审计口径归因。"""
    revision = new["summary"].get("revision")
    source = revision["source"]
    entries = [entry for entry in comparison["entries"] if isinstance(entry.get("after"), dict)]
    direct = source["ref"] == old["summary"]["ref"]
    if direct:
        comparison["entries"] = entries
        comparison["counts"] = dict(Counter(entry["comparison"] for entry in entries))
        comparison["comparable"] = bool(entries) and all(
            entry.get("engineering_comparability") == "comparable" for entry in entries
        )
    entry = next((entry for entry in entries if isinstance(entry.get("before"), dict)), None)
    if entry is None:
        return comparison
    from .execution_archive import EXECUTION_ARCHIVE_FIELD, unavailable_archive_structure

    if any(entry[side].get(EXECUTION_ARCHIVE_FIELD) or unavailable_archive_structure(entry[side])
           for side in ("before", "after")):
        return comparison
    before_sequence = entry["before"]["case_sequence"]
    if direct and before_sequence != source["sequence"]:
        return comparison
    old_case = old["summary"]["cases"][before_sequence - 1]
    comparable = entry.get("engineering_comparability") == "comparable"
    old_report, new_report = (run["reports"].get(seq, {}).get("engineering_audit", {})
                              for run, seq in ((old, old_case["entry"]), (new, 1)))
    before = {check["check"]: check for check in old_report.get("checks", [])}
    after = new_report.get("checks", [])
    events = entry["coverage_events"]
    ranks = {"EXECUTED": 2, "PARTIAL": 1}
    for check in after:
        name = check["check"]
        if name not in THERMAL_REQUIRED or name not in before:
            continue
        previous = before[name]
        path = "/checks/" + name
        node_loss = any(event["code"] == "coverage_lost" and event["path"].startswith(path + "/nodes/")
                        for event in events)
        if not node_loss and ranks.get(check["status"], 0) > ranks.get(previous["status"], 0):
            events.append({"code": "coverage_gained", "path": path,
                           "before": previous["status"], "after": check["status"]})
        if direct and comparable and not node_loss and previous.get("executed") is True:
            old_nodes = previous.get("nodes", {})
            for name, node in sorted(check.get("nodes", {}).items()):
                prior_node = old_nodes.get(name, {})
                if (prior_node.get("declared") is True and node.get("declared") is True
                        and prior_node.get("status") == "SKIPPED" and node.get("status") == "EXECUTED"):
                    events.append({"code": "coverage_gained", "path": path + "/nodes/" + name,
                                   "before": "SKIPPED", "after": "EXECUTED"})
        if check["check"] == "I2_implied_resistance":
            old_codes, new_codes = (i2_finding_codes(row.get("finding_codes")) or ()
                                    for row in (previous, check))
        else:
            old_codes, new_codes = previous["finding_codes"], check["finding_codes"]
        persistent = (set(old_codes) & set(new_codes)
                      & set(old_report.get("anomalies", [])) & set(new_report.get("anomalies", [])))
        if comparable and persistent:
            events.append({"code": "anomaly_persists", "path": path,
                           "before": sorted(persistent), "after": sorted(persistent)})
    return comparison


def _result(root, old, ref):
    new = _load(root, ref)
    revision = new["summary"]["revision"]
    return {"run": new["summary"], "comparison": _comparison(old, new),
            "source": revision["source"], "changes": revision["changes"]}


def audit_revision(root, request):
    """绑定预览、确认及源归档。同一确认重复提交返回同一回执。"""
    from .audit_packet import revision_interval_reviews

    action = request["action"]
    sequence = request.get("sequence")
    if request.keys() != _ACTIONS[action] or type(sequence) is not int or not 1 <= sequence <= 20:
        raise _invalid()
    ref = _ref(request["ref"])
    root = _archive_root(root, create=False)
    prior = _load(root, ref, retain_inputs=True)
    document, catalog = _catalog(prior, sequence)
    if action == "revision":
        for row in catalog["rows"]:
            if row["editable"] and _interval_unit_change(row["field"], row["raw"]):
                row.update(editable=False, edit_block_reason=_INTERVAL_UNIT_CHANGE)
        reviews = revision_interval_reviews(root, prior, catalog)
        if reviews:
            catalog["interval_reviews"] = reviews
        return _safe_value(catalog, pointers=True)
    token = request.get("preview_token")
    if action == "run_revision" and not isinstance(token, str):
        raise _invalid()
    key = (root, ref["run_id"], ref["sha256"], sequence)
    with _LOCK:
        if action == "preview_revision":
            previous = _PREVIEWS.get(key)
            if previous:
                _PREVIEWS.pop(key)
        elif request["confirmed"] is not True:
            raise AuditLoopError(HTTPStatus.BAD_REQUEST, "audit_confirmation_required")
        _check_revision_source_numbers(prior, catalog["source"])
        data, preview = _prepare(request, document, catalog)
        if not preview["ready"]:
            if action == "run_revision":
                raise _error("audit_revision_preview_mismatch")
            return _safe_value(preview, pointers=True)
        binding = _digest(_canonical({"data": _digest(data), "reason": preview["reason"],
                                      "changes": preview["changes"]}).encode("utf-8"))
        current = _PREVIEWS.get(key)
        if action == "preview_revision":
            reviews = revision_interval_reviews(root, prior, catalog)
            current = {"token": uuid4().hex, "binding": binding, "interval_reviews": reviews,
                       "expires": monotonic() + _PREVIEW_TTL, "result": None}
            if reviews:
                preview["interval_reviews"] = reviews
            _PREVIEWS[key] = current
            _PREVIEWS.move_to_end(key)
            if len(_PREVIEWS) > 256:
                _PREVIEWS.popitem(last=False)
            return _safe_value({**preview, "preview_token": current["token"]}, pointers=True)
        completed_key = (*key, token)
        done = _COMPLETED.get(completed_key)
        if done is not None:
            if binding != done["binding"]:
                raise _error("audit_revision_preview_mismatch")
            return _safe_comparison_response(_result(root, prior, done["result"]))
        if (current is None or token != current["token"] or current["binding"] != binding
                or current["result"] is None and current["expires"] < monotonic()):
            raise _error("audit_revision_preview_mismatch")
        if current["result"] is None:
            if revision_interval_reviews(root, prior, catalog) != current["interval_reviews"]:
                raise _error("audit_revision_preview_mismatch")
            formal = {key: catalog["source"][key] for key in _IDENTITY_KEYS}
            formal["cases"] = [{"text": data.decode("utf-8"), "sha256": _digest(data)}]
            revision = {key: preview[key] for key in ("source", "changes", "reason")}
            current["result"] = _start(root, formal, revision=revision)["summary"]["ref"]
        _COMPLETED[completed_key] = current
        if len(_COMPLETED) > 256:
            _COMPLETED.popitem(last=False)
        return _safe_comparison_response(_result(root, prior, current["result"]))

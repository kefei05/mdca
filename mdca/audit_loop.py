"""本地人工确认后的正式案例审计、归档与重放。"""

from collections import Counter
from hashlib import sha256
from http import HTTPStatus
import json
import os
from pathlib import Path
import re
from stat import FILE_ATTRIBUTE_REPARSE_POINT, S_ISDIR, S_ISREG
from tempfile import TemporaryDirectory

from .design_compare import compare_designs
from .motorcad_native import ORIGIN_FIELDS, describe_result_origin
from .replay import (AuditConfig, AuditInput, ReplayError, archive_run, compare_runs,
                     load_manifest, replay_run)
from .schema import CASE_ID_RE, SCHEMA_VERSION


MAX_REQUEST = 8 * 1024 * 1024
MAX_RESPONSE = 16 * 1024 * 1024
MAX_CASE_BYTES = 512 * 1024
_MAX_ARTIFACT = 32 * 1024 * 1024
_RECEIPT = "audit-loop.json"
_COMPLETION = ".audit-loop.complete"
_READ_FAILURES = {"case_too_large", "invalid_case_utf8", "case_read_failed"}
_CASE_FAILURES = _READ_FAILURES | {"invalid_case_payload", "case_hash_mismatch", "not_formal_case",
                                  "invalid_case_id", "invalid_case_json", "duplicate_case_id"}
_IDENTITY_KEYS = ("design_id", "version", "point_id")
_HEX64 = re.compile(r"[a-f0-9]{64}")
_HEX32 = re.compile(r"[a-f0-9]{32}")
_IDENTIFIER = re.compile(r"[^\W_][\w.-]{0,127}")
_PRIVATE_REFERENCE = re.compile(r"(?:[a-z][a-z0-9+.-]*://|[a-z]:[\\/]|\\\\|(?:^|\s)/(?!/))", re.I)
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]")
_COVERAGE = {"EXECUTED": "complete", "PARTIAL": "partial",
             "NOT_EXECUTED": "not_executed", "NOT_APPLICABLE": "not_applicable"}


class AuditLoopError(ValueError):
    """本地服务可返回的固定错误码。"""

    def __init__(self, status, code):
        self.status = status
        self.code = code
        super().__init__(code)


def _invalid():
    return AuditLoopError(HTTPStatus.BAD_REQUEST, "invalid_audit_request")


def _mismatch():
    return AuditLoopError(HTTPStatus.CONFLICT, "audit_archive_mismatch")


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _digest(data):
    return sha256(data).hexdigest()


def _pairs(items):
    values = dict(items)
    if len(values) != len(items):
        raise ValueError("JSON 键重复")
    return values


def _decode(data):
    return json.loads(data.decode("utf-8-sig"), object_pairs_hook=_pairs)


def _encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _safe_value(value, *, pointers=False):
    """前端显示不携带外部 URI 与明显的本地绝对路径。"""
    if isinstance(value, str):
        return "[本地或外部引用已隐藏]" if _PRIVATE_REFERENCE.search(value) else value
    if isinstance(value, list):
        return [_safe_value(item, pointers=pointers) for item in value]
    if isinstance(value, dict):
        return {_safe_value(key): (_safe_pointer(item) if pointers and key == "path"
                                  else _safe_value(item, pointers=pointers)) for key, item in value.items()}
    return value


def _safe_pointer(value):
    if not isinstance(value, str) or not value.startswith("/"):
        return _safe_value(value)
    parts = value[1:].split("/")
    return "/" + "/".join(_safe_value(part.replace("~1", "/").replace("~0", "~"))
                          .replace("~", "~0").replace("/", "~1") for part in parts)


def _local_kind(path, predicate):
    info = path.lstat()
    return predicate(info.st_mode) and not getattr(info, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT


def _archive_root(root, *, create):
    root = Path(os.path.abspath(root))
    for directory in (*reversed(root.parents), root):
        try:
            if create and directory in (root, root.parent):
                directory.mkdir(exist_ok=True)
            if not _local_kind(directory, S_ISDIR):
                raise _mismatch()
        except FileNotFoundError:
            raise AuditLoopError(HTTPStatus.NOT_FOUND, "audit_run_not_found") from None
    return root


def _read(root, filename, limit=_MAX_ARTIFACT):
    path = root / filename
    if not _local_kind(path, S_ISREG):
        raise _mismatch()
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise _mismatch()
    return data


def _ref(value):
    if (not isinstance(value, dict) or value.keys() != {"run_id", "sha256"}
            or not _matches(_HEX32, value["run_id"]) or not _matches(_HEX64, value["sha256"])):
        raise _invalid()
    return value


def _evidence(data):
    if not isinstance(data, dict) or not data or not data.keys() <= {"model_sha256", "results"}:
        raise _invalid()
    result = {"status": "unverified"}
    if "model_sha256" in data:
        if not _matches(_HEX64, data["model_sha256"]):
            raise _invalid()
        result["model_sha256"] = data["model_sha256"]
    if "results" not in data:
        return result
    rows = data["results"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 2:
        raise _invalid()
    result["results"] = []
    limits = {"section": 512, "field": 1024, "value": 4096, "unit": 128,
              "result_origin": 32, "recalculation_run_id": 128, "recalculation_evidence_ref": 512}
    required = {"result_type", "sha256", "line", "section", "field", "value", "unit"}
    for raw in rows:
        if (not isinstance(raw, dict) or not required <= raw.keys() <= required | set(ORIGIN_FIELDS)
                or not _matches(_HEX64, raw["sha256"]) or type(raw["line"]) is not int
                or not 1 <= raw["line"] <= 10_000 or raw["result_type"] not in ("SteadyState", "EMagnetic")):
            raise _invalid()
        for key, limit in limits.items():
            text = raw.get(key, "")
            if (not isinstance(text, str) or len(text) > limit or _CONTROL.search(text)
                    or _PRIVATE_REFERENCE.search(text) or key in ORIGIN_FIELDS and any(c in text for c in "\r\n\t")):
                raise _invalid()
        declarations = {"result_origin": raw.get("result_origin", "unknown"),
                        **{key: raw[key] for key in ORIGIN_FIELDS[1:] if key in raw}}
        if declarations["result_origin"] not in ("unknown", "existing_solution", "export_recalculation"):
            raise _invalid()
        result["results"].append({**raw, **declarations, "origin": describe_result_origin(declarations)})
    return result


def _inspect_case(item):
    row = {"case_id": None, "input_sha256": None, "entry": None, "failure": None}
    failure = {"stage": "input", "code": "invalid_case_payload"}
    if isinstance(item, dict) and item.keys() == {"read_error"}:
        code = item["read_error"]
        if isinstance(code, str) and code in _READ_FAILURES:
            failure["code"] = code
    if isinstance(item, dict) and item.keys() == {"text", "sha256"} and isinstance(item["text"], str):
        try:
            raw = item["text"].encode("utf-8")
            row["input_sha256"] = _digest(raw)
            if len(raw) > MAX_CASE_BYTES:
                failure["code"] = "case_too_large"
            elif not _matches(_HEX64, item["sha256"]) or row["input_sha256"] != item["sha256"]:
                failure["code"] = "case_hash_mismatch"
            else:
                document = _decode(raw)
                _encode(document)
                if (not isinstance(document, dict) or document.get("schema") != SCHEMA_VERSION
                        or not all(isinstance(document.get(key), dict) for key in ("params", "limits"))
                        or {"preview_version", "reports", "engineering_audit", "audit", "result_origin"}
                        .intersection(document)):
                    failure["code"] = "not_formal_case"
                elif not _matches(CASE_ID_RE, document.get("case_id")):
                    failure["code"] = "invalid_case_id"
                else:
                    row["case_id"] = document["case_id"]
                    return row, raw
        except (ValueError, RecursionError):
            failure["code"] = "invalid_case_json"
    row["failure"] = failure
    return row, None


def _start(root, request):
    labels = {key: request.get(key) for key in _IDENTITY_KEYS}
    cases = request.get("cases")
    if (not all(_matches(_IDENTIFIER, value) for value in labels.values())
            or not isinstance(cases, list) or not 1 <= len(cases) <= 20):
        raise _invalid()
    evidence = None
    if "evidence" in request:
        if len(cases) != 1:
            raise _invalid()
        evidence = _evidence(request["evidence"])
    inspected = [_inspect_case(case) for case in cases]
    ids = Counter(row["case_id"] for row, _ in inspected)
    entries = []
    metadata = {"identity": labels, "evidence": evidence, "replayed_from": None,
                "cases": [row for row, _ in inspected]}
    with TemporaryDirectory(dir=root, prefix=".inputs-") as staging:
        for row, raw in inspected:
            if raw is None:
                continue
            if ids[row["case_id"]] > 1:
                row["failure"] = {"stage": "input", "code": "duplicate_case_id"}
                continue
            path = Path(staging) / f"{len(entries) + 1:06d}.json"
            path.write_bytes(raw)
            entries.append(AuditInput(row["case_id"], path, AuditConfig(purpose="thermal"), retain_input=True))
            row["entry"] = len(entries)
        directory = archive_run(entries, root)
    # 声称的旁证仅随有效正式输入封存。
    if evidence is not None and not entries:
        metadata["evidence"] = None
    return _finish(root, directory, metadata)


def _finish(root, directory, metadata):
    data = _encode({**metadata, "version": 1, "run_id": directory.name,
                    "manifest_sha256": _digest(_read(directory, "manifest.json"))})
    pending = directory / ".audit-loop.pending"
    with pending.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    target = directory / _RECEIPT
    if os.path.lexists(target):
        raise _mismatch()
    digest = _digest(data)
    with (directory / _COMPLETION).open("xb") as stream:
        stream.write(digest.encode("ascii"))
        stream.flush()
        os.fsync(stream.fileno())
    # 回执最后发布，手动读取之前完成内部绑定。
    pending.rename(target)
    return _load(root, {"run_id": directory.name, "sha256": digest})


def _load(root, ref, *, retain_inputs=False):
    directory = root / ref["run_id"]
    try:
        if not _local_kind(directory, S_ISDIR):
            raise _mismatch()
    except FileNotFoundError:
        raise AuditLoopError(HTTPStatus.NOT_FOUND, "audit_run_not_found") from None
    try:
        data = _read(directory, _RECEIPT, 512 * 1024)
        if (_digest(data) != ref["sha256"]
                or _read(directory, _COMPLETION, 64) != ref["sha256"].encode("ascii")):
            raise _mismatch()
        metadata = _decode(data)
        manifest_data = _read(directory, "manifest.json")
        if (not isinstance(metadata, dict)
                or metadata.keys() != {"version", "run_id", "manifest_sha256", "identity",
                                       "cases", "evidence", "replayed_from"}
                or type(metadata["version"]) is not int or metadata["version"] != 1
                or metadata["run_id"] != ref["run_id"]
                or _digest(manifest_data) != metadata["manifest_sha256"]):
            raise _mismatch()
        manifest = load_manifest(directory)
        if manifest["run_id"] != ref["run_id"] or manifest != _decode(manifest_data):
            raise _mismatch()
        cases_by_entry = _check_metadata(metadata, manifest)
        reports, inputs = {}, {}
        for row in manifest["entries"]:
            seq = row["sequence"]
            case = cases_by_entry[seq]
            case_digest = _digest(_encode(case["case_id"]))
            if (row["kind"] != "audit" or row.get("key_sha256") != case_digest
                    or row.get("audit_case_id_sha256") not in (None, case_digest)
                    or row.get("input_sha256") not in (None, case["input_sha256"])
                    or row["archive_status"] == "archived" and (
                        row.get("audit_case_id_sha256") != case_digest
                        or row.get("input_sha256") != case["input_sha256"])):
                raise _mismatch()
            for slot in ("input", "report", "view"):
                link = row.get(slot)
                if link is None and row["archive_status"] == "failed":
                    continue
                filename = f"{seq:06d}.{slot}.json"
                if link["file"] != filename:
                    raise _mismatch()
                artifact = _read(directory, filename)
                if _digest(artifact) != link["sha256"] or slot == "input" and link["sha256"] != row["input_sha256"]:
                    raise _mismatch()
                if slot == "input":
                    original = _decode(artifact)
                    if (original.get("case_id") != case["case_id"] or original.get("schema") != SCHEMA_VERSION
                            or link["sha256"] != case["input_sha256"]):
                        raise _mismatch()
                    if retain_inputs:
                        inputs[seq] = original
                if slot == "report":
                    report = _decode(artifact)
                    if report.get("case_id") != case["case_id"]:
                        raise _mismatch()
                    if row["archive_status"] == "archived":
                        reports[seq] = report
        summary = _summary(ref, metadata, manifest, reports)
        return {"directory": directory, "metadata": metadata, "summary": summary, "reports": reports,
                "inputs": inputs, "manifest": manifest}
    except (OSError, KeyError, IndexError, TypeError, ValueError, AttributeError, RecursionError):
        raise _mismatch() from None


def _check_metadata(metadata, manifest):
    """按原输入顺序核对预检失败记录和实际归档条目的一一对应。"""
    identity = metadata["identity"]
    cases = metadata["cases"]
    parent = metadata["replayed_from"]
    if (not isinstance(identity, dict) or identity.keys() != set(_IDENTITY_KEYS)
            or not all(_matches(_IDENTIFIER, value) for value in identity.values())
            or not isinstance(cases, list) or not 1 <= len(cases) <= 20):
        raise _mismatch()
    if (None if parent is None else _ref(parent)["run_id"]) != manifest["replayed_from"]:
        raise _mismatch()
    checked = {}
    seen = Counter()
    duplicates = set()
    for case in cases:
        if not isinstance(case, dict) or case.keys() != {"case_id", "input_sha256", "entry", "failure"}:
            raise _mismatch()
        key, digest, index, failure = (case[name] for name in ("case_id", "input_sha256", "entry", "failure"))
        if key is not None and not _matches(CASE_ID_RE, key) or digest is not None and not _matches(_HEX64, digest):
            raise _mismatch()
        if key is not None:
            seen[key] += 1
        if index is None:
            if (not isinstance(failure, dict) or failure.keys() != {"stage", "code"}
                    or failure["stage"] != "input" or failure["code"] not in _CASE_FAILURES):
                raise _mismatch()
            if failure["code"] == "duplicate_case_id":
                if key is None or digest is None:
                    raise _mismatch()
                duplicates.add(key)
            elif key is not None or failure["code"] in {"invalid_case_utf8", "case_read_failed"} and digest is not None:
                raise _mismatch()
        else:
            if (type(index) is not int or index != len(checked) + 1
                    or key is None or digest is None or failure is not None):
                raise _mismatch()
            checked[index] = case
    archived_keys = [case["case_id"] for case in checked.values()]
    if (len(checked) != len(manifest["entries"])
            or any(seen[key] != 1 for key in archived_keys)
            or any(seen[key] < 2 for key in duplicates)):
        raise _mismatch()
    evidence = metadata["evidence"]
    if evidence is not None:
        if len(cases) != 1 or not checked or not isinstance(evidence, dict):
            raise _mismatch()
        base = {key: value for key, value in evidence.items() if key != "status"}
        if "results" in base:
            base["results"] = [{key: value for key, value in row.items() if key != "origin"}
                               for row in base["results"]]
        if _evidence(base) != evidence:
            raise _mismatch()
    return checked


def _summary(ref, metadata, manifest, reports):
    case_summaries = []
    totals = Counter({**dict.fromkeys(_COVERAGE.values(), 0), "archived": 0, "failed": 0})
    required_total = required_executed = 0
    for sequence, row in enumerate(metadata["cases"], 1):
        index = row["entry"]
        entry = manifest["entries"][index - 1] if index else {}
        result = reports.get(index, {}).get("engineering_audit", {})
        checks = result.get("checks", [])
        coverage = Counter(dict.fromkeys(_COVERAGE.values(), 0))
        issues = []
        required = sum(bool(check.get("required")) for check in checks)
        executed = sum(check.get("required") is True and check["status"] == "EXECUTED" for check in checks)
        required_total += required
        required_executed += executed
        for check in checks:
            state = check["status"]
            coverage[_COVERAGE.get(state, "not_executed")] += 1
            if state != "EXECUTED" or check.get("anomaly"):
                issues.append({"check_id": check["check"], "status": state,
                               "reason": check.get("reason") or ("anomaly" if check.get("anomaly") else state)})
        status = entry.get("archive_status", "failed")
        totals.update(coverage)
        totals[status] += 1
        case_summaries.append({
            "sequence": sequence, "entry": index, "case_id": row["case_id"], "input_sha256": row["input_sha256"],
            "archive_status": status, "engineering_status": entry.get("engineering_status"),
            "execution_status": entry.get("execution_status"),
            "coverage": dict(coverage), "required_total": required, "required_executed": executed,
            "issues": issues, "status_reasons": result.get("status_reasons", []),
            "input_basis": _safe_value(result.get("input_basis")),
            "failure": row["failure"] or entry.get("failure"),
        })
    return {"ref": ref, "created_at": manifest["created_at"], "replayed_from": metadata["replayed_from"],
            **metadata["identity"], "counts": dict(totals), "cases": case_summaries,
            "required_total": required_total, "required_executed": required_executed,
            "archive_status": ("failed" if not totals["archived"] else "partial" if totals["failed"] else "complete"),
            "evidence": metadata["evidence"]}


def _comparison(left, right):
    first, second = left["summary"], right["summary"]
    same_design = first["design_id"] == second["design_id"]
    same_point = first["point_id"] == second["point_id"]
    comparison = compare_runs(left["directory"], right["directory"])
    by_entry = [{row["entry"]: row for row in summary["cases"] if row["entry"] is not None}
                for summary in (first, second)]
    for entry in comparison["entries"]:
        for side, cases in zip(("before", "after"), by_entry):
            trace = entry.get(side)
            traces = trace if isinstance(trace, list) else ([trace] if trace else [])
            for item in traces:
                case = cases[item["sequence"]]
                item.update(case_id=case["case_id"], case_sequence=case["sequence"])
        entry.setdefault("coverage_events", [])
        if entry["comparison"] in ("unavailable", "execution_unavailable", "unpaired"):
            trace = entry["before"]
            if isinstance(trace, list):
                trace = trace[0] if len(trace) == 1 else None
            if trace is not None:
                checks = left["reports"].get(trace["sequence"], {}).get("engineering_audit", {}).get("checks", [])
                entry["coverage_events"].extend(
                    {"code": "coverage_lost", "path": "/checks/" + check["check"],
                     "before": check, "after": None}
                    for check in checks if check.get("executed") is True
                )
        entry.setdefault("changes", [])
        if not (same_design and same_point):
            entry["engineering_comparability"] = "design_changed" if not same_design else "operating_context_changed"
            entry["changes"] = []
        comparable = (entry.get("engineering_comparability", "comparable") == "comparable"
                      and entry["comparison"] not in ("unavailable", "execution_unavailable", "unpaired",
                                                      "duplicate_identity", "missing_pairing_identity", "needs_review"))
        if not comparable and "engineering_comparability" not in entry:
            entry["engineering_comparability"] = "context_unavailable"
        if not comparable:
            entry["basis_changes"] = None
            entry["coverage_events"] = [
                {"code": event["code"], "path": event["path"],
                 **{side: (event[side] or {}).get("status") for side in ("before", "after")}}
                for event in entry["coverage_events"] if event["code"] == "coverage_lost"
            ]
    comparison["comparable"] = (bool(comparison["entries"]) and same_design and same_point
                                and first["archive_status"] == second["archive_status"] == "complete" and all(
        entry.get("engineering_comparability", "comparable") == "comparable"
        and entry["comparison"] not in ("unavailable", "execution_unavailable", "unpaired",
                                        "duplicate_identity", "missing_pairing_identity", "needs_review")
        for entry in comparison["entries"]))
    comparison["evidence_changed"] = first["evidence"] != second["evidence"]
    return comparison


def _compare_response(left, right):
    comparison = _comparison(left, right)
    summaries = {}
    for side, run in (("before", left), ("after", right)):
        sequences = {entry[side]["case_sequence"] for entry in comparison["entries"]
                     if entry.get("engineering_comparability") == "comparable"
                     and isinstance(entry.get(side), dict)}
        summary = run["summary"]
        summaries[side] = {**summary, "cases": [
            case if case["sequence"] in sequences else {**case, "input_basis": None}
            for case in summary["cases"]
        ]}
    return _safe_value({**summaries, "comparison": comparison}, pointers=True)


def _design_items(items):
    if not isinstance(items, list) or not 2 <= len(items) <= 4:
        raise _invalid()
    selected = []
    for item in items:
        if not isinstance(item, dict) or item.keys() != {"ref", "sequence"}:
            raise _invalid()
        sequence = item["sequence"]
        if type(sequence) is not int or not 1 <= sequence <= 20:
            raise _invalid()
        selected.append((_ref(item["ref"]), sequence))
    if len({(ref["run_id"], ref["sha256"], sequence) for ref, sequence in selected}) != len(selected):
        raise AuditLoopError(HTTPStatus.BAD_REQUEST, "duplicate_design_selection")
    return selected


def _design_comparison(root, items, request):
    runs, cases, identities = {}, [], set()
    for ref, sequence in items:
        key = ref["run_id"], ref["sha256"]
        if key not in runs:
            runs[key] = _load(root, ref, retain_inputs=True)
        run = runs[key]
        summaries = run["summary"]["cases"]
        if sequence > len(summaries):
            raise _invalid()
        identity = ref["run_id"], summaries[sequence - 1]["case_id"]
        if identity[1] is not None:
            if identity in identities:
                raise AuditLoopError(HTTPStatus.BAD_REQUEST, "duplicate_design_selection")
            identities.add(identity)
        cases.append((run, sequence))
    result = compare_designs(cases, request["context"], request["scoring"])
    return _safe_value({"comparison": result}, pointers=True)


def audit_loop(root, data):
    """执行明确限定的本地请求，只读取服务生成的归档引用。"""
    try:
        request = _decode(data)
    except (ValueError, RecursionError):
        raise _invalid() from None
    action = request.get("action") if isinstance(request, dict) else None
    keys = {
        "run": {"action", "confirmed", *_IDENTITY_KEYS, "cases"},
        "open": {"action", "ref"}, "replay": {"action", "ref", "confirmed"},
        "compare": {"action", "before", "after"}, "report": {"action", "ref", "sequence"},
        "compare_designs": {"action", "items", "context", "scoring"},
    }
    if not isinstance(action, str) or action not in keys:
        raise _invalid()
    actual = request.keys() - {"evidence"} if action == "run" else request.keys()
    if action in ("run", "replay") and request.get("confirmed") is not True:
        raise AuditLoopError(HTTPStatus.BAD_REQUEST, "audit_confirmation_required")
    if actual != keys[action]:
        raise _invalid()
    refs = {key: _ref(request[key]) for key in ("ref", "before", "after") if key in request}
    if action == "report" and (type(request["sequence"]) is not int or not 1 <= request["sequence"] <= 20):
        raise _invalid()
    designs = _design_items(request["items"]) if action == "compare_designs" else None
    try:
        directory = _archive_root(root, create=action == "run")
        if action == "run":
            return {"run": _start(directory, request)["summary"]}
        if action == "compare_designs":
            return _design_comparison(directory, designs, request)
        if action == "compare":
            left = _load(directory, refs["before"])
            right = _load(directory, refs["after"])
            return _compare_response(left, right)
        prior = _load(directory, refs["ref"])
        if action == "open":
            return {"run": prior["summary"]}
        if action == "report":
            sequence = request["sequence"]
            rows = prior["metadata"]["cases"]
            if sequence > len(rows):
                raise _invalid()
            report = prior["reports"].get(rows[sequence - 1]["entry"])
            if report is None:
                raise AuditLoopError(HTTPStatus.NOT_FOUND, "audit_report_not_found")
            return {"report": _safe_value(report)}
        metadata = {key: prior["metadata"][key] for key in ("identity", "cases", "evidence")}
        metadata["replayed_from"] = request["ref"]
        path = replay_run(prior["directory"], directory)
        replayed = _finish(directory, path, metadata)
        return _safe_value({"run": replayed["summary"], "comparison": _comparison(prior, replayed)}, pointers=True)
    except (ReplayError, OSError):
        raise AuditLoopError(HTTPStatus.INTERNAL_SERVER_ERROR, "audit_archive_failed") from None

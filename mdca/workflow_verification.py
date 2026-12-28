"""运行合成归档工作流，核对固定内核与多因素差异。"""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from verification_cases import cases
from .audit_loop import audit_loop
from .replay import AuditConfig, AuditInput, BuildIdentity, archive_run, compare_runs
from .verification import build_report, project_actual
from .verification_diff import changes, compare_baseline


I1 = "I1_thermal_kcl"
I2 = "I2_implied_resistance"
_CORE_IDS = {
    *(f"T{n:02}" for n in range(1, 13)), *(f"{p}{s}{n}" for p in "RW" for s in "LH" for n in range(3)),
    "G99", "G100", "G101", "Gnear", "U1", "U2", "D1", "D2", "D3", "Z0", "Z1", "Z2",
}


def write_json(path, payload):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")


def verdict(label, expected, actual, **details):
    """按独立字段预期判断，差异定位使用现有 JSON Pointer。"""
    differences = list(changes(label, expected, actual, "/actual"))
    return {"id": label, "status": "failed" if differences else "passed",
            "expected": expected, "actual": actual, "changes": differences, **details}


def kernel_cases(report):
    """沿用 P4.0 的数值容差和失败定位，再核对固定用例清单。"""
    result = [
        {"id": row["id"], "status": "passed" if row["outcome"] == "pass" else "failed",
         "expected": row["expected"], "actual": row["actual"], "changes": row["differences"],
         "error": row["error"]}
        for row in report["cases"]
    ]
    inventory = verdict("fixed_inventory", {"count": 36, "ids": sorted(_CORE_IDS)},
                        {"count": len(result), "ids": sorted(row["id"] for row in result)})
    if inventory["status"] == "failed":
        result.append(inventory)
    return result


def _request(root, action, **kwargs):
    return audit_loop(root, json.dumps({"action": action, **kwargs}, ensure_ascii=False).encode("utf-8"))


def _formal(document):
    text = json.dumps(document, ensure_ascii=False, allow_nan=False)
    return {"text": text, "sha256": sha256(text.encode("utf-8")).hexdigest()}


def _snapshot(folder):
    return {path.relative_to(folder).as_posix(): sha256(path.read_bytes()).hexdigest()
            for path in folder.rglob("*") if path.is_file()}


def _revision(root, source, sequence, edits):
    args = {"ref": source, "sequence": sequence, "reason": "SYN 独立合成依据", "edits": edits}
    preview = _request(root, "preview_revision", **args)
    if not preview["ready"]:
        return preview
    return _request(root, "run_revision", **args, preview_token=preview["preview_token"], confirmed=True)


def _manual(value, unit):
    return {"mode": "manual", "value": value, "unit": unit, "method": "measured", "evidence": "SYN-PRIVATE-NEW"}


def _statuses(report):
    checks = {row["check"]: row for row in report["checks"]}
    return {"state": report["status"], "i1": checks[I1]["status"], "i2": checks[I2]["status"]}


def _packet(root, out, source, after, sequence, label):
    data = _request(root, "review_packet", ref=after, source_ref=source, sequence=sequence)
    packet = data["packet"]
    filename = label + ".json"
    write_json(out / "packets" / filename, packet)
    raw = json.dumps(packet, ensure_ascii=False)
    safe = all(secret not in raw for secret in (
        "SYN-PRIVATE", "/synthetic/private/", source["run_id"], source["sha256"],
        after["run_id"], after["sha256"],
    ))
    valid = safe and data["binding"] == {"source_ref": source, "ref": after, "sequence": sequence}
    return packet, valid, "packets/" + filename


def fixed_kernel(out):
    """固定同次构建，只用公开审核、修订与复核包入口更改合成申报。"""
    documents = {row["id"]: row["input"] for row in cases()}
    documents["T04"]["meta"] = {"note": "/synthetic/private/SYN-PRIVATE-ORIGINAL"}
    root = out / "archives" / "revisions"
    (out / "packets").mkdir()
    source = _request(root, "run", confirmed=True, design_id="SYN-PRIVATE-DESIGN",
                      version="v1", point_id="steady",
                      cases=[_formal(documents[key]) for key in ("T04", "T10", "T11", "T12")])["run"]["ref"]
    parent = root / source["run_id"]
    original = _snapshot(parent)
    planned = [
        ("T04-repair", 1, {"reported.Tw": _manual("53.333", "C")}, {
            "before": {"state": "BLOCK", "i1": "EXECUTED", "i2": "EXECUTED"},
            "after": {"state": "PASS", "i1": "EXECUTED", "i2": "EXECUTED"},
            "resolved": True, "lost": False, "gained": False, "comparable": "comparable",
            "record": {"before": [50, "C"], "after": [53.333, "C"]},
            "candidates": ["kcl_missing_peddy", "unconverged_cold"],
        }),
        ("T04-withdrawal", 1, {"reported.Tw": {"mode": "remove", "evidence": "SYN-PRIVATE-WITHDRAWAL"}}, {
            "before": {"state": "BLOCK", "i1": "EXECUTED", "i2": "EXECUTED"},
            "after": {"state": "INCOMPLETE", "i1": "SKIPPED", "i2": "SKIPPED"},
            "resolved": False, "lost": True, "gained": False, "comparable": "comparable",
            "record": {"before": [50, "C"], "after": [None, "C"]},
        }),
        ("T10-recovery", 2, {"reported.Tw": _manual("70", "C")}, {
            "before": {"state": "INCOMPLETE", "i1": "SKIPPED", "i2": "SKIPPED"},
            "after": {"state": "BLOCK", "i1": "EXECUTED", "i2": "EXECUTED"},
            "resolved": False, "lost": False, "gained": True, "comparable": "comparable",
            "record": {"before": [None, "C"], "after": [70.0, "C"]},
            "missing_temperature_requests": [I1, I2],
        }),
        ("T11-partial", 3, {"limits.Tw_max": _manual("150", "C")}, {
            "before": {"state": "BLOCK", "i1": "PARTIAL", "i2": "EXECUTED"},
            "after": {"state": "BLOCK", "i1": "PARTIAL", "i2": "EXECUTED"},
            "resolved": False, "lost": False, "gained": False, "comparable": "comparable",
            "temperature_residual": None, "feedback": {"gain": 1.0, "threshold": 1.0},
        }),
        ("T12-unit-correction", 4, {"params.Pcu": _manual("10", "W")}, {
            "before": {"state": "BLOCK", "i1": "SKIPPED", "i2": "SKIPPED"},
            "after": {"state": "PASS", "i1": "EXECUTED", "i2": "EXECUTED"},
            "resolved": False, "lost": False, "gained": True, "comparable": "measurement_basis_changed",
            "record": {"before": [10, "kW"], "after": [10.0, "W"]},
        }),
    ]
    rows = []
    for label, sequence, edits, expected in planned:
        expected.update({"binding": True, "factors": ["input_changed"], "packet_matches": True})
        before = _request(root, "revision", ref=source, sequence=sequence)
        run = _revision(root, source, sequence, edits)
        if "run" not in run:
            rows.append(verdict(label, {"ready": True}, {"ready": run["ready"]}, error=run["issues"]))
            continue
        ref = run["run"]["ref"]
        after = _request(root, "revision", ref=ref, sequence=1)
        entry = run["comparison"]["entries"][0]
        events = {event["code"] for event in entry["coverage_events"]}
        packet, binding, path = _packet(root, out, source, ref, sequence, label)
        packet_matches = all(packet[side]["state"] == data["status"]
                             for side, data in (("before", before), ("after", after)))
        packet_matches = packet_matches and {event["code"] for event in packet["events"]} == events
        actual = {"before": _statuses(before), "after": _statuses(after),
                  "resolved": "anomaly_resolved" in events, "lost": "coverage_lost" in events,
                  "gained": "coverage_gained" in events, "comparable": entry["engineering_comparability"],
                  "binding": binding and run["source"]["ref"] == source and run["source"]["sequence"] == sequence,
                  "factors": sorted(entry["factors"]), "packet_matches": packet_matches}
        if label == "T11-partial":
            i1 = next(check for check in packet["after"]["checks"] if check["check_id"] == I1)
            actual.update(temperature_residual=i1["comparison"], feedback=i1["feedback"])
        if "record" in expected:
            actual["record"] = {side: [packet["changes"][0][side][key] for key in ("value", "unit")]
                                for side in ("before", "after")}
        if "candidates" in expected:
            actual["candidates"] = sorted(row["code"] for row in packet["before"]["candidates"])
        if "missing_temperature_requests" in expected:
            actual["missing_temperature_requests"] = sorted({
                row["check_id"] for row in packet["requests"]
                if row["side"] == "before" and row["field"] == "reported.Tw" and row["required"]
            })
        rows.append(verdict(label, expected, actual, observed_changes=entry["changes"],
                            events=entry["coverage_events"], source_ref=source, source_sequence=sequence,
                            ref=ref, packet=path))
    rows.append(verdict("source_archive_unchanged", {"unchanged": True},
                        {"unchanged": original == _snapshot(parent)}))
    return rows


def mixed_changes(out):
    """用不同合成构建标识验证双变更分类，不冒充执行过另一版内核。"""
    root = out / "archives" / "mixed"
    root.mkdir(parents=True)
    document = next(row["input"] for row in cases() if row["id"] == "T04")
    modified = deepcopy(document)
    del modified["reported"]["Tw"]
    runs = []
    for label, data, commit in (("before", document, "1" * 40), ("after", modified, "2" * 40)):
        path = root / (label + ".json")
        write_json(path, data)
        runs.append(archive_run([AuditInput("T04", path, AuditConfig(purpose="thermal"), retain_input=True)],
                                root, build=BuildIdentity(commit=commit)))
    result = compare_runs(*runs)["entries"][0]
    expected = {"classification": "multifactor", "factors": ["input_changed", "version_changed"],
                "comparability": "version_changed", "resolved": False, "has_coverage_difference": True,
                "numeric_engineering_difference": False}
    actual = {"classification": result["comparison"], "factors": sorted(result["factors"]),
              "comparability": result["engineering_comparability"],
              "resolved": any(event["code"] == "anomaly_resolved" for event in result["coverage_events"]),
              "has_coverage_difference": any(event["code"] == "coverage_lost" for event in result["coverage_events"]),
              "numeric_engineering_difference": any(
                  any(term in row["path"] for term in ("residual", "threshold", "/evidence"))
                  for row in result["changes"])}
    return [verdict("T04-input-and-build-label", expected, actual, observed_changes=result["changes"],
                    events=result["coverage_events"], archives=[f"archives/mixed/{run.name}" for run in runs],
                    build_mode="synthetic_build_identity")]


def negative_controls(out, kernel):
    """仅在内存和独立临时副本中注入错误，保留正向报告与外部基线。"""
    expected = next(row for row in cases() if row["id"] == "T04")
    expected["expected"]["status"] = "PASS"
    run = build_report([expected])
    row = run["cases"][0]
    altered = verdict("T04-tampered-expectation", {"rejected": True, "location": True},
                      {"rejected": not run["summary"]["ok"],
                       "location": any(diff["path"] == "/actual/status" for diff in row["differences"])},
                      observed_changes=row["differences"])

    current = deepcopy(kernel)
    changed = next(row for row in current["cases"] if row["id"] == "T04")
    changed["evidence"]["checks"][I1].update(status="SKIPPED", executed=False, anomaly=None)
    with TemporaryDirectory(dir=out, prefix=".negative-") as folder:
        snapshot = deepcopy(kernel)
        snapshot["baseline"] = None
        snapshot["summary"]["ok"] = snapshot["summary"]["passed"] == snapshot["summary"]["total"]
        path = Path(folder) / "report.json"
        write_json(path, snapshot)
        compared = compare_baseline(path, current, project_actual)
    detected = verdict("T04-anomaly-to-unreviewed",
                       {"rejected": True, "coverage_location": True},
                       {"rejected": not compared["ok"] and compared["error"] is None,
                        "coverage_location": any(
                            diff["kind"] == "anomaly_to_unreviewed"
                            and diff["path"] == "/evidence/checks/" + I1 + "/status"
                            for diff in compared["differences"])},
                       observed_changes=compared["differences"])
    return [altered, detected]

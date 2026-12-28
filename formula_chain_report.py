"""比较公开审计回执与合成算例的独立预期。"""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import dataclass, field
from fractions import Fraction
from io import StringIO
import json
import math
import re
from typing import Optional


_ABSENT = object()
_DECIMAL_TEXT = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]{1,2})?\Z")
_UNIT_SUFFIXES = {
    "mNm_per_A": "mN·m/A", "mWb": "mWb", "Ohm": "Ω", "V": "V",
    "W": "W", "rpm": "rpm", "pct": "%", "pp": "百分点",
}


@dataclass(frozen=True)
class Number:
    expected: Optional[str]
    unit: str
    tolerance: str = "0.000000000001"
    projects_to: Optional[str] = None


@dataclass(frozen=True)
class Check:
    check: str
    executed: bool
    missing: tuple = ()
    findings: tuple = ()
    anomaly: Optional[bool] = None
    has_receipt: bool = True
    numbers: dict = field(default_factory=dict)
    fields: dict = field(default_factory=dict)
    receipt_path: Optional[str] = None
    skipped_reason: str = "missing_fields"


@dataclass(frozen=True)
class Expectation:
    legacy_status: str
    legacy_reasons: tuple
    engineering_status: str
    engineering_reasons: tuple
    checks: tuple
    issues: tuple
    hand_only: dict = field(default_factory=dict)
    purpose: Optional[str] = None
    legacy_coverage_total: int = 11
    required_checks: tuple = ()


def _get(record, path):
    for name in path.split("."):
        if not isinstance(record, dict) or name not in record:
            return _ABSENT
        record = record[name]
    return record


def _same(actual, expected):
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(_same(actual[key], value) for key, value in expected.items())
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(_same(a, b) for a, b in zip(actual, expected))
    return actual == expected


def _ordered_codes(values):
    return sorted(values) if type(values) is list and all(type(value) is str for value in values) else None


def _finite_number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _measure(detail, path, number):
    actual = _get(detail, path)
    if number.projects_to is not None:
        valid = type(actual) is str and len(actual) <= 96 and _DECIMAL_TEXT.fullmatch(actual) is not None
        raw = Fraction(actual) if valid else None
        projected = _get(detail, number.projects_to)
        projection_ok = valid and _finite_number(projected) and float(raw) == projected
    else:
        valid = _finite_number(actual)
        raw = Fraction(str(actual)) if valid else None
        projection_ok = None
    if number.expected is None:
        matches = actual is _ABSENT
    else:
        matches = (valid and projection_ok is not False
                   and abs(raw - Fraction(number.expected)) <= Fraction(number.tolerance))
    unit = next((unit for suffix, unit in _UNIT_SUFFIXES.items() if path.endswith("_" + suffix)), None)
    return {
        "expected": number.expected, "expected_unit": number.unit,
        "actual": actual if valid else None, "actual_unit": unit if valid else None,
        "actual_unit_basis": "receipt_field_name_suffix" if valid and unit else None,
        "absolute_tolerance": number.tolerance if number.expected is not None else None,
        "projection_field": number.projects_to, "projection_matches": projection_ok, "matches": matches,
    }


def _receipt(check, report):
    path = check.receipt_path or f"consistency.electromagnetic.{check.check}"
    return _get(report, path)


def _compare_check(check, report, differences):
    consistency = report["consistency"]
    coverage = consistency["coverage"]
    engineering = report["engineering_audit"]["checks"]
    target = check.check
    entries = [entry for entry in engineering if entry["check"] == target]
    detail = _receipt(check, report)
    entry = entries[0] if len(entries) == 1 else {}
    skipped = [row["missing"] for row in coverage["skipped"] if row["check"] == target]

    def compare(field, expected, actual):
        matches = _same(actual, expected)
        if not matches:
            differences.append(f"{target}.{field}")
        return {"expected": expected, "actual": None if actual is _ABSENT else actual, "matches": matches}

    check_row = {
        "check": target,
        "executed": compare("executed", check.executed, entry.get("executed", _ABSENT)),
        "status": compare("status", "EXECUTED" if check.executed else "SKIPPED", entry.get("status", _ABSENT)),
        "missing": compare("missing_fields", list(check.missing), entry.get("missing_fields", _ABSENT)),
        "reason": compare("reason", None if check.executed else check.skipped_reason, entry.get("reason", _ABSENT)),
        "finding_codes": compare("finding_codes", list(check.findings), entry.get("finding_codes", _ABSENT)),
        "invalid_units": compare("invalid_units", [], entry.get("invalid_units", _ABSENT)),
        "rejected_fields": compare("rejected_fields", {}, entry.get("rejected_fields", _ABSENT)),
        "anomaly": compare("anomaly", check.anomaly, entry.get("anomaly", _ABSENT)),
        "receipt_recorded": compare("receipt_recorded", check.has_receipt, detail is not _ABSENT),
        "fields": {path: compare(path, expected, _get(detail, path)) for path, expected in check.fields.items()},
        "numbers": {},
    }
    compare("coverage.skipped", [list(check.missing)] if check.missing else [], skipped)
    compare("evidence_mirror", detail if check.executed else None, entry.get("evidence", _ABSENT))

    for path, number in check.numbers.items():
        measurement = _measure(detail, path, number)
        if not measurement["matches"]:
            differences.append(f"{target}.{path}")
        check_row["numbers"][path] = measurement
    return check_row


def _issue_rows(issues):
    return [{"severity": severity, "code": code, "params": list(params)}
            for severity, code, params in sorted(issues)]


def _report_issues(issues):
    if not isinstance(issues, list):
        return None
    return _issue_rows((issue["severity"], issue["code"], tuple(issue["params"])) for issue in issues)


def _coverage(report, expectation, expected_checks, differences, *, optional=(), outside=None, partial=(), nodes=None):
    consistency = report["consistency"]
    legacy = consistency["coverage"]
    engineering = report["engineering_audit"]
    current = engineering["coverage"]
    rows = engineering["checks"]
    skipped = sorted(row["check"] for row in legacy["skipped"])
    not_applicable = sorted(row["check"] for row in rows if row["status"] == "NOT_APPLICABLE")
    if outside is None:
        outside = not_applicable
    legacy_executed = [code for code in expected_checks if code not in optional]
    executed = sorted(row["check"] for row in rows if row["executed"] is True)
    required = sorted(expectation.required_checks)
    reviewed = set(expected_checks)
    required_reviewed = sorted(reviewed & set(required))
    outside = set(outside)
    unreviewed = set(skipped) | (set(optional) - reviewed - outside)
    for row in rows:
        code = row["check"]
        state = ("PARTIAL" if code in partial else "EXECUTED" if code in reviewed else
                 "SKIPPED" if code in unreviewed else "NOT_APPLICABLE")
        if (row["status"] != state or row["executed"] is not (code in reviewed)
                or row["applicable"] is not (code not in outside) or row["required"] is not (code in required)):
            differences.append(f"engineering_audit.checks.{code}.execution")

    audit_coverage = report["audit"].get("coverage", _ABSENT)
    if expectation.legacy_status in ("AUDIT_PASS", "AUDIT_REVIEW"):
        coverage_mirror_ok = _same(audit_coverage, legacy)
    else:
        coverage_mirror_ok = audit_coverage is _ABSENT
    pairs = {
        "engineering_audit.execution": (engineering["execution"], {"status": "COMPLETED", "reason": None}),
        "consistency.ran": (consistency["ran"], bool(expected_checks)),
        "consistency.execution": (consistency["execution"], rows),
        "consistency.coverage.audited": (_ordered_codes(legacy["audited"]), legacy_executed),
        "consistency.coverage.audited_count": (legacy["audited_count"], len(legacy_executed)),
        "consistency.coverage.skipped_count": (legacy["skipped_count"], len(skipped)),
        "consistency.coverage.total": (legacy["total"], expectation.legacy_coverage_total),
        "engineering_audit.coverage.executed": (_ordered_codes(current["executed"]), expected_checks),
        "engineering_audit.coverage.unreviewed": (_ordered_codes(current["unreviewed"]), sorted(unreviewed)),
        "engineering_audit.coverage.not_applicable": (_ordered_codes(current["not_applicable"]), sorted(outside)),
        "engineering_audit.checks.executed": (executed, expected_checks),
        "engineering_audit.required_checks": (_ordered_codes(engineering["required_checks"]), required),
        "engineering_audit.coverage.required_total": (current["required_total"], len(required)),
        "engineering_audit.coverage.required_executed": (current["required_executed"], len(required_reviewed)),
        "engineering_audit.coverage.required_fully_executed":
            (_ordered_codes(current["required_fully_executed"]), [code for code in required_reviewed if code not in partial]),
        "engineering_audit.coverage.required_unreviewed":
            (_ordered_codes(current["required_unreviewed"]), sorted(set(required) - reviewed)),
    }
    if nodes is not None:
        pairs.update({f"engineering_audit.coverage.{key}": (current.get(key), expected) for key, expected in nodes.items()})
    differences.extend(name for name, (actual, expected) in pairs.items() if not _same(actual, expected))
    if not coverage_mirror_ok:
        differences.append("audit.coverage")
    partition = expected_checks + sorted(unreviewed) + sorted(outside)
    if (sorted(partition) != sorted(row["check"] for row in rows) or len(partition) != len(set(partition))
            or len(legacy_executed) + len(skipped) != expectation.legacy_coverage_total
            or len(skipped) != len(set(skipped))):
        differences.append("coverage.partition")
    return {
        "consistency_ran": consistency["ran"], "engineering_execution": engineering["execution"],
        "total": legacy["total"], "expected_total": expectation.legacy_coverage_total,
        "audited_count": legacy["audited_count"], "skipped_count": legacy["skipped_count"],
        "audited": legacy["audited"], "unreviewed": current["unreviewed"], "not_applicable": current["not_applicable"],
        "required_total": current["required_total"], "required_executed": current["required_executed"],
        "required_unreviewed": current["required_unreviewed"],
    }


def _input_records(report, declared, differences):
    original = report["engineering_audit"].get("original_input")
    effective = {"case_id": report.get("case_id"), "params": report.get("params"), "limits": report.get("limits")}
    fields = ("value", "unit", "verified", "palette", "source")
    # 本组输入没有单位换算或覆盖，生效值允许产品把原整数规范为浮点。
    expected_effective = {key: declared[key] for key in effective}
    expected_effective["params"] = {
        name: {**data, "value": float(data["value"]), "source": data.get("source", "")}
        for name, data in declared["params"].items()
    }
    if isinstance(effective["params"], dict):
        effective["params"] = {
            name: {key: value for key, value in data.items() if key in fields} if isinstance(data, dict) else data
            for name, data in effective["params"].items()
        }
    if not _same(original, declared):
        differences.append("engineering_audit.original_input")
    if not _same(effective, expected_effective):
        differences.append("effective_input")
    return {"original": original, "effective": effective}


def compare_report(report, expectation, *, declared_input=None):
    """只读取各算例用到的回执字段，保留原状态与核对结果。"""
    audit = report["audit"]
    engineering = report["engineering_audit"]
    consistency = report["consistency"]
    expected_checks = sorted(row.check for row in expectation.checks if row.executed)
    validation = report["validation"]
    actual_issues = validation.get("issues")
    consistency_issues = consistency.get("issues")
    expected_anomalies = sorted(code for severity, code, _ in expectation.issues if severity == "BLOCK")

    targets = {finding: row for row in expectation.checks for finding in row.findings}
    differences = []
    checked = [_compare_check(row, report, differences) for row in expectation.checks]
    expected = {
        "legacy": {"status": expectation.legacy_status, "reasons": list(expectation.legacy_reasons)},
        "engineering": {"status": expectation.engineering_status, "reasons": list(expectation.engineering_reasons),
                        "purpose": expectation.purpose},
        "execution": expected_checks,
        "issues": _issue_rows(expectation.issues),
        "consistency_issues": _issue_rows(issue for issue in expectation.issues if issue[1] in targets),
        "input_validation": {"status": "PARSED", "blocked": bool(expected_anomalies)},
    }
    actual = {
        "legacy": {"status": audit["overall_status"], "reasons": audit["reasons"]},
        "engineering": {"status": engineering["status"], "reasons": engineering["status_reasons"],
                        "purpose": engineering["purpose"]},
        "execution": _ordered_codes(consistency["checks_run"]),
        "issues": _report_issues(actual_issues),
        "consistency_issues": _report_issues(consistency_issues),
        "input_validation": {"status": engineering.get("input_status"), "blocked": validation.get("blocked")},
    }
    for name in expected:
        if not _same(actual[name], expected[name]):
            differences.append(name)
    coverage = _coverage(report, expectation, expected_checks, differences)
    inputs = _input_records(report, declared_input, differences) if declared_input is not None else None
    if engineering["legacy_status"] != expectation.legacy_status:
        differences.append("engineering_audit.legacy_status")
    if engineering["anomalies"] != expected_anomalies:
        differences.append("engineering_audit.anomalies")
    # 物理异常的两份回执都应与已经独立核对过的判据凭据吻合。
    for section, issues in (("validation", actual_issues), ("consistency", consistency_issues)):
        if not isinstance(issues, list):
            continue
        for issue in issues:
            code = issue["code"]
            if code in targets and not _same(issue.get("detail", _ABSENT), _receipt(targets[code], report)):
                differences.append(f"{section}.issues.{code}.detail")

    return {
        **{name: {"expected": expected[name], "actual": actual[name]} for name in expected},
        "checks": checked, "coverage": coverage, "input_records": inputs,
        "hand_only": expectation.hand_only, "differences": differences,
        "verification": "mismatch" if differences else "matches_expectation",
    }


# 复合算例的补充覆盖预期。目标判据和物理数值仍由案例库独立提供。
_COPPER = "C2a_copper_loss_ohm"
_WINDING = "I1_thermal_kcl"
_RESISTANCE = "I2_implied_resistance"
_OPTIONAL_CHECKS = ("I3_multipoint_consistency", "I4_topology_reduction")
_COMPANION_CHECKS = {
    "reference-copper-thermal": (),
    "shaft-system-loss": (_COPPER, _WINDING, _RESISTANCE),
    "multipoint-topology": (_COPPER, _WINDING, _RESISTANCE),
}
_PHYSICAL_ISSUES = {
    "C2_copper_loss_mismatch": ("BLOCK", ("Pcu", "I_rms", "R_phase")),
    "I1_kcl_violation": ("BLOCK", ("Tw", "Rws", "Rsa", "Pcu")),
    "C3_efficiency_denom_bug": ("REVIEW", ("eta", "P_out", "P_loss")),
    "I3_rsa_non_constant": ("REVIEW", ("Rsa", "Rws")),
    "I4_topology_reduction_mismatch": ("BLOCK", ("Rsa",)),
}
_ISSUE_DETAIL_FIELDS = {
    "I1_kcl_violation": ("comparison.gain_exact", "comparison.Tw_exact"),
    "I3_rsa_non_constant": ("points", "Rws_summary", "Rsa_summary"),
}


_CONSISTENCY_EVIDENCE = {
    "C1c_back_emf": "electromagnetic.C1c_back_emf",
    _COPPER: "electromagnetic.C2a_copper_loss_ohm",
    "C3a_mech_power": "electromagnetic.C3a_mech_power",
    "C3b_efficiency_closure": "electromagnetic.C3b_efficiency_closure",
    _WINDING: "thermal_single.I1_kcl",
    _RESISTANCE: "thermal_single.I2_implied",
    "I3_multipoint_consistency": "multipoint",
    "I4_topology_reduction": "topology",
}
_KCL_COMPARISON_CONFIGURATION = {"gain_threshold": 1.0, "gain_operator": ">=",
                                 "residual_operator": ">", "candidate_operator": "<="}


def _receipt_mirrors(consistency, rows, executed, problems):
    """把旧原回执绑定到工程行，执行行的全量镜像由覆盖核对。"""
    for check, path in _CONSISTENCY_EVIDENCE.items():
        raw = _get(consistency, path)
        saved = rows.get(check, {}).get("evidence", _ABSENT)
        label = f"consistency.{path}"
        if check not in executed:
            empty_topology = path == "topology" and _same(raw, {})
            if (raw is not _ABSENT and raw is not None and not empty_topology) or saved is not None:
                problems.append(label)
            continue
        if not isinstance(raw, dict) or not raw:
            problems.append(label)
            continue
        if check == _WINDING:
            comparison = raw.get("comparison")
            if not isinstance(comparison, dict) or comparison.keys() & _KCL_COMPARISON_CONFIGURATION.keys():
                problems.append(f"{label}.comparison")
                continue
            raw = {**raw, "comparison": {**comparison, **_KCL_COMPARISON_CONFIGURATION}}
        if not _same(raw, saved):
            problems.append(label)


def compare_extended_report(case, report, group_id, observed):
    """补充复合算例的档案身份、覆盖、问题及回执间一致性。"""
    from formula_chain_cases import observation_contract

    declared = case["document"]
    expected = case["expected"]
    checks = expected["checks"]
    engineering = report["engineering_audit"]
    validation = report["validation"]
    consistency = report["consistency"]
    problems = []
    inputs = _input_records(report, declared, problems)
    keys = ("expected", "unit", "abs_tol")
    declared_values = [
        {"path": ["engineering_audit", "checks", item["check"], "evidence", *item["path"]],
         **{key: item[key] for key in keys}}
        for item in expected["values"]
    ]
    observed = tuple(observed)
    contract = [{"path": list(path), "expected": value, "unit": unit, "abs_tol": tolerance}
                for path, value, unit, tolerance in observation_contract(case)]
    contract_values = [row for row in contract if len(row["path"]) >= 5 and row["path"][3] == "evidence"]
    if not _same(contract_values, declared_values):
        problems.append("observation.value_contract")
    actual_contract = [{key: row.get(key, _ABSENT) for key in ("path", *keys)}
                       for row in observed]
    if not _same(actual_contract, contract) or any(
            type(row.get("present")) is not bool or type(row.get("matches")) is not bool for row in observed):
        problems.append("observation.inventory")
    observations = [{**row, "unit_basis": "expected" if row["unit"] is not None else None} for row in observed]

    def observe(path, wanted, actual):
        present = actual is not _ABSENT
        observations.append({"path": list(path), "expected": wanted, "actual": actual if present else None,
                             "present": present, "matches": present and _same(actual, wanted),
                             "unit": None, "unit_basis": None, "abs_tol": None})

    states = {check: "EXECUTED" for check in _COMPANION_CHECKS[group_id]}
    states.update({check: fields["status"] for check, fields in checks.items()})
    executed = sorted(code for code, status in states.items() if status in ("EXECUTED", "PARTIAL"))
    partial = tuple(code for code, status in states.items() if status == "PARTIAL")
    outside = tuple(code for code in _OPTIONAL_CHECKS if code not in states)
    declared_nodes = [name for name in ("Tw", "Ts", "Tr") if name in declared.get("reported", {})]
    expected_nodes = checks.get(_WINDING, {}).get("nodes", {})
    covered_nodes = [name for name in declared_nodes
                     if expected_nodes.get(name, {}).get("status", states[_WINDING]) == "EXECUTED"]
    nodes = {"required_nodes": declared_nodes, "required_nodes_executed": covered_nodes,
             "required_nodes_unreviewed": [name for name in declared_nodes if name not in covered_nodes]}
    expectation = Expectation(expected["legacy_status"], (), expected["engineering_status"], (), (), (),
                              required_checks=(_WINDING, _RESISTANCE))
    coverage = _coverage(report, expectation, executed, problems, optional=_OPTIONAL_CHECKS, outside=outside,
                         partial=partial, nodes=nodes)
    coverage.update({key: engineering["coverage"].get(key) for key in nodes})
    coverage["required_fully_executed"] = engineering["coverage"].get("required_fully_executed")
    observe(("consistency", "checks_run"), executed, _ordered_codes(consistency.get("checks_run")))
    observe(("engineering_audit", "legacy_status"), expected["legacy_status"], engineering.get("legacy_status", _ABSENT))
    reported = report.get("reported", _ABSENT)
    observe(("reported",), declared["reported"], reported)
    inputs["effective"]["reported"] = reported if reported is not _ABSENT else None
    calibration = {}
    for key, value in declared["calibration"].items():
        normalized = float(value) if key == "delta_cal_K" else value
        actual = _get(report, f"calibration.{key}")
        observe(("calibration", key), normalized, actual)
        calibration[key] = actual if actual is not _ABSENT else None
    inputs["effective"]["calibration"] = calibration

    rows = {row["check"]: row for row in engineering["checks"]}
    _receipt_mirrors(consistency, rows, executed, problems)
    finding_owners = {code: check for check, fields in checks.items() for code in fields["finding_codes"]}
    rejected = {name for fields in checks.values() for name, reasons in fields["rejected_fields"].items()
                if "invalid_unit" in reasons}
    for check in _CONSISTENCY_EVIDENCE:
        row = rows.get(check, {})
        fields = checks.get(check) or {"finding_codes": [], "rejected_fields": {},
                                      "anomaly": False if check in executed else None}
        invalid = sorted(name for name, reasons in fields["rejected_fields"].items() if "invalid_unit" in reasons)
        observe(("engineering_audit", "checks", check, "invalid_units"), invalid, row.get("invalid_units", _ABSENT))
        if check not in checks:
            for key, wanted in fields.items():
                observe(("engineering_audit", "checks", check, key), wanted, row.get(key, _ABSENT))

    blocked = expected["legacy_status"] == "AUDIT_BLOCKED"
    input_status = "INVALID" if rejected else "PARSED"
    observe(("validation", "blocked"), blocked, validation.get("blocked", _ABSENT))
    observe(("engineering_audit", "input_status"), input_status, engineering.get("input_status", _ABSENT))
    anomalies = expected["status_reasons"] if expected["engineering_status"] == "BLOCK" else []
    observe(("engineering_audit", "anomalies"), anomalies, engineering.get("anomalies", _ABSENT))

    physical = _issue_rows((severity, code, params) for code in finding_owners
                           for severity, params in (_PHYSICAL_ISSUES[code],))
    validation_expected = _issue_rows(("BLOCK", "V1_unit", (name,)) for name in rejected)
    if not case["plugins"]:
        validation_expected += physical
    raw_validation = validation.get("issues")
    significant = ([row for row in raw_validation if row["severity"] != "WARN"]
                   if isinstance(raw_validation, list) else None)
    validation_actual = _report_issues(significant)
    physical_actual = _report_issues(consistency.get("issues"))
    observe(("validation", "issues"), validation_expected, validation_actual)
    observe(("consistency", "issues"), physical, physical_actual)
    for issue in consistency.get("issues") or []:
        code = issue["code"]
        if code not in finding_owners:
            continue
        detail = issue.get("detail")
        evidence = rows[finding_owners[code]].get("evidence")
        path = ("consistency", "issues", code, "detail")
        fields = _ISSUE_DETAIL_FIELDS.get(code)
        if fields:
            if any(not _same(_get(detail, key), _get(evidence, key)) for key in fields):
                problems.append(".".join(path))
        elif not _same(detail, evidence):
            problems.append(".".join(path))
        if code == "I1_kcl_violation" and not _same(detail, _get(consistency, "thermal_single.I1_kcl")):
            problems.append("consistency.thermal_single.I1_kcl")
        if not case["plugins"]:
            mirrored = [row.get("detail") for row in significant or [] if row["code"] == code]
            if not _same(mirrored, [detail]):
                problems.append(f"validation.issues.{code}.detail")

    problems.extend(".".join(map(str, row["path"])) for row in observations if not row["matches"])
    return {
        "legacy": {"expected": {"status": expected["legacy_status"], "reasons": expected["legacy_reasons"]},
                   "actual": {"status": report["audit"]["overall_status"], "reasons": report["audit"]["reasons"]}},
        "engineering": {"expected": {"status": expected["engineering_status"], "reasons": expected["status_reasons"],
                                     "purpose": case["purpose"]},
                        "actual": {"status": engineering["status"], "reasons": engineering["status_reasons"],
                                   "purpose": engineering["purpose"]}},
        "input_records": inputs, "coverage": coverage, "observations": observations,
        "checks": [{"check": check,
                    "expected": {key: fields[key] for key in ("status", "executed", "reason", "finding_codes", "anomaly")},
                    "actual": {key: rows.get(check, {}).get(key) for key in ("status", "executed", "reason", "finding_codes", "anomaly")}}
                   for check, fields in checks.items()],
        "verification": "mismatch" if problems else "matches_expectation", "differences": problems,
    }


def build_report(scenarios, run, independent_expectation, *, input_document=None):
    """按已声明顺序运行每组算例，独立标注比对差异与运行错误。"""
    cases = []
    groups = completed = errors = different = 0
    for group, check, examples in scenarios:
        groups += 1
        errors_before = errors
        for example in examples:
            case_id = f"formula-review-{len(cases) + 1}"
            parameters = deepcopy(example.params)
            declared = input_document(case_id, parameters) if input_document else None
            row = {"id": case_id, "group": group, "case": example.name, "target_check": check,
                   "input_basis": example.basis, "parameters": declared["params"] if declared else parameters,
                   "hand_check": example.expected}
            try:
                expectation = independent_expectation(check, example)
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    report = run(case_id, deepcopy(parameters))
                    result = compare_report(report, expectation, declared_input=declared)
                json.dumps(result, allow_nan=False)
            except Exception:
                row.update(verification="execution_error", error="scenario_execution_error",
                           legacy=None, engineering=None, execution=None, issues=None, consistency_issues=None,
                           input_validation=None, checks=None,
                           coverage=None, input_records=None, hand_only=None, differences=[])
                errors += 1
            else:
                row.update(result)
                different += bool(result["differences"])
            cases.append(row)
        completed += errors_before == errors
    return {
        "schema_version": 1, "cases": cases,
        "summary": {"groups": groups, "completed_groups": completed, "scenarios": len(cases),
                    "differences": different, "errors": errors},
    }

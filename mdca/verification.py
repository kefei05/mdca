"""以固定配置运行 MDCA 回归用例，并报告独立预期与历史差异。"""

from __future__ import annotations

from copy import deepcopy
from fractions import Fraction
from math import isclose, isfinite, ulp
import json
from pathlib import Path
import platform
import re
import subprocess

from . import __version__, audit, parse_case_doc
from .audit_result import RESULT_VERSION, THERMAL_INPUT_UNITS
from .precision import shortest_fraction
from .provenance import CONSTRAINT_VERSION, code_fingerprint, fingerprint_digest, sha256_file
from .verification_diff import (
    CASE_ID,
    SCHEMA_VERSION,
    VerificationError,
    canonical,
    compare_baseline,
    digest,
    error_record,
    expected_changes,
    public_value,
    validate_expected,
)


ROOT = Path(__file__).resolve().parent.parent
I1 = "I1_thermal_kcl"
I2 = "I2_implied_resistance"
PURPOSE = "thermal"
# 显式固定插件选择，避免调用者的环境改变验收配置。
PLUGINS = ()
# 套件固定的输入默认口径与五个绕组候选窗口，不读取被测内核的常量。
DEFAULT_BASIS = {"Peddy": 0.0, "Tref": 20.0, "alpha": 0.00393}
WINDOW_FINGERPRINTS = {"kcl_missing_pcu_in_rsa", "unconverged_cold", "unconverged_1step",
                       "kcl_pfe_through_rws", "kcl_missing_peddy"}
CONFIG_FILES = ("grading.json", "mdca_schema.json")
VERIFICATION_FILES = ("verify_mdca.py", "verification_cases.py", "verification_view.py",
                      "mdca/verification.py", "mdca/verification_diff.py")


def _git_commit():
    try:
        result = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"], check=True, capture_output=True,
            text=True, encoding="ascii", timeout=5,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    commit = result.stdout.strip()
    return commit if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit) else None


def _version():
    configuration = {"purpose": PURPOSE, "plugins": list(PLUGINS),
                     "files": {name: sha256_file(ROOT / name) for name in CONFIG_FILES}}
    verification = {name: sha256_file(ROOT / name) for name in VERIFICATION_FILES if (ROOT / name).is_file()}
    return {"git_commit": _git_commit(), "mdca": __version__,
            "audit_digest": fingerprint_digest(code_fingerprint()),
            "verification_digest": digest(verification), "constraint_version": CONSTRAINT_VERSION,
            "engineering_result": RESULT_VERSION, "config_digest": digest(configuration),
            "configuration": configuration, "python": platform.python_version()}


def _evidence(result):
    """保留所有原生工程证据，以判据名索引检查；排除临时来源与版本元数据。"""
    engineering = result["engineering_audit"]
    checks = {row["check"]: row for row in engineering["checks"]}
    if len(checks) != len(engineering["checks"]):
        raise VerificationError("审计结果包含重名判据")
    view = {key: value for key, value in engineering.items()
            if key not in {"source", "case_hash", "code_digest", "original_input", "version"}}
    view["checks"] = checks
    view["active_plugins"] = result["plugins"]["active"]
    # 内核允许元组，报告统一使用 JSON 类型，避免同一证据被误报为异型。
    return json.loads(canonical(public_value(view)))


def _numeric(value):
    return type(value) in (float, int) and isfinite(value)


def _basis_values(evidence, case_input):
    rows = evidence["input_basis"]
    fields = {(check, field) for check in (I1, I2) for field in THERMAL_INPUT_UNITS}
    if not isinstance(rows, list):
        raise VerificationError("审计结果缺少输入取值依据")
    actual_fields = {(row["check"], row["field"]) for row in rows}
    if actual_fields != fields or len(rows) != len(fields):
        raise VerificationError("审计结果的输入取值依据缺项或重复")
    for row in rows:
        source, reason, field = row["source"], row["reason"], row["field"]
        label = f"{row['check']}.{field}"
        raw = case_input["params"].get(field, {})
        declared = raw.get("value")
        effective = row["effective"]
        if (row["unit"] != THERMAL_INPUT_UNITS[field] or row["path"] != f"params.{field}"
                or canonical(row["declared"]) != canonical(declared if _numeric(declared) else None)
                or not isinstance(reason, str) or not reason):
            raise VerificationError(f"{label} 输入取值依据与申报不符")
        if source == "explicit":
            valid = (_numeric(declared) and _numeric(effective) and effective == declared
                     and reason == "declared_input")
        elif source == "default":
            valid = (field not in case_input["params"] and _numeric(effective)
                     and effective == DEFAULT_BASIS[field] and reason == "missing_input")
        elif source in {"rejected", "not_used", "unknown"}:
            valid = effective is None
        else:
            valid = False
        if not valid:
            raise VerificationError(f"{label} 的有效取值与其来源不符")
    return rows


def _coverage(evidence, checks):
    coverage = evidence["coverage"]
    if not isinstance(coverage, dict) or not isinstance(evidence["evidence"], dict):
        raise VerificationError("审计结果缺少覆盖或未审依据")
    required = [row for row in checks.values() if row["required"]]
    nodes = checks[I1]["nodes"]
    expected = {
        "required_total": len(required),
        "required_executed": sum(row["executed"] for row in required),
        "required_fully_executed": [row["check"] for row in required if row["status"] == "EXECUTED"],
        "required_unreviewed": [row["check"] for row in required if not row["executed"]],
        "executed": [name for name, row in checks.items() if row["executed"]],
        "unreviewed": [name for name, row in checks.items() if row["applicable"] and not row["executed"]],
        "not_applicable": [name for name, row in checks.items() if not row["applicable"]],
        "required_nodes": [name for name, node in nodes.items() if node["required"]],
        "required_nodes_executed": [name for name, node in nodes.items()
                                    if node["required"] and node["status"] == "EXECUTED"],
        "required_nodes_unreviewed": [name for name, node in nodes.items()
                                      if node["required"] and node["status"] != "EXECUTED"],
    }
    for key, value in expected.items():
        stored = coverage.get(key)
        if isinstance(value, list):
            valid = isinstance(stored, list) and sorted(stored) == sorted(value)
        else:
            valid = type(stored) is int and stored == value
        if not valid:
            raise VerificationError(f"覆盖汇总 {key} 与判据和节点执行记录不符")


def _checks(evidence):
    if (evidence["purpose"] != PURPOSE or evidence["active_plugins"] != list(PLUGINS)
            or set(evidence["required_checks"]) != {I1, I2}):
        raise VerificationError("审计结果与无插件 thermal 配置不符")
    checks = evidence["checks"]
    if not isinstance(checks, dict) or not {I1, I2} <= checks.keys():
        raise VerificationError("审计结果缺少必审检查")
    for name, check in checks.items():
        if not isinstance(check, dict) or check.get("check") != name:
            raise VerificationError("审计判据记录无效")
        status = check["status"]
        if (status not in {"EXECUTED", "PARTIAL", "SKIPPED", "NOT_APPLICABLE"}
                or check["required"] is not (name in (I1, I2))
                or check["applicable"] is not (status != "NOT_APPLICABLE")
                or check["executed"] is not (status in {"EXECUTED", "PARTIAL"})
                or type(check.get("anomaly")) is not (bool if check["executed"] else type(None))):
            raise VerificationError(f"{name} 的执行状态、适用性或异常标记不一致")
        if "nodes" in check or name in (I1, I2):
            nodes = check.get("nodes")
            if not isinstance(nodes, dict) or (name in (I1, I2) and not {"Tw", "Ts", "Tr"} <= nodes.keys()):
                raise VerificationError("审计判据缺少完整节点记录")
            for node in nodes.values():
                if (not isinstance(node, dict) or node.get("status") not in {"EXECUTED", "SKIPPED", "NOT_APPLICABLE"}
                        or type(node.get("declared")) is not bool
                        or node["required"] is not (name == I1 and node["declared"])
                        or (node["status"] == "EXECUTED") != isinstance(node.get("evidence"), dict)):
                    raise VerificationError("审计判据的节点状态与证据不一致")
    _coverage(evidence, checks)
    return checks


def _thermal_comparison(check, tw_fields):
    label = check["check"]
    detail = check["evidence"]
    if not check["executed"]:
        if detail is not None or check["nodes"]["Tw"]["status"] == "EXECUTED":
            raise VerificationError(f"{label} 未执行但包含比较量或已执行的绕组节点")
        return {}, {}
    if not isinstance(detail, dict) or not isinstance(detail.get("comparison"), dict):
        raise VerificationError(f"{label} 已执行但缺少原始比较量")
    comp = detail["comparison"]
    tw = check["nodes"]["Tw"]
    observed = set(tw_fields).intersection(comp)
    if label == I1 and "Tw_residual_K" not in comp:
        if tw["status"] == "EXECUTED" or check["status"] == "EXECUTED":
            raise VerificationError("I1 绕组节点执行状态与温差比较不一致")
    elif observed != set(tw_fields) or tw["status"] != "EXECUTED" or any(
        not _numeric(comp[field]) or canonical(comp[field]) != canonical(tw["evidence"].get(field))
        for field in tw_fields
    ):
        raise VerificationError(f"{label} 缺少完整绕组比较量或节点证据与比较量不一致")
    return detail, comp


def _exact_value(data, key):
    value = data.get(key) if isinstance(data, dict) else None
    try:
        if isinstance(value, str):
            exact = Fraction(value)
            if str(exact) == value:
                return exact
    except (ValueError, ZeroDivisionError):
        pass
    raise VerificationError("I1 缺少有效的原始有理数比较值")


_THERMAL_RESIDUAL_FIELDS = ("reported_C", "model_C", "residual_K", "limit_K")


def _has_exact_receipt(comparison, nodes):
    if {"gain_exact", "Tw_exact", "Tr_exact", "Tr_candidate_window"} & comparison.keys():
        return True
    if any(f"{node}_exact" in (nodes[node].get("evidence") or {}) for node in ("Tw", "Tr")):
        return True
    windows = comparison.get("Tw_windows")
    return isinstance(windows, list) and any(
        isinstance(row, dict) and {"low_exact_C", "high_exact_C"} & row.keys() for row in windows)


def _exact_residual(comparison, nodes, node):
    key = f"{node}_exact"
    if key not in comparison:
        if f"{node}_residual_K" in comparison or nodes[node]["status"] == "EXECUTED":
            raise VerificationError("I1 已执行节点缺少原始有理数比较值")
        return None
    values = comparison[key]
    node_evidence = nodes[node].get("evidence") or {}
    if node_evidence.get(key) != values:
        raise VerificationError("I1 节点证据与有理数比较量不一致")
    exact = {field: _exact_value(values, field) for field in _THERMAL_RESIDUAL_FIELDS}
    reported, model, residual, limit = exact.values()
    if reported - model != residual or limit <= 0:
        raise VerificationError("I1 有理数温差证据不一致")
    if comparison.get(f"{node}_exceeded") is not (abs(residual) > limit):
        raise VerificationError("I1 温差是否越限与原始有理数比较值不一致")
    return exact


def _matches_projection(exact, recorded):
    try:
        return _numeric(recorded) and float(exact) == recorded
    except OverflowError:
        return False


class ExactProjectionError(VerificationError):
    """拒收有原始证据冲突的案例，同时保留验收差异定位。"""

    def __init__(self, message, actual):
        super().__init__(message)
        self.actual = actual


def _verify_exact_projection(detail, comparison, nodes, receipts):
    gain = _exact_value(comparison, "gain_exact")
    if not _matches_projection(gain, comparison.get("gain")):
        raise VerificationError("I1 反馈增益投影与原始有理数不一致")
    if (gain >= 1) != (detail.get("status") == "feedback_divergent_g_ge_1"):
        raise VerificationError("I1 反馈稳定状态与原始有理数不一致")
    for node, exact in receipts.items():
        node_evidence = nodes[node]["evidence"]
        for field, value in exact.items():
            key = f"{node}_{field}"
            if (not _matches_projection(value, comparison.get(key))
                    or not _matches_projection(value, node_evidence.get(key))):
                raise VerificationError(f"I1 {key} 投影或节点副本与原始有理数不一致")
        flag = f"{node}_exceeded"
        if node_evidence.get(flag) is not comparison[flag]:
            raise VerificationError("I1 节点越限标记与比较量不一致")


def _window_match(row, comparison, node, tolerance, exact_reported):
    low, high = row["low_C"], row["high_C"]
    if not _numeric(low) or not _numeric(high) or low > high:
        raise VerificationError("I1 候选窗口边界无效")
    if exact_reported is not None:
        exact_low = _exact_value(row, "low_exact_C")
        exact_high = _exact_value(row, "high_exact_C")
        if (not _matches_projection(exact_low, low) or not _matches_projection(exact_high, high)
                or exact_high - exact_low != 2 * shortest_fraction(tolerance)):
            raise VerificationError("I1 候选窗口边界与原始有理数比较值不一致")
        matched = exact_low <= exact_reported <= exact_high
    else:
        if not isclose(high - low, 2 * tolerance, rel_tol=0, abs_tol=max(1e-9, ulp(low) + ulp(high))):
            raise VerificationError("I1 候选窗口边界无效")
        matched = low <= comparison[f"{node}_reported_C"] <= high
    if row["matched"] is not matched:
        raise VerificationError("I1 候选窗口命中标记与原始比较值不一致")
    return matched


def _thermal_candidates(detail, comparison, nodes, receipts):
    candidates = [row["fingerprint"] for row in detail.get("Tw_fingerprint_candidates", [])]
    if "Tw_residual_K" in comparison:
        tw = receipts.get("Tw", {}).get("reported_C")
        exceeded = comparison.get("Tw_exceeded")
        if tw is None and exceeded is not (abs(comparison["Tw_residual_K"]) > comparison["Tw_limit_K"]):
            raise VerificationError("I1 绕组温差是否越限与原始比较值不一致")
        windows = comparison.get("Tw_windows")
        if exceeded:
            if not isinstance(detail.get("Tw_fingerprint_candidates"), list):
                raise VerificationError("I1 绕组越限但缺少候选列表")
            tolerance = comparison.get("Tw_window_K")
            if (not _numeric(tolerance) or tolerance <= 0 or not isinstance(windows, list)
                    or len(windows) != len(WINDOW_FINGERPRINTS)
                    or {row["fingerprint"] for row in windows} != WINDOW_FINGERPRINTS):
                raise VerificationError("I1 绕组越限但候选窗口缺项或重复")
            hits = [row["fingerprint"] for row in windows
                    if _window_match(row, comparison, "Tw", tolerance, tw)]
            if sorted(hits) != sorted(candidates):
                raise VerificationError("I1 绕组候选与窗口命中不一致")
        elif windows is not None or candidates:
            raise VerificationError("I1 绕组温差在限内却生成了越限候选")
    rotor_candidate = detail.get("Tr_fingerprint")
    tr = receipts.get("Tr", {}).get("reported_C")
    if tr is not None:
        window = comparison.get("Tr_candidate_window")
        matched = False
        if window is not None:
            tolerance = comparison.get("Tr_window_K")
            if (comparison.get("Tr_exceeded") is not True or not isinstance(window, dict)
                    or not _numeric(tolerance) or tolerance <= 0
                    or window != nodes["Tr"]["evidence"].get("Tr_candidate_window")):
                raise VerificationError("I1 转子候选窗口与节点证据不一致")
            matched = _window_match(window, comparison, "Tr", tolerance, tr)
        if rotor_candidate != ("topo_rotor_on_winding" if matched else None):
            raise VerificationError("I1 转子候选与窗口命中不一致")
    if rotor_candidate is not None:
        candidates.append(rotor_candidate)
    return sorted(candidates)


def project_actual(evidence, case_input):
    """提取验收字段，数值仅取 I1 和 I2 未舍入的原始比较量。"""
    checks = _checks(evidence)
    basis = _basis_values(evidence, case_input)
    i1, i2 = (checks[name] for name in (I1, I2))
    thermal, comparison = _thermal_comparison(i1, ("Tw_reported_C", "Tw_model_C", "Tw_residual_K", "Tw_limit_K"))
    _, inversion = _thermal_comparison(i2, ("Tw_C", "rise_K", "Pcu_W", "total_loss_W"))
    nodes = i1["nodes"]
    modern = _has_exact_receipt(comparison, nodes)
    receipts = {}
    if modern:
        for node in ("Tw", "Tr"):
            exact = _exact_residual(comparison, nodes, node)
            if exact is not None:
                receipts[node] = exact
    actual = {
        "status": evidence["status"], "i1": i1["status"], "i2": i2["status"],
        "codes": sorted(evidence["anomalies"]),
        "candidates": _thermal_candidates(thermal, comparison, nodes, receipts),
        "model_C": comparison.get("Tw_model_C"), "residual_K": comparison.get("Tw_residual_K"),
        "threshold_K": comparison["Tw_limit_K"] if "Tw_residual_K" in comparison else None,
        "gain": comparison.get("gain"), "rws_KpW": inversion.get("Rws_given_Rsa"),
        "defaults": sorted({row["field"] for row in basis if row["source"] == "default"}),
        "basis": sorted(f"{row['check'][:2]}.{row['field']}={row['source']}" for row in basis),
    }
    if modern:
        try:
            _verify_exact_projection(thermal, comparison, nodes, receipts)
        except VerificationError as error:
            raise ExactProjectionError(str(error), actual) from error
    return actual


def _case_row(fixture, index):
    label = f"条目 {index}"
    if isinstance(fixture, dict):
        value = fixture.get("id")
        if isinstance(value, str) and CASE_ID.fullmatch(value):
            label = value
    return {"id": label, "group": "", "note": "", "input": None, "input_digest": None,
            "expected": None, "actual": None, "differences": [], "error": None, "evidence": None,
            "outcome": "error", "reproduce": (f"python -B verify_mdca.py --out-dir NEWDIR --case {label}"
                                             if CASE_ID.fullmatch(label) else "")}


def _fixture(row, fixture):
    if not isinstance(fixture, dict) or not CASE_ID.fullmatch(row["id"]):
        raise VerificationError("用例需要可唯一定位的标识")
    for key in ("group", "note"):
        value = fixture.get(key)
        if not isinstance(value, str):
            raise VerificationError(f"用例的 {key} 必须为字符串")
        row[key] = value
    # 验收脚本在解析之前保留原申报，审计异常也可从报告复现。
    row["input"] = json.loads(canonical(fixture["input"]))
    row["input_digest"] = digest(row["input"])
    row["expected"] = json.loads(canonical(fixture["expected"]))
    validate_expected(row["expected"])


def _run_case(fixture, index, seen, parse_case, run_audit):
    row = _case_row(fixture, index)
    stage = "fixture"
    try:
        if row["id"] in seen:
            # 对比使用 ID 唯一索引；重复行仍保留复现信息，但使用独立报告标识。
            row["id"] = f"条目 {index}（{row['id']} 重复）"
            raise VerificationError("用例标识重复")
        seen.add(row["id"])
        _fixture(row, fixture)
        stage = "parse"
        case = parse_case(deepcopy(row["input"]), "verification:" + row["id"])
        stage = "audit"
        result = run_audit(case, plugins=PLUGINS, purpose=PURPOSE)
        stage = "evidence"
        evidence = _evidence(result)
        execution = evidence["execution"]
        if execution["status"] in {"INPUT_ERROR", "EXECUTION_ERROR"}:
            row["evidence"] = evidence
            row["error"] = {"stage": "audit", "type": execution["status"],
                            "message": "工程审计未正常完成"}
            return row
        if execution["status"] != "COMPLETED" or execution["reason"] is not None:
            raise VerificationError("工程审计执行状态无效")
        try:
            row["actual"] = project_actual(evidence, row["input"])
        except ExactProjectionError as error:
            row["actual"] = error.actual
            row["error"] = error_record(stage, error)
        row["evidence"] = evidence
        row["differences"] = expected_changes(row["id"], row["expected"], row["actual"])
        row["outcome"] = "fail" if row["differences"] or row["error"] else "pass"
    except Exception as error:
        row["error"] = error_record(stage, error)
    return row


def build_report(fixtures, *, baseline=None, selection=None, parse_case=parse_case_doc, run_audit=audit):
    """逐案运行，允许对测试使用注入的解析器与审计调用。"""
    if not isinstance(fixtures, list) or not fixtures:
        raise VerificationError("验收需要非空用例列表")
    if selection is not None:
        fixtures = [fixture for fixture in fixtures if isinstance(fixture, dict) and fixture.get("id") == selection]
        if len(fixtures) != 1:
            raise VerificationError("单案重现需要唯一的用例标识")
    version = _version()
    seen = set()
    cases = [_run_case(fixture, index, seen, parse_case, run_audit)
             for index, fixture in enumerate(fixtures, 1)]
    passed = sum(row["outcome"] == "pass" for row in cases)
    failed = sum(row["outcome"] == "fail" for row in cases)
    errors = len(cases) - passed - failed
    report = {"schema_version": SCHEMA_VERSION, "selection": selection,
              "version": version, "cases": cases, "baseline": None,
              "summary": {"total": len(cases), "passed": passed, "failed": failed,
                          "errors": errors, "ok": passed == len(cases)}}
    if baseline is not None:
        report["baseline"] = compare_baseline(Path(baseline), report, project_actual)
        report["summary"]["ok"] = report["summary"]["ok"] and report["baseline"]["ok"]
    return report

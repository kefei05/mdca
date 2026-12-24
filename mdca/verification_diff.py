"""比较验证报告中的固定输入、独立预期和工程证据。"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path


SCHEMA_VERSION = "p40-verification-1"
OUTCOMES = {"PASS", "BLOCK", "INCOMPLETE"}
COVERAGE_STATES = {"EXECUTED", "PARTIAL", "SKIPPED"}
NUMERIC_FIELDS = {"model_C", "residual_K", "threshold_K", "gain", "rws_KpW"}
LIST_FIELDS = {"codes", "candidates", "defaults", "basis"}
EXPECTED_FIELDS = {"status", "i1", "i2"} | LIST_FIELDS | NUMERIC_FIELDS
CASE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_ABSENT = object()
# 只清理异常消息中的绝对路径，证据中的逻辑字段路径仍可定位。
_ABSOLUTE_PATH = re.compile(
    r"""(?:["'](?:[a-z]:[\\/]|\\\\|/)[^"'\n]+["']|"""
    r"""(?<![\w:/])(?:[a-z]:[\\/]|\\\\|/)[^\n"'<>|，：；)]+)""",
    re.IGNORECASE,
)


class VerificationError(ValueError):
    """可公开展示的验收诊断。"""


def public_value(value):
    """保留逻辑字段路径，替换可能随本机位置变化的绝对路径。"""
    if isinstance(value, str):
        return _ABSOLUTE_PATH.sub("<本机路径>", value)
    if isinstance(value, dict):
        return {public_value(key): public_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [public_value(item) for item in value]
    return value


def error_record(stage, error):
    """未知异常只公开阶段和类型，避免泄露异常载荷。"""
    if isinstance(error, VerificationError):
        message = public_value(str(error))
    else:
        message = {"parse": "输入解析失败", "audit": "审计调用失败", "evidence": "工程证据结构无效",
                   "baseline": "无法读取或比较基线", "fixture": "用例结构无效",
                   "run": "无法生成或写入验收报告"}.get(stage, "验收阶段执行失败")
    return {"stage": stage, "type": type(error).__name__, "message": message}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def _pointer(path, key):
    return path + "/" + public_value(str(key)).replace("~", "~0").replace("/", "~1")


def _difference(case_id, path, kind, before, after):
    return {"case_id": case_id, "path": path, "kind": kind,
            "before": None if before is _ABSENT else public_value(before),
            "after": None if after is _ABSENT else public_value(after)}


def changes(case_id, before, after, path="", kind=None):
    """以 JSON Pointer 定位差异，区分字段不存在和显式空值。"""
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(before.keys() | after.keys()):
            yield from changes(case_id, before.get(key, _ABSENT), after.get(key, _ABSENT),
                               _pointer(path, key), kind)
    elif isinstance(before, list) and isinstance(after, list):
        for index in range(max(len(before), len(after))):
            left = before[index] if index < len(before) else _ABSENT
            right = after[index] if index < len(after) else _ABSENT
            yield from changes(case_id, left, right, _pointer(path, index), kind)
    elif before is _ABSENT:
        yield _difference(case_id, path, kind or "field_added", before, after)
    elif after is _ABSENT:
        yield _difference(case_id, path, kind or "field_removed", before, after)
    elif canonical(before) != canonical(after):
        yield _difference(case_id, path, kind or "field_changed", before, after)


def validate_expected(expected):
    if not isinstance(expected, dict) or expected.keys() != EXPECTED_FIELDS:
        raise VerificationError("expected 必须完整声明独立预期字段")
    if expected["status"] not in OUTCOMES or any(expected[key] not in COVERAGE_STATES for key in ("i1", "i2")):
        raise VerificationError("expected 中的工程状态或执行状态无效")
    for key in LIST_FIELDS:
        values = expected[key]
        if not isinstance(values, list) or any(not isinstance(value, str) or not value for value in values):
            raise VerificationError(f"expected.{key} 必须为非空字符串组成的列表")
        if values != sorted(set(values)):
            raise VerificationError(f"expected.{key} 必须升序且无重项")
    if len(expected["basis"]) != 6:
        raise VerificationError("expected.basis 必须声明 I1 和 I2 的六条输入取值依据")
    for key in NUMERIC_FIELDS:
        value = expected[key]
        if value is not None and (type(value) not in (float, int) or not math.isfinite(value)):
            raise VerificationError(f"expected.{key} 必须为有限数值或空值")


def expected_changes(case_id, expected, actual):
    differences = []
    for key in sorted(expected):
        left, right = expected[key], actual[key]
        if (key in NUMERIC_FIELDS and type(left) in (float, int) and type(right) in (float, int)
                and math.isclose(left, right, abs_tol=1e-9, rel_tol=0.0)):
            continue
        differences.extend(changes(case_id, left, right, _pointer("/actual", key)))
    return differences


def _unique_keys(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise VerificationError("基线 JSON 含重复字段")
        obj[key] = value
    return obj


def _coverage_losses(case_id, before, after, path):
    was_executed = before.get("executed") is True or before.get("status") in {"EXECUTED", "PARTIAL"}
    still_executed = (after.get("status") == "EXECUTED" or
                      before.get("status") == after.get("status") == "PARTIAL")
    if was_executed and not still_executed:
        kind = "anomaly_to_unreviewed" if before.get("anomaly") is True else "coverage_lost"
        yield _difference(case_id, path + "/status", kind, before.get("status"), after.get("status"))
    for name, node in sorted(before.get("nodes", {}).items()):
        new_node = after.get("nodes", {}).get(name, {})
        yield from _coverage_losses(case_id, node, new_node, _pointer(path + "/nodes", name))


def _baseline_version(version, current):
    fields = {"audit_digest": r"[0-9a-f]{16}", "verification_digest": r"[0-9a-f]{64}",
              "config_digest": r"[0-9a-f]{64}", "constraint_version": r"mdca-constraints-[0-9.]+",
              "python": r"[0-9][0-9a-z.+-]{0,31}", "mdca": r"[0-9][0-9a-z.+-]{0,31}",
              "engineering_result": r"[0-9][0-9a-z.+-]{0,31}"}
    if not isinstance(version, dict) or any(
        not isinstance(version.get(key), str) or not re.fullmatch(pattern, version[key])
        for key, pattern in fields.items()
    ):
        raise VerificationError("基线缺少有效的版本溯源")
    commit = version["git_commit"]
    if commit is not None and (not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit)):
        raise VerificationError("基线 Git 提交标识无效")
    if version["config_digest"] != digest(version.get("configuration")):
        raise VerificationError("基线的审计配置摘要不符")
    if canonical(version["configuration"]) != canonical(current["configuration"]):
        raise VerificationError("基线的审计配置与本次运行不同")
    return {key: version[key] for key in fields} | {"git_commit": commit,
                                                    "configuration": current["configuration"]}


def _index_baseline(previous, current, project_actual):
    if not isinstance(previous, dict) or previous.get("schema_version") != SCHEMA_VERSION:
        raise VerificationError("基线需要同一报告契约")
    if "selection" not in previous or previous["selection"] is not None:
        raise VerificationError("基线需要完整用例套件")
    if current["selection"] is not None:
        raise VerificationError("单案重现不能用于套件对比")
    summary = previous["summary"]
    cases = previous["cases"]
    if not isinstance(cases, list) or not cases:
        raise VerificationError("基线需要非空 cases 列表")
    required_summary = {"total": len(cases), "passed": len(cases), "failed": 0, "errors": 0, "ok": True}
    if not isinstance(summary, dict) or any(
        canonical(summary.get(key)) != canonical(value) for key, value in required_summary.items()
    ):
        raise VerificationError("基线必须是通过验收的完整套件报告")
    source_baseline = previous["baseline"]
    if source_baseline is not None and (
        source_baseline["ok"] is not True or source_baseline["error"] is not None
        or source_baseline["differences"] or source_baseline["compared"] != len(cases)
    ):
        raise VerificationError("基线报告的历史对比未通过")
    by_id = {}
    for row in cases:
        case_id = row["id"]
        if not isinstance(case_id, str) or not CASE_ID.fullmatch(case_id) or case_id in by_id:
            raise VerificationError("基线用例标识无效或重复")
        if not isinstance(row["input"], dict) or row["input"]["schema"] != "1.0":
            raise VerificationError(f"基线用例 {case_id} 缺少 schema 1.0 输入")
        if row["input_digest"] != digest(row["input"]):
            raise VerificationError(f"基线用例 {case_id} 输入摘要不符")
        validate_expected(row["expected"])
        if (row["outcome"] != "pass" or row["error"] is not None or row["differences"] != []
                or expected_changes(case_id, row["expected"], row["actual"])):
            raise VerificationError(f"基线用例 {case_id} 未通过独立预期")
        if canonical(row["actual"]) != canonical(project_actual(row["evidence"], row["input"])):
            raise VerificationError(f"基线用例 {case_id} 实际值与工程证据不相符")
        by_id[case_id] = row
    return by_id


def compare_baseline(path: Path, current, project_actual):
    """比较同输入的工程输出，输入和预期变更也作为门禁差异报告。"""
    outcome = {"version": None, "compared": 0, "differences": [], "error": None, "ok": False}
    try:
        previous = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_keys)
        canonical(previous)
        before = _index_baseline(previous, current, project_actual)
        version = _baseline_version(previous["version"], current["version"])
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError) as error:
        outcome["error"] = error_record("baseline", error)
        return outcome

    outcome["version"] = version
    try:
        _compare_cases(before, current, outcome)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError) as error:
        outcome["error"] = error_record("baseline", error)
        return outcome
    outcome["ok"] = not outcome["differences"]
    return outcome


def _compare_cases(before, current, outcome):
    differences = outcome["differences"]
    after = {row["id"]: row for row in current["cases"]}
    for case_id in sorted(before.keys() | after.keys()):
        left, right = before.get(case_id), after.get(case_id)
        if left is None or right is None:
            kind = "case_added" if left is None else "case_missing"
            differences.append(_difference(case_id, "/id", kind, case_id if left else None,
                                           case_id if right else None))
            continue
        differences.extend(changes(case_id, left["expected"], right["expected"], "/expected",
                                   "expected_changed"))
        if left["input_digest"] != right["input_digest"]:
            differences.extend(changes(case_id, left["input"], right["input"], "/input", "input_changed"))
            continue
        outcome["compared"] += 1
        for field in ("actual", "evidence", "error"):
            differences.extend(changes(case_id, left[field], right[field], "/" + field,
                                       "execution_changed" if field == "error" else None))
        if right["evidence"] is not None:
            old_checks, new_checks = left["evidence"]["checks"], right["evidence"]["checks"]
            for check, row in sorted(old_checks.items()):
                differences.extend(_coverage_losses(case_id, row, new_checks.get(check, {}),
                                                     _pointer("/evidence/checks", check)))

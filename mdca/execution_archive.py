"""只读核对归档中明确声明的判据执行凭据。"""

import re

from .audit_result import THERMAL_REQUIRED
from .check_catalog import CHECK_CATALOG, CHECK_REQUIREMENTS


EXECUTION_RECEIPT_CONFLICT = "execution_receipt_conflict"
EXECUTION_ARCHIVE_FIELD = "execution_archive_conflicts"
EXECUTION_HOLD = "暂缓送审，核对存档执行凭据"
ARCHIVE_STRUCTURE_FIELD = "archive_structure_issues"
ARCHIVE_STRUCTURE_UNAVAILABLE = "audit_archive_structure_unavailable"
_CHECK_IDS = frozenset(item.check_id for item in CHECK_CATALOG)
_STATES = {"EXECUTED": (True, True), "PARTIAL": (True, True), "SKIPPED": (False, True),
           "NOT_APPLICABLE": (False, False)}
_I1 = "I1_thermal_kcl"
_THERMAL_NODES = {"Tw", "Ts", "Tr"}
_NODE_STATES = {"EXECUTED", "SKIPPED", "NOT_APPLICABLE"}
_ROW_PATH = r"(?:/[0-9]+/(?:check|status|executed|applicable|required|nodes/(?:Tw|Ts|Tr)/(?:status|executed|applicable|required|declared)))?"
_CONFLICT_PATH = re.compile(
    r"/(?:execution_archive_conflicts|checks_run|consistency/(?:ran|checks_run"
    r"|coverage/(?:audited|skipped|audited_count|skipped_count|total)"
    rf"|execution{_ROW_PATH})"
    rf"|engineering_audit/(?:required_checks|checks{_ROW_PATH}"
    r"|coverage/(?:executed|unreviewed|not_applicable|required_unreviewed|required_fully_executed"
    r"|required_executed|required_total|required_nodes(?:_executed|_unreviewed)?)))"
)


def _record(value):
    return value if isinstance(value, dict) else {}


def archive_structure_issues(report):
    """定位热必审节点中存在但无法读取的对象。旧档缺键和空对象照常读取。"""
    issues = {}
    for section, field in (("engineering_audit", "checks"), ("consistency", "execution")):
        rows = _record(_record(report).get(section)).get(field)
        if not isinstance(rows, list):
            continue
        for index, value in enumerate(rows):
            row = _record(value)
            check = row.get("check")
            if check not in THERMAL_REQUIRED or "nodes" not in row:
                continue
            nodes = row["nodes"]
            invalid = (sorted({name if name in _THERMAL_NODES else ""
                               for name, node in nodes.items() if not isinstance(node, dict)})
                       if isinstance(nodes, dict) else [""])
            for name in invalid:
                suffix = "/nodes" + (f"/{name}" if name else "")
                issue = issues.setdefault((check, name), {})
                # 每份执行清单只保留首个位置，既有重复判据另由执行冲突诊断。
                issue.setdefault(section, f"/{section}/{field}/{index}{suffix}")
    return [{"code": ARCHIVE_STRUCTURE_UNAVAILABLE, "check_id": check,
             "path": f"/checks/{check}/nodes" + (f"/{name}" if name else ""),
             **({"node": name} if name else {}), "sources": list(sources.values())}
            for (check, name), sources in issues.items()]


def unavailable_archive_structure(record):
    """工程执行清单供比较与补件消费。兼容清单的结构提示只用于回查。"""
    return [issue for issue in _record(record).get(ARCHIVE_STRUCTURE_FIELD, ())
            if any(path.startswith("/engineering_audit/checks/") for path in issue["sources"])]


def _ids(container, field, path, mark):
    if field not in container:
        return None
    values = container[field]
    if not isinstance(values, list) or any(not isinstance(item, str) or not item for item in values):
        mark(path)
        return None
    seen = set()
    for check in values:
        if check in seen:
            mark(path, check)
        seen.add(check)
    return seen


def _execution_rows(container, field, path, mark):
    if field not in container:
        return {}
    values = container[field]
    if not isinstance(values, list):
        mark(path)
        return {}
    rows = {}
    for index, value in enumerate(values):
        position = f"{path}/{index}"
        row = _record(value)
        check = row.get("check")
        if not isinstance(check, str) or not check:
            mark(position + "/check")
            continue
        if check in rows:
            mark(position + "/check", check)
            continue
        status = row.get("status")
        expected = _STATES.get(status) if isinstance(status, str) else None
        if "status" in row and expected is None:
            mark(position + "/status", check)
        flags = []
        for offset, key in enumerate(("executed", "applicable")):
            inferred = expected[offset] if expected else None
            flag = row.get(key, inferred)
            if key in row and (type(flag) is not bool or inferred is not None and flag != inferred):
                mark(position + "/" + key, check)
            flags.append(flag if type(flag) is bool else inferred)
        if flags == [True, False]:
            mark(position + "/applicable", check)
        rows[check] = (position, status if expected else None, *flags, row)
    return rows


def _node_coverage(rows, coverage, path, mark):
    inventories = {field: _ids(coverage, field, path + field, mark)
                   for field in ("required_nodes", "required_nodes_executed", "required_nodes_unreviewed")}
    declared, completed, pending = inventories.values()
    required_nodes = (declared or set()) | (completed or set()) | (pending or set())
    if completed is not None and pending is not None and completed & pending:
        mark(path + "required_nodes_executed", _I1)
        mark(path + "required_nodes_unreviewed", _I1)
    if declared is not None:
        for field, inventory in (("required_nodes_executed", completed), ("required_nodes_unreviewed", pending)):
            if inventory is not None and inventory - declared:
                mark(path + field, _I1)
        if completed is not None and pending is not None and declared - (completed | pending):
            mark(path + "required_nodes", _I1)
    # 归档覆盖清单以 I1 的节点名为索引，I2 可保存同名证据但不计入。
    for inventory in rows:
        if _I1 not in inventory:
            continue
        row = inventory[_I1][-1]
        nodes = row.get("nodes")
        if not isinstance(nodes, dict):
            continue
        if inventory is rows[-1]:
            for field, node_ids in inventories.items():
                if node_ids is not None and node_ids - nodes.keys():
                    mark(path + field, _I1)
        for name, value in nodes.items():
            node = _record(value)
            required = node.get("required")
            status = node.get("status")
            if type(required) is not bool:
                required = True if name in required_nodes else None
            executed = status == "EXECUTED"
            for field, membership in (("required_nodes", required),
                                      ("required_nodes_executed", required and executed),
                                      ("required_nodes_unreviewed", required and not executed)):
                node_ids = inventories[field]
                if (node_ids is not None and type(membership) is bool
                        and (field == "required_nodes" or required is False
                             or isinstance(status, str) and status in _NODE_STATES)
                        and (name in node_ids) != membership):
                    mark(path + field, _I1)
    return required_nodes, completed or set()


def _coverage_count(coverage, field, path, mark, *expected):
    if field not in coverage:
        return
    count = coverage[field]
    if type(count) is not int or count < 0 or any(number is not None and count != number for number in expected):
        mark(path + field)


def _nonnegative_count(value):
    return type(value) is int and value >= 0


def _execution_claims(rows):
    reviewed, unreviewed = set(), set()
    for inventory in rows:
        for check, (_, status, active, _, _) in inventory.items():
            if active is True or status is not None and _STATES[status][0]:
                reviewed.add(check)
            if active is False or status is not None and not _STATES[status][0]:
                unreviewed.add(check)
    return reviewed, unreviewed


def _required_count_conflict(count, total, required, full, missing, run, executed, claims):
    if not _nonnegative_count(count) or _nonnegative_count(total) and count > total:
        return True
    reviewed, unreviewed = (set(ids) for ids in claims)
    reviewed.update(full or ())
    unreviewed.update(missing or ())
    for inventory in (run, executed):
        if inventory is not None:
            reviewed.update(inventory)
            if required is not None:
                unreviewed.update(required - inventory)
    if required is not None:
        if missing is not None:
            reviewed.update(required - missing)
        low = len(required & (reviewed - unreviewed))
        high = len(required) - len(required & (unreviewed - reviewed))
        return not low <= count <= high

    known_full = (full or set()) - unreviewed
    known_missing = (missing or set()) - reviewed
    if count < len(known_full) or _nonnegative_count(total) and count + len(known_missing) > total:
        return True
    return (_nonnegative_count(total) and missing is not None and not (reviewed & missing)
            and count + len(missing) != total)


def _legacy_coverage(consistency, run, executed, claims, started, unreviewed, mark):
    coverage = _record(consistency.get("coverage"))
    path = "/consistency/coverage/"
    audited = _ids(coverage, "audited", path + "audited", mark)
    skipped = None
    if "skipped" in coverage:
        values = coverage["skipped"]
        projected = ({"skipped": [_record(item).get("check") for item in values]}
                     if isinstance(values, list) else coverage)
        skipped = _ids(projected, "skipped", path + "skipped", mark)
    executed_counts = []
    for inventory in (run, executed):
        if inventory is None:
            continue
        relevant = inventory & CHECK_REQUIREMENTS.keys()
        executed_counts.append(len(relevant))
        if audited is not None:
            for check in (audited & CHECK_REQUIREMENTS.keys()) ^ relevant:
                mark(path + "audited", check)
        if skipped is not None:
            for check in relevant & skipped:
                mark(path + "skipped", check)
    if audited is not None and skipped is not None:
        for check in audited & skipped:
            mark(path + "skipped", check)
        _coverage_count(coverage, "total", path, mark, len(audited | skipped))
    else:
        _coverage_count(coverage, "total", path, mark)
    _coverage_count(coverage, "audited_count", path, mark,
                    len(audited) if audited is not None else None, *executed_counts)
    _coverage_count(coverage, "skipped_count", path, mark, len(skipped) if skipped is not None else None)
    reviewed_claims, unreviewed_claims = claims
    known_audited = (audited or set()) | (run or set()) | (executed or set()) | (started or set()) | reviewed_claims
    known_skipped = (skipped or set()) | unreviewed | unreviewed_claims
    known_audited &= CHECK_REQUIREMENTS.keys()
    known_skipped &= CHECK_REQUIREMENTS.keys()
    # 冲突 ID 仍计入固定分母，但在两侧状态未核定前只占一个位置。
    audited_min = len(known_audited - known_skipped)
    skipped_min = len(known_skipped - known_audited)
    known_total = len(known_audited | known_skipped)
    total = coverage.get("total")
    audited_count = coverage.get("audited_count", len(audited) if audited is not None else None)
    skipped_count = coverage.get("skipped_count", len(skipped) if skipped is not None else None)
    for field, count, minimum in (("audited_count", audited_count, audited_min),
                                  ("skipped_count", skipped_count, skipped_min)):
        if field in coverage and _nonnegative_count(count) and count < minimum:
            mark(path + field)
    if _nonnegative_count(total):
        audited_lower = max(audited_min, audited_count) if _nonnegative_count(audited_count) else audited_min
        skipped_lower = max(skipped_min, skipped_count) if _nonnegative_count(skipped_count) else skipped_min
        if max(known_total, audited_lower + skipped_lower) > total:
            mark(path + "total")
            if "audited_count" in coverage and audited_lower > audited_min:
                mark(path + "audited_count")
            if "skipped_count" in coverage and skipped_lower > skipped_min:
                mark(path + "skipped_count")
        for field, count in (("audited_count", audited_count), ("skipped_count", skipped_count),
                             ("audited", len(audited) if audited is not None else None),
                             ("skipped", len(skipped) if skipped is not None else None)):
            if field in coverage and _nonnegative_count(count) and count > total:
                mark(path + field)
                mark(path + "total")
    if (all(_nonnegative_count(count) for count in (total, audited_count, skipped_count))
            and audited_count + skipped_count != total):
        for field in coverage.keys() & {"audited_count", "skipped_count", "total"}:
            mark(path + field)
    return audited, skipped, audited_count


def _required_node_states(row, position, required_nodes, completed_nodes, mark):
    for name, value in _record(row.get("nodes")).items():
        node = _record(value)
        if name not in _THERMAL_NODES or not (node.get("required") is True or name in (required_nodes or ())):
            continue
        status = node.get("status")
        path = f"{position}/nodes/{name}/"
        for field in ("declared", "required"):
            if field in node and type(node[field]) is not bool:
                mark(path + field, _I1)
        if "status" in node and (not isinstance(status, str) or status not in _NODE_STATES):
            mark(path + "status", _I1)
        if node.get("declared") is False and (status == "EXECUTED" or name in completed_nodes):
            mark(path + "declared", _I1)


def execution_archive_conflicts(report):
    """缺省旧字段保留未知；只报告已声明值的冲突及字段位置。"""
    document = _record(report)
    engineering = _record(document.get("engineering_audit"))
    consistency = _record(document.get("consistency"))
    coverage = _record(engineering.get("coverage"))
    conflicts = set()

    def mark(path, check=None):
        conflicts.add((path, check if check in _CHECK_IDS else None))

    run_path = "/consistency/checks_run"
    coverage_path = "/engineering_audit/coverage/"
    ran_path = "/consistency/ran"
    audited_path = "/consistency/coverage/audited"
    run = _ids(consistency, "checks_run", run_path, mark)
    executed = _ids(coverage, "executed", coverage_path + "executed", mark)
    unreviewed = _ids(coverage, "unreviewed", coverage_path + "unreviewed", mark)
    excluded = _ids(coverage, "not_applicable", coverage_path + "not_applicable", mark)
    required_missing = _ids(coverage, "required_unreviewed", coverage_path + "required_unreviewed", mark)
    required_full = _ids(coverage, "required_fully_executed", coverage_path + "required_fully_executed", mark)
    legacy_rows = _execution_rows(consistency, "execution", "/consistency/execution", mark)
    modern_rows = _execution_rows(engineering, "checks", "/engineering_audit/checks", mark)
    rows = (legacy_rows, modern_rows)
    claims = _execution_claims(rows)
    required_path = "/engineering_audit/required_checks"
    required = _ids(engineering, "required_checks", required_path, mark)
    if required is None:
        required_flags = {flag: {check for inventory in rows for check, row in inventory.items()
                                 if row[-1].get("required") is flag} for flag in (False, True)}
        outside_required = required_flags[False] - required_flags[True]
    else:
        outside_required = ((required_full or set()) | (required_missing or set())) - required
    scoped_full = required_full - outside_required if required_full is not None else None
    scoped_missing = required_missing - outside_required if required_missing is not None else None
    not_started = (unreviewed or set()) | (excluded or set()) | (scoped_missing or set())
    audited, skipped, audited_count = _legacy_coverage(consistency, run, executed, claims, scoped_full,
                                                       not_started, mark)
    required_total = coverage.get("required_total")
    declared_total = len(required) if required is not None else None
    if declared_total is None and modern_rows and all(type(row[-1].get("required")) is bool
                                                       for row in modern_rows.values()):
        declared_total = sum(row[-1]["required"] for row in modern_rows.values())
    _coverage_count(coverage, "required_total", coverage_path, mark, declared_total)
    if _nonnegative_count(required_total):
        for field, inventory in (("required_fully_executed", scoped_full), ("required_unreviewed", scoped_missing)):
            if inventory is not None and len(inventory) > required_total:
                mark(coverage_path + field)
                mark(coverage_path + "required_total")
    for field, inventory in (("required_fully_executed", required_full), ("required_unreviewed", required_missing)):
        for check in (inventory or set()) & outside_required:
            mark(coverage_path + field, check)
    required_count = coverage.get("required_executed")
    count_path = coverage_path + "required_executed"
    if "required_executed" in coverage and _required_count_conflict(required_count, required_total, required,
                                                                  scoped_full, scoped_missing, run, executed, claims):
        mark(count_path)
    required_nodes, completed_nodes = _node_coverage(rows, coverage, coverage_path, mark)

    if run is not None and executed is not None:
        for check in run ^ executed:
            mark(run_path, check)
            mark(coverage_path + "executed", check)
    positive = (run or set()) | (executed or set()) | (required_full or set()) | (audited or set())
    for inventory in rows:
        for check, (position, status, active, applicable, row) in inventory.items():
            if check == _I1:
                _required_node_states(row, position, required_nodes, completed_nodes, mark)
            if active is True:
                positive.add(check)
            if active is not None:
                if audited is not None and check in CHECK_REQUIREMENTS and (check in audited) != active:
                    mark(audited_path, check)
                if skipped is not None and check in CHECK_REQUIREMENTS and (check in skipped) == active:
                    mark("/consistency/coverage/skipped", check)
                for path, inventory in ((run_path, run), (coverage_path + "executed", executed)):
                    if inventory is not None and (check in inventory) != active:
                        mark(path, check)
            if active is False and applicable is not None and unreviewed is not None:
                if (check in unreviewed) != applicable:
                    mark(coverage_path + "unreviewed", check)
            if applicable is not None and excluded is not None and (check in excluded) == applicable:
                mark(coverage_path + "not_applicable", check)
            if check in (required_full or ()) and (active is False or status == "PARTIAL"):
                mark(coverage_path + "required_fully_executed", check)
            declared_required = row.get("required")
            if "required" in row and (type(declared_required) is not bool
                                      or required is not None and (check in required) != declared_required):
                mark(position + "/required", check)
                if required is not None and type(declared_required) is bool:
                    mark(required_path, check)
            if (required is not None and check in required) or declared_required is True:
                if required_full is not None and status is not None and (check in required_full) != (status == "EXECUTED"):
                    mark(coverage_path + "required_fully_executed", check)
                if required_missing is not None and active is not None and (check in required_missing) == active:
                    mark(coverage_path + "required_unreviewed", check)

    for path, declared, rows in (("/consistency/execution", consistency.get("execution"), legacy_rows),
                                 ("/engineering_audit/checks", engineering.get("checks"), modern_rows)):
        if isinstance(declared, list):
            for check in positive - rows.keys():
                mark(path, check)

    for check in legacy_rows.keys() & modern_rows.keys():
        legacy_position, legacy_status, legacy_active, legacy_applicable, legacy_row = legacy_rows[check]
        position, status, active, applicable, row = modern_rows[check]
        for key, a, b in (("status", legacy_status, status), ("executed", legacy_active, active),
                          ("applicable", legacy_applicable, applicable), ("required", legacy_row.get("required"), row.get("required"))):
            if a is not None and b is not None and (type(a) is not type(b) or a != b):
                mark(legacy_position + "/" + key, check)
                mark(position + "/" + key, check)
        legacy_nodes, nodes = _record(legacy_row.get("nodes")), _record(row.get("nodes"))
        for name in legacy_nodes.keys() & nodes.keys() & _THERMAL_NODES:
            before, after = _record(legacy_nodes[name]), _record(nodes[name])
            for key in before.keys() & after.keys() & {"status", "executed", "applicable", "required", "declared"}:
                if type(before[key]) is not type(after[key]) or before[key] != after[key]:
                    suffix = f"/nodes/{name}/{key}"
                    mark(legacy_position + suffix, check)
                    mark(position + suffix, check)

    for field, inventory in (("unreviewed", unreviewed), ("not_applicable", excluded),
                             ("required_unreviewed", required_missing)):
        for check in positive.intersection(inventory or ()):
            mark(coverage_path + field, check)
    for check in (unreviewed or set()).intersection(excluded or ()):
        mark(coverage_path + "not_applicable", check)

    if "ran" in consistency:
        ran = consistency["ran"]
        if type(ran) is not bool or (ran and (run == set() or executed == set())):
            mark(ran_path)
        elif ran is False:
            for check in positive:
                mark(ran_path, check)
            if not positive and any(_nonnegative_count(count) and count > 0 for count in (audited_count, required_count)):
                mark(ran_path)

    return [{"code": EXECUTION_RECEIPT_CONFLICT, "path": path, "check": check}
            for path, check in sorted(conflicts, key=lambda item: (item[0], item[1] or ""))]


def review_execution_conflicts(row):
    """精简预审行只验证留存的检查，并携带受控的原报告警告。"""
    consistency = {"checks_run": row["checks_run"]} if "checks_run" in row else {}
    conflicts = execution_archive_conflicts({"consistency": consistency,
                                             "engineering_audit": row.get("engineering_audit")})
    for conflict in conflicts:
        if conflict["path"] == "/consistency/checks_run":
            conflict["path"] = "/checks_run"
    recorded = row.get(EXECUTION_ARCHIVE_FIELD)
    if EXECUTION_ARCHIVE_FIELD in row:
        invalid = not isinstance(recorded, list)
        for item in recorded if isinstance(recorded, list) else ():
            item = _record(item)
            path, check = item.get("path"), item.get("check")
            if (item.get("code") == EXECUTION_RECEIPT_CONFLICT and isinstance(path, str)
                    and _CONFLICT_PATH.fullmatch(path) and (check is None or isinstance(check, str) and check in _CHECK_IDS)):
                issue = {"code": EXECUTION_RECEIPT_CONFLICT, "path": path, "check": check}
                if issue not in conflicts:
                    conflicts.append(issue)
            else:
                invalid = True
        if invalid:
            conflicts.append({"code": EXECUTION_RECEIPT_CONFLICT,
                              "path": "/" + EXECUTION_ARCHIVE_FIELD, "check": None})
    return conflicts

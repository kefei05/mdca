"""核对正式判据、产码归属与原生电磁适配的结构契约。"""
import ast
from pathlib import Path
import unittest

from mdca import audit, em_review, inverter, parse_case_doc
from mdca.audit_core import OPTIONAL, REQUIRED_A, _norm_unit
from mdca.audit_result import PURPOSES

from test_cross_formula import export_text, motor
from test_formula_links import FUNCTIONS as FORMULA_FUNCTIONS, is_execution_list


_ENGINES = ("audit_electromagnetic_chain", "audit_thermal_kcl_and_inversion")
_WRAPPER = "audit_case_consistency"


def _functions():
    source = Path(inverter.__file__).read_text(encoding="utf-8-sig")
    return {node.name: node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)}


def _string_constants(function):
    # 支持直接字面量与入口中对 I3/I4 别名使用的局部赋值。
    names = {}
    for statement in function.body:
        if not isinstance(statement, ast.Assign) or len(statement.targets) != 1:
            continue
        target, value = statement.targets[0], statement.value
        pairs = zip(target.elts, value.elts) if isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple) else (
            (target, value),
        )
        for target, value in pairs:
            if isinstance(target, ast.Name) and isinstance(value, ast.Constant) and isinstance(value.value, str):
                names[target.id] = value.value
    return names


def _is_execution_target(node):
    return is_execution_list(node) or isinstance(node, ast.Name) and node.id == "checks_run"


def _execution_ids(function):
    """先收集生产者发出的 ID，再与登记表比较。"""
    names = _string_constants(function)
    result = set()
    for node in ast.walk(function):
        if isinstance(node, ast.AugAssign) and _is_execution_target(node.target):
            method = "extend" if isinstance(node.op, ast.Add) else None
            argument = node.value
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and _is_execution_target(node.func.value)
              and node.func.attr in ("append", "extend", "insert", "__iadd__")):
            method = node.func.attr
            argument = node.args[0] if len(node.args) == 1 and not node.keywords else None
        else:
            continue
        if method == "append" and argument is not None:
            entries = (argument,)
        elif method == "extend" and isinstance(argument, (ast.List, ast.Tuple)):
            entries = argument.elts
        else:
            raise AssertionError(f"{function.name}:{node.lineno} 无法静态核对 checks_run 的增量写入")
        for entry in entries:
            if isinstance(entry, ast.Name):
                check = names.get(entry.id)
            else:
                check = entry.value if isinstance(entry, ast.Constant) else None
            if not isinstance(check, str) or not check:
                raise AssertionError(f"{function.name}:{node.lineno} 无法识别执行 ID")
            result.add(check)
    return result


def _finding_owners(function, engine_ids, function_owner=None):
    """按最近的含判据 ID 的代码块定位产码，单判据函数直接使用其索引。"""
    parents = {child: node for node in ast.walk(function) for child in ast.iter_child_nodes(node)}
    for call in ast.walk(function):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "AuditFinding"):
            continue
        args = dict(zip(("code", "severity"), call.args))
        args.update({item.arg: item.value for item in call.keywords})
        code, severity = (ast.literal_eval(args[key]) for key in ("code", "severity"))
        owners = {function_owner} if function_owner else set()
        scope = parents[call]
        while not owners and scope is not function:
            owners = {node.value for node in ast.walk(scope) if isinstance(node, ast.Constant)
                      and isinstance(node.value, str) and node.value in engine_ids}
            scope = parents[scope]
        if len(owners) != 1:
            raise AssertionError(f"{function.name}:{call.lineno} {code} 判据归属不唯一 {sorted(owners)}")
        yield code, owners.pop(), severity


class FormulaContractTests(unittest.TestCase):
    def test_execution_producers_have_registered_rows(self):
        functions = _functions()
        compatibility = set(inverter.CHECK_REQUIREMENTS)
        self.assertEqual(compatibility, set(inverter.CHECK_DESC))
        emitted = [_execution_ids(functions[name]) for name in _ENGINES]
        self.assertTrue(emitted[0].isdisjoint(emitted[1]))
        self.assertEqual(set.union(*emitted), compatibility)
        optional = _execution_ids(functions[_WRAPPER])
        self.assertTrue(compatibility.isdisjoint(optional))
        report = audit(parse_case_doc(motor(), "synthetic"), plugins=(), purpose="thermal")
        rows = report["engineering_audit"]["checks"]
        self.assertCountEqual([row["check"] for row in rows], compatibility | optional)
        self.assertCountEqual(report["consistency"]["checks_run"], [row["check"] for row in rows if row["executed"]])

    def test_required_checks_match_execution_rows(self):
        # 现行热审签核明确要求 I1 和 I2，不能由运行时用途表反推审批范围。
        self.assertIn("thermal", PURPOSES)
        self.assertCountEqual(PURPOSES["thermal"][1], ("I1_thermal_kcl", "I2_implied_resistance"))
        for purpose, (_, required) in PURPOSES.items():
            with self.subTest(purpose=purpose):
                report = audit(parse_case_doc(motor(), "synthetic"), plugins=(), purpose=purpose)["engineering_audit"]
                rows = [row for row in report["checks"] if row["required"]]
                self.assertCountEqual([row["check"] for row in rows], required)
                self.assertEqual(report["required_checks"], list(required))
                self.assertEqual(report["coverage"]["required_executed"], sum(row["executed"] for row in rows))
                self.assertCountEqual(report["coverage"]["required_unreviewed"],
                                      [row["check"] for row in rows if not row["executed"]])

    def test_findings_stay_with_producing_checks(self):
        functions = _functions()
        observed = [(code, owner) for name in _ENGINES
                    for code, owner, _ in _finding_owners(functions[name], _execution_ids(functions[name]))]
        for check in _execution_ids(functions[_WRAPPER]):
            symbol, = FORMULA_FUNCTIONS[check.split("_", 1)[0]]
            module, name = symbol.split(".")
            self.assertEqual(module, "inverter")
            observed.extend((code, owner) for code, owner, _ in _finding_owners(functions[name], (), check))
        self.assertEqual(set(observed), set(inverter.FINDING_OWNERS.items()))

    def test_native_em_checks_match_core_contract(self):
        definition = em_review._CHECKS
        self.assertCountEqual([short for short, _, _, _ in definition], em_review._BLOCK_FINDINGS.keys())
        self.assertEqual({field for _, _, fields, _ in definition for field in fields}, set(em_review._FIELDS))
        expected_labels = {(section, label): key for key, (section, label, _, _) in em_review._FIELDS.items()}
        self.assertEqual(len(expected_labels), len(em_review._FIELDS))
        self.assertEqual(em_review._NATIVE_LABELS, expected_labels)
        audit_units = {**REQUIRED_A, **OPTIONAL}
        for key, (_, _, _, target_unit) in em_review._FIELDS.items():
            self.assertEqual(_norm_unit(target_unit), audit_units[key], key)

        report = em_review.review_em_request(export_text())
        self.assertCountEqual([row["id"] for row in report["checks"]], [row[0] for row in definition])
        returned = {row["id"]: row for row in report["checks"]}
        functions = _functions()
        em = functions[_ENGINES[0]]
        blocks = {(code, owner) for code, owner, severity in _finding_owners(em, _execution_ids(em))
                  if severity == "BLOCK"}
        for short, check, fields, threshold in definition:
            with self.subTest(check=check):
                self.assertEqual(short, check.split("_", 1)[0])
                self.assertIn((em_review._BLOCK_FINDINGS[short], check), blocks)
                groups = [set(field.split(" | ")) & set(fields) for field in inverter.CHECK_REQUIREMENTS[check]]
                self.assertTrue(all(len(group) == 1 for group in groups))
                self.assertCountEqual([field for group in groups for field in group], fields)
                self.assertEqual(returned[short]["status"], "EXECUTED")
                self.assertEqual(returned[short]["comparison"]["metric"]["threshold"], threshold)


if __name__ == "__main__":
    unittest.main()

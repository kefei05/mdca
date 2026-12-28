"""核对《公式依据》的判据、实现符号和行链接，不复用计算结果作预期。"""
import ast
from pathlib import Path
import re
import unittest

from mdca.inverter import CHECK_REQUIREMENTS


ROOT = Path(__file__).resolve().parent
GUIDE = ROOT / "docs" / "公式依据.md"
LINK = re.compile(r"\[([^\]]+)\]\(\.\./mdca/(\w+)\.py#L(\d+)\)")
FUNCTIONS = {
    "I3": ("inverter.audit_multipoint_consistency",),
    "I4": ("inverter.audit_topology_reduction",),
    "B 路几何缩放": ("scaling.scale", "plugin_scaling.run"),
    "B 路热反馈与区间": ("thermal.solve_point", "thermal.solve_three",
                         "thermal.solve_box", "plugin_thermal.run"),
    "B 路校准与温升分级": ("thermal.calibrate", "thermal.judge_point",
                           "grading.extract_features", "grading.grade"),
}


def is_execution_list(node):
    if not isinstance(node, ast.Subscript):
        return False
    key = node.slice
    return isinstance(key, ast.Constant) and key.value == "checks_run"


def implementation_lines():
    """由函数定义和 checks_run 登记位置定位，避免测试再抄一份行号。"""
    expected = {}
    names = {name for row in FUNCTIONS.values() for name in row}
    for module in {name.split(".")[0] for name in names}:
        source = (ROOT / "mdca" / (module + ".py")).read_text(encoding="utf-8-sig")
        tree = ast.parse(source)
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and module + "." + node.name in names:
                label = node.name if module == "inverter" else module + "." + node.name
                expected[module + "." + node.name] = (label, module, str(node.lineno))
        if module == "inverter":
            for call in ast.walk(tree):
                if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                        and call.func.attr == "append" and len(call.args) == 1
                        and isinstance(call.args[0], ast.Constant)
                        and call.args[0].value in CHECK_REQUIREMENTS
                        and is_execution_list(call.func.value)):
                    check = call.args[0].value
                    expected[check] = (check, module, str(call.lineno))
    return expected


def reference_errors(text):
    symbols = implementation_lines()
    expected = {key.split("_")[0]: (key,) for key in CHECK_REQUIREMENTS}
    expected.update(FUNCTIONS)
    seen = set()
    errors = []
    for line in text.splitlines():
        if not line.startswith("| ") or " · " not in line.split("|")[1]:
            continue
        cell = line.split("|")[1].strip()
        key = cell.split(" · ")[0]
        if key not in expected or key in seen:
            errors.append(f"{key} 条目未知或重复")
            continue
        seen.add(key)
        missing = [name for name in expected[key] if name not in symbols]
        if missing:
            errors.append(f"{key} 找不到实现 {missing}")
            continue
        want = [symbols[name] for name in expected[key]]
        if LINK.findall(cell) != want:
            errors.append(f"{key} 应链接到 {want}")
    errors.extend(f"缺少 {key}" for key in sorted(expected.keys() - seen))
    return errors


class FormulaLinksTest(unittest.TestCase):
    def test_formula_references(self):
        self.assertEqual(reference_errors(GUIDE.read_text(encoding="utf-8")), [])

    def test_c3a_cannot_point_to_c2b(self):
        text = GUIDE.read_text(encoding="utf-8")
        anchors = {label: number for label, _, number in LINK.findall(text)}
        old = "C3a_mech_power](../mdca/inverter.py#L" + anchors["C3a_mech_power"]
        wrong = "C3a_mech_power](../mdca/inverter.py#L" + anchors["C2b_turn_scaling_R"]
        errors = reference_errors(text.replace(old, wrong))
        self.assertTrue(any("C3a" in error for error in errors))

    def test_missing_and_duplicate_are_visible(self):
        text = GUIDE.read_text(encoding="utf-8")
        rows = text.splitlines()
        i3 = next(row for row in rows if row.startswith("| I3 · "))
        i4 = next(row for row in rows if row.startswith("| I4 · "))
        errors = reference_errors(text.replace(i3, i4))
        self.assertCountEqual(errors, ["I4 条目未知或重复", "缺少 I3"])

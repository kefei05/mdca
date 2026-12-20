"""检查判据、覆盖率、契约与回归算例的登记。"""
from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

from .anatomy import CODE_TO_PART
from .cli import REQUIRED_A
from .inverter import CHECK_DESC, CHECK_REQUIREMENTS
from .palette import PALETTE_FIELDS
from .schema import REQUIRED_PARAMS, REQUIRED_TOP
from .resources import resource_path

ROOT = Path(__file__).resolve().parent.parent


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def source_calls(module: str) -> list[ast.Call]:
    source = (ROOT / "mdca" / f"{module}.py").read_text(encoding="utf-8")
    return [node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Call)]


def literal(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return ""


def block_codes(calls: list[ast.Call]) -> set[str]:
    return {literal(call.args[0]) for call in calls
            if isinstance(call.func, ast.Name) and call.func.id in {"Issue", "AuditFinding"}
            and len(call.args) >= 2 and literal(call.args[0]) and literal(call.args[1]) == "BLOCK"}


def coverage_codes(calls: list[ast.Call]) -> set[str]:
    """从判据执行时写入的记录提取覆盖率键。"""
    codes = set()
    for call in calls:
        if (isinstance(call.func, ast.Attribute) and call.func.attr == "append"
                and isinstance(call.func.value, ast.Subscript)
                and literal(call.func.value.slice) == "checks_run"
                and len(call.args) == 1):
            code = literal(call.args[0])
            if re.match(r"^(?:C\d|I[12]_)", code):
                codes.add(code)
    return codes


def selftest() -> bool:
    calls = source_calls("inverter")
    blocks = block_codes(calls + source_calls("audit_core") + source_calls("cli") + source_calls("palette"))
    grading = read_json(resource_path("grading.json"))["block_kinds"]
    registered = set(grading["hard_violation"]) | set(grading["data_issue"])
    covered = coverage_codes(calls)
    schema = read_json(resource_path("mdca_schema.json"))
    params = set(schema["properties"]["params"]["required"])
    palette = schema["definitions"]["param"]["properties"]["palette"]["properties"]
    missing = []
    for directory in ("cases_negative", "cases_edge"):
        for path in sorted((ROOT / directory).glob("*.json")):
            case = read_json(path)
            for key in ("_expect", "_expect_a"):
                expect = case.get(key)
                if not isinstance(expect, dict) or not expect.get("status"):
                    missing.append(f"{directory}/{path.name}: {key}")

    results = [
        ("BLOCK → grading.json", blocks - registered),
        ("BLOCK → CODE_TO_PART", blocks - CODE_TO_PART.keys()),
        ("覆盖率 → CHECK_REQUIREMENTS", covered ^ CHECK_REQUIREMENTS.keys()),
        ("覆盖率 → CHECK_DESC", covered ^ CHECK_DESC.keys()),
        ("Schema 顶层必需集", set(REQUIRED_TOP) ^ set(schema["required"])),
        ("Schema 参数必需集（CLI）", set(REQUIRED_A) ^ params),
        ("Schema 参数必需集（Python）", set(REQUIRED_PARAMS) ^ params),
        ("Schema palette 字段", set(PALETTE_FIELDS) ^ palette.keys()),
        ("负例与边界算例双期望", missing),
    ]
    print("=== Spec 闭环审查 ===")
    for label, differences in results:
        detail = ": " + ", ".join(repr(item) for item in sorted(differences)) if differences else ""
        print(f"  {'FAIL' if differences else 'PASS'} {label}{detail}")
    ok = all(not differences for _, differences in results)
    print(f"自测结果：{'全部通过' if ok else '有失败项'}")
    return ok


if __name__ == "__main__":
    if sys.argv[1:] != ["selftest"]:
        sys.exit("用法：python -m mdca.spec_audit selftest")
    sys.exit(0 if selftest() else 1)

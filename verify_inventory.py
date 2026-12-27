"""核对 CI 的 unittest 和公式链实跑清单。"""
import argparse
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import re
import sys
import unittest


BASELINE = Path(__file__).resolve().parent / "ci" / "p476-unittest-ids.txt"
MINIMUM_TESTS = 506
FORMULA_BASELINE = (
    ("磁链及覆盖", "C1a_flux_linkage", ("只给线圈匝数", "给相串联匝数", "两种匝数都缺")),
    ("转矩常数", "C1b_kt_flux", ("未声明电流基准", "声明 rms", "误声明 peak")),
    ("改匝", "C2b_turn_scaling_R", ("固定线规", "固定总净铜面积")),
    ("效率", "C3b_efficiency_closure", ("省略总损耗", "声明总损耗")),
    ("母线", "C1d_bus_voltage_margin", ("允许弱磁",)),
    ("槽满率", "C2c_slot_fill_factor", ("两个分母", "没有分母")),
)
TEST_ID = re.compile(r"\w+(?:\.\w+){2,}")
TEST_HEADER = re.compile(r"(  )?(\w+) \((\w+(?:\.\w+)+)\)")
TEST_COUNT = re.compile(r"Ran (\d+) tests? in \d+(?:\.\d+)?s")
TEST_OK = re.compile(r"OK(?: \(skipped=(\d+)\))?")
TEST_STATUS = re.compile(
    r"(?:^| \.\.\. )(ok|ERROR|FAIL|expected failure|unexpected success|skipped (['\"].*['\"]))$"
)
ANSI_COLOR = re.compile(r"\x1b\[[0-9;]*m")
FORMULA_GROUP = re.compile(r"\[([^\]]+)\] (\w+)")
FORMULA_TITLE = re.compile(r"  (.+?)｜输入口径：.+")
FORMULA_DETAILS = ("    独立预期：", "    实际：", "    覆盖：")
FORMULA_SUMMARY = re.compile(r"汇总：(\d+)/(\d+) 组完成；(\d+) 个情景，(\d+) 个存在差异，(\d+) 个执行错误")


class InventoryError(ValueError):
    """只携带可打印的验收诊断。"""


def load_baseline(path):
    """读取每行一个 ID 的最低基准。"""
    ids = [
        line for line in path.read_text(encoding="utf-8-sig").splitlines()
        if line and not line.startswith("#")
    ]
    if len(ids) < MINIMUM_TESTS or len(ids) != len(set(ids)):
        raise InventoryError("P4.76 最低基准缺项或有重复 ID")
    if any(not TEST_ID.fullmatch(test_id) for test_id in ids):
        raise InventoryError("P4.76 最低基准存在无效 ID")
    return Counter(ids)


def iter_test_ids(suite):
    """展平标准发现套件，保留 ID 的多重性。"""
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from iter_test_ids(item)
        else:
            yield item.id()


def discover_tests():
    """用与 CI 一致的默认规则发现测试，屏蔽导入阶段原始输出。"""
    loader = unittest.TestLoader()
    with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
        discovered = Counter(iter_test_ids(loader.discover(".")))
    if loader.errors:
        raise InventoryError(f"unittest 发现错误 {len(loader.errors)} 项")
    if any(not TEST_ID.fullmatch(test_id) for test_id in discovered):
        raise InventoryError("unittest 发现无效 ID")
    return discovered


def parse_unittest(log, discovered):
    """读取详细日志中的主测试记录、状态和跳过原因。"""
    lines = ANSI_COLOR.sub("", log).splitlines()
    summaries = [(index, match) for index, line in enumerate(lines)
                 if (match := TEST_COUNT.fullmatch(line))]
    if len(summaries) != 1:
        raise InventoryError("unittest 缺少唯一执行汇总")
    end, summary = summaries[0]
    tail = [line for line in lines[end + 1:] if line.strip()]
    if len(tail) > 1:
        raise InventoryError("unittest 执行汇总后有多余内容")
    success = TEST_OK.fullmatch(tail[0]) if tail else None
    if success is None:
        raise InventoryError("unittest 执行汇总未报告成功")
    reported_count = int(summary[1])
    reported_skips = int(success[1] or 0)

    executed = Counter()
    skips = []
    current_id = None
    finished = True
    for line in lines[:end]:
        header = TEST_HEADER.match(line)
        if header:
            indent, method, name = header.groups()
            remainder = line[header.end():]
            legacy_id = f"{name}.{method}"
            modern_id = name if name.endswith(f".{method}") else legacy_id
            test_id = legacy_id if legacy_id in discovered and modern_id not in discovered else modern_id
            if indent and remainder.startswith((" (", " [")):
                if test_id != current_id:
                    raise InventoryError("unittest 子测试缺少对应的主测试记录")
            elif not indent and (not remainder or remainder.startswith(" ... ")):
                if not finished:
                    raise InventoryError(f"unittest 缺少结果 {current_id}")
                current_id = test_id
                executed[current_id] += 1
                finished = False

        # 有文档字符串时状态在下一行，旧版本也可能单独打印跳过的子测试状态。
        status = TEST_STATUS.search(line)
        if current_id is None or status is None:
            continue
        if status[2] is not None:
            skips.append((current_id, status[2]))
        elif status[1] != "ok":
            raise InventoryError(f"unittest 测试结果未通过 {current_id}")
        finished = True

    if not finished:
        raise InventoryError(f"unittest 缺少结果 {current_id}")
    if reported_count != sum(executed.values()) or reported_skips != len(skips):
        raise InventoryError("unittest 执行汇总与详细测试记录数量不一致")
    return executed, skips


def verify_tests(baseline, discovered, executed):
    """逐项核对最低基准、发现与实跑的多重性。"""
    if not discovered or not executed:
        raise InventoryError("unittest 发现或执行为零")
    problems = []
    for label, counts in (
        ("发现缺少 P4.76 ID", baseline - discovered),
        ("执行缺少发现 ID", discovered - executed),
        ("执行多出 ID", executed - discovered),
        ("发现重复 ID", Counter({test_id: count for test_id, count in discovered.items() if count > 1})),
        ("执行重复 ID", Counter({test_id: count for test_id, count in executed.items() if count > 1})),
    ):
        problems.extend(f"{label} {test_id} ({count})" for test_id, count in sorted(counts.items()))
    if problems:
        raise InventoryError("\n".join(problems))


# 旧公式链保留原有 6 组身份。以下路径在 unittest 中执行，不计入原 13 个场景。
CROSS_CHAINS = {
    "CopperToHeat": ("reference_and_hot_losses", "bad_phase_unit", "bad_copper_unit", "unreported_winding"),
    "ShaftToEfficiency": ("energy_closure", "missing_loss", "output_as_denominator", "bad_power_unit"),
    "ExportToComparison": ("match_core_to_export", "strict_torque", "approved_boundary", "beyond_or_changed_temperature"),
}


def verify_cross_chains(executed, skips):
    """跨模块的合成计算无需专用硬件。漏跑、重复和跳过均不能当作通过。"""
    skipped = {key for key, _ in skips}
    needed = [f"test_cross_formula.{name}.test_{scenario}"
              for name, cases in CROSS_CHAINS.items() for scenario in cases]
    bad = [key for key in needed if executed.get(key) != 1 or key in skipped]
    if bad or len(needed) != len(set(needed)):
        raise InventoryError("跨模块公式链未逐项通过或清单重复 " + "、".join(bad))
    return len(CROSS_CHAINS), len(needed)


# 独立于原跨模块用例清单，防止新增验收同时从发现与执行中消失。
CROSS_EXTENSION_IDS = (
    "test_cross_formula_extension.CrossFormulaExtension."
    "test_peak_copper_reference_does_not_replace_reported_heat_loss",
    "test_cross_formula_extension.CrossFormulaExtension."
    "test_system_total_loss_does_not_replace_per_point_denominators",
    "test_cross_formula_extension.CrossFormulaExtension."
    "test_rotor_point_coverage_and_winding_limit_basis_survive_reload",
)
FORMULA_CONTRACT_IDS = (
    "test_formula_contract.FormulaContractTests.test_execution_producers_have_registered_rows",
    "test_formula_contract.FormulaContractTests.test_required_checks_match_execution_rows",
    "test_formula_contract.FormulaContractTests.test_findings_stay_with_producing_checks",
    "test_formula_contract.FormulaContractTests.test_native_em_checks_match_core_contract",
)


def verify_formula_extensions(discovered, executed, skips):
    """验收两组新增测试的独立发现、执行和通过记录。"""
    required = CROSS_EXTENSION_IDS + FORMULA_CONTRACT_IDS
    if len(required) != len(set(required)):
        raise InventoryError("扩展公式链或结构契约清单存在重复 ID")
    skipped = {test_id for test_id, _ in skips}
    problems = []
    for test_id in required:
        found = discovered.get(test_id, 0)
        ran = executed.get(test_id, 0)
        if found != 1 or ran != 1 or test_id in skipped:
            skip_note = "，有跳过记录" if test_id in skipped else ""
            problems.append(f"{test_id}（发现 {found} 次，执行 {ran} 次{skip_note}）")
    if problems:
        raise InventoryError("扩展公式链或结构契约未逐项通过 " + "、".join(problems))
    return len(CROSS_EXTENSION_IDS), len(FORMULA_CONTRACT_IDS)


def verify_formula(log):
    """以输出顺序还原原场景编号，并要求每个场景完整对照。"""
    lines = [line for line in log.splitlines() if line.strip()]
    summary = FORMULA_SUMMARY.fullmatch(lines[-1]) if lines else None
    if summary is None:
        raise InventoryError("公式链缺少最终汇总")
    completed, reported_groups, reported_scenarios, differences, errors = map(int, summary.groups())
    if differences or errors:
        raise InventoryError(f"公式链汇总报告 {differences} 项差异、{errors} 项执行错误")

    groups = []
    cases = []
    seen_cases = set()
    index = 0
    while index < len(lines) - 1:
        group = FORMULA_GROUP.fullmatch(lines[index])
        if group:
            identity = group.groups()
            if identity in groups or (groups and (not cases or cases[-1][0] != groups[-1])):
                raise InventoryError(f"公式链第 {len(groups) + 1} 组重复，或前一组没有场景")
            groups.append(identity)
            index += 1
            continue

        title = FORMULA_TITLE.fullmatch(lines[index])
        number = len(cases) + 1
        detail = lines[index + 1:index + 5]
        if (not groups or title is None or len(detail) != 4
                or any(not line.startswith(prefix) or not line[len(prefix):].strip()
                       for line, prefix in zip(detail, FORMULA_DETAILS))
                or detail[3] != "    对照：一致"):
            raise InventoryError(f"公式链第 {number} 个场景缺少完整的一致对照")
        identity = (groups[-1], title[1])
        if identity in seen_cases:
            raise InventoryError(f"公式链第 {number} 个场景重复")
        seen_cases.add(identity)
        cases.append(identity)
        index += 5

    if not cases or cases[-1][0] != groups[-1]:
        raise InventoryError("公式链有组缺少场景")
    if (completed, reported_groups, reported_scenarios) != (len(groups), len(groups), len(cases)):
        raise InventoryError("公式链汇总数量与输出记录不一致")
    for number, (title, check, _) in enumerate(FORMULA_BASELINE, 1):
        if groups[number - 1:number] != [(title, check)]:
            raise InventoryError(f"公式链缺少原第 {number} 组 [{title}] {check}")
    expected_cases = [((title, check), name) for title, check, names in FORMULA_BASELINE for name in names]
    for number, expected in enumerate(expected_cases, 1):
        if cases[number - 1:number] != [expected]:
            (title, _), name = expected
            raise InventoryError(f"公式链缺少原第 {number} 个场景 [{title}] {name}")
    return len(groups), len(cases)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--unittest-log", type=Path, required=True)
    parser.add_argument("--formula-log", type=Path, required=True)
    args = parser.parse_args()
    try:
        baseline = load_baseline(BASELINE)
        discovered = discover_tests()
        executed, skips = parse_unittest(args.unittest_log.read_text(encoding="utf-8-sig"), discovered)
        for test_id, reason in sorted(skips):
            print(f"unittest 跳过 {test_id}，平台 {sys.platform}，原因 {reason}")
        verify_tests(baseline, discovered, executed)
        paths, cases = verify_cross_chains(executed, skips)
        extensions, contracts = verify_formula_extensions(discovered, executed, skips)
        print(f"跨模块公式链验收通过，{paths} 组 {cases} 个场景，已计入单测")
        print(f"unittest 验收通过，发现 {sum(discovered.values())} 项，运行记录 {sum(executed.values())} 项（含跳过），"
              f"跳过记录 {len(skips)} 条，覆盖 P4.76 基准 {len(baseline)} 项")
        groups, scenarios = verify_formula(args.formula_log.read_text(encoding="utf-8-sig"))
        print(f"公式链验收通过，{groups} 组 {scenarios} 个场景，差异 0 项，执行错误 0 项")
        print(f"扩展公式链 {extensions} 项，结构契约 {contracts} 项，已计入单测")
    except InventoryError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, UnicodeError) as exc:
        print(f"无法读取验收输入 ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""覆盖 CI 清单验收的输出格式和漏跑反例。"""
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import patch

import verify_inventory
from verify_inventory import (
    BASELINE,
    InventoryError,
    iter_test_ids,
    load_baseline,
    parse_unittest,
    verify_cross_chains,
    verify_formula,
    verify_tests,
)


ALPHA = "test_example.Example.test_alpha"
BETA = "test_example.Example.test_beta"
GAMMA = "test_example.Example.test_gamma"
FORMULA_LOG = """\
[磁链及覆盖] C1a_flux_linkage
  只给线圈匝数｜输入口径：合成
  给相串联匝数｜输入口径：合成
  两种匝数都缺｜输入口径：合成
[转矩常数] C1b_kt_flux
  未声明电流基准｜输入口径：合成
  声明 rms｜输入口径：合成
  误声明 peak｜输入口径：合成
[改匝] C2b_turn_scaling_R
  固定线规｜输入口径：合成
  固定总净铜面积｜输入口径：合成
[效率] C3b_efficiency_closure
  省略总损耗｜输入口径：合成
  声明总损耗｜输入口径：合成
[母线] C1d_bus_voltage_margin
  允许弱磁｜输入口径：合成
[槽满率] C2c_slot_fill_factor
  两个分母｜输入口径：合成
  没有分母｜输入口径：合成
汇总：6/6 组完成；13 个情景，0 个存在差异，0 个执行错误
"""
DETAILS = """\
    独立预期：合成
    实际：AUDIT_PASS
    覆盖：合成
    对照：一致
"""


def formula_log(titles=FORMULA_LOG):
    """将每条场景标题扩展成实际输出所用的完整记录。"""
    return titles.replace("｜输入口径：合成\n", "｜输入口径：合成\n" + DETAILS)


def unittest_log(*rows, count=2, result="OK"):
    """生成含标准尾部的简明详细日志。"""
    return "\n".join((*rows, "-" * 70, f"Ran {count} tests in 0.002s", "", result, ""))


class UnittestInventoryTest(unittest.TestCase):
    def test_legacy_and_modern_verbose_output(self):
        """兼容旧签名、新签名、跨行文档字符串、ANSI 和跳过原因。"""
        for parenthesized in ("test_example.Example", BETA):
            with self.subTest(parenthesized=parenthesized):
                log = unittest_log(
                    "test_alpha (test_example.Example) ... ok",
                    f"test_beta ({parenthesized})",
                    "中文说明 ... \x1b[33mskipped\x1b[0m '平台限制 ... 仍是原因'",
                    result="OK (skipped=1)",
                )
                expected = Counter((ALPHA, BETA))
                self.assertEqual(parse_unittest(log, expected), (expected, [(BETA, "'平台限制 ... 仍是原因'")]))

    def test_current_runtime_subtest_skip_logs_parent_id(self):
        def exercise(case):
            """文档字符串。"""
            with case.subTest(item="参数应保持不输出"):
                case.skipTest("合成原因")

        example_type = type("Example", (unittest.TestCase,), {"test_alpha": exercise})
        stream = StringIO()
        result = unittest.TextTestRunner(stream=stream, verbosity=2).run(
            unittest.TestSuite((example_type("test_alpha"),))
        )
        self.assertTrue(result.wasSuccessful())
        expected = Counter({f"{__name__}.Example.test_alpha": 1})
        executed, skips = parse_unittest(stream.getvalue(), expected)
        self.assertEqual(executed, expected)
        self.assertEqual(skips, [(next(iter(expected)), "'合成原因'")])

    def test_allows_tests_discovered_since_baseline(self):
        verify_tests(Counter((ALPHA,)), Counter((ALPHA, BETA)), Counter((ALPHA, BETA)))

    def test_detects_same_count_swaps_missing_and_duplicates(self):
        baseline = Counter((ALPHA, BETA))
        for discovered, executed, issue in (
            ((ALPHA, GAMMA), (ALPHA, GAMMA), "发现缺少 P4.76 ID"),
            ((ALPHA, BETA), (ALPHA, GAMMA), "执行多出 ID"),
            ((ALPHA, BETA), (ALPHA,), "执行缺少发现 ID"),
            ((ALPHA, BETA), (ALPHA, ALPHA), "执行重复 ID"),
            ((ALPHA, BETA, BETA), (ALPHA, BETA, BETA), "发现重复 ID"),
        ):
            with self.subTest(discovered=discovered, executed=executed):
                with self.assertRaisesRegex(InventoryError, issue):
                    verify_tests(baseline, Counter(discovered), Counter(executed))

    def test_rejects_zero_failed_and_incomplete_runs(self):
        expected = Counter((ALPHA, BETA))
        with self.assertRaisesRegex(InventoryError, "为零"):
            verify_tests(expected, Counter(), Counter())
        for log in (
            unittest_log(f"test_alpha ({ALPHA}) ... FAIL", count=1, result="FAILED (failures=1)"),
            unittest_log(f"test_alpha ({ALPHA}) ... FAIL", count=1),
            unittest_log(f"test_alpha ({ALPHA})", count=1),
            unittest_log(f"test_alpha ({ALPHA}) ... ok", count=2),
            unittest_log(f"test_alpha ({ALPHA}) ... skipped '理由'", count=1),
            f"test_alpha ({ALPHA}) ... ok\n",
        ):
            with self.subTest(log=log):
                with self.assertRaises(InventoryError):
                    parse_unittest(log, expected)

    def test_rejects_test_data_after_final_outcome(self):
        log = unittest_log(
            f"test_alpha ({ALPHA})",
            "中文文档字符串 ... ok",
            f"test_beta ({BETA}) ... skipped '平台限制'",
            result="OK (skipped=1)",
        )
        expected = Counter((ALPHA, BETA))
        self.assertEqual(parse_unittest(log + "\n\t \n", expected),
                         (expected, [(BETA, "'平台限制'")]))
        for tail in (
            f"test_alpha ({ALPHA}) ... ok\n",
            f"test_alpha ({ALPHA})\n第二轮跨行文档 ... ",
            f"test_beta ({BETA}) ... skipped '第二轮跳过'\n",
            "OK\n",
            "FAILED (failures=1)\n",
            "Ran 1 test in 0.001s\n",
        ):
            with self.subTest(tail=tail):
                with self.assertRaises(InventoryError):
                    parse_unittest(log + tail, expected)


    def test_p476_manifest_contains_506_unique_ids(self):
        baseline = load_baseline(BASELINE)
        self.assertEqual(len(baseline), 506)
        self.assertEqual(set(baseline.values()), {1})


class CrossChainInventoryTest(unittest.TestCase):
    def test_requires_each_real_id_in_the_log(self):
        import test_cross_formula

        discovered = Counter(iter_test_ids(unittest.defaultTestLoader.loadTestsFromModule(test_cross_formula)))
        self.assertEqual(verify_cross_chains(discovered, []), (3, 12))
        key = "test_cross_formula.CopperToHeat.test_reference_and_hot_losses"
        with self.assertRaises(InventoryError):
            verify_cross_chains(discovered, [(key, "not available")])
        for count in (0, 2):
            changed = discovered.copy()
            changed[key] = count
            with self.assertRaises(InventoryError):
                verify_cross_chains(changed, [])


class FormulaExtensionInventoryTest(unittest.TestCase):
    @staticmethod
    def _current_chains():
        suite = unittest.TestLoader().loadTestsFromNames(
            ("test_cross_formula", "test_cross_formula_extension", "test_formula_contract")
        )
        return Counter(iter_test_ids(suite))

    def _run_cli(self, discovered, log):
        streams = {"unittest.log": log, "formula.log": formula_log()}
        read_text = Path.read_text

        def read_log(path, *args, **kwargs):
            if path.name in streams:
                return streams[path.name]
            return read_text(path, *args, **kwargs)

        args = ["verify_inventory.py", "--unittest-log", "unittest.log", "--formula-log", "formula.log"]
        out, err = StringIO(), StringIO()
        with patch.object(Path, "read_text", read_log), patch.object(sys, "argv", args), \
                patch.object(verify_inventory, "discover_tests", return_value=discovered), \
                redirect_stdout(out), redirect_stderr(err):
            status = verify_inventory.main()
        return status, out.getvalue(), err.getvalue()

    def test_each_real_extension_is_discovered_and_passes_once(self):
        discovered = self._current_chains()
        self.assertEqual(verify_inventory.verify_formula_extensions(discovered, discovered, []), (3, 4))
        for test_id in discovered:
            if test_id.startswith("test_cross_formula."):
                continue
            for found, ran, skipped in ((0, 1, False), (1, 0, False), (0, 0, False),
                                        (2, 1, False), (1, 2, False), (1, 1, True)):
                with self.subTest(test_id=test_id, found=found, ran=ran, skipped=skipped):
                    found_ids, executed_ids = discovered.copy(), discovered.copy()
                    found_ids[test_id], executed_ids[test_id] = found, ran
                    skips = [(test_id, "合成跳过")] if skipped else []
                    with self.assertRaisesRegex(InventoryError, re.escape(test_id)):
                        verify_inventory.verify_formula_extensions(found_ids, executed_ids, skips)

    def test_cli_rejects_missing_extension_even_when_discovery_and_execution_agree(self):
        complete = load_baseline(BASELINE) | self._current_chains()
        for module in ("test_cross_formula_extension", "test_formula_contract"):
            with self.subTest(module=module):
                missing = next(key for key in complete if key.startswith(module + "."))
                discovered = complete.copy()
                del discovered[missing]
                lines = [f"{name.rsplit('.', 1)[1]} ({name}) ... ok" for name in discovered]
                status, out, err = self._run_cli(discovered, unittest_log(*lines, count=len(lines)))
                self.assertEqual(status, 1)
                self.assertIn(missing, err)
                self.assertNotIn("扩展公式链 3 项，结构契约 4 项", out)

    def test_cli_reports_extensions_separately_and_rejects_a_skipped_id(self):
        discovered = load_baseline(BASELINE) | self._current_chains()
        lines = [f"{name.rsplit('.', 1)[1]} ({name}) ... ok" for name in discovered]
        status, out, err = self._run_cli(discovered, unittest_log(*lines, count=len(lines)))
        self.assertEqual((status, err), (0, ""))
        self.assertIn("跨模块公式链验收通过，3 组 12 个场景，已计入单测", out)
        self.assertIn("覆盖 P4.76 基准 506 项", out)
        self.assertIn("公式链验收通过，6 组 13 个场景，差异 0 项，执行错误 0 项", out)
        self.assertIn("扩展公式链 3 项，结构契约 4 项，已计入单测", out.splitlines())

        index, test_id = next((index, name) for index, name in enumerate(discovered)
                              if name.startswith("test_formula_contract."))
        lines[index] = lines[index].removesuffix("ok") + "skipped '合成跳过'"
        log = unittest_log(*lines, count=len(lines), result="OK (skipped=1)")
        status, out, err = self._run_cli(discovered, log)
        self.assertEqual(status, 1)
        self.assertIn(test_id, err)
        self.assertNotIn("扩展公式链 3 项，结构契约 4 项", out)


class FormulaInventoryTest(unittest.TestCase):
    def test_real_output_structure(self):
        self.assertEqual(verify_formula(formula_log()), (6, 13))

    def test_additions_keep_original_numbers(self):
        titles = FORMULA_LOG.replace("汇总：6/6 组完成；13", "[追加组] C9_more\n"
                                     "  新增场景｜输入口径：合成\n汇总：7/7 组完成；14")
        self.assertEqual(verify_formula(formula_log(titles)), (7, 14))

    def test_detects_missing_replaced_and_duplicate_cases(self):
        for titles in (
            FORMULA_LOG.replace("  固定线规｜输入口径：合成\n", "")
            .replace("13 个情景", "12 个情景"),
            FORMULA_LOG.replace("固定线规", "其他情况"),
            FORMULA_LOG.replace("固定线规", "固定总净铜面积"),
            FORMULA_LOG.replace("只给线圈匝数", "暂存")
            .replace("给相串联匝数", "只给线圈匝数").replace("暂存", "给相串联匝数"),
        ):
            with self.subTest(titles=titles):
                with self.assertRaises(InventoryError):
                    verify_formula(formula_log(titles))

    def test_detects_wrong_group_and_omitted_record_details(self):
        for log in (
            formula_log(FORMULA_LOG.replace("C2b_turn_scaling_R", "C2c_slot_fill_factor")),
            formula_log().replace(DETAILS, "", 1),
            "汇总：6/6 组完成；13 个情景，0 个存在差异，0 个执行错误\n",
        ):
            with self.subTest(log=log):
                with self.assertRaises(InventoryError):
                    verify_formula(log)

    def test_rejects_empty_formula_details(self):
        for label, value in (
            ("独立预期：", "合成"),
            ("实际：", "AUDIT_PASS"),
            ("覆盖：", "合成"),
        ):
            for blank in ("", " \t　"):
                with self.subTest(label=label, blank=blank):
                    log = formula_log().replace(label + value + "\n", label + blank + "\n", 1)
                    with self.assertRaisesRegex(InventoryError, "第 1 个场景"):
                        verify_formula(log)


    def test_detects_wrong_expectation_despite_passing_summary(self):
        with self.assertRaisesRegex(InventoryError, "第 1 个场景"):
            verify_formula(formula_log().replace("对照：一致", "对照：合成差异", 1))

    def test_detects_error_and_failing_summary(self):
        with self.assertRaisesRegex(InventoryError, "1 项执行错误"):
            verify_formula(formula_log().replace("0 个执行错误", "1 个执行错误"))


if __name__ == "__main__":
    unittest.main()

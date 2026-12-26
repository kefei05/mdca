"""覆盖 CI 清单验收的输出格式和漏跑反例。"""
from collections import Counter
from io import StringIO
import unittest

from verify_inventory import (
    BASELINE,
    InventoryError,
    load_baseline,
    parse_unittest,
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

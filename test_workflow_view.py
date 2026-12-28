"""离线工作流报告的电磁证据、失败定位与旧版兼容。"""
from copy import deepcopy
import unittest

from mdca.em_verification import run_em_verification
from workflow_view import render_html


class WorkflowViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = run_em_verification()

    @staticmethod
    def render(rows=None):
        tracks = {name: {"status": "passed", "cases": []} for name in
                  ("fixed_inputs", "fixed_kernel", "mixed_changes", "negative_controls")}
        tracks["gui"] = {"status": "not_run", "cases": []}
        if rows is not None:
            tracks["em_verification"] = {"status": "passed", "cases": rows}
        return render_html({"version": 1, "status": "passed", "tracks": tracks, "failures": []})

    def test_legacy_report_and_gui_not_run(self):
        html = self.render()
        self.assertNotIn('id="em_verification"', html)
        self.assertIn("本次未执行浏览器操作", html)
        self.assertIn('href="#gui"><small>05</small>', html)
        self.assertNotIn('href="gui/', html)

    def test_checks_and_comparisons_use_actual_evidence(self):
        original = deepcopy(self.rows)
        html = self.render(self.rows)
        self.assertEqual(self.rows, original)
        self.assertIn('href="#gui"><small>06</small>', html)
        self.assertIn("等电流 · 同一输入</dd>", html)
        self.assertIn("单表核对 · 12 项", html)
        self.assertIn("两版对照 · 14 项", html)
        for row in self.rows:
            self.assertIn("<code>" + row["id"] + "</code>", html)
        self.assertIn("第 19 行　3.00000e+00 Watts", html)
        self.assertIn("C3a 未审 · 单位错误", html)
        self.assertIn("C2a 已执行 BLOCK", html)
        self.assertIn("C2a 未审 · 字段缺失", html)
        self.assertIn("未报告异常消除", html)
        self.assertIn("B − A　-25.0 百分点", html)
        self.assertIn("相对变化 -50.0%", html)
        self.assertIn("B − A　0.5 A", html)
        self.assertIn("A　48.000　→　B　48.00000000000000001", html)
        self.assertNotIn("SYN-PRIVATE", html)
        self.assertNotIn("— → —", html)

    def test_record_text_is_escaped_even_on_failure(self):
        row = deepcopy(self.rows[0])
        row["status"] = "failed"
        row["actual"]["fields"]["Pcu"]["records"][0]["raw_value"] = "<em>bad</em>"
        html = self.render([row])
        self.assertNotIn("<em>bad", html)
        self.assertIn("&lt;em&gt;bad", html)
        self.assertIn("<details open>", html)

    def test_inventory_error_is_not_a_single_or_comparison_case(self):
        bad = {"id": "em_inventory", "status": "failed", "expected": {}, "actual": {}}
        html = self.render([bad])
        self.assertIn("阶段检查 · 1 项", html)
        self.assertIn("固定案例清单不一致", html)
        self.assertNotIn("单表核对 ·", html)
        self.assertNotIn("两版对照 ·", html)

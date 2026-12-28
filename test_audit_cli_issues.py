"""audit 人读摘要覆盖校验与自洽性证据，并保持机器输出。"""
from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from mdca.cli import print_report
from test_c2b_reference_basis import _audit as c2b_audit, _case as c2b_case
from test_review_consistency_findings import _efficiency


def _text(report):
    output = io.StringIO()
    with redirect_stdout(output):
        print_report(report)
    return output.getvalue()


class AuditCliIssuesTest(unittest.TestCase):
    def test_cli_shows_both_physical_severities_and_keeps_json_and_exit_code(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for eta in (90, 80):
                raw = _efficiency(eta).original_input
                raw["case_id"] = f"synthetic-{eta}"
                (root / f"case-{eta}.json").write_text(json.dumps(raw), encoding="utf-8")
            out = root / "out"
            run = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", "-m", "mdca", "audit", str(root),
                 "--scope", "thermal", "--plugins", "thermal", "--out-dir", str(out)],
                encoding="utf-8", capture_output=True, check=False)
            self.assertEqual(run.returncode, 0, run.stderr + run.stdout)
            self.assertEqual(run.stdout.count("旧版校验：OK（block 0 / review 0）"), 2)
            self.assertEqual(run.stdout.count("[REVIEW] C3_efficiency_denom_bug:"), 1)
            self.assertEqual(run.stdout.count("[BLOCK] C3_efficiency_mismatch:"), 1)
            self.assertEqual(run.stdout.count("判据 C3b_efficiency_closure"), 2)
            self.assertEqual(run.stdout.count("工程状态 BLOCK ·"), 2)

            payload = json.loads((out / "audit.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["batch_summary"]["engineering_statuses"], {"PASS": 0, "BLOCK": 2, "INCOMPLETE": 0})
            expected = {"synthetic-90": ("REVIEW", "C3_efficiency_denom_bug"),
                        "synthetic-80": ("BLOCK", "C3_efficiency_mismatch")}
            for report in payload["reports"]:
                severity, code = expected[report["case_id"]]
                self.assertEqual(report["validation"]["block_count"], 0)
                self.assertEqual(report["validation"]["review_count"], 0)
                self.assertEqual(report["audit"]["overall_status"], "POINT_PASS")
                issue, = report["consistency"]["issues"]
                self.assertEqual((issue["severity"], issue["code"]), (severity, code))
                before = deepcopy(report)
                _text(report)
                self.assertEqual(report, before)

    def test_a_and_b_routes_show_one_c2b_finding_and_exact_stopped_sources(self):
        for plugins, validation_reviews in (((), 1), (("thermal",), 0)):
            with self.subTest(plugins=plugins):
                report = c2b_audit(c2b_case(), plugins)
                before = deepcopy(report)
                text = _text(report)
                self.assertIn(f"旧版校验：OK（block 0 / review {validation_reviews}）", text)
                self.assertEqual(text.count("[REVIEW] C2_turn_scaling_mismatch:"), 1)
                self.assertIn("判据 C2b_turn_scaling_R · 未执行 · 相电阻与参考电阻的申报温标不同", text)
                self.assertIn("params.R_phase.palette.temp_basis、meta.R_ref.palette.temp_basis", text)
                self.assertIn("R_phase（20C）和 R_ref（100C）", text)
                self.assertIn("工程状态 INCOMPLETE", text)
                self.assertEqual(report, before)

    def test_c2b_summary_does_not_fabricate_temperature_paths_or_stop_reasons(self):
        same = c2b_audit(c2b_case("20℃"), ("thermal",))
        self.assertNotIn("相电阻与参考电阻的申报温标不同", _text(same))
        self.assertNotIn("[REVIEW] C2_turn_scaling_mismatch:", _text(same))

        unmarked = c2b_case("20℃")
        del unmarked["params"]["R_phase"]["palette"]["winding_constraint"]
        text = _text(c2b_audit(unmarked, ("thermal",)))
        self.assertIn("判据 C2b_turn_scaling_R · 未执行", text)
        self.assertIn("R_phase.palette.winding_constraint", text)
        self.assertNotIn("申报温标不同", text)

        invalid = c2b_case()
        invalid["meta"]["R_ref"]["unit"] = "mOhm"
        text = _text(c2b_audit(invalid, ("thermal",)))
        self.assertIn("[BLOCK] V1_unit:", text)
        self.assertIn("meta.R_ref", text)
        self.assertNotIn("[REVIEW] C2_turn_scaling_mismatch:", text)
        self.assertNotIn("申报温标不同", text)

    def test_reason_text_omits_unrecognized_source_paths_and_control_characters(self):
        report = c2b_audit(c2b_case(), ("thermal",))
        issue, = report["consistency"]["issues"]
        issue["detail"]["reference_basis"]["R_ref_path"] = "unsupported.source"
        issue["message"] += chr(27) + "[J"
        text = _text(report)
        self.assertIn("相电阻与参考电阻的申报温标不同", text)
        self.assertNotIn("unsupported.source", text)
        self.assertNotIn(chr(27), text)


if __name__ == "__main__":
    unittest.main()

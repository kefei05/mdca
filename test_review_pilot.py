"""用真实 review 入口核对送仿真前的补件说明。"""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from mdca import review

ROOT = Path(__file__).resolve().parent


class ReviewPilotTest(unittest.TestCase):
    def run_report(self, path, *sources, expected=0):
        report = path / "review.md"
        args = [*(str(s) for s in sources), "--out-dir", str(path), "--md", str(report)]
        console = io.StringIO()
        with redirect_stdout(console), redirect_stderr(io.StringIO()):
            self.assertEqual(review.main(args), expected, console.getvalue())
        return console.getvalue(), report.read_text(encoding="utf-8")

    def test_model_evidence_and_separate_thermal_mode(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            path = Path(folder)
            ai = next((ROOT / "cases_ai").glob("AI01*"))
            with patch.dict(os.environ, MDCA_PLUGINS="none"):
                for text in self.run_report(path, ai):
                    for item in ("146.752", "102.66", "-44.092", "I1_kcl_violation",
                                 "I2_negative_implied_Rws", "V2_optimistic", "Rws=1.16 K/W", "模型复算"):
                        self.assertIn(item, text)
                    self.assertNotIn("真实 Tr=", text)
                    self.assertNotIn("收敛真解", text)
            with patch.dict(os.environ, MDCA_PLUGINS="thermal"):
                for text in self.run_report(path, ROOT / "cases/joint_A_body_conduction.json"):
                    for item in ("启用插件 thermal", "MODEL_FAIL", "winding_over_insulation_limit",
                                 "绕组点值 146.752", "修正值 179.752", "转子点值 168.838"):
                        self.assertIn(item, text)
                    self.assertNotIn("(无，A 路)", text)

    def test_markdown_external_fields_are_plain_text(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            path = Path(folder)
            source = path / "batch.json"
            doc = json.loads((ROOT / "cases_edge/E5_aligned_temp_basis_out_of_domain.json").read_text(encoding="utf-8"))
            doc.update(case_id="bad\n## override", source_type="x|y<img>![x](link)")
            source.write_text(json.dumps(doc), encoding="utf-8")
            _, md = self.run_report(path, source)
            for unsafe in ("\n## override", "x|y", "<img>", "![x](link)"):
                self.assertNotIn(unsafe, md)
            self.assertIn("P0_contract", md)

    def test_repeated_finding_does_not_prove_cause(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            ai = next((ROOT / "cases_ai").glob("AI01*"))
            for text in self.run_report(Path(folder), ai, ai, ai):
                self.assertNotIn("系统性", text)
                self.assertIn("重复出现", text)

    def test_isolated_rerun_and_input_protection(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            path = Path(folder)
            source = path / "review.json"
            original = (ROOT / "cases_edge/E5_aligned_temp_basis_out_of_domain.json").read_bytes()
            source.write_bytes(original)
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                for name in ("before", "after"):
                    output = path / name
                    self.assertEqual(review.main([str(source), f"--out-dir={output}"]), 0)
                    self.assertTrue((output / "review.json").exists())
                self.assertEqual(review.main([str(source), "--out-dir", str(path)]), 2)
                self.assertEqual(review.main([str(source), "--out-dir", str(output), "--md", str(source)]), 2)
                self.assertEqual(review.main([str(source), "--out-dir", "--md", "x.md"]), 2)
            self.assertEqual(source.read_bytes(), original)

    def test_candidate_guidance(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            path = Path(folder)
            params = {key: {"value": value, "unit": unit, "verified": True}
                      for key, value, unit in (("Pcu", 10, "W"), ("Pfe", 3, "W"), ("Ta", 25, "C"))}
            bare = {"schema": "1.0", "case_id": "bare", "params": params,
                    "source_type": "human", "limits": {"Tw_max": 155, "temperature_type": "mean"}}
            winding = {key: {"value": value, "unit": unit, "verified": True}
                       for key, value, unit in (("R_phase", 0.024, "Ohm"), ("R_ref", 0.032, "Ohm"),
                                                ("N_ref", 8, "turns"), ("N_coil", 6, "turns"))}
            turns = dict(bare, case_id="wire", params=dict(params, **winding))
            batch = path / "batch.json"
            batch.write_text(json.dumps([bare, turns]), encoding="utf-8")
            report = path / "check.md"
            console = io.StringIO()
            domain = ROOT / "cases_edge/E5_aligned_temp_basis_out_of_domain.json"
            with patch.object(review, "OUT_DIR", path), redirect_stdout(console), redirect_stderr(io.StringIO()):
                self.assertEqual(review.main([str(batch), str(domain), "--md", str(report)]), 0)
            rows = json.loads((path / "review.json").read_text(encoding="utf-8"))["rows"]
            self.assertEqual(rows[0]["class"], "clean")
            self.assertNotIn("guidance", rows[0])
            self.assertEqual(rows[1]["review_codes"], ["C2_turn_scaling_mismatch"])
            self.assertEqual(rows[2]["review_codes"], ["D1_out_of_domain"])
            for text in (console.getvalue(), report.read_text(encoding="utf-8")):
                for expected in ("bare · AUDIT_PASS", "wire · AUDIT_REVIEW", "0/11", "N_series",
                                 "线规", "并联支路", "同温电阻", "D1_out_of_domain", "13.6–13.8 W",
                                 "5–12 W", "20C", "校准记录", "未审 C1a_flux_linkage"):
                    self.assertIn(expected, text)
                self.assertNotIn("直接淘汰", text)

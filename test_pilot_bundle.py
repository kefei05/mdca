"""在不加载用户包、仓库模块和站点依赖的独立目录验收本地试用包。"""
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

import pilot_bundle


ROOT = Path(__file__).resolve().parent


class PilotBundleTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "独立 试用"
        self.path.mkdir()
        self.data = pilot_bundle.build_archive()
        with zipfile.ZipFile(io.BytesIO(self.data)) as package:
            package.extractall(self.path)

    def command(self, *args, expected=0):
        env = dict(os.environ, MDCA_PLUGINS="none")
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-E", "-S", *args],
                                cwd=self.path, env=env, capture_output=True, encoding="utf-8", timeout=25)
        self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
        return result.stdout

    def test_allowlist_and_repeatable_archive(self):
        self.assertEqual(self.data, pilot_bundle.build_archive())
        files = {f.relative_to(self.path).as_posix() for f in self.path.rglob("*") if f.is_file()}
        expected = {"LICENSE", "grading.json", "mdca_schema.json", "docs/预审试用.md", "docs/预审模板.csv",
                    "cases_edge/E5_aligned_temp_basis_out_of_domain.json", "SHA256SUMS", "pilot_check.py",
                    "README.md"}
        expected.update("mdca/" + name + ".py" for name in pilot_bundle.MODULES)
        self.assertEqual(files, expected)
        self.assertEqual(len(pilot_bundle.MODULES), 30)
        essential = {"audit_core", "audit_result", "check_catalog", "engineering_display", "execution_archive", "precision",
                     "thermal_interval_coverage", "thermal_receipt"}
        self.assertTrue(essential <= set(pilot_bundle.MODULES))
        for line in (self.path / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
            digest, name = line.split("  ", 1)
            self.assertIn(name, files)
            self.assertEqual(hashlib.sha256((self.path / name).read_bytes()).hexdigest(), digest)

    def test_check_detects_drift_and_unlisted_modules(self):
        self.assertIn("校验通过", self.command("pilot_check.py"))
        extra = self.path / "mdca/unexpected.py"
        extra.write_text("raise RuntimeError", encoding="utf-8")
        self.assertIn("unexpected.py", self.command("pilot_check.py", expected=2))
        extra.unlink()
        (self.path / "docs/预审模板.csv").write_bytes(b"changed")
        self.assertIn("预审模板.csv", self.command("pilot_check.py", expected=2))
        self.assertFalse((self.path / "out").exists())

    def test_separate_directories_without_site_packages(self):
        self.command("-m", "mdca", "review", "docs/预审模板.csv", "--out-dir", "out/before",
                     "--md", "out/before.md", "--tasks", "out/tasks.csv")
        with (self.path / "out/tasks.csv").open(encoding="utf-8-sig", newline="") as sheet:
            tasks = list(csv.DictReader(sheet))
        self.assertEqual([row["kind"] for row in tasks], ["REVIEW", "SCOPE", "SCOPE", "BLOCK", "SCOPE"])
        lines = (self.path / "docs/预审模板.csv").read_text(encoding="utf-8-sig").splitlines()
        lines[1] += "fixed_wire"
        (self.path / "out/corrected.csv").write_text("\n".join(lines), encoding="utf-8")
        self.command("-m", "mdca", "review", "out/corrected.csv", "--out-dir", "out/after",
                     "--compare", "out/before/review.json")
        report = json.loads((self.path / "out/after/review.json").read_text(encoding="utf-8"))
        self.assertEqual(report["comparison"]["input_changed"], ["DEMO-unknown"])
        self.assertEqual(report["comparison"]["changes"][0]["after"], "AUDIT_PASS")
        self.command("-m", "mdca", "audit", "cases_edge", "--out-dir", "out/trace")
        audit = json.loads((self.path / "out/trace/audit.json").read_text(encoding="utf-8"))
        self.assertEqual(audit["audit"]["overall_status"], "AUDIT_REVIEW")
        self.assertIn("D1_out_of_domain", audit["audit"]["reasons"])
        self.assertEqual(len((self.path / "out/trace/ledger.jsonl").read_bytes().splitlines()), 1)
        self.assertIn("校验通过", self.command("pilot_check.py"))

    def test_archive_runs_thermal_receipt_and_grading_without_site_packages(self):
        program = '''
import json
import sys
from contextlib import redirect_stdout
from io import StringIO

output = StringIO()
reconfigurations = []
output.reconfigure = lambda **args: reconfigurations.append(args)
with redirect_stdout(output):
    from mdca.thermal_receipt import thermal_receipt_warning
    for report in ({}, {"plugins": {"active": []}, "temperature": None},
                   {"limits": {"Tw_max": "100"}, "temperature": {"winding_corrected_C": "42"}}):
        assert thermal_receipt_warning(report) is None
        assert thermal_receipt_warning(report) is None
assert not reconfigurations and not output.getvalue()
assert all("mdca." + module not in sys.modules for module in
           ("grading", "audit_core", "audit_result", "inverter", "schema", "palette", "thermal"))

from mdca.audit_core import audit, parse_case_doc
from mdca.grading import grade

params = {key: {"value": value, "unit": unit, "verified": True} for key, (value, unit) in {
    "Ta": (20, "C"), "Pcu": (10, "W"), "Pfe": (2, "W"),
    "Rws": (1, "K/W"), "Rsa": (1, "K/W"), "alpha": (0, "1/K"),
}.items()}
doc = {"schema": "1.0", "case_id": "pilot-thermal", "params": params, "reported": {"Tw": 42},
       "limits": {"Tw_max": 100, "temperature_type": "mean"},
       "calibration": {"source_type": "simulation_hifi", "delta_cal_K": 0}}
report = audit(parse_case_doc(doc, "pilot-thermal"), ("thermal",), purpose="thermal")
report = json.loads(json.dumps(report, allow_nan=False))
assert grade(report)["features"]["margin_source"] == "point_equilibrium"
assert grade(report)["features"]["margin_K"] == 58
assert thermal_receipt_warning(report) is None
report["verdict_point"]["Tw_corrected"] = 120
assert thermal_receipt_warning(report) == "invalid_thermal_equilibrium"
assert grade(report)["features"]["margin_K"] is None
'''
        self.assertEqual(self.command("-c", program), "")

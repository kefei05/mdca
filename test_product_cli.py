"""从用户命令验证预审入口、独立输出和包公开接口。"""
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from mdca import cli, review

ROOT = Path(__file__).resolve().parent
CSV = ROOT / "docs/预审模板.csv"


class ProductCliTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.default = self.root / "default"

    def invoke(self, *args):
        stream = io.StringIO()
        with patch.object(cli, "OUT_DIR", self.default), patch.object(review, "OUT_DIR", self.default), \
                redirect_stdout(stream), redirect_stderr(io.StringIO()):
            code = cli.main(list(args))
        return code, stream.getvalue()

    def test_separate_output_and_shared_review_entry(self):
        out = self.root / "design trial"
        self.assertEqual(self.invoke("audit", str(CSV), f"--out-dir={out}")[0], 0)
        self.assertEqual(len((out / "ledger.jsonl").read_text(encoding="utf-8").splitlines()), 3)
        self.assertEqual(self.invoke("review", "--out-dir", str(out), str(CSV),
                                     "--md", str(out / "review.md"), "--plugins", "none")[0], 0)
        self.assertTrue((out / "review.md").exists())
        statuses = [r["audit"]["overall_status"] for r in
                    json.loads((out / "audit.json").read_text(encoding="utf-8"))["reports"]]
        rows = json.loads((out / "review.json").read_text(encoding="utf-8"))["rows"]
        self.assertEqual(statuses, [r["status"] for r in rows])
        self.assertEqual(statuses, ["AUDIT_REVIEW", "AUDIT_PASS", "AUDIT_BLOCKED"])
        self.assertFalse(self.default.exists())

    def test_help_and_invalid_options_have_no_side_effects(self):
        for args in [("--help",), ("audit", "-h"), ("review", "--help")]:
            code, help_text = self.invoke(*args)
            self.assertEqual(code, 0)
            self.assertIn("--out-dir", help_text)
            self.assertIn(".csv", help_text)
        for command in ("audit", "review"):
            for args in [("--out-dir",), ("--out-dir", "--plugins", "none"), ("--out-dir=",),
                         ("--out-dit", str(self.root)), ("--out-dir", str(self.root), "--out-dir", str(self.root))]:
                with self.subTest(command=command, args=args):
                    self.assertEqual(self.invoke(command, str(CSV), *args)[0], 2)
                    self.assertFalse(any(self.root.iterdir()))

    def test_missing_values_cannot_consume_another_option_or_an_input(self):
        out = self.root / "intended"
        for command in ("audit", "review"):
            with self.subTest(command=command):
                code, _ = self.invoke(command, str(CSV), "--plugins", "--out-dir", str(out))
                self.assertEqual(code, 2)
                self.assertFalse(self.default.exists())
        other = self.root / "another.md"
        other.write_bytes(b"previous")
        code, _ = self.invoke("review", str(CSV), "--md", "--plugins", "none", str(other),
                              "--out-dir", str(out))
        self.assertEqual(code, 2)
        self.assertEqual(other.read_bytes(), b"previous")
        self.assertFalse(out.exists())

    def test_markdown_cannot_replace_another_audit_or_ledger(self):
        for name in ("ledger.jsonl", "audit.json", "review.json"):
            with self.subTest(name=name):
                history = self.root / name
                history.write_bytes(b"previous")
                code, _ = self.invoke("review", str(CSV), "--md", str(history))
                self.assertEqual(code, 2)
                self.assertEqual(history.read_bytes(), b"previous")
                self.assertFalse(self.default.exists())

    def test_package_api_and_module_startup(self):
        script = ("import sys, mdca\nassert 'mdca.cli' not in sys.modules\n"
                  "from mdca import *\nfrom mdca import cli\n"
                  "assert all(getattr(mdca, k) is getattr(cli, k) for k in mdca.__all__ if k != '__version__')")
        for args in (["-c", script], ["-m", "mdca.plugins", "selftest"], ["-m", "mdca", "review", "-h"]):
            result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-Werror::RuntimeWarning", *args],
                                    cwd=ROOT, capture_output=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stderr)

"""CSV 设计表导入和真实批次审计回归。"""
import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from mdca import cli, review


ROOT = Path(__file__).resolve().parent
HEADER = "case_id,Tw_max[C],Pcu[W],Pfe[W],Ta[C],Pcu.verified,Pfe.verified,Ta.verified"
ROW = "motor,155,13.6,5.33,25,true,true,true"


class CsvInputTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.path = self.folder / "design.CSV"

    def invoke(self, module, *args):
        stderr = io.StringIO()
        with patch.object(module, "OUT_DIR", self.folder), redirect_stdout(io.StringIO()), redirect_stderr(stderr):
            status = module.main(list(args))
        return status, stderr.getvalue()

    def test_template(self):
        status, _ = self.invoke(review, str(ROOT / "docs/预审模板.csv"))
        self.assertEqual(status, 0)
        rows = json.loads((self.folder / "review.json").read_text(encoding="utf-8"))["rows"]
        self.assertEqual([row["status"] for row in rows], ["AUDIT_REVIEW", "AUDIT_PASS", "AUDIT_BLOCKED"])
        self.assertEqual([row["source"] for row in rows], [f"预审模板.csv:{i}" for i in range(2, 5)])

    def test_partial_batch(self):
        lines = [HEADER, ROW, "", '"bad', ROW.replace("13.6", "NaN"), ROW.replace("motor", "second")]
        self.path.write_text("\n".join(lines), encoding="utf-8-sig")
        status, logs = self.invoke(review, str(self.path))
        self.assertEqual(status, 2)
        payload = json.loads((self.folder / "review.json").read_text(encoding="utf-8"))
        self.assertEqual([row["source"] for row in payload["rows"]], ["design.CSV:2", "design.CSV:6"])
        self.assertEqual([row["source"] for row in payload["failures"]], ["design.CSV:4", "design.CSV:5"])
        self.assertIn("design.CSV:4", logs)
        self.assertEqual(self.invoke(cli, "audit", str(self.path))[0], 0)
        self.assertEqual(len((self.folder / "ledger.jsonl").read_text(encoding="utf-8").splitlines()), 2)

    def test_bad_utf8_does_not_drop_other_csv_rows(self):
        self.path.write_bytes(b"\n".join([HEADER.encode(), ROW.encode(), bytes([255]), ROW.encode()]))
        self.assertEqual(self.invoke(review, str(self.path))[0], 2)
        report = json.loads((self.folder / "review.json").read_text(encoding="utf-8"))
        self.assertEqual([r["source"] for r in report["rows"]], ["design.CSV:2", "design.CSV:4"])
        self.assertEqual(report["failures"][0]["source"], "design.CSV:3")

    def test_evidence_and_interval(self):
        proof = self.folder / "data.txt"
        proof.write_bytes(b"trial")
        digest = hashlib.sha256(b"trial").hexdigest()
        header = HEADER + ",source_path,source_sha256,Pcu.low,Pcu.high,Pcu.source,eta[%]"
        row = ROW + f',data.txt,{digest},13.5,13.7,"sample, A",'
        self.path.write_text(header + "\n" + row, encoding="utf-8")
        found, failures = review.collect_cases([str(self.path)])
        self.assertFalse(failures)
        case = found[0][1]
        self.assertEqual(case.params["Pcu"].interval, (13.5, 13.7))
        self.assertEqual(case.params["Pcu"].source, "sample, A")
        self.assertNotIn("eta", case.params)
        self.assertEqual(cli.audit(case)["audit"]["overall_status"], "AUDIT_PASS")
        proof.write_bytes(b"changed")
        self.assertIn("input_blocked: P1_source_hash", cli.audit(case)["audit"]["reasons"])

    def test_invalid_headers_and_values_protect_previous_report(self):
        report = self.folder / "review.json"
        report.write_bytes(b"previous")
        for header, row in ((HEADER + ",Pcu[kW]", ROW + ",1"), (HEADER + ",typo", ROW + ",1"),
                            (HEADER, ROW.replace("true", "yes")), (HEADER, ROW.replace("13.6", "")),
                            (HEADER + ",Pcu.low", ROW + ",10"), (HEADER, ROW + ",extra")):
            with self.subTest(header=header, row=row):
                self.path.write_text(header + "\n" + row, encoding="utf-8")
                self.assertEqual(self.invoke(review, str(self.path))[0], 2)
                self.assertEqual(report.read_bytes(), b"previous")

    def test_units_and_verification(self):
        for header, row, code in ((HEADER.replace("Pcu[W]", "Pcu[kW]"), ROW, "V1_unit"),
                                  (HEADER, ROW.replace("true", ""), "V2_unverified")):
            with self.subTest(code=code):
                self.path.write_text(header + "\n" + row, encoding="utf-8")
                self.assertEqual(self.invoke(review, str(self.path))[0], 0)
                payload = json.loads((self.folder / "review.json").read_text(encoding="utf-8"))
                self.assertIn(code, payload["rows"][0]["block_codes"])

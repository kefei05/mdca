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

    def test_csv_numbers_preserve_valid_rows_in_review_and_audit(self):
        values = ("12.0", "1_2", "1e-900", "1.2e1", "0", "+0.0", "-0.00e-800", "１２.０", "٠e٩")
        self.path.write_text(HEADER + "\n" + "\n".join(
            f"NUM-{i},155,{value},5.33,25,true,true,true" for i, value in enumerate(values)
        ), encoding="utf-8")
        expected_ids = ["NUM-0", "NUM-3", "NUM-4", "NUM-5", "NUM-6", "NUM-7", "NUM-8"]
        expected_lines = [f"design.CSV:{i}" for i in (2, 5, 6, 7, 8, 9, 10)]
        for module, command, expected_status, filename, rows_key in (
            (review, [], 2, "review.json", "rows"),
            (cli, ["audit"], 0, "audit.json", "reports"),
        ):
            with self.subTest(command=filename):
                status, logs = self.invoke(module, *command, str(self.path))
                self.assertEqual(status, expected_status)
                result = json.loads((self.folder / filename).read_text(encoding="utf-8"))
                rows = result[rows_key]
                self.assertEqual([row["case_id"] for row in rows], expected_ids)
                self.assertEqual([row["source"] if rows_key == "rows" else row["source_file"] for row in rows],
                                 expected_lines)
                self.assertEqual([row["status"] if rows_key == "rows" else row["audit"]["overall_status"]
                                  for row in rows], ["AUDIT_PASS"] * len(expected_ids))
                self.assertEqual([(failure["source"], failure["reason"]) for failure in result["failures"]], [
                    ("design.CSV:3", "CSV 解析失败 Pcu 数值不能含下划线"),
                    ("design.CSV:4", "CSV 解析失败 Pcu 非零数值下溢为零"),
                ])
                for raw in ("1_2", "1e-900"):
                    self.assertNotIn(raw, logs)
                    self.assertNotIn(raw, json.dumps(result["failures"]))
                if rows_key == "reports":
                    self.assertEqual([row["engineering_audit"]["original_input"]["params"]["Pcu"]["value"]
                                      for row in rows], [12, 12, 0, 0, 0, 12, 0])

    def test_csv_limits_intervals_and_nonfinite_numbers_keep_field_diagnostics(self):
        header = HEADER + ",Tr_max[C],Pcu.low,Pcu.high"
        lines = [
            header,
            ROW + ",150,13.5,13.7",
            ROW.replace("motor,155", "underscored,1_55") + ",150,13.5,13.7",
            ROW.replace("motor,", "limit,") + ",-1E-900,13.5,13.7",
            "",
            ROW.replace("motor,", "interval,") + ",150,١e-٩٠٠,13.7",
            ROW.replace("motor,", "nan,") + ",150,13.5,NaN",
            ROW.replace("motor,", "infinity,") + ",150,13.5,Inf",
        ]
        self.path.write_text("\n".join(lines), encoding="utf-8")
        status, _ = self.invoke(review, str(self.path))
        self.assertEqual(status, 2)
        result = json.loads((self.folder / "review.json").read_text(encoding="utf-8"))
        self.assertEqual([row["source"] for row in result["rows"]], ["design.CSV:2"])
        self.assertEqual([(failure["source"], failure["reason"]) for failure in result["failures"]], [
            ("design.CSV:3", "CSV 解析失败 Tw_max[C] 数值不能含下划线"),
            ("design.CSV:4", "CSV 解析失败 Tr_max[C] 非零数值下溢为零"),
            ("design.CSV:6", "CSV 解析失败 Pcu.low 非零数值下溢为零"),
            ("design.CSV:7", "CSV 解析失败 Pcu.high 需要有限数值"),
            ("design.CSV:8", "CSV 解析失败 Pcu.high 需要有限数值"),
        ])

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

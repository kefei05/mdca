"""补件清单按问题分行、保留覆盖缺口和手工回复。"""
import csv
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from mdca import cli


ROOT = Path(__file__).resolve().parent
DEMO = ROOT / "docs/预审模板.csv"
E5 = ROOT / "cases_edge/E5_aligned_temp_basis_out_of_domain.json"


class ReviewTasksTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.tasks = self.root / "return" / "补件.csv"
        self.report = self.root / "review.json"
        self.md = self.root / "review.md"

    def invoke(self, *sources, expected=0):
        stdout = io.StringIO()
        args = ["review", *(str(f) for f in sources), "--out-dir", str(self.root),
                "--md", str(self.md), "--tasks", str(self.tasks)]
        with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(args), expected, stdout.getvalue())
        return stdout.getvalue()

    def records(self):
        self.assertTrue(self.tasks.read_bytes().startswith(b"\xef\xbb\xbf"))
        with self.tasks.open(encoding="utf-8-sig", newline="") as stream:
            return list(csv.DictReader(stream))

    def test_task_fields_and_unreviewed_coverage(self):
        self.invoke(DEMO, E5)
        records = self.records()
        domain = next(r for r in records if r["code"] == "D1_out_of_domain")
        self.assertEqual(domain["kind"], "REVIEW")
        self.assertIn("Pcu", domain["fields"])
        self.assertIn("13.6–13.8 W", domain["observation"])
        self.assertIn("校准记录", domain["action"])
        winding = next(r for r in records if r["kind"] == "BLOCK")
        self.assertEqual(winding["case_id"], "DEMO-copper")
        self.assertEqual(winding["source"], "预审模板.csv:4")
        self.assertIn("线规", winding["action"])
        self.assertEqual(winding["response"], "")
        self.assertEqual(winding["reviewer"], "")
        wire = [r for r in records if r["case_id"] == "DEMO-wire"]
        self.assertEqual([r["kind"] for r in wire], ["SCOPE"])
        self.assertIn("N_series", wire[0]["fields"])
        self.assertIn("C1a", wire[0]["observation"])
        self.assertTrue(all(len(r["case_hash"]) == 64 for r in records))

    def test_failure_in_batch_and_unsafe_spreadsheet_fields(self):
        broken = self.root / "=batch.jsonl"
        doc = json.loads(E5.read_text(encoding="utf-8"))
        doc["case_id"] = "=10+20"
        broken.write_text(json.dumps(doc) + "\nbad", encoding="utf-8")
        self.invoke(broken, expected=2)
        rows = self.records()
        self.assertTrue(any(r["case_id"] == "'=10+20" for r in rows))
        failed = next(r for r in rows if r["kind"] == "ERROR")
        self.assertEqual(failed["source"], "'=batch.jsonl:2")
        self.assertIn("JSONL", failed["observation"])
        self.assertFalse(any(value.lstrip().startswith(("=", "+", "-", "@"))
                             for row in rows for value in row.values()))

    def test_same_file_names_and_duplicate_ids_are_distinct_on_first_review(self):
        files = []
        lines = DEMO.read_text(encoding="utf-8-sig").splitlines()
        for team in ("team-a", "team-b"):
            path = self.root / team / "inputs" / "design.csv"
            path.parent.mkdir(parents=True)
            path.write_text("\n".join([*lines[:2], "bad"]), encoding="utf-8")
            files.append(path)
        output = self.invoke(*files, expected=2)
        payload = json.loads(self.report.read_text(encoding="utf-8"))
        expected = ["team-a/inputs/design.csv", "team-b/inputs/design.csv"]
        self.assertEqual([r["source"] for r in payload["rows"]], [p + ":2" for p in expected])
        self.assertEqual([r["source"] for r in payload["failures"]], [p + ":3" for p in expected])
        self.assertEqual(payload["duplicate_ids"], ["DEMO-unknown"])
        self.assertEqual([r["source"] for r in self.records() if r["kind"] == "DUPLICATE"],
                         [p + ":2" for p in expected])
        for text in (output, self.md.read_text(encoding="utf-8")):
            self.assertIn("ID 重复", text)
            self.assertIn("team-b/inputs/design.csv:2", text)

    def test_report_id_links_artifacts_and_exposes_interrupted_rerun(self):
        self.invoke(DEMO)
        first = json.loads(self.report.read_text(encoding="utf-8"))["report_id"]
        self.assertRegex(first, r"^R-[0-9a-f]{32}$")
        self.assertIn(first, self.md.read_text(encoding="utf-8"))
        self.assertEqual({r["report_id"] for r in self.records()}, {first})
        self.tasks = self.root / "second.csv"
        replace = Path.replace

        def locked(path, destination):
            if destination == self.md:
                raise PermissionError("locked")
            return replace(path, destination)

        with patch.object(Path, "replace", locked), self.assertRaises(PermissionError):
            self.invoke(DEMO)
        second = json.loads(self.report.read_text(encoding="utf-8"))["report_id"]
        self.assertNotEqual(first, second)
        self.assertNotIn(second, self.md.read_text(encoding="utf-8"))
        self.assertFalse(self.tasks.exists())

    def test_filled_sheet_and_other_reports_survive_rerun(self):
        self.tasks.parent.mkdir()
        self.tasks.write_bytes(b"human response")
        self.report.write_bytes(b"old report")
        self.md.write_bytes(b"old markdown")
        self.invoke(E5, expected=2)
        self.assertEqual(self.tasks.read_bytes(), b"human response")
        self.assertEqual(self.report.read_bytes(), b"old report")
        self.assertEqual(self.md.read_bytes(), b"old markdown")

    def test_bad_sheet_path_and_staging_failure(self):
        self.report.write_bytes(b"old report")
        for target in (self.root / "return.md", self.md, self.root / "review.json" / "tasks.csv"):
            with self.subTest(target=target), patch.object(self, "tasks", target):
                self.invoke(DEMO, expected=2)
                self.assertEqual(self.report.read_bytes(), b"old report")
                self.assertFalse(self.md.exists())
        with patch("mdca.case_io.os.fsync", side_effect=[None, None, OSError("disk full")]):
            with self.assertRaises(OSError):
                self.invoke(DEMO)
        self.assertEqual(self.report.read_bytes(), b"old report")
        self.assertFalse(self.md.exists())
        self.assertFalse(self.tasks.exists())
        self.assertFalse(list(self.root.rglob(".mdca-*.tmp")))

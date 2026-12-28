"""正式候选逐案拒收重复 JSON 键。"""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mdca.audit_core import load_case, parse_case_doc
from mdca.case_io import collect_candidates
from mdca.cli import main as audit_cli
from mdca.review import main as review_cli
from mdca.review_compare import compare_reports


def sample(case_id, **extra):
    parameters = {field: {"value": value, "unit": unit, "verified": True}
                  for field, value, unit in (
                      ("Pcu", 10, "W"), ("Pfe", 2, "W"), ("Peddy", 0, "W"),
                      ("Ta", 20, "C"), ("Rws", 1, "K/W"), ("Rsa", 2, "K/W"),
                      ("alpha", 0, "1/K"), ("Tref", 20, "C"),
                  )}
    return json.dumps({"schema": "1.0", "case_id": case_id, "params": parameters,
                       "reported": {"Tw": 54}, "limits": {"Tw_max": 155}, **extra},
                      allow_nan=False, separators=(",", ":"))


def peddy(raw, values):
    return raw.replace('"Peddy":{"value":0', '"Peddy":{' + values, 1)


class CaseDuplicateKeysTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def write(self, name, raw):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw.encode("utf-8"))
        return path

    def run_cli(self, kind, paths, output):
        with redirect_stdout(StringIO()) as messages, redirect_stderr(StringIO()) as diagnostics:
            argv = [*map(str, paths), "--scope", "thermal", "--out-dir", str(output)]
            rc = audit_cli(["audit", *argv]) if kind == "audit" else review_cli(argv)
        report = output / f"{kind}.json"
        result = json.loads(report.read_bytes()) if report.exists() else None
        return rc, result, messages.getvalue() + diagnostics.getvalue()

    def test_direct_load_rejects_decoded_duplicates_and_keeps_other_numeric_checks(self):
        valid = sample("SYN-DIRECT", meta={"label": "one", "Label": "two", "sibling": {"label": "three"}})
        for values in ('"value":-1,"value":0', '"value":0,"value":0', r'"value":0,"v\u0061lue":0',
                       '"value":NaN,"value":0', '"value":0,"value":NaN',
                       '"value":-1e-500,"value":0', '"value":0,"value":-1e-500'):
            with self.subTest(values=values):
                path = self.write("single.json", peddy(valid, values))
                with self.assertRaisesRegex(ValueError, "重复键") as error:
                    load_case(path)
                for fragment in ("value", "NaN", "1e-500", str(self.root)):
                    self.assertNotIn(fragment, str(error.exception))
        for injected, reason in (('"value":NaN', "有限数值"), ('"value":-1e-500', "非零数值下溢为零")):
            with self.assertRaisesRegex(ValueError, reason):
                load_case(self.write("single.json", peddy(valid, injected)))
        case = load_case(self.write("single.json", valid))
        self.assertEqual(case.case_id, "SYN-DIRECT")
        self.assertEqual(case.meta["sibling"], {"label": "three"})

    def test_audit_plain_and_jsonl_keep_good_siblings_and_positions(self):
        bad = peddy(sample("SYN-BAD"), '"value":-1,"value":0')
        standalone = self.write("single.json", bad)
        good = sample("SYN-GOOD")
        records = self.write("records.jsonl", "\n# 合成行\n" + bad + "\n" + good + "\n")
        code, result, output = self.run_cli("audit", [standalone, records], self.root / "audit-out")
        self.assertEqual(code, 0)
        self.assertEqual(result["case_id"], "SYN-GOOD")
        self.assertEqual(result["input_sequence"], 3)
        self.assertEqual(result["engineering_audit"]["status"], "PASS")
        self.assertEqual([(row["source"], row["sequence"]) for row in result["failures"]],
                         [("single.json", 1), ("records.jsonl:3", 2)])
        self.assertTrue(all("重复键" in failure["reason"] for failure in result["failures"]))
        skipped = [line for line in output.splitlines() if line.startswith("[跳过]")]
        self.assertEqual(len(skipped), 2)
        self.assertNotIn(str(self.root), "\n".join(skipped))

    def test_review_marks_duplicate_id_candidate_unidentified_and_keeps_pairing(self):
        good = sample("SYN-GOOD")
        bad = sample("SYN-BAD").replace('"case_id":"SYN-BAD"',
                 r'"case_id":"SYN-BAD","case_\u0069d":"SYN-GOOD"')
        _, reference, _ = self.run_cli("review", [self.write("good.json", good)], self.root / "prior")
        variants = ("[" + bad + "," + good + "]",
                    '{"cases":[' + bad + "," + good + "]}",
                    bad + "\n" + good + "\n")
        for index, contents in enumerate(variants):
            with self.subTest(index=index):
                suffix = ".jsonl" if index == 2 else ".json"
                inputs = self.write("current" + suffix, contents)
                code, current, _ = self.run_cli("review", [inputs], self.root / f"review-{index}")
                self.assertEqual(code, 2)
                self.assertEqual([row["case_id"] for row in current["rows"]], ["SYN-GOOD"])
                failed, = current["failures"]
                self.assertEqual(failed["source"], "current.jsonl:1" if index == 2 else "current.json#0")
                self.assertEqual(failed["sequence"], 1)
                self.assertNotIn("case_id", failed)
                compared = compare_reports(reference, current)
                self.assertEqual(compared["ambiguous"], [])
                self.assertEqual(compared["unchanged_count"], 1)

    def test_conflicting_envelope_is_one_failure_and_other_files_still_run(self):
        lost = "[" + sample("SYN-ENVELOPE") + "]"
        cases = ('{"cases":' + lost + r',"c\u0061ses":null}',
                 '{"cases":' + lost + ',"cases":' + lost + '}',
                 '{"cases":' + lost + ',"annotation":{"internal-key":1,"internal-key":1}}')
        valid = self.write("good.json", sample("SYN-GOOD"))
        for index, raw in enumerate(cases):
            with self.subTest(index=index):
                bad = self.write("envelope.json", raw)
                code, review, output = self.run_cli("review", [bad, valid], self.root / f"envelope-{index}")
                self.assertEqual(code, 2)
                self.assertEqual([row["case_id"] for row in review["rows"]], ["SYN-GOOD"])
                failed, = review["failures"]
                self.assertEqual((failed["source"], failed["sequence"]), ("envelope.json", 1))
                self.assertIn("重复键", failed["reason"])
                self.assertNotIn("case_id", failed)
                self.assertNotIn("internal-key", output)
                self.assertNotIn("SYN-ENVELOPE", output)

    def test_every_duplicate_source_and_path_is_protected_before_discarding_case(self):
        raw = sample("SYN-SOURCES", sources=[{"path": "safe-file"}]).replace(
            '"sources":[{"path":"safe-file"}]',
            r'"sources":[{"path":"first.dat","p\u0061th":"second.dat"}],'
            r'"sourc\u0065s":[{"path":"third.dat"}]')
        ambiguous = self.write("sources.json", raw)
        disputed = self.write("envelope.json", '{"cases":[' + raw + '],"cases":['
                               + sample("SYN-LATER", sources=[{"path": "fourth.dat"}]) + ']}')
        for path, arrays, names in (
            (ambiguous, False, {"first.dat", "second.dat", "third.dat"}),
            (disputed, True, {"first.dat", "second.dat", "third.dat", "fourth.dat"}),
        ):
            with self.subTest(source=path.name):
                protected = set()
                found, failures = collect_candidates([path], parse_case_doc, arrays=arrays, protected=protected)
                self.assertEqual(found, [])
                self.assertEqual(len(failures), 1)
                self.assertEqual(protected, {path, *(self.root / name for name in names)})
                self.assertNotIn("first.dat", failures[0]["reason"])

    def test_audit_output_cannot_overwrite_original_named_by_discarded_path(self):
        raw = sample("SYN-SOURCES", sources=[{"path": "safe-file"}]).replace(
            '"path":"safe-file"', '"path":"out/audit.json","path":"other.dat"')
        rejected = self.write("sources.json", raw)
        good = self.write("good.json", sample("SYN-GOOD"))
        original = self.write("out/audit.json", '{"original":"keep"}')
        code, _, messages = self.run_cli("audit", [rejected, good], original.parent)
        self.assertEqual(code, 2)
        self.assertIn("输出路径冲突", messages)
        self.assertEqual(original.read_bytes(), b'{"original":"keep"}')

    def test_same_named_inputs_keep_a_safe_file_number_and_record_position(self):
        bad = peddy(sample("SYN-DUP"), '"value":-1,"value":0')
        good = self.write("good.json", sample("SYN-GOOD"))
        cases = (
            ("audit", "input.json", bad, bad, "", ""),
            ("review", "input.json", bad, bad, "", ""),
            ("audit", "input.jsonl", "# 定位行\n" + bad, bad, ":2", ":1"),
            ("review", "input.jsonl", "# 定位行\n" + bad, bad, ":2", ":1"),
            ("review", "input.json", '{"cases":[],"cases":[' + bad + "]}",
             '{"cases":[' + bad + "]}", "", "#0"),
        )
        for index, (kind, filename, left, right, left_suffix, right_suffix) in enumerate(cases):
            with self.subTest(kind=kind, filename=filename, index=index):
                first = self.write(f"private-marker-a/{filename}", left)
                last = self.write(f"private-marker-b/{filename}", right)
                code, report, output = self.run_cli(kind, [first, good, last], self.root / f"same-{index}")
                self.assertEqual(code, 0 if kind == "audit" else 2)
                kept = report["rows"] if kind == "review" else [report]
                self.assertEqual([row["case_id"] for row in kept], ["SYN-GOOD"])
                self.assertEqual(kept[0]["input_sequence"], 2)
                failed = report["failures"]
                self.assertEqual([row["sequence"] for row in failed], [1, 3])
                self.assertEqual([row["source"] for row in failed],
                                 [f"{filename}（输入文件 1）{left_suffix}",
                                  f"{filename}（输入文件 3）{right_suffix}"])
                self.assertNotIn("private-marker", json.dumps(failed))
                skipped = [line for line in output.splitlines() if line.startswith("[跳过]")]
                self.assertNotIn("private-marker", "\n".join(skipped))

"""运行诊断的阶段、stderr 与兼容性回归。"""
import hashlib
import io
import json
import logging
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from mdca import cli, plugins, review


ROOT = Path(__file__).resolve().parent


class RunDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="mdca-diagnostics-", dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "reports"
        self.candidate = {
            "schema": "1.0", "case_id": "diagnostic-case", "source_type": "human",
            "params": {
                name: {"value": value, "unit": unit, "verified": True}
                for name, value, unit in (("Pcu", 10, "W"), ("Pfe", 5, "W"), ("Ta", 20, "C"))
            },
            "limits": {"Tw_max": 155, "temperature_type": "mean"},
        }
        self.path = self.root / "candidate.json"
        self.path.write_text(json.dumps(self.candidate), encoding="utf-8")

    def test_preflight_protects_failed_inputs_and_evidence(self):
        self.out.mkdir()
        for module, args, target in (
            (cli, ["audit"], "audit.json"),
            (cli, ["audit"], "ledger.jsonl"),
            (review, [], "review.json"),
            (review, ["--md", str(self.out / "evidence.txt")], "evidence.txt"),
        ):
            with self.subTest(target=target):
                destination = self.out / target
                destination.write_bytes(b"damaged input")
                self.path.write_text(json.dumps(self.candidate), encoding="utf-8")
                status, _, _ = self.invoke(module, [*args, str(self.path), str(destination)])
                self.assertEqual(status, 2)
                self.assertEqual(destination.read_bytes(), b"damaged input")
                doc = dict(self.candidate, sources=[{"path": "reports/" + target}])
                self.path.write_text(json.dumps(doc), encoding="utf-8")
                self.assertEqual(self.invoke(module, [*args, str(self.path)])[0], 2)
                self.assertEqual(destination.read_bytes(), b"damaged input")
                destination.unlink()
                self.assertEqual(self.invoke(module, [*args, str(self.path)])[0], 2)
                self.assertFalse(destination.exists())
                self.assertFalse(any(self.out.iterdir()))

    def test_bad_sources_block_only_affected_candidate(self):
        batch = self.root / "bad_sources.jsonl"
        variants = [[{"path": "."}], ["missing"], [{"path": ""}], [{"path": "bad" + chr(0) + "name"}]]
        docs = [dict(self.candidate, case_id=f"bad-{i}", sources=value) for i, value in enumerate(variants)]
        batch.write_text("\n".join(json.dumps(d) for d in docs + [self.candidate]), encoding="utf-8")
        for module, args in ((cli, ["audit"]), (review, [])):
            with self.subTest(command=module.__name__):
                status, _, _ = self.invoke(module, [*args, str(batch)])
                self.assertEqual(status, 0)
                if module is cli:
                    rows = json.loads((self.out / "audit.json").read_text(encoding="utf-8"))["reports"]
                    statuses = [r["audit"]["overall_status"] for r in rows]
                    self.assertTrue(all(any(i["code"] == "P1_source_hash" for i in r["validation"]["issues"])
                                        for r in rows[:-1]))
                else:
                    rows = json.loads((self.out / "review.json").read_text(encoding="utf-8"))["rows"]
                    statuses = [r["status"] for r in rows]
                    self.assertTrue(all("P1_source_hash" in r["block_codes"] for r in rows[:-1]))
                self.assertEqual(statuses, ["AUDIT_BLOCKED"] * len(docs) + ["AUDIT_PASS"])

    def test_nonfinite_json_records_and_invalid_utf8_are_isolated(self):
        path = self.root / "invalid.JSONL"
        good = json.dumps(self.candidate).encode()
        malformed = [good.replace(b'"value": 10', b'"value": ' + token)
                     for token in (b"NaN", b"1e999", b"-Infinity")]
        path.write_bytes(b"\n".join([good, *malformed, bytes([255]), good]))
        for module, args, expected in ((review, [], 2), (cli, ["audit"], 0)):
            with self.subTest(command=module.__name__):
                code, output, _ = self.invoke(module, [*args, str(path)])
                self.assertEqual(code, expected)
                for line in (2, 3, 4, 5):
                    self.assertIn(f"invalid.JSONL:{line}", output)
                if module is review:
                    report = json.loads((self.out / "review.json").read_text(encoding="utf-8"))
                    self.assertEqual([r["source"] for r in report["rows"]], ["invalid.JSONL:1", "invalid.JSONL:6"])
                else:
                    self.assertEqual(len((self.out / "ledger.jsonl").read_bytes().splitlines()), 2)

    def test_all_invalid_review_shows_bad_record(self):
        batch = self.root / "broken.jsonl"
        batch.write_text("{} bad\n", encoding="utf-8")
        status, output, _ = self.invoke(review, [str(batch)])
        self.assertEqual(status, 2)
        self.assertIn("broken.jsonl:1", output)
        self.assertIn("JSONL", output)
        self.assertFalse(self.out.exists())

    def invoke(self, module, argv, raises=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(module, "OUT_DIR", self.out), redirect_stdout(stdout), redirect_stderr(stderr):
            if raises is None:
                status = module.main(argv)
            else:
                with self.assertRaises(raises):
                    module.main(argv)
                status = None
        events = [json.loads(line.split(" ", 2)[2]) for line in stderr.getvalue().splitlines()]
        return status, stdout.getvalue(), events

    def event(self, events, name):
        return next(event for event in events if event["event"] == name)

    def ordered(self, events, *names):
        names_in_log = [event["event"] for event in events]
        positions = [names_in_log.index(name) for name in names]
        self.assertEqual(positions, sorted(positions))

    def test_normal_audit_and_repeat(self):
        for _ in range(2):
            status, stdout, events = self.invoke(cli, ["audit", str(self.path)])
            self.assertEqual(status, 0)
            self.assertNotIn('"event"', stdout)
            self.assertNotIn("case_start", [event["event"] for event in events])
            self.ordered(events, "run_start", "input_scan_start", "input_scan_end", "input_read_start",
                         "ledger_append_start", "ledger_append_end", "report_write_start",
                         "report_write_end", "run_end")
            self.assertEqual(sum(event["event"] == "run_start" for event in events), 1)
            root_id = self.event(events, "run_start")["run_id"]
            self.assertTrue(all(event["run_id"] == root_id for event in events))
            self.assertNotEqual(root_id, getattr(self, "previous_id", None))
            self.previous_id = root_id
            summary = self.event(events, "run_end")
            self.assertEqual(summary["counts"]["audited"], 1)
            self.assertEqual(summary["counts"]["published"], 1)
            self.assertEqual(summary["exit_code"], 0)
        data = json.loads((self.out / "audit.json").read_text(encoding="utf-8"))
        self.assertEqual(data["audit"]["overall_status"], "AUDIT_PASS")
        self.assertNotIn("run_id", data)

    def test_mixed_jsonl_reports_failed_line(self):
        mixed = self.root / "mixed.jsonl"
        secret = "private-payload"
        mixed.write_text(secret + "\n[]\n" + json.dumps(self.candidate) + "\n", encoding="utf-8-sig")
        for module, args, expected in ((cli, ["audit", str(mixed)], 0), (review, [str(mixed)], 2)):
            with self.subTest(module=module.__name__):
                status, _, events = self.invoke(module, args)
                self.assertEqual(status, expected)
                summary = self.event(events, "run_end")
                self.assertEqual(summary["counts"]["loaded"], 1)
                self.assertEqual(summary["counts"]["failed"], 2)
                self.assertEqual(summary["outcome"], "partial")
                self.assertEqual(self.event(events, "input_record_failed")["source"], "mixed.jsonl:1")
                self.assertNotIn(secret, str(events))

    def test_missing_target_empty_directory_and_zero_records(self):
        missing = self.root / "missing"
        empty = self.root / "empty"
        empty.mkdir()
        status, _, events = self.invoke(cli, ["audit", str(missing), str(empty)])
        self.assertEqual(status, 2)
        self.ordered(events, "input_path_missing", "input_directory_empty", "input_scan_end", "zero_results", "run_end")
        self.assertEqual(self.event(events, "run_end")["counts"]["scanned_files"], 0)
        empty_file = empty / "empty.jsonl"
        empty_file.write_text("\n", encoding="utf-8")
        bad_file = empty / "bad.jsonl"
        bad_file.write_text("broken\n[]\n", encoding="utf-8")
        self.out.mkdir()
        saved = [self.out / name for name in ("audit.json", "review.json", cli.LEDGER_NAME)]
        for path in saved:
            path.write_bytes(b"previous")
        for target in (empty_file, bad_file, empty):
            for module, args in ((cli, ["audit", str(target)]), (review, [str(target)])):
                with self.subTest(command=module.__name__, target=target.name):
                    status, _, events = self.invoke(module, args)
                    self.assertEqual(status, 2)
                    self.ordered(events, "zero_results", "run_end")
                    self.assertFalse(any(e["event"] in ("ledger_append_start", "report_write_start") for e in events))
                    self.assertTrue(all(path.read_bytes() == b"previous" for path in saved))


    def test_plugin_load_failure_keeps_original_result(self):
        with patch.dict(plugins._LOADED, clear=True):
            with patch.object(plugins.importlib, "import_module", side_effect=ImportError("secret-import")):
                status, _, events = self.invoke(cli, ["audit", str(self.path), "--plugins", "thermal"])
        self.assertEqual(status, 0)
        self.ordered(events, "plugin_selected", "plugin_start", "plugin_failed", "run_end")
        self.assertEqual(self.event(events, "plugin_failed")["failure_kind"], "import")
        self.assertNotIn("secret-import", str(events))
        report = json.loads((self.out / "audit.json").read_text(encoding="utf-8"))
        self.assertEqual(report["audit"]["overall_status"], "SOLVER_UNKNOWN")

    def test_report_directory_and_injected_write_failure(self):
        self.out.mkdir()
        (self.out / "audit.json").mkdir()
        ledger = self.out / cli.LEDGER_NAME
        ledger.write_bytes(b"previous ledger\n")
        status, _, events = self.invoke(cli, ["audit", str(self.path)])
        self.assertEqual(status, 2)
        self.ordered(events, "output_path_conflict", "run_end")
        self.assertNotIn("ledger_append_start", [e["event"] for e in events])
        self.assertEqual(ledger.read_bytes(), b"previous ledger\n")
        with patch("mdca.case_io.os.fsync", side_effect=PermissionError("secret-write")):
            _, _, events = self.invoke(review, [str(self.path)], raises=PermissionError)
        self.ordered(events, "report_write_start", "report_write_failed", "run_end")
        self.assertEqual(self.event(events, "report_write_failed")["exception_type"], "PermissionError")
        self.assertNotIn("secret-write", str(events))


    def test_injected_ledger_and_source_failures(self):
        with patch.object(cli.Ledger, "append", side_effect=PermissionError("secret-ledger")):
            _, _, events = self.invoke(cli, ["audit", str(self.path)], raises=PermissionError)
        self.ordered(events, "ledger_append_start", "ledger_append_failed", "run_end")
        self.assertNotIn("report_write_start", [event["event"] for event in events])
        self.candidate["sources"] = [{"path": "evidence.txt", "sha256": "a" * 64}]
        self.path.write_text(json.dumps(self.candidate), encoding="utf-8")
        with patch.object(cli, "check_sources", side_effect=OSError("secret-source")):
            _, _, events = self.invoke(cli, ["audit", str(self.path)], raises=OSError)
        self.ordered(events, "source_check_start", "source_check_failed", "run_end")
        self.assertNotIn("secret-source", str(events))

    def test_review_checks_markdown_before_json_publish(self):
        self.out.mkdir()
        json_path = self.out / "review.json"
        json_path.write_bytes(b"previous report")
        folder = self.root / "directory.md"
        folder.mkdir()
        parent_file = self.root / "parent.txt"
        parent_file.touch()
        for md_path in (folder, parent_file / "nested" / "report.md", json_path,
                        self.out / "review.json" / "nested.md"):
            with self.subTest(path=md_path):
                status, _, events = self.invoke(review, [str(self.path), "--md", str(md_path)])
                self.assertEqual(status, 2)
                self.assertEqual(json_path.read_bytes(), b"previous report")
                self.ordered(events, "output_path_conflict", "run_end")
                self.assertNotIn("report_write_start", [e["event"] for e in events])

    def test_staging_failure_preserves_reports(self):
        self.out.mkdir()
        for name in ("review.json", "audit.json", "report.md"):
            (self.out / name).write_bytes(b"old report")
        with patch("mdca.case_io.os.fsync", side_effect=[None, OSError("disk full")]):
            _, _, events = self.invoke(review, [str(self.path), "--md", str(self.out / "report.md")],
                                       raises=OSError)
        self.assertEqual(self.event(events, "run_end")["counts"]["published"], 0)
        self.assertEqual(self.event(events, "report_write_failed")["format"], "markdown")
        with patch.object(Path, "replace", side_effect=PermissionError("locked")):
            _, _, events = self.invoke(cli, ["audit", str(self.path)], raises=PermissionError)
        self.assertEqual(self.event(events, "run_end")["counts"]["published"], 0)
        for name in ("review.json", "audit.json", "report.md"):
            self.assertEqual((self.out / name).read_bytes(), b"old report")
        self.assertFalse(list(self.root.rglob(".mdca-*.tmp")))

    def test_review_detects_partial_publication_on_actual_error(self):
        md_path = self.root / "report.md"
        md_path.write_bytes(b"old markdown")
        replace = Path.replace

        def publish(path, target):
            if target == md_path:
                raise PermissionError("injected-markdown")
            return replace(path, target)

        with patch.object(Path, "replace", publish):
            _, _, events = self.invoke(review, [str(self.path), "--md", str(md_path)], raises=PermissionError)
        writes = [event for event in events if event["event"].startswith("report_publish_")]
        self.assertEqual([(event["event"], event["format"]) for event in writes], [
            ("report_publish_start", "json"), ("report_publish_end", "json"),
            ("report_publish_start", "markdown"), ("report_publish_failed", "markdown"),
        ])
        self.assertEqual(md_path.read_bytes(), b"old markdown")
        self.assertFalse(list(self.root.rglob(".mdca-*.tmp")))
        summary = self.event(events, "run_end")
        self.assertEqual(summary["outcome"], "partial")
        self.assertEqual(summary["counts"]["published"], 1)
        data = json.loads((self.out / "review.json").read_text(encoding="utf-8"))
        self.assertEqual(data["rows"][0]["case_id"], "diagnostic-case")
        self.assertNotIn("run_id", data)


    def test_input_file_error_and_config_error(self):
        target = self.root / "unreadable.jsonl"
        target.touch()
        open_path = Path.open

        def read(path, *args, **kwargs):
            if path == target:
                raise OSError("secret-input")
            return open_path(path, *args, **kwargs)

        with patch.object(Path, "open", read):
            status, _, events = self.invoke(review, [str(target), str(self.path)])
        self.assertEqual(status, 2)
        self.ordered(events, "input_read_start", "input_read_failed", "input_file_failed", "report_write_end", "run_end")
        self.assertEqual(self.event(events, "run_end")["counts"]["file_failures"], 1)
        self.assertNotIn("secret-input", str(events))
        with patch.object(review, "load_config", side_effect=OSError("secret-config")):
            status, _, events = self.invoke(review, [str(self.path)])
        self.assertEqual(status, 2)
        self.ordered(events, "config_read_start", "config_read_failed", "run_end")
        self.assertEqual(self.event(events, "run_end")["last_failure"], "config_read")
        self.assertNotIn("secret-config", str(events))

    def test_bad_plugin_option_and_business_block(self):
        status, _, events = self.invoke(cli, ["audit", str(self.path), "--plugins"])
        self.assertEqual(status, 2)
        self.ordered(events, "run_start", "plugin_request_invalid", "run_end")
        self.candidate["params"].pop("Pcu")
        self.path.write_text(json.dumps(self.candidate), encoding="utf-8")
        status, _, events = self.invoke(cli, ["audit", str(self.path)])
        self.assertEqual(status, 0)
        summary = self.event(events, "run_end")
        self.assertEqual(summary["counts"]["blocked"], 1)
        self.assertEqual(summary["counts"]["failed"], 0)
        self.assertEqual(summary["outcome"], "complete")

    def test_relative_source_in_subdirectory_and_wrappers(self):
        directory = self.root / "nested"
        directory.mkdir()
        data = b"independent evidence"
        (directory / "evidence.txt").write_bytes(data)
        self.candidate["sources"] = [{"path": "evidence.txt", "sha256": hashlib.sha256(data).hexdigest()}]
        for name, raw in (("case.json", self.candidate), ("case.jsonl", self.candidate),
                          ("array.json", [self.candidate]), ("wrapped.json", {"cases": [self.candidate]})):
            path = directory / name
            path.write_text(json.dumps(raw), encoding="utf-8-sig")
            modes = [(review, [str(path)], "review.json")]
            if name.startswith("case."):
                modes.append((cli, ["audit", str(path)], "audit.json"))
            for module, args, report_name in modes:
                with self.subTest(command=module.__name__, name=name):
                    status, _, events = self.invoke(module, args)
                    self.assertEqual(status, 0)
                    self.assertNotIn("source_check_rejected", [e["event"] for e in events])
                    report = json.loads((self.out / report_name).read_text(encoding="utf-8"))
                    actual = report["rows"][0]["status"] if module is review else report["audit"]["overall_status"]
                    self.assertEqual(actual, "AUDIT_PASS")

    def test_plugin_events_identify_second_case_in_batch(self):
        first = self.candidate
        second = dict(first, case_id="second-case")
        path = self.root / "pair.jsonl"
        path.write_text(json.dumps(first) + "\n" + json.dumps(second) + "\n", encoding="utf-8")
        array = self.root / "pair.json"
        array.write_text(json.dumps([first, second]), encoding="utf-8")

        def invoke(case, opts):
            if case.case_id == second["case_id"]:
                raise RuntimeError("secret-plugin-argument")
            return {"ok": True, "issues": [], "answer": {}}

        from types import SimpleNamespace
        for module, args, filename, position, values in (
            (cli, ["audit", str(path), "--plugins", "scaling"], "pair.jsonl", "line", [1, 1, 2, 2]),
            (review, [str(array), "--plugins", "scaling"], "pair.json", "index", [0, 0, 1, 1]),
        ):
            with self.subTest(command=module.__name__):
                with patch.dict(plugins._LOADED, {"scaling": SimpleNamespace(run=invoke)}):
                    status, _, events = self.invoke(module, args)
                self.assertEqual(status, 0)
                phases = [e for e in events if e["event"] in ("plugin_start", "plugin_end", "plugin_failed")]
                self.assertEqual([e["event"] for e in phases],
                                 ["plugin_start", "plugin_end", "plugin_start", "plugin_failed"])
                self.assertEqual([e["case_id"] for e in phases], ["diagnostic-case"] * 2 + ["second-case"] * 2)
                self.assertEqual([e["source_file"] for e in phases], [filename] * 4)
                self.assertEqual([e[position] for e in phases], values)
                self.assertNotIn("secret-plugin-argument", str(events))

    def test_api_does_not_configure_logging(self):
        handlers = list(logging.getLogger().handlers)
        stream = io.StringIO()
        case = cli.parse_case_doc(self.candidate, "candidate.json")
        with redirect_stderr(stream):
            result = cli.audit(case, plugins=())
        self.assertEqual(result["audit"]["overall_status"], "AUDIT_PASS")
        self.assertEqual(stream.getvalue(), "")
        self.assertEqual(logging.getLogger().handlers, handlers)


if __name__ == "__main__":
    unittest.main()

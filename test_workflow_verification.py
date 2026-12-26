"""P4.4 单命令合成验收的产物、退出码和负向门禁。"""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import verify_gui
from verify_workflow import _em_cases, _fixed_inputs, _stage, _track, main
from mdca.em_verification import run_em_verification
from mdca.verification import build_report
from mdca.workflow_verification import verdict, write_json
from verification_cases import cases


_PASS_CASES = [verdict("synthetic", {"ok": True}, {"ok": True})]


class BrowserDiscoveryTests(unittest.TestCase):
    def test_windows_search_skips_script_and_still_finds_path_executable(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            script, binary = root / "chrome.py", root / "chrome.exe"
            script.touch()
            binary.touch()
            # 同一短名称在 Windows 可能先匹配到脚本。仅查找，不启动。
            def lookup(name):
                return {"chrome": str(script), "chrome.exe": str(binary)}.get(name)

            with patch.object(verify_gui.sys, "platform", "win32"), \
                    patch.dict(verify_gui.os.environ, {}, clear=True), \
                    patch.object(verify_gui.shutil, "which", side_effect=lookup):
                self.assertEqual(verify_gui._browser(None), str(binary.resolve()))
                self.assertEqual(verify_gui._browser(binary), str(binary.resolve()))
                with self.assertRaises(FileNotFoundError):
                    verify_gui._browser(root / "unavailable.exe")

    def test_windows_fallback_and_posix_extensionless_name(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "chrome.exe.py"
            script.touch()
            edge = root / "Microsoft/Edge/Application/msedge.exe"
            edge.parent.mkdir(parents=True)
            edge.touch()
            with patch.object(verify_gui.sys, "platform", "win32"), \
                    patch.dict(verify_gui.os.environ, {"PROGRAMFILES": tmp}, clear=True), \
                    patch.object(verify_gui.shutil, "which", return_value=str(script)):
                self.assertEqual(verify_gui._browser(None), str(edge.resolve()))
            chromium = root / "chromium"
            chromium.touch()
            with patch.object(verify_gui.sys, "platform", "linux"), \
                    patch.object(verify_gui.shutil, "which",
                                 side_effect=lambda name: str(chromium) if name == "chromium" else None):
                self.assertEqual(verify_gui._browser(None), str(chromium.resolve()))


class GuiMarkerTests(unittest.TestCase):
    private = "SYN-DO-NOT-PRINT"

    def run_browser(self, html, *, code=0, error=None, expected=None):
        output = io.StringIO()
        proc = subprocess.CompletedProcess([], code, stdout=html, stderr=self.private.encode())
        with redirect_stdout(output), redirect_stderr(output), \
                patch.object(verify_gui.subprocess, "run", return_value=proc, side_effect=error) as run:
            if expected:
                with self.assertRaises(RuntimeError) as caught:
                    verify_gui._run(self.private, self.private, Path(self.private), "合成场景")
                self.assertIsNone(caught.exception.__context__)
                message = str(caught.exception)
                self.assertIn(expected, message)
                self.assertNotIn("通过", message)
                self.assertEqual("", output.getvalue())
            else:
                verify_gui._run(self.private, self.private, Path(self.private), "合成场景")
                message = output.getvalue()
                self.assertIn("合成场景 通过", message)
        run.assert_called_once()
        self.assertEqual(65, run.call_args.kwargs["timeout"])
        args = run.call_args.args[0]
        self.assertIn("--dump-dom", args)
        self.assertFalse(any(arg.startswith("--virtual-time-budget") for arg in args))
        self.assertRegex(message, r"耗时=[0-9]+ms")
        self.assertNotIn(self.private, message)
        return message

    def test_instrument_delays_load_until_the_scenario_finishes(self):
        page = "<html><body>测试</body></html>"
        action = "await readFixture();"
        html = verify_gui._instrument(page, action).decode("utf-8")
        self.assertEqual(1, html.count(action))
        self.assertLess(html.index("pending.open()"), html.index(action))
        for marker in ("dataset.p40='pass'", "dataset.p40='fail'"):
            self.assertLess(html.index(action), html.index(marker))
            self.assertLess(html.index(marker), html.index("pending.close()"))
        self.assertNotIn("data-p40=", html)
        self.assertEqual("marker_missing", verify_gui._page_result(html.encode())[0])

    def test_pass_requires_real_body_not_script_comment_or_text(self):
        fake = b"""<script>const sample='<body data-p40="pass">'</script>"""
        head = b"<!DOCTYPE html><html><head>" + fake + b"</head>"
        self.run_browser(head + b'<body title="a > b" data-p40="pass"></body></html>')
        for body in (b"", fake, b"<!-- <body data-p40=\"pass\"> -->",
                     b'<p data-p40="pass"></p>', b'&lt;body data-p40="pass"&gt;'):
            self.run_browser(head + b"<body>" + body + b"</body></html>", expected="marker_missing")
        message = self.run_browser(head + b'<body data-p40="fail-examples"></body></html>',
                                   expected="scenario_failed")
        self.assertIn("位置=examples", message)

    def test_duplicate_nested_invalid_and_incomplete_dom(self):
        good = b'<body data-p40="pass"></body>'
        for bad in (good + good, b'<body DATA-P40="pass" data-p40="fail"></body>',
                    b'<body data-p40="pass"/>', b'<body data-p40="pass">',
                    b"<html>" + good, b"<html><head>" + good + b"</head></html>",
                    b"<template>" + good + b"</template>", b"<body>" + good + b"</body>",
                    b'<body data-p40="SYN-DO-NOT-PRINT"></body>', b"<body data-p40></body>",
                    b"\xff" + good):
            self.run_browser(bad, expected="marker_invalid")

    def test_script_enabled_head_does_not_let_embedded_markup_hide_the_real_body(self):
        prefix = b'<html><head><noscript></head><body data-p40="pass"><script></noscript></head>'
        suffix = b'<script>0</script></body></html>'
        self.run_browser(prefix + b'<body data-p40="fail">' + suffix, expected="scenario_failed")
        self.run_browser(prefix + b'<body>' + suffix, expected="marker_missing")
        for bad in (b'<html><head><template></head><body data-p40="pass"></body></html>',
                    b'<html><head><script><!--<script></script>--></head><body data-p40="pass">'
                    b'<style></script></head><body data-p40="fail"><style>0</style></body></html>'):
            self.run_browser(bad, expected="marker_invalid")

    def test_last_progress_is_distinct_from_wait_limit_and_scenario_failure(self):
        wait = b'<body data-p40-phase="wait" data-p40-seq="7" data-p40-site="batch-ready"></body>'
        message = self.run_browser(wait, expected="marker_missing")
        self.assertIn("阶段=wait 步骤=7 位置=batch-ready", message)
        self.assertNotIn("wait_limit", message)
        self.run_browser(b'<body data-p40-phase="wait-limit" data-p40="fail"></body>',
                         expected="wait_limit")
        message = self.run_browser(b'<body data-p40="fail-C2a"></body>', expected="scenario_failed")
        self.assertIn("位置=C2a", message)
        self.run_browser(b'<body data-p40="fail-SYN-DO-NOT-PRINT" data-p40-phase="SYN-DO-NOT-PRINT" '
                         b'data-p40-seq="SYN-DO-NOT-PRINT" data-p40-site="SYN-DO-NOT-PRINT"></body>',
                         expected="scenario_failed")

    def test_browser_failure_takes_precedence_without_reprinting_process_data(self):
        good = b'<body data-p40="pass">SYN-DO-NOT-PRINT</body>'
        message = self.run_browser(good, code=9, expected="nonzero_exit")
        self.assertIn("退出码=9", message)
        self.assertNotIn("pass", message)
        self.run_browser(good, error=OSError(self.private), expected="launch_failed")
        self.run_browser(good, error=subprocess.TimeoutExpired(self.private, 65, output=good),
                         expected="process_timeout")


class WorkflowVerificationTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def run_workflow(self, name, *arguments):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = main(["--out-dir", str(self.root / name), *arguments])
        return code

    def test_real_workflow_explicit_baseline_and_immutable_output(self):
        path = self.root / "baseline.json"
        write_json(path, build_report(cases()))
        pristine = path.read_bytes()
        self.assertEqual(self.run_workflow("run", "--baseline", str(path)), 0)
        self.assertEqual(path.read_bytes(), pristine)
        out = self.root / "run"
        workflow = out / "workflow.json"
        initial = workflow.read_bytes()
        report = json.loads(initial)
        tracks = report["tracks"]
        self.assertEqual(report["status"], "passed")
        self.assertEqual(tracks["fixed_inputs"]["baseline_mode"], "explicit_baseline")
        self.assertEqual(tracks["fixed_inputs"]["baseline_summary"]["compared"], 36)
        self.assertEqual(len(tracks["fixed_inputs"]["cases"]), 36)
        self.assertEqual(tracks["gui"]["status"], "not_run")
        self.assertEqual(len(tracks["gui"]["cases"]), 4)
        em = tracks["em_verification"]
        self.assertEqual(em["status"], "passed")
        self.assertEqual(len(em["cases"]), 26)
        by_id = {row["id"]: row for row in em["cases"]}
        self.assertEqual(by_id["EM-compare-last-digit-voltage"]["actual"]["condition_values"]["U_bus"],
                         {"before": "48.000", "after": "48.00000000000000001"})
        self.assertEqual(by_id["EM-compare-same-torque"]["actual"]["metrics"]["I_rms"]["delta_unit"], "A")
        self.assertEqual(by_id["EM-compare-same-current-deltas"]["actual"]["metrics"]["cogging_torque_ripple"]
                         ["delta_unit"], "N·m")
        self.assertTrue(all(row["status"] == "not_run" for row in tracks["gui"]["cases"]))
        self.assertEqual(report["failures"], [])
        self.assertTrue((out / "kernel" / "report.json").is_file())
        self.assertTrue((out / "packets" / "T04-repair.json").is_file())
        self.assertTrue(any((out / "archives" / "revisions").rglob("audit-loop.json")))
        mixed = tracks["mixed_changes"]["cases"][0]
        self.assertEqual(mixed["actual"]["classification"], "multifactor")
        self.assertEqual(mixed["build_mode"], "synthetic_build_identity")
        negative = {row["id"]: row for row in tracks["negative_controls"]["cases"]}
        self.assertTrue(negative["T04-anomaly-to-unreviewed"]["actual"]["coverage_location"])
        self.assertTrue(negative["T04-tampered-expectation"]["actual"]["location"])
        self.assertEqual(self.run_workflow("run"), 2)
        self.assertEqual(workflow.read_bytes(), initial)

    def test_required_browser_failure_affects_exit_and_other_suites_run(self):
        class Kernel:
            def __call__(self, arguments):
                out = Path(arguments[1])
                out.mkdir()
                write_json(out / "report.json", {"cases": [], "baseline": None})
                return 0

        calls = []

        def gui_script(command, **options):
            self.assertEqual(options["env"]["PYTHONIOENCODING"], "utf-8")
            calls.append(command)
            return subprocess.CompletedProcess(command, [0, 0, 0, 1][len(calls) - 1], stdout="合成日志\n".encode())

        with patch("verify_workflow.verify_kernel", new=Kernel()), \
                patch("verify_workflow.kernel_cases", side_effect=lambda _: deepcopy(_PASS_CASES)), \
                patch("verify_workflow.fixed_kernel", return_value=_PASS_CASES), \
                patch("verify_workflow.mixed_changes", return_value=_PASS_CASES), \
                patch("verify_workflow.negative_controls", return_value=_PASS_CASES), \
                patch("verify_workflow.subprocess.run", side_effect=gui_script):
            self.assertEqual(self.run_workflow("failed", "--with-gui", "--browser", "browser.exe"), 1)
        report = json.loads((self.root / "failed" / "workflow.json").read_bytes())
        self.assertEqual(report["tracks"]["fixed_inputs"]["baseline_mode"], "fixed_expectations")
        self.assertEqual([Path(command[2]).name for command in calls],
                         ["verify_gui.py", "verify_design_gui.py", "verify_revision_gui.py", "verify_em_gui.py"])
        self.assertTrue(all(command[-2] == "--browser" for command in calls))
        self.assertEqual(report["failures"][0]["stage"], "gui")
        self.assertEqual(report["failures"][0]["id"], "verify_em_gui")
        self.assertEqual(report["tracks"]["em_verification"]["status"], "passed")
        log = self.root / "failed" / "gui" / "verify_em_gui.log"
        self.assertEqual(log.read_text(encoding="utf-8"), "合成日志\n")

    def test_absent_explicit_baseline_cannot_create_output(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            main(["--out-dir", str(self.root / "absent"), "--baseline", str(self.root / "missing.json")])
        self.assertEqual(error.exception.code, 2)
        self.assertFalse((self.root / "absent").exists())

    def test_explicit_bad_baseline_does_not_suppress_failure_report(self):
        baseline = self.root / "invalid.json"
        baseline.write_text("{}", encoding="utf-8")
        with patch("verify_workflow.fixed_kernel", return_value=_PASS_CASES), \
                patch("verify_workflow.mixed_changes", return_value=_PASS_CASES), \
                patch("verify_workflow.negative_controls", return_value=_PASS_CASES):
            self.assertEqual(self.run_workflow("invalid", "--baseline", str(baseline)), 1)
        self.assertEqual(baseline.read_text(encoding="utf-8"), "{}")
        report = json.loads((self.root / "invalid" / "workflow.json").read_bytes())
        failure = report["failures"][0]
        self.assertEqual((failure["stage"], failure["id"]), ("fixed_inputs", "baseline"))
        self.assertFalse(failure["actual"]["ok"])
        self.assertEqual(failure["actual"]["error"]["stage"], "baseline")

    def test_failed_renderer_retains_json_and_returns_two(self):
        fake_kernel = ({"status": "passed", "cases": []}, {}, 0)
        with patch("verify_workflow._fixed_inputs", return_value=fake_kernel), \
                patch("verify_workflow.fixed_kernel", return_value=_PASS_CASES), \
                patch("verify_workflow.mixed_changes", return_value=_PASS_CASES), \
                patch("verify_workflow.negative_controls", return_value=_PASS_CASES), \
                patch("workflow_view.render_html", side_effect=ValueError("synthetic render failure")):
            self.assertEqual(self.run_workflow("render-failure"), 2)
        result = self.root / "render-failure"
        report = json.loads((result / "workflow.json").read_bytes())
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["failures"][0]["stage"], "render")
        self.assertFalse((result / "index.html").exists())

    def test_fixed_input_exception_preserves_safe_context_in_failures(self):
        private = "C:/synthetic/private/input.json"

        def kernel_runner(arguments):
            out = Path(arguments[1])
            out.mkdir()
            rows = [
                {"id": "T01", "outcome": "error", "expected": {"status": "PASS"}, "actual": None,
                 "differences": [], "error": {"stage": "parse", "type": "OSError", "message": private}},
                {"id": "T02", "outcome": "error", "expected": {"status": "PASS"}, "actual": None,
                 "differences": [], "error": {"stage": private, "type": private, "message": private}},
            ]
            write_json(out / "report.json", {"cases": rows, "baseline": None})
            return 1

        with patch("verify_workflow.verify_kernel", side_effect=kernel_runner), \
                patch("verify_workflow.fixed_kernel", return_value=_PASS_CASES), \
                patch("verify_workflow.mixed_changes", return_value=_PASS_CASES), \
                patch("verify_workflow.negative_controls", return_value=_PASS_CASES):
            self.assertEqual(self.run_workflow("case-error"), 1)
        serialized = (self.root / "case-error" / "workflow.json").read_text(encoding="utf-8")
        self.assertNotIn(private, serialized)
        report = json.loads(serialized)
        first, second = report["failures"][:2]
        self.assertEqual(first, {"stage": "fixed_inputs", "id": "T01", "path": "/error", "expected": None,
                                 "actual": {"stage": "parse", "type": "OSError", "message": "输入解析失败"}})
        self.assertEqual((second["path"], second["actual"]["stage"], second["actual"]["type"]),
                         ("/error", "run", "UnknownError"))
        self.assertEqual(report["tracks"]["fixed_inputs"]["cases"][0]["error"], first["actual"])

    def test_empty_required_stage_and_bad_electromagnetic_inventory_cannot_pass(self):
        self.assertEqual(_track([])["cases"][0]["id"], "empty_suite")
        self.assertEqual(_track([])["status"], "failed")
        good = run_em_verification()
        mutations = {
            "empty": [], "missing": good[:-1], "duplicate": [*good, good[0]],
            "substituted": [{**good[0], "id": "unknown"}, *good[1:]],
            "non_list": {"cases": good},
        }
        for label, rows in mutations.items():
            with self.subTest(label=label), patch("verify_workflow.run_em_verification", return_value=rows):
                result = _stage(_em_cases)
                self.assertEqual(result["status"], "failed")
                self.assertEqual([row["id"] for row in result["cases"] if row["status"] == "failed"], ["em_inventory"])
        with patch("verify_workflow.run_em_verification", return_value=list(reversed(good))):
            self.assertEqual(_stage(_em_cases)["status"], "passed")

    def test_tampered_electromagnetic_verdict_and_malformed_row_are_reported(self):
        good = run_em_verification()
        corrupt = deepcopy(good)
        corrupt[0]["actual"]["sha256"] = "0" * 64
        corrupt[1]["actual"] = {}
        with patch("verify_workflow.run_em_verification", return_value=corrupt):
            track = _stage(_em_cases)
        failed = {row["id"]: row for row in track["cases"] if row["status"] == "failed"}
        self.assertEqual(set(failed), {good[0]["id"], good[1]["id"]})
        self.assertEqual({diff["path"] for diff in failed[good[0]["id"]]["changes"]},
                         {"/actual/sha256", "/reported_case"})
        self.assertEqual(failed[good[1]["id"]]["changes"][0]["path"], "/actual/case_contract")
        self.assertEqual(track["status"], "failed")

    def test_electromagnetic_runner_exception_does_not_hide_other_stages(self):
        positive = ({"status": "passed", "cases": _PASS_CASES}, {}, 0)
        with patch("verify_workflow._fixed_inputs", return_value=positive), \
                patch("verify_workflow.fixed_kernel", return_value=_PASS_CASES), \
                patch("verify_workflow.mixed_changes", return_value=_PASS_CASES), \
                patch("verify_workflow.negative_controls", return_value=_PASS_CASES) as negative, \
                patch("verify_workflow.run_em_verification", side_effect=RuntimeError("C:/synthetic/private.csv")):
            self.assertEqual(self.run_workflow("em-crash"), 1)
        negative.assert_called_once()
        payload = (self.root / "em-crash" / "workflow.json").read_text(encoding="utf-8")
        self.assertNotIn("private.csv", payload)
        report = json.loads(payload)
        self.assertEqual(report["tracks"]["em_verification"]["status"], "failed")
        self.assertEqual(report["tracks"]["negative_controls"]["status"], "passed")
        self.assertEqual(report["tracks"]["gui"]["status"], "not_run")
        self.assertEqual(report["failures"][0]["stage"], "em_verification")
        self.assertEqual(report["failures"][0]["id"], "stage_error")
        self.assert_em_error("em-crash", "stage_error", "em_verification", "电磁验收轨道执行失败")

    def test_kernel_exit_and_missing_explicit_baseline_cannot_be_hidden(self):
        def runner(arguments):
            output = Path(arguments[1])
            output.mkdir()
            write_json(output / "report.json", {"cases": [], "baseline": None})
            return int("--baseline" not in arguments)

        for configured, failed_case in ((False, "kernel_runner"), (True, "baseline")):
            out = self.root / str(configured)
            out.mkdir()
            baseline = self.root / "baseline.json" if configured else None
            with patch("verify_workflow.verify_kernel", side_effect=runner), \
                    patch("verify_workflow.kernel_cases", side_effect=lambda _: deepcopy(_PASS_CASES)):
                track, _, _ = _fixed_inputs(out, baseline)
            self.assertEqual(track["status"], "failed")
            self.assertEqual([row["id"] for row in track["cases"] if row["status"] == "failed"], [failed_case])

    def assert_em_error(self, output, label, stage, message):
        root = self.root / output
        payload = (root / "workflow.json").read_text(encoding="utf-8")
        html = (root / "index.html").read_text(encoding="utf-8")
        for source in (payload, html):
            self.assertNotIn("SYN-PRIVATE", source)
            self.assertNotIn("private.csv", source)
        expected = {"stage": stage, "type": "RuntimeError", "message": message}
        report = json.loads(payload)
        row = next(case for case in report["tracks"]["em_verification"]["cases"] if case["id"] == label)
        self.assertEqual(row["error"], expected)
        self.assertEqual(row["actual"]["error"], expected)
        self.assertEqual(next(change["after"] for change in row["changes"] if change["path"] == "/actual/error"),
                         expected)
        errors = {failure["path"]: failure["actual"] for failure in report["failures"]
                  if failure["stage"] == "em_verification" and failure["id"] == label}
        self.assertEqual(errors["/error"], expected)
        self.assertEqual(errors["/actual/error"], expected)
        self.assertIn(message, html)
        self.assertIn(stage, html)
        self.assertIn("RuntimeError", html)
        self.assertNotIn("无法生成或写入验收报告", html)

    def test_single_and_comparison_runtime_errors_have_consistent_safe_diagnostics(self):
        for producer, label, stage, message in (
            ("review_em_request", "EM-single-native-evidence", "em_single", "电磁单表核对执行失败"),
            ("compare_em_request", "EM-compare-same-current-deltas", "em_compare", "电磁两表对照执行失败"),
        ):
            with self.subTest(stage=stage):
                positive = ({"status": "passed", "cases": _PASS_CASES}, {}, 0)
                with patch("verify_workflow._fixed_inputs", return_value=positive), \
                        patch("verify_workflow.fixed_kernel", return_value=_PASS_CASES), \
                        patch("verify_workflow.mixed_changes", return_value=_PASS_CASES), \
                        patch("verify_workflow.negative_controls", return_value=_PASS_CASES), \
                        patch("mdca.em_verification." + producer, side_effect=RuntimeError("SYN-PRIVATE")):
                    self.assertEqual(self.run_workflow(stage), 1)
                self.assert_em_error(stage, label, stage, message)

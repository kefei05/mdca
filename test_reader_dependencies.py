"""在新解释器核对读档、分级与实际审计入口的导入边界。"""

from pathlib import Path
import json
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent
import unittest

from test_thermal_receipt import _audit, _box_document, _document, _rotor_document


_ROOT = Path(__file__).resolve().parent
_INVERTER_GUARD = """
import sys
from importlib.abc import MetaPathFinder

class RejectInverter(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in ("mdca.inverter", "inverter"):
            raise AssertionError(f"读档路径载入 {fullname}")

sys.meta_path.insert(0, RejectInverter())
"""


class ReaderDependenciesTest(unittest.TestCase):
    def _run(self, script, *args, reports=None):
        done = subprocess.run([sys.executable, "-B", "-E", "-S", "-X", "utf8", "-c", script, *args],
                              cwd=_ROOT, input=json.dumps(reports, allow_nan=False), capture_output=True,
                              encoding="utf-8", timeout=40)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout

    def test_reader_modules_import_without_loading_inverter(self):
        self._run(_INVERTER_GUARD + dedent("""
            from mdca import audit_core, audit_result, cli, engineering_display, grading, locate, query_bundle, replay
            assert 'mdca.inverter' not in sys.modules
        """))

    def test_archive_explanation_and_healthy_thermal_grading_do_not_run_engines(self):
        legacy_rotor = _rotor_document()
        legacy_rotor["params"]["alpha"]["value"] = -0.002
        reports = [_audit(document) for document in (_document(), _box_document(), _rotor_document(), legacy_rotor)]
        self._run(_INVERTER_GUARD + dedent("""
            import json
            from unittest.mock import patch
            from mdca import audit_core, thermal
            from mdca.audit_result import read_audit_cases
            from mdca.grading import grade, thermal_receipt_conflict
            from mdca.locate import explain, locate
            from mdca.query_bundle import build_query_bundle
            from mdca.thermal_receipt import thermal_receipt_warning

            def forbidden(*args, **kwargs):
                raise AssertionError("读档重新运行了审计或求解")

            reports = json.load(sys.stdin)
            with patch.object(audit_core, "audit", forbidden), patch.multiple(
                    thermal, solve_point=forbidden, solve_three=forbidden, solve_box=forbidden):
                sources = ("point_equilibrium", "box_equilibrium", "point_equilibrium", "three_node_solver")
                for report, source in zip(reports, sources):
                    saved = json.dumps(report, allow_nan=False)
                    entry, = read_audit_cases(report)
                    assert locate(entry)["case_id"] == report["case_id"]
                    assert explain(entry, "I1_thermal_kcl")["check"]["executed"] is True
                    assert build_query_bundle(report)["cases"][0]["report"] == report
                    assert thermal_receipt_conflict(report) is None
                    assert thermal_receipt_warning(report) is None
                    assert grade(report)["features"]["margin_source"] == source
                    assert json.dumps(report, allow_nan=False) == saved
                reports[-1]["model"]["Tr_max_source"] = "params.Tr_max"
                assert thermal_receipt_warning(reports[-1]) == "invalid_thermal_equilibrium"
            assert 'mdca.inverter' not in sys.modules
        """), reports=reports)

    def test_cli_readers_keep_report_outputs_without_loading_inverter(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            report = _audit(_box_document())
            path.write_text(json.dumps(report, allow_nan=False), encoding="utf-8")
            self._run(_INVERTER_GUARD + dedent("""
                from contextlib import redirect_stdout
                from io import StringIO
                import json
                import runpy

                path = sys.argv[1]
                commands = (["locate", path, "--format", "json"],
                            ["explain", path, "--check", "I1_thermal_kcl", "--format", "json"],
                            ["query-bundle", path])
                results = []
                for args in commands:
                    sys.argv = ["mdca", *args]
                    text = StringIO()
                    with redirect_stdout(text):
                        try:
                            runpy.run_module("mdca", run_name="__main__")
                        except SystemExit as done:
                            assert done.code == 0, done.code
                    results.append(json.loads(text.getvalue()))
                located, explained, bundle = results
                case, = bundle["cases"]
                assert case["locate"] == located
                assert case["explain"]["I1_thermal_kcl"] == explained
                assert 'mdca.inverter' not in sys.modules
            """), str(path))

    def test_validation_and_actual_audit_load_inverter_when_needed(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "case.json"
            path.write_text(json.dumps(_document(), allow_nan=False), encoding="utf-8")
            for mode in ("validate", "audit"):
                with self.subTest(mode=mode):
                    self._run(dedent("""
                        import sys
                        from pathlib import Path
                        from mdca import audit_core
                        assert 'mdca.inverter' not in sys.modules
                        if sys.argv[1] == "validate":
                            from mdca.cli import cmd_validate
                            assert cmd_validate([sys.argv[2]]) == 0
                        else:
                            case = audit_core.load_case(Path(sys.argv[2]))
                            report = audit_core.audit(case, purpose="thermal")
                            assert report["engineering_audit"]["status"] == "PASS"
                        assert 'mdca.inverter' in sys.modules
                    """), mode, str(path))

    def test_new_interpreter_preserves_cp1252_when_importing_inverter_as_library(self):
        self._run(dedent("""
            import sys
            assert 'mdca.audit_core' not in sys.modules
            assert 'mdca.inverter' not in sys.modules
            sys.stdout.reconfigure(encoding="cp1252", errors="backslashreplace")
            from mdca import inverter
            assert callable(inverter.audit_case_consistency)
            assert sys.stdout.encoding == "cp1252", sys.stdout.encoding
            assert sys.stdout.errors == "backslashreplace", sys.stdout.errors
        """))

    def test_first_lazy_engine_import_preserves_the_hosts_stdout(self):
        for mode in ("import", "validate", "audit"):
            with self.subTest(mode=mode):
                self._run(dedent("""
                    import json
                    import sys
                    from mdca import audit_core

                    assert "mdca.inverter" not in sys.modules
                    sys.stdout.reconfigure(encoding="cp1252", errors="backslashreplace")
                    mode = sys.argv[1]
                    case = audit_core.parse_case_doc(json.load(sys.stdin), "synthetic-stdout")
                    if mode == "import":
                        from mdca.audit_core import audit_case_consistency
                        assert callable(audit_case_consistency)
                    elif mode == "validate":
                        issues = audit_core.validate(case)
                        assert not any(issue.severity == "BLOCK" for issue in issues)
                    else:
                        report = audit_core.audit(case, plugins=(), purpose="thermal")
                        assert report["engineering_audit"]["status"] == "PASS"
                    assert "mdca.inverter" in sys.modules
                    assert sys.stdout.encoding == "cp1252", sys.stdout.encoding
                    assert sys.stdout.errors == "backslashreplace", sys.stdout.errors
                """), mode, reports=_document())

    def test_inverter_command_selftests_keep_utf8_under_a_cp1252_pipe(self):
        env = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
        env["PYTHONIOENCODING"] = "cp1252"
        command = [sys.executable, "-B", "-S", "-X", "utf8=0"]
        probe = subprocess.run([*command, "-c", "import sys; print(sys.stdout.encoding)"],
                               cwd=_ROOT, env=env, capture_output=True, timeout=40, check=True)
        self.assertEqual(probe.stdout.strip().lower(), b"cp1252")
        for entry in (("-m", "mdca.inverter"), ("mdca/inverter.py",)):
            with self.subTest(entry=entry):
                done = subprocess.run([*command, *entry, "selftest"], cwd=_ROOT, env=env, capture_output=True,
                                      timeout=40)
                self.assertEqual(done.returncode, 0, done.stderr.decode("utf-8", errors="replace"))
                self.assertIn("自测结果：全部通过", done.stdout.decode("utf-8"))

    def test_explicit_old_imports_resolve_to_original_objects(self):
        self._run(dedent("""
            import sys
            import mdca.audit_core
            assert 'mdca.inverter' not in sys.modules
            from mdca.audit_core import (I3_NONNEGATIVE_FIELDS, I3_POSITIVE_FIELDS, I4_POSITIVE_FIELDS,
                                         audit_case_consistency, same_temperature_basis)
            from mdca.cli import _finding_check
            from mdca import check_catalog, inverter
            for value in (I3_NONNEGATIVE_FIELDS, I3_POSITIVE_FIELDS, I4_POSITIVE_FIELDS,
                          audit_case_consistency, same_temperature_basis):
                assert any(item is value for item in vars(inverter).values())
            assert audit_case_consistency is inverter.audit_case_consistency
            assert same_temperature_basis is inverter.same_temperature_basis
            assert _finding_check is check_catalog.finding_check
            assert _finding_check is inverter._finding_check
        """))


if __name__ == "__main__":
    unittest.main()

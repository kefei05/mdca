"""查询只为确证的热凭据冲突增加读档警告。"""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent
import unittest
from unittest.mock import call, patch

from mdca.audit_result import read_audit_cases
from mdca.cli import main
from mdca.locate import explain, locate
from mdca.query_bundle import build_query_bundle
from mdca.thermal_receipt import thermal_receipt_conflict, thermal_receipt_warning
from test_thermal_receipt import _audit, _box_document, _rotor_document
from test_thermal_receipt_reader import _mixed, _with_winding_basis_conflict


_WARNING = "invalid_thermal_equilibrium"
_CHECK = "I1_thermal_kcl"
_ROOT = Path(__file__).resolve().parent


def _entry(report):
    entry, = read_audit_cases(report)
    return entry


def _bad_box():
    report = _audit(_box_document())
    report["verdict_box"]["status"] = "MODEL_FAIL"
    return report


class QueryThermalReceiptTests(unittest.TestCase):
    def test_verdict_only_damage_marks_each_projection_without_changing_archived_evidence(self):
        original = _audit(_box_document())
        damaged = deepcopy(original)
        damaged["verdict_box"]["status"] = "MODEL_FAIL"
        self.assertEqual(thermal_receipt_warning(damaged), _WARNING)
        before = json.dumps(damaged, ensure_ascii=False, allow_nan=False)
        old_entry, new_entry = _entry(original), _entry(damaged)
        old, = build_query_bundle(original)["cases"]
        new, = build_query_bundle(damaged)["cases"]
        self.assertEqual(new["report"], damaged)
        self.assertNotIn("archive_warning", new["report"])
        self.assertEqual(new["locate"], locate(new_entry))
        self.assertEqual(new["explain"][_CHECK], explain(new_entry, _CHECK))
        self.assertEqual(new["explain"].keys(), old["explain"].keys())
        projections = [(new["locate"], locate(old_entry)), *(
            (new["explain"][check], old["explain"][check]) for check in old["explain"]
        )]
        for after, expected in projections:
            with self.subTest(query=after.get("check", {}).get("check", after["mode"])):
                self.assertEqual(after["archive_warning"], _WARNING)
                self.assertEqual(after["status"], "PASS")
                self.assertEqual({key: value for key, value in after.items() if key != "archive_warning"},
                                 expected)
        self.assertEqual(json.dumps(damaged, ensure_ascii=False, allow_nan=False), before)

    def test_winding_scope_suspension_keeps_independent_rotor_warning(self):
        report = _with_winding_basis_conflict(_rotor_document())
        self.assertIsNone(thermal_receipt_warning(report))
        report["verdict_point"]["rotor_equilibrium"]["margin_exact_K"] = "999"
        self.assertIsNone(thermal_receipt_conflict(report))
        self.assertEqual(thermal_receipt_warning(report), _WARNING)
        self.assertEqual(explain(_entry(report), _CHECK)["archive_warning"], _WARNING)

    def test_cli_default_text_and_json_keep_pass_or_block_as_archived_states(self):
        blocked = _audit(_rotor_document(limit=43))
        blocked["verdict_point"]["status"] = "POINT_PASS"
        for status, report in (("PASS", _bad_box()), ("BLOCK", blocked)):
            with self.subTest(status=status), TemporaryDirectory() as directory:
                path = Path(directory) / "report.json"
                raw = json.dumps(report, ensure_ascii=False, allow_nan=False).encode("utf-8")
                path.write_bytes(raw)
                for command in (["locate", str(path)], ["explain", str(path), "--check", _CHECK]):
                    out, err = StringIO(), StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        rc = main(command)
                    self.assertEqual((rc, err.getvalue()), (0, ""))
                    first, second, *_ = out.getvalue().splitlines()
                    self.assertIn(f"原记录工程状态 {status}", first)
                    self.assertIn("热凭据冲突", second)
                    self.assertIn("暂缓送审", second)
                    self.assertIn("热裕量待核对", second)
                    self.assertNotIn("可评估送审", out.getvalue())

                    out = StringIO()
                    with redirect_stdout(out):
                        self.assertEqual(main(command + ["--format", "json"]), 0)
                    projection = json.loads(out.getvalue())
                    self.assertEqual(projection["status"], status)
                    self.assertEqual(projection["status_reasons"], report["engineering_audit"]["status_reasons"])
                    self.assertEqual(projection["archive_warning"], _WARNING)
                self.assertEqual(path.read_bytes(), raw)

    def test_cli_warning_keeps_uncovered_alpha_and_i1_but_hides_interval_temperatures(self):
        document = _rotor_document()
        document["params"]["alpha"].update(value=0.004, interval=[0, 0.004])
        original = _audit(document)
        damaged = deepcopy(original)
        damaged["temperature"]["rotor_point_C"] = 99
        self.assertIsNone(thermal_receipt_warning(original))
        self.assertEqual(thermal_receipt_warning(damaged), _WARNING)

        with TemporaryDirectory() as directory, patch(
                "mdca.locate.thermal_receipt_warning", wraps=thermal_receipt_warning) as warning:
            path = Path(directory) / "report.json"
            for mode in (["locate"], ["explain", "--check", _CHECK]):
                texts = []
                for report in (original, damaged):
                    path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
                    out = StringIO()
                    with redirect_stdout(out):
                        self.assertEqual(main([mode[0], str(path), *mode[1:]]), 0)
                    texts.append(out.getvalue())
                healthy, disputed = texts
                with self.subTest(mode=mode[0]):
                    self.assertIn("工程状态 BLOCK", healthy)
                    self.assertIn("原记录工程状态 BLOCK", disputed)
                    self.assertIn("热凭据冲突", disputed)
                    self.assertIn("定点判定区间 [45, 1085/23] °C", healthy)
                    self.assertIn("转子仅点值 45.087 °C", healthy)
                    self.assertNotIn("定点判定区间", disputed)
                    self.assertNotIn("已算绕组区间", disputed)
                    self.assertNotIn("转子仅点值 45.087 °C", disputed)
                    self.assertIn("热区间覆盖不足 · 绕组已展开 alpha", disputed)
                    self.assertIn("热区间未覆盖 alpha（转子 · 转子仅比较点值）", disputed)
                    comparisons = [line for line in disputed.splitlines()
                                   if "比较记录 {" in line and '"Tr_exact"' in line]
                    self.assertTrue(comparisons)
                    self.assertTrue(all(line in healthy for line in comparisons))
            self.assertEqual(warning.call_count, 4)

    def test_legacy_missing_fields_and_valid_mixed_archives_get_no_warning(self):
        legacy = {"schema": "1.0", "case_id": "legacy", "audit": {"overall_status": "AUDIT_PASS"},
                  "consistency": {"coverage": {"skipped": [{"check": _CHECK, "missing": ["Tw"]}]}},
                  "archive_warning": _WARNING}
        point_only = _mixed(0.004, [-0.002, 0.004])
        box_only = _mixed(-0.002, [0, 0.004])
        self.assertEqual(thermal_receipt_conflict(point_only), _WARNING)
        for report in (legacy, point_only, box_only):
            with self.subTest(case=report["case_id"], status=report["audit"]["overall_status"]):
                self.assertIsNone(thermal_receipt_warning(report))
                entry = _entry(report)
                self.assertNotIn("archive_warning", locate(entry))
                self.assertNotIn("archive_warning", explain(entry, _CHECK))
                case, = build_query_bundle(report)["cases"]
                self.assertNotIn("archive_warning", case["locate"])
                self.assertTrue(all("archive_warning" not in query for query in case["explain"].values()))

    def test_bundle_checks_once_per_report_with_no_shared_or_stale_warning(self):
        good = _audit(_box_document())
        bad = deepcopy(good)
        bad["verdict_box"]["status"] = "MODEL_FAIL"
        good["input_sequence"], bad["input_sequence"] = 1, 2
        bad["archive_warning"] = None
        document = {"schema": "1.0", "reports": [good, bad]}
        with patch("mdca.locate.thermal_receipt_warning", wraps=thermal_receipt_warning, create=True) as warning:
            bundle = build_query_bundle(document)
            self.assertEqual(warning.call_args_list, [call(good), call(bad)])
            self.assertNotIn("archive_warning", bundle["cases"][0]["locate"])
            self.assertEqual(bundle["cases"][1]["locate"]["archive_warning"], _WARNING)
            bad["verdict_box"]["status"] = good["verdict_box"]["status"]
            reread = build_query_bundle(document, sequence=2)
            self.assertNotIn("archive_warning", reread["cases"][0]["locate"])
            self.assertEqual(warning.call_count, 3)

    def test_fresh_reader_checks_warning_without_engine_or_path_io(self):
        script = dedent("""
            import json
            import sys
            from importlib.abc import MetaPathFinder
            from unittest.mock import patch

            class RejectInverter(MetaPathFinder):
                def find_spec(self, fullname, path=None, target=None):
                    if fullname in ("mdca.inverter", "inverter"):
                        raise AssertionError("读档载入反推器")

            sys.meta_path.insert(0, RejectInverter())
            from mdca import audit_core, thermal
            from mdca.query_bundle import build_query_bundle

            def forbidden(*args, **kwargs):
                raise AssertionError("读档访问模型路径或运行求解")

            report = json.load(sys.stdin)
            with patch("builtins.open", forbidden), patch("pathlib.Path.open", forbidden):
                with patch.object(audit_core, "audit", forbidden), patch.multiple(
                        thermal, solve_point=forbidden, solve_three=forbidden, solve_box=forbidden):
                    case, = build_query_bundle(report)["cases"]
                    assert case["locate"]["archive_warning"] == "invalid_thermal_equilibrium"
                    assert case["explain"]["I1_thermal_kcl"]["archive_warning"] == "invalid_thermal_equilibrium"
            assert "mdca.inverter" not in sys.modules
        """)
        result = subprocess.run([sys.executable, "-B", "-E", "-S", "-X", "utf8", "-c", script],
                                cwd=_ROOT, input=json.dumps(_bad_box(), allow_nan=False),
                                capture_output=True, encoding="utf-8", timeout=40)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()

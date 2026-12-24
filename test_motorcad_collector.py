"""Motor-CAD 采集器验收，所有结果源均为离线合成数据。"""

from dataclasses import replace
import csv
from decimal import Decimal
from hashlib import sha256
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from mdca.motorcad_collector import CollectionError, collect_bundle, preview_bundle, verify_bundle
from mdca.motorcad_native import ORIGIN_FIELDS
from mdca.motorcad_sources import (
    ApiRead, ApiSource, Binding, MotorCADAPIAdapter, OfflineAdapter, OfflineSource,
    SyntheticAdapter, SyntheticSource,
)


_COLUMNS = ("field", "value", "unit", "target", "basis", "role", "basis_ref",
            "reference_temperature_C", "point_id", "speed_rpm", "load_case")


def _row(field, value, unit, target, basis, role="result"):
    return dict(field=field, value=value, unit=unit, target=target, basis=basis, role=role,
                basis_ref="synthetic-protocol#measurement-definitions")


class CollectorAcceptance(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.model = self.root / "input.mot"
        self.model.write_bytes(b"[Synthetic]\r\nConfigOnly=999\r\n")
        self.model_sha256 = sha256(self.model.read_bytes()).hexdigest()
        self.binding = Binding(
            design_id="SYN", design_version="r1", software_version="synthetic",
            model_sha256=self.model_sha256, point_id="op-A", speed_rpm="3000",
            load_case="continuous", analysis="steady_state", solution_type="synthetic-paired",
            solve_status="converged", freshness="current", conditions_id="synthetic-protocol#op-A",
        )
        self.rows = {
            "electromagnetic": [
                _row("Test speed", "3000", "rpm", "n_rpm", "shaft_speed"),
                _row("Test torque", "10", "N.m", "T_out", "shaft_output_torque"),
                _row("Test rms", "20", "A", "I_rms", "phase_rms"),
                _row("Test peak", "26", "A", "I_peak", "phase_peak"),
                _row("Test power", "1.25", "kW", "P_out", "shaft_output_power"),
            ],
            "thermal": [
                _row("Test winding mean", "80", "C", "Tw", "winding_mean_temperature"),
                _row("Test ambient", "22", "C", "Ta", "thermal_ambient_boundary", "boundary"),
            ],
            "losses": [
                dict(_row("Test copper loss", "50", "W", "Pcu",
                          "three_phase_total_copper_loss_at_reference_temperature"),
                     reference_temperature_C="22"),
                _row("Test stator iron loss", "0", "W", "Pfe", "total_stator_iron_loss"),
                _row("Test copper temperature", "22", "C", "Tref", "copper_reference_temperature",
                     "boundary"),
            ],
        }

    def _offline(self, bindings=None, *, thermal_encoding="utf-8-sig", uniform_format=None):
        sources = []
        for group, rows in self.rows.items():
            if uniform_format == "csv" or (uniform_format is None and group == "thermal"):
                path = self.root / f"{group}.csv"
                output = io.StringIO(newline="")
                origin_columns = tuple(key for key in ORIGIN_FIELDS if any(key in row for row in rows))
                csv_file = csv.DictWriter(output, fieldnames=_COLUMNS + origin_columns)
                csv_file.writeheader()
                csv_file.writerows(rows)
                data = output.getvalue().encode(thermal_encoding)
                encoding = thermal_encoding
            else:
                path = self.root / f"{group}.json"
                data = (json.dumps(rows, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                encoding = "utf-8-sig"
            path.write_bytes(data)
            sources.append(OfflineSource(group, (bindings or {}).get(group, self.binding), path,
                                         sha256(data).hexdigest(), encoding=encoding))
        return OfflineAdapter(sources)

    def _collect(self, adapter=None, *, name="bundle", include_model=False, bindings=None):
        output = self.root / name
        manifest = collect_bundle(
            adapter if adapter is not None else self._offline(bindings), self.binding, self.model,
            output, model_ref="fixture-mot", include_model=include_model,
        )
        return manifest, output

    def _preview(self, output):
        return preview_bundle(output, model_path=self.model)

    def _result(self, preview, field):
        return next(row for row in preview["results"] if row["field"] == field)

    def test_ac01_complete_offline_and_synthetic(self):
        manifest, output = self._collect()
        self.assertEqual(manifest["status"], "COMPLETE")
        self.assertEqual(verify_bundle(output, model_path=self.model), manifest)
        preview = self._preview(output)
        self.assertEqual(len(preview["results"]), 10)
        for target in ("params.n_rpm", "params.T_out", "params.I_rms", "params.I_peak",
                       "params.P_out", "reported.Tw", "params.Ta", "params.Pcu", "params.Pfe",
                       "params.Tref"):
            with self.subTest(target=target):
                self.assertEqual(preview["targets"][target]["status"], "pending")
        self.assertTrue(preview["evidence_requests"])
        self.assertFalse(any(row.get("verified", False) for row in preview["results"]))
        for row in preview["results"]:
            with self.subTest(field=row["field"]):
                group = row["source"]["group"]
                suffix = "csv" if group == "thermal" else "json"
                source_data = (self.root / f"{group}.{suffix}").read_bytes()
                self.assertEqual((output / row["source"]["ref"]).read_bytes(), source_data)
                self.assertEqual(row["source"]["sha256"], sha256(source_data).hexdigest())
        synthetic = SyntheticAdapter([
            SyntheticSource(group, self.binding, rows) for group, rows in self.rows.items()
        ])
        synthetic_manifest, synthetic_output = self._collect(synthetic, name="synthetic")
        self.assertEqual(synthetic_manifest["status"], "COMPLETE")
        self.assertEqual(
            [row["normalized_value"] for row in self._preview(synthetic_output)["results"]],
            [row["normalized_value"] for row in preview["results"]],
        )

    def test_ac02_missing_thermal_is_partial(self):
        del self.rows["thermal"]
        manifest, output = self._collect()
        self.assertEqual(manifest["status"], "PARTIAL")
        self.assertEqual(self._preview(output)["targets"]["reported.Tw"]["status"], "missing")

    def test_each_supported_field_is_read_through_both_offline_formats(self):
        self.rows["electromagnetic"].extend([
            _row("Test bus", "350000", "mV", "U_bus", "dc_bus", "boundary"),
            dict(_row("Test resistance", "10", "mΩ", "R_phase", "phase_resistance_at_reference_temperature"),
                 reference_temperature_C="22"),
            _row("Test flux", "0.08", "Wb", "lambda_pm", "permanent_magnet_flux_linkage"),
            _row("Test emf", "25", "V", "E_line_pk", "line_to_line_back_emf_peak"),
            _row("Test efficiency", "0.88", "1", "eta", "shaft_output_over_input_power"),
        ])
        self.rows["thermal"].extend([
            _row("Test stator", "70", "°C", "Ts", "stator_mean_temperature"),
            _row("Test rotor", "65", "℃", "Tr", "rotor_mean_temperature"),
        ])
        self.rows["losses"].extend([
            _row("Test eddy", "3000", "mW", "Peddy", "eddy_current_loss"),
            _row("Test loss total", "100", "W", "P_loss", "total_loss"),
        ])
        expected = {
            "params.n_rpm": ("3000", "rpm"),
            "params.T_out": ("10", "N.m"),
            "params.I_rms": ("20", "A"),
            "params.I_peak": ("26", "A"),
            "params.U_bus": ("350", "V"),
            "params.R_phase": ("0.01", "Ohm"),
            "params.lambda_pm": ("80", "mWb"),
            "params.E_line_pk": ("25", "V"),
            "params.P_out": ("1250", "W"),
            "params.eta": ("88", "%"),
            "params.Pcu": ("50", "W"),
            "params.Pfe": ("0", "W"),
            "params.Peddy": ("3", "W"),
            "params.P_loss": ("100", "W"),
            "params.Ta": ("22", "C"),
            "reported.Tw": ("80", "C"),
            "reported.Ts": ("70", "C"),
            "reported.Tr": ("65", "C"),
            "params.Tref": ("22", "C"),
        }
        for file_format in ("csv", "json"):
            manifest, output = self._collect(
                self._offline(uniform_format=file_format), name=f"bundle-{file_format}",
            )
            self.assertEqual(manifest["status"], "COMPLETE")
            preview = self._preview(output)
            self.assertEqual(set(preview["targets"]), set(expected))
            for target, (value, unit) in expected.items():
                with self.subTest(file_format=file_format, target=target):
                    item = preview["targets"][target]
                    self.assertEqual(item["status"], "pending")
                    self.assertEqual(len(item["candidates"]), 1)
                    row = preview["results"][item["candidates"][0]]
                    self.assertEqual(Decimal(row["normalized_value"]), Decimal(value))
                    self.assertEqual(row["normalized_unit"], unit)
                    self.assertEqual(row["evidence"]["kind"], file_format)

    def test_ac03_missing_electromagnetic_is_partial(self):
        del self.rows["electromagnetic"]
        manifest, output = self._collect()
        self.assertEqual(manifest["status"], "PARTIAL")
        self.assertEqual(self._preview(output)["targets"]["params.T_out"]["status"], "missing")

    def test_ac04_wrong_model_hash_stops_binding(self):
        self.binding = replace(self.binding, model_sha256="0" * 64)
        manifest, output = self._collect()
        self.assertEqual(manifest["status"], "FAILED")
        self.assertIn("model_hash_mismatch", manifest["unconfirmed"]["model"])
        # 失败包可供核对诊断，模型与数值未绑定。
        preview = self._preview(output)
        self.assertFalse(preview["results"])
        self.assertIsNone(preview["configuration_preview"])

    def test_ac05_speed_mismatch_does_not_join_groups(self):
        manifest, output = self._collect(bindings={"thermal": replace(self.binding, speed_rpm="4500")})
        self.assertEqual(manifest["status"], "PARTIAL")
        preview = self._preview(output)
        self.assertIsNone(self._result(preview, "Test winding mean")["normalized_value"])
        self.assertEqual(preview["targets"]["reported.Tw"]["status"], "conflict")
        self.assertIsNotNone(self._result(preview, "Test torque")["normalized_value"])

    def test_ac06_rms_and_peak_do_not_substitute(self):
        self.rows["electromagnetic"][2]["basis"] = "phase_peak"
        _, output = self._collect()
        row = self._result(self._preview(output), "Test rms")
        self.assertEqual(row["value_original"], "20")
        self.assertIsNone(row["normalized_value"])
        self.assertTrue(any("basis" in reason for reason in row["reasons"]))

    def test_ac07_explicit_kw_to_w_preserves_raw_data(self):
        manifest, output = self._collect()
        self.assertEqual(manifest["status"], "COMPLETE")
        row = self._result(self._preview(output), "Test power")
        self.assertEqual((row["value_original"], row["source_unit"]), ("1.25", "kW"))
        self.assertEqual(Decimal(row["normalized_value"]), Decimal("1250"))

    def test_ac08_duplicate_losses_are_never_summed(self):
        first = self.rows["losses"][0]
        self.rows["losses"].append(dict(first, field="Comparable copper label"))
        _, output = self._collect()
        preview = self._preview(output)
        target = preview["targets"]["params.Pcu"]
        self.assertEqual(len(target["candidates"]), 2)
        for index in target["candidates"]:
            self.assertIsNone(preview["results"][index]["normalized_value"])
            self.assertEqual(preview["results"][index]["value_original"], "50")

    def test_ac09_winding_hotspot_cannot_populate_mean(self):
        self.rows["thermal"].append(_row("Test hotspot", "99", "C", "Tw", "winding_hotspot_temperature"))
        _, output = self._collect()
        preview = self._preview(output)
        self.assertIsNone(self._result(preview, "Test hotspot")["normalized_value"])
        self.assertEqual(Decimal(self._result(preview, "Test winding mean")["normalized_value"]), 80)

    def test_ac10_stale_results_are_isolated(self):
        _, output = self._collect(bindings={"losses": replace(self.binding, freshness="stale")})
        row = self._result(self._preview(output), "Test copper loss")
        self.assertNotEqual(row["status"], "confirmed")
        self.assertIsNone(row["normalized_value"])
        self.assertTrue(any("stale" in reason or "fresh" in reason for reason in row["reasons"]))

    def test_ac11_non_finite_and_illegal_numbers_do_not_map(self):
        self.rows["electromagnetic"][1]["value"] = "NaN"
        self.rows["electromagnetic"][2]["value"] = "1,23"
        self.rows["electromagnetic"][3]["value"] = "Infinity"
        _, output = self._collect()
        preview = self._preview(output)
        for field, value in (("Test torque", "NaN"), ("Test rms", "1,23"), ("Test peak", "Infinity")):
            with self.subTest(field=field):
                row = self._result(preview, field)
                self.assertEqual(row["value_original"], value)
                self.assertIsNone(row["normalized_value"])

    def test_ac12_empty_and_zero_remain_distinct(self):
        self.rows["losses"][0]["value"] = ""
        _, output = self._collect()
        preview = self._preview(output)
        blank = self._result(preview, "Test copper loss")
        zero = self._result(preview, "Test stator iron loss")
        self.assertEqual(blank["value_original"], "")
        self.assertIsNone(blank["normalized_value"])
        self.assertEqual(zero["value_original"], "0")
        self.assertEqual(Decimal(zero["normalized_value"]), 0)

    def test_ac13_encoding_quoted_comma_and_multiline_source_location(self):
        self.rows["thermal"][0]["field"] = '温度,"平均"\r\n续行'
        manifest, output = self._collect(self._offline(thermal_encoding="gb18030"))
        self.assertEqual(manifest["status"], "COMPLETE")
        preview = self._preview(output)
        row = self._result(preview, '温度,"平均"\r\n续行')
        raw = (output / row["source"]["ref"]).read_bytes()
        self.assertEqual(raw, (self.root / "thermal.csv").read_bytes())
        self.assertEqual(row["source"]["sha256"], sha256(raw).hexdigest())
        self.assertEqual(row["evidence"]["line"], 2)
        self.assertEqual(row["evidence"]["end_line"], 3)
        self.assertEqual(row["evidence"]["column"], 2)

    def _api(self, connection):
        reads = {
            "electromagnetic": [
                ApiRead("Test torque", "N.m", "T_out", "shaft_output_torque", "result",
                        "get_variable", "synthetic-torque", basis_ref="synthetic#shaft"),
            ],
            "thermal": [
                ApiRead("Test winding mean", "C", "Tw", "winding_mean_temperature", "result",
                        "get_node_temperature", 7, node_name="synthetic-winding",
                        basis_ref="synthetic#topology"),
            ],
            "losses": [
                ApiRead("Test copper loss", "W", "Pcu",
                        "three_phase_total_copper_loss_at_reference_temperature", "result",
                        "get_variable", "synthetic-copper", basis_ref="synthetic#reference-temp",
                        reference_temperature_C="22"),
                ApiRead("Test copper temperature", "C", "Tref", "copper_reference_temperature", "boundary",
                        "get_variable", "synthetic-reference", basis_ref="synthetic#reference-temp"),
            ],
        }
        return MotorCADAPIAdapter(connection, [
            ApiSource(group, self.binding, group_reads) for group, group_reads in reads.items()
        ], synthetic=True)

    def test_ac14_api_errors_keep_independent_groups_and_source_type(self):
        class Connection:
            def __init__(self):
                self.calls = []

            def get_variable(self, name):
                self.calls.append(("get_variable", name))
                if name == "synthetic-copper":
                    raise RuntimeError("PRIVATE: do not persist the exception text")
                return {"synthetic-torque": 10, "synthetic-reference": 22}[name]

            def get_node_temperature(self, number):
                self.calls.append(("get_node_temperature", number))
                return 80.0

        connection = Connection()
        manifest, output = self._collect(self._api(connection))
        self.assertEqual(manifest["status"], "PARTIAL")
        self.assertEqual(manifest["source_type"], "synthetic_api")
        preview = self._preview(output)
        self.assertEqual(preview["targets"]["params.T_out"]["status"], "pending")
        node = self._result(preview, "Test winding mean")
        self.assertEqual(Decimal(node["normalized_value"]), 80)
        self.assertIn("get_node_temperature", json.dumps(node["evidence"]))
        self.assertEqual(connection.calls, [
            ("get_variable", "synthetic-torque"), ("get_node_temperature", 7),
            ("get_variable", "synthetic-copper"), ("get_variable", "synthetic-reference"),
        ])
        report = (output / "collection_report.json").read_text(encoding="utf-8")
        self.assertIn("api_read_failed", report)
        for path in output.rglob("*.json"):
            self.assertNotIn("PRIVATE", path.read_text(encoding="utf-8"))

    def test_ac14_api_success_uses_only_injected_getters(self):
        class Connection:
            def get_variable(self, name):
                return {"synthetic-torque": 10, "synthetic-copper": 50, "synthetic-reference": 22}[name]

            def get_node_temperature(self, number):
                if number != 7:
                    raise AssertionError("unexpected node")
                return 80

        manifest, output = self._collect(self._api(Connection()))
        self.assertEqual(manifest["status"], "COMPLETE")
        self.assertEqual(manifest["source_type"], "synthetic_api")
        preview = self._preview(output)
        self.assertEqual(Decimal(self._result(preview, "Test copper loss")["normalized_value"]), 50)

    def test_ac15_base_imports_without_pymotorcad(self):
        code = """
import sys
class NoAnsys:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.partition('.')[0] in {'ansys', 'pymotorcad'}:
            raise AssertionError(fullname)
sys.meta_path.insert(0, NoAnsys())
from mdca.motorcad_collector import collect_bundle
from mdca.motorcad_sources import MotorCADAPIAdapter
from mdca.model_sessions import SessionStore
from mdca.local_server import SESSION_ROUTE
from mdca.replay import archive_run
assert SESSION_ROUTE == '/api/motorcad/session'
assert isinstance(SessionStore(), SessionStore)
"""
        run = subprocess.run(
            [sys.executable, "-B", "-c", code], cwd=Path(__file__).resolve().parent,
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_ac16_repeat_collect_stable_engineering_payload(self):
        first_manifest, first = self._collect(name="first")
        second_manifest, second = self._collect(name="second")
        base = first_manifest["fingerprints"]
        self.assertEqual(base, second_manifest["fingerprints"])
        self.assertEqual(self._preview(first), self._preview(second))
        self.assertEqual((first / "normalized.json").read_bytes(), (second / "normalized.json").read_bytes())
        self.assertEqual((first / "collection_report.json").read_bytes(),
                         (second / "collection_report.json").read_bytes())

        self.rows["electromagnetic"][1]["value"] = "11"
        changed_result, _ = self._collect(name="new-result")
        result = changed_result["fingerprints"]
        self.assertEqual(result["model_sha256"], base["model_sha256"])
        self.assertEqual(result["binding_sha256"], base["binding_sha256"])
        self.assertNotEqual(result["results_sha256"], base["results_sha256"])
        self.assertNotEqual(result["normalized_sha256"], base["normalized_sha256"])
        self.assertEqual(changed_result["mapping_version"], first_manifest["mapping_version"])

        self.rows["electromagnetic"][1]["value"] = "10"
        self.model.write_bytes(self.model.read_bytes() + b"AnotherConfig=1\r\n")
        self.binding = replace(self.binding, model_sha256=sha256(self.model.read_bytes()).hexdigest())
        changed_model, _ = self._collect(name="new-model")
        model = changed_model["fingerprints"]
        self.assertNotEqual(model["model_sha256"], base["model_sha256"])
        self.assertEqual(model["results_sha256"], base["results_sha256"])

    def test_ac17_interruption_keeps_manifest_unpublished(self):
        adapter = self._offline()

        class Interrupted(OfflineAdapter):
            def capture(self):
                yield next(iter(adapter.capture()))
                raise KeyboardInterrupt

        output = self.root / "bundle"
        with self.assertRaises(KeyboardInterrupt):
            self._collect(Interrupted([]))
        self.assertFalse((output / "manifest.json").exists())

    def test_ac18_model_is_read_only_with_and_without_copy(self):
        data = self.model.read_bytes()
        _, link = self._collect(name="link")
        _, copied = self._collect(name="copied", include_model=True)
        self.assertFalse(list(link.rglob("*.mot")))
        self.assertEqual((copied / "model" / "source.mot").read_bytes(), data)
        self.assertEqual(sha256(self.model.read_bytes()).hexdigest(), self.model_sha256)
        self.assertEqual(preview_bundle(copied), self._preview(link))

    def test_external_model_requires_matching_explicit_binding(self):
        _, output = self._collect()
        with self.assertRaises(CollectionError) as missing:
            preview_bundle(output)
        self.assertEqual(missing.exception.code, "model_binding_required")
        self.model.write_bytes(self.model.read_bytes() + b"NoMatch=1\r\n")
        with self.assertRaises(CollectionError) as mismatch:
            self._preview(output)
        self.assertEqual(mismatch.exception.code, "model_hash_mismatch")

    def test_included_model_integrity_does_not_depend_on_external_path(self):
        _, output = self._collect(include_model=True)
        self.model.unlink()
        included = output / "model" / "source.mot"
        self.assertTrue(preview_bundle(output)["results"])
        included.write_bytes(included.read_bytes() + b"Unexpected=1\r\n")
        with self.assertRaises(CollectionError) as mismatch:
            preview_bundle(output)
        self.assertEqual(mismatch.exception.code, "artifact_hash_mismatch")

    def test_declared_speed_mismatch_isolates_entire_source(self):
        self.rows["electromagnetic"][0]["value"] = "4200"
        manifest, output = self._collect()
        self.assertEqual(manifest["status"], "PARTIAL")
        preview = self._preview(output)
        for row in preview["results"]:
            if row["source"]["group"] == "electromagnetic":
                self.assertIsNone(row["normalized_value"])
                self.assertIn("speed_conflict", row["reasons"])
        self.assertIsNotNone(self._result(preview, "Test winding mean")["normalized_value"])

    def test_raw_copy_tampering_stops_bundle_verification(self):
        _, output = self._collect()
        source = output / self._preview(output)["results"][0]["source"]["ref"]
        source.write_bytes(source.read_bytes() + b" ")
        with self.assertRaises(CollectionError):
            verify_bundle(output, model_path=self.model)

    def test_offline_source_digest_mismatch_quarantines_different_bytes(self):
        adapter = self._offline()
        source = self.root / "thermal.csv"
        raw = source.read_bytes()
        source.write_bytes(raw + b"\r\n")
        manifest, output = self._collect(adapter)
        self.assertEqual(manifest["status"], "PARTIAL")
        report = (output / "collection_report.json").read_text(encoding="utf-8")
        self.assertIn("source_sha256_mismatch", report)
        preview = self._preview(output)
        self.assertFalse(any(row["source"]["group"] == "thermal" for row in preview["results"]))

    def test_same_speed_and_point_with_different_load_does_not_join(self):
        manifest, output = self._collect(
            bindings={"thermal": replace(self.binding, load_case="peak")},
        )
        self.assertEqual(manifest["status"], "PARTIAL")
        preview = self._preview(output)
        self.assertIsNone(self._result(preview, "Test winding mean")["normalized_value"])

        # 同一个源表自带行级绑定时，也须阻断与文件声明不相容的工况。
        self.rows["thermal"][0].update(point_id="op-A", speed_rpm="3000.0", load_case="continuous")
        self.rows["thermal"][1].update(point_id="op-A", speed_rpm="3000", load_case="peak")
        manifest, output = self._collect(name="mixed-thermal-rows")
        self.assertEqual(manifest["status"], "PARTIAL")
        preview = self._preview(output)
        for field in ("Test winding mean", "Test ambient"):
            row = self._result(preview, field)
            self.assertIsNone(row["normalized_value"])
            self.assertIn("operating_point_conflict", row["reasons"])

    def test_hot_copper_loss_does_not_replace_reference_loss(self):
        self.rows["losses"][0]["reference_temperature_C"] = "80"
        _, output = self._collect()
        row = self._result(self._preview(output), "Test copper loss")
        self.assertEqual(row["value_original"], "50")
        self.assertIsNone(row["normalized_value"])
        self.assertIn("temperature", " ".join(row["reasons"]))

    def test_api_does_not_guess_success_tuple_or_call_export(self):
        class Connection:
            def get_variable(self, name):
                return (0, 10)

            def export_results(self, *_):
                raise AssertionError("export called")

        reads = (
            ApiRead("Test torque", "N.m", "T_out", "shaft_output_torque", "result",
                    "get_variable", "synthetic-torque", basis_ref="synthetic#shaft"),
            ApiRead("Test forbidden export", "", "", "", "result",
                    "export_results", "EMagnetic"),
        )
        adapter = MotorCADAPIAdapter(
            Connection(), [ApiSource("electromagnetic", self.binding, reads)], synthetic=True,
        )
        _, output = self._collect(adapter)
        report = (output / "collection_report.json").read_text(encoding="utf-8")
        self.assertIn("unsupported_api_response", report)
        self.assertIn("unsupported_api_read", report)
        self.assertNotIn("api_read_failed", report)

    def test_explicit_result_origins_are_isolated_and_rebuilt(self):
        original = self.rows["thermal"][0]
        self.rows["thermal"] = [
            dict(original, field="Recalculation", result_origin="export_recalculation",
                 value="80.00", recalculation_run_id="synthetic-new-run"),
            dict(original, field="Unknown", result_origin="unknown", value="81", unit="invalid", point_id="other"),
            dict(original, field="Existing claim", result_origin="existing_solution", value="82"),
            dict(original, field="Conflicting claim", result_origin="existing_solution", value="83",
                 recalculation_run_id="synthetic-new-run",
                 recalculation_evidence_ref="synthetic-proof#recalculation"),
        ]
        for format in ("csv", "json"):
            with self.subTest(format=format):
                manifest, output = self._collect(self._offline(uniform_format=format), name=format)
                self.assertEqual(verify_bundle(output, model_path=self.model), manifest)
                preview = self._preview(output)
                for source in self.rows["thermal"]:
                    row = self._result(preview, source["field"])
                    self.assertIsNone(row["normalized_value"])
                    self.assertEqual(row["value_original"], source["value"])
                unknown = self._result(preview, "Unknown")
                self.assertIn("unit_mismatch", unknown["reasons"])
                self.assertIn("operating_point_conflict", unknown["reasons"])
                row = self._result(preview, "Recalculation")
                self.assertIn("recalculation_evidence_ref", row["result_origin"]["missing"])
                row = self._result(preview, "Conflicting claim")
                self.assertIn("result_origin_conflict", row["reasons"])
                self.assertFalse(row["result_origin"]["recalculation_record_complete"])

    def test_live_zero_remains_unverified_and_only_getters_are_accessed(self):
        accesses = []

        class Connection:
            def __getattr__(self, name):
                accesses.append(name)
                return lambda argument: 0

        reads = [
            ApiRead("Zero temperature", "C", "Tw", "winding_mean_temperature", "result",
                    "get_node_temperature", 1, basis_ref="synthetic#measurement"),
            ApiRead("Zero scalar", "", "", "", "result", "get_variable", "synthetic-scalar"),
        ]
        for method in ("export_results", "save_results", "do_steady_state_analysis",
                       "do_magnetic_calculation"):
            reads.append(ApiRead(method, "", "", "", "result", method, "synthetic"))
        adapter = MotorCADAPIAdapter(Connection(), [ApiSource("thermal", self.binding, reads)])
        _, output = self._collect(adapter)
        self.assertEqual(accesses, ["get_node_temperature", "get_variable"])
        row = self._result(self._preview(output), "Zero temperature")
        self.assertEqual(row["value_original"], "0")
        self.assertIsNone(row["normalized_value"])
        self.assertIn("live_verification_required", row["reasons"])


    def test_existing_bundle_cannot_be_replaced(self):
        _, output = self._collect()
        original = (output / "manifest.json").read_bytes()
        with self.assertRaises((CollectionError, FileExistsError)):
            self._collect()
        self.assertEqual((output / "manifest.json").read_bytes(), original)

    def test_configuration_can_be_read_without_becoming_result(self):
        self.rows["electromagnetic"][1]["role"] = "configuration"
        _, output = self._collect()
        row = self._result(self._preview(output), "Test torque")
        self.assertIsNone(row["normalized_value"])
        self.assertIn("role", " ".join(row["reasons"]))


if __name__ == "__main__":
    unittest.main()

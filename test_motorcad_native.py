"""原生 CSV 只读预览的合成验收。"""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mdca.motorcad_native import preview_native_csv


class NativePreviewTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "synthetic.csv"
        self.thermal = (
            '温度\r\n"合成;字段";"第一行\r\n第二行";°C;\r\n'
            '"合成;字段";0;°C;\r\n温度\r\n合成空值;;;\r\n\r\n'
            'Node Temperatures\r\n001;;0;°C\r\n'
            'Node to Node Thermal Resistances\r\n001;;002;;1.00;K/W\r\n'
            'Node to Node Heat Flow\r\n001;;002;;-3.0;W\r\n'
        ).encode("utf-8-sig")
        self.path.write_bytes(self.thermal)

    def preview(self, **kwargs):
        options = {"result_type": "SteadyState", "expected_sha256": sha256(self.thermal).hexdigest()}
        return preview_native_csv(self.path, **{**options, **kwargs})

    def test_rows_preserve_raw_and_positions(self):
        report = self.preview()
        self.assertEqual(report["result_origin"]["status"], "unknown")
        first, second, empty, node, resistance, heat = [
            row for row in report["rows"] if row["kind"] == "data"
        ]
        self.assertEqual((first["line"], first["end_line"]), (2, 3))
        self.assertEqual(first["cells"], ["合成;字段", "第一行\r\n第二行", "°C", ""])
        self.assertEqual(second["cells"][0], first["cells"][0])
        self.assertNotEqual(first["section_line"], empty["section_line"])
        self.assertEqual(empty["cells"], ["合成空值", "", "", ""])
        self.assertEqual(node["fields"]["node_name"], {"value": "", "column": 2})
        self.assertEqual(node["fields"]["node_number"]["value"], "001")
        self.assertEqual(resistance["fields"]["value"]["value"], "1.00")
        self.assertEqual(heat["fields"]["value"]["value"], "-3.0")
        self.assertEqual(self.path.read_bytes(), self.thermal)

    def test_electromagnetic_signature_and_wrong_type(self):
        em = "驱动\n合成; 0 ;V;\n\n电磁\n矢量图\n等效电路\n".encode("utf-8")
        self.path.write_bytes(em)
        digest = sha256(em).hexdigest()
        self.assertEqual(self.preview(result_type="EMagnetic", expected_sha256=digest)["rows"][1]["cells"],
                         ["合成", " 0 ", "V", ""])
        with self.assertRaisesRegex(ValueError, "声明类型"):
            self.preview(expected_sha256=digest)

    def test_origin_needs_both_recalculation_fields_and_overrides_existing_claim(self):
        origin = self.preview(result_origin="existing_solution")["result_origin"]
        self.assertEqual(origin["status"], "existing_solution_declared")
        origin = self.preview(result_origin="existing_solution",
                              recalculation_evidence_ref="synthetic-proof#source")["result_origin"]
        self.assertEqual(origin["status"], "export_recalculation")
        self.assertIn("result_origin_conflict", origin["reasons"])
        self.assertIn("recalculation_run_id", origin["missing"])
        origin = self.preview(result_origin="existing_solution", recalculation_run_id="synthetic-run-B",
                              recalculation_evidence_ref="synthetic-proof#source")["result_origin"]
        self.assertFalse(origin["recalculation_record_complete"])
        self.assertIn("export_recalculation_isolated", origin["reasons"])

    def test_origin_placeholders_lone_run_and_invalid_enum(self):
        origin = self.preview(result_origin="export_recalculation", recalculation_run_id="unknown",
                              recalculation_evidence_ref="需实机确认")["result_origin"]
        self.assertFalse(origin["recalculation_record_complete"])
        self.assertEqual(origin["missing"], ["recalculation_run_id", "recalculation_evidence_ref"])
        origin = self.preview(result_origin="invalid", recalculation_run_id="synthetic-run")["result_origin"]
        self.assertEqual(origin["status"], "unknown")
        self.assertIn("result_origin_invalid", origin["reasons"])
        origin = self.preview(result_origin="export_recalculation", recalculation_run_id="synthetic-run",
                              recalculation_evidence_ref="synthetic-proof#source")["result_origin"]
        self.assertTrue(origin["recalculation_record_complete"])

    def test_mixed_signatures_with_or_without_midstream_bom_are_rejected(self):
        em = "驱动\n合成;0;V;\n电磁\n矢量图\n等效电路\n".encode("utf-8")
        for main, extra, kind in ((self.thermal, em, "SteadyState"),
                                  (em, self.thermal[3:], "EMagnetic")):
            for bom in (b"", bytes.fromhex("efbbbf")):
                with self.subTest(kind=kind, bom=bom):
                    combined = main + bom + extra
                    self.path.write_bytes(combined)
                    with self.assertRaisesRegex(ValueError, "声明类型|内部 BOM"):
                        self.preview(result_type=kind, expected_sha256=sha256(combined).hexdigest())

    def test_invalid_origin_cannot_complete_recalculation_record(self):
        origin = self.preview(result_origin="invalid", recalculation_run_id="synthetic-run",
                              recalculation_evidence_ref="synthetic-proof#source")["result_origin"]
        self.assertEqual(origin["status"], "export_recalculation")
        self.assertFalse(origin["recalculation_record_complete"])
        self.assertIn("valid_result_origin", origin["missing"])

    def test_complete_same_type_restarts_are_rejected(self):
        em = "驱动\n合成;0;V;\n电磁\n矢量图\n等效电路\n".encode("utf-8")
        for data, kind in ((self.thermal, "SteadyState"), (em, "EMagnetic")):
            with self.subTest(kind=kind):
                combined = data + data.removeprefix(bytes.fromhex("efbbbf"))
                self.path.write_bytes(combined)
                with self.assertRaisesRegex(ValueError, "多份同类型结果表"):
                    self.preview(result_type=kind, expected_sha256=sha256(combined).hexdigest())

    def test_repeat_first_section_after_complete_signature_is_preserved(self):
        data = self.thermal + "温度\r\n合成新增;0;°C;\r\n".encode("utf-8")
        self.path.write_bytes(data)
        rows = self.preview(expected_sha256=sha256(data).hexdigest())["rows"]
        self.assertEqual(rows[-1]["cells"], ["合成新增", "0", "°C", ""])
        self.assertEqual(rows[-1]["section"], "温度")

    def test_reject_bad_hash_unreadable_invalid_structure_and_encoding(self):
        with self.assertRaisesRegex(ValueError, "摘要不符"):
            self.preview(expected_sha256="0" * 64)
        with self.assertRaisesRegex(ValueError, "^无法读取 Motor-CAD 原生 CSV$"):
            preview_native_csv(self.path.with_suffix(".missing"), result_type="SteadyState",
                               expected_sha256="0" * 64)
        for bad, message in ((b"\xff", "UTF-8"), (b'"unclosed', "引号"), (b"a;b;c", "缺少分区")):
            with self.subTest(bad=bad):
                self.path.write_bytes(bad)
                with self.assertRaisesRegex(ValueError, message):
                    self.preview(expected_sha256=sha256(bad).hexdigest())

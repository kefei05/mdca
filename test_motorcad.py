"""P3.1 合成输入回归，独立于本机 Motor-CAD 与模型文件。"""

import codecs
from contextlib import redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
import json
import logging
from pathlib import Path
import tempfile
import traceback
import unittest
from unittest.mock import patch

from mdca.motorcad import MotReadError, MotStats, parse_mot


class MotorCadParserTest(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.directory = Path(temp_dir.name)

    def write_mot(self, content, name="fixture.mot"):
        path = self.directory / name
        path.write_bytes(content)
        return path

    def test_preserves_utf8_bom_mixed_newlines_and_literal_values(self):
        precise = "0.000000000000000000012345678901234567890123456789"
        text = (f"\t[ 原始段 ] \r\n\r 精度=@{precise}\n精度={precise}\r"
                "科学计数=-1.2E+014\n空值=\r\nIph_[1pu]=a=b=c\n"
                " 带空格 \t=  内容\u2028继续\v内容  ")
        content = codecs.BOM_UTF8 + text.encode("utf-8")
        path = self.write_mot(content)
        document = parse_mot(path)
        self.assertTrue(document.has_utf8_bom)
        self.assertEqual(document.file_sha256, hashlib.sha256(content).hexdigest())
        self.assertEqual(document.size_bytes, len(content))
        self.assertEqual(document.stats, MotStats(8, 1, 1, 1, 6, 0))
        self.assertEqual([(r.key, r.raw_value, r.line_number) for r in document.records], [
            (" 精度", "@" + precise, 3), ("精度", precise, 4), ("科学计数", "-1.2E+014", 5),
            ("空值", "", 6), ("Iph_[1pu]", "a=b=c", 7), (" 带空格 \t", "  内容\u2028继续\v内容  ", 8),
        ])
        self.assertEqual(len(document.query_records(section=" 原始段 ")), 6)
        self.assertEqual(document.query_records(section="原始段"), ())
        for record in document.records:
            self.assertEqual(record.file_sha256, document.file_sha256)
            self.assertEqual(record.section_line_number, 1)
            self.assertEqual(record.status, "ok")
        self.assertEqual(path.read_bytes(), content)

    def test_cross_section_names_and_equal_values_remain_independent(self):
        content = (b"[Miscellaneous]\nShaft_Speed=6000\nShaftSpeed=6000\n"
                   b"[Through_Vent]\nShaft_Speed=3000\n"
                   b"[Losses_At_RPM_Ref]\nArmature_Copper_Loss_@Ref_Speed=3247.0534382098\n"
                   b"Stator_Copper_Loss_@Ref_Speed=3247.0534382098\n"
                   b"[Calc_Data_Keys]\n[1]=first\n[2]=second\n[Empty]\n")
        document = parse_mot(str(self.write_mot(content)))
        speeds = document.query_records(key="Shaft_Speed")
        self.assertEqual([(r.section, r.raw_value, r.line_number) for r in speeds], [
            ("Miscellaneous", "6000", 2), ("Through_Vent", "3000", 5),
        ])
        self.assertEqual(document.query_records(section="Through_Vent", key="Shaft_Speed"), speeds[1:])
        losses = document.query_records(section="Losses_At_RPM_Ref")
        self.assertEqual([r.key for r in losses], ["Armature_Copper_Loss_@Ref_Speed",
                                                  "Stator_Copper_Loss_@Ref_Speed"])
        self.assertEqual([r.raw_value for r in losses], ["3247.0534382098"] * 2)
        self.assertEqual([r.key for r in document.query_records(section="Calc_Data_Keys")], ["[1]", "[2]"])
        self.assertEqual(document.query_sections("Empty")[0].line_number, 12)
        self.assertEqual(document.query_records(section="Empty"), ())
        self.assertEqual(document.stats, MotStats(12, 0, 5, 4, 7, 0))
        self.assertFalse(document.has_utf8_bom)

    def test_duplicate_keys_and_sections_retain_all_occurrences(self):
        document = parse_mot(self.write_mot(b"[A]\nk=1\nk=2\n[A]\nk=3\nK=4\n[A]"))
        self.assertEqual([(s.line_number, s.status) for s in document.query_sections("A")],
                         [(1, "ok"), (4, "anomalous"), (7, "anomalous")])
        self.assertEqual([(r.section_line_number, r.line_number, r.raw_value, r.status)
                          for r in document.query_records(section="A", key="k")], [
            (1, 2, "1", "ok"), (1, 3, "2", "anomalous"), (4, 5, "3", "anomalous"),
        ])
        self.assertEqual(document.query_records(key="K")[0].status, "ok")
        self.assertEqual([(d.code, d.line_number, d.related_line_number, d.raw_line)
                          for d in document.diagnostics], [
            ("duplicate_key", 3, 2, "k=2"), ("duplicate_section", 4, 1, "[A]"),
            ("duplicate_key", 5, 2, "k=3"), ("duplicate_section", 7, 1, "[A]"),
        ])
        self.assertEqual(document.stats, MotStats(7, 0, 3, 2, 4, 4))

    def test_unknown_and_malformed_lines_are_diagnosed_without_data_loss(self):
        content = b"loose=1\n[A]\n# unknown\n \t=x\nk=v\n[broken\nnext=unassigned\n[B]\nlast=z"
        document = parse_mot(self.write_mot(content))
        self.assertEqual([(d.code, d.line_number, d.raw_line, d.status) for d in document.diagnostics], [
            ("record_without_section", 1, "loose=1", "anomalous"),
            ("unrecognized_line", 3, "# unknown", "unrecognized"),
            ("empty_key", 4, " \t=x", "anomalous"),
            ("malformed_section", 6, "[broken", "anomalous"),
            ("record_without_section", 7, "next=unassigned", "anomalous"),
        ])
        self.assertEqual([(r.section, r.key, r.status) for r in document.records], [
            (None, "loose", "anomalous"), ("A", "k", "ok"),
            (None, "next", "anomalous"), ("B", "last", "ok"),
        ])
        self.assertIsNone(document.records[2].section_line_number)
        for diagnostic in document.diagnostics:
            self.assertEqual(diagnostic.file_sha256, document.file_sha256)

    def test_ambiguous_section_with_equals_isolates_following_records(self):
        for header, key, value in ((b"[Broken=1", "ShaftSpeed", "5000"),
                                   (b"[B] ; mode=1", "X", "2"),
                                   (b"  [Named]=value", "Next", "a=b")):
            with self.subTest(header=header):
                content = b"[A]\n" + header + f"\n{key}={value}\n[Good]\nDone=1".encode("ascii")
                document = parse_mot(self.write_mot(content))
                self.assertEqual([(d.code, d.line_number, d.raw_line) for d in document.diagnostics], [
                    ("malformed_section", 2, header.decode("ascii")),
                    ("record_without_section", 3, f"{key}={value}"),
                ])
                self.assertEqual(document.query_records(section="A"), ())
                self.assertEqual([(r.section, r.section_line_number, r.key, r.raw_value,
                                   r.line_number, r.status) for r in document.records], [
                    (None, None, key, value, 3, "anomalous"),
                    ("Good", 4, "Done", "1", 5, "ok"),
                ])
                self.assertTrue(all(d.file_sha256 == document.file_sha256 for d in document.diagnostics))

    def test_index_keys_and_embedded_brackets_remain_valid(self):
        content = (b"[Calc_Data_Keys]\n[1]=value\n[2]=value\n\t[20] =a=b\n[Losses]\n"
                   b"Stator_Iron_Loss_@Ref_Speed_[Back_Iron]=571.48\n"
                   b"Stator_Iron_Loss_@Ref_Speed_[Tooth]=647.75")
        document = parse_mot(self.write_mot(content))
        self.assertEqual(document.diagnostics, ())
        self.assertEqual([(r.key, r.raw_value, r.section_line_number) for r in document.records], [
            ("[1]", "value", 1), ("[2]", "value", 1), ("\t[20] ", "a=b", 1),
            ("Stator_Iron_Loss_@Ref_Speed_[Back_Iron]", "571.48", 5),
            ("Stator_Iron_Loss_@Ref_Speed_[Tooth]", "647.75", 5),
        ])

    def test_private_literals_are_preserved_only_as_source_content(self):
        fake_licence = r"C:\synthetic\licences\demo.lic"
        fake_note = r"unknown note C:\synthetic\home\demo_user"
        content = (f"[Header]\nLicence_Name_Line1={fake_licence}\nUser=demo_user\n"
                   f"{fake_note}\n[Main]\nPoles=8").encode("ascii")
        path = self.write_mot(content, "private-input-name.mot").resolve()
        output = StringIO()
        with redirect_stdout(output), redirect_stderr(output), patch.object(logging.Logger, "handle") as log:
            document = parse_mot(path)
            payload = document.to_json()
        log.assert_not_called()
        self.assertEqual(output.getvalue(), "")
        self.assertNotIn(path.name, payload)
        self.assertNotIn(json.dumps(str(path))[1:-1], payload)
        data = json.loads(payload)
        self.assertEqual(data["file_sha256"], hashlib.sha256(content).hexdigest())
        self.assertEqual([(r["raw_value"], r["line_number"]) for r in data["records"]], [
            (fake_licence, 2), ("demo_user", 3), ("8", 6),
        ])
        self.assertEqual(data["diagnostics"][0]["raw_line"], fake_note)
        self.assertEqual(data["diagnostics"][0]["line_number"], 4)

    def test_read_errors_do_not_attach_path_bearing_lower_level_errors(self):
        invalid = self.write_mot(b"[A]\n\xff", "private-invalid.mot")
        for path, code in ((self.directory / "private-not-found.mot", "file_not_found"),
                           (self.directory, "read_failed"), (invalid, "unsupported_encoding")):
            with self.subTest(code=code):
                with self.assertRaises(MotReadError) as raised:
                    parse_mot(path)
                error = raised.exception
                formatted = "".join(traceback.format_exception(type(error), error, error.__traceback__))
                self.assertEqual(error.code, code)
                self.assertNotIn(str(path), formatted)
                self.assertIsNone(error.__context__)
                self.assertIsNone(error.__cause__)

    def test_invalid_encoding_reports_original_byte_offset_and_hash(self):
        for content, offset in ((b"[A]\n\x88", 4), (codecs.BOM_UTF8 + b"x\xff", 4),
                                ("[A]\nk=1".encode("utf-16"), 0),
                                ("[A]\nk=1".encode("utf-16-le"), 1)):
            with self.subTest(content=content):
                with self.assertRaises(MotReadError) as raised:
                    parse_mot(self.write_mot(content))
                exc = raised.exception
                self.assertEqual(exc.code, "unsupported_encoding")
                self.assertEqual(exc.byte_offset, offset)
                self.assertEqual(exc.file_sha256, hashlib.sha256(content).hexdigest())

    def test_empty_and_whitespace_only_documents(self):
        for content, lines in ((b"", 0), (codecs.BOM_UTF8, 0), (b"\r\n \t\r", 2)):
            with self.subTest(content=content):
                document = parse_mot(self.write_mot(content))
                self.assertEqual(document.stats, MotStats(lines, lines, 0, 0, 0, 1))
                self.assertEqual(document.diagnostics[0].code, "empty_document")
                self.assertIsNone(document.diagnostics[0].line_number)

    def test_io_failure_has_no_source_path(self):
        for path, code in ((self.directory / "missing.mot", "file_not_found"),
                           (self.directory, "read_failed")):
            with self.subTest(code=code):
                with self.assertRaises(MotReadError) as raised:
                    parse_mot(path)
                exc = raised.exception
                self.assertEqual(exc.code, code)
                self.assertIsNone(exc.file_sha256)
                self.assertIsNone(exc.byte_offset)
                self.assertNotIn(str(self.directory), str(exc))

    def test_repeated_parse_and_json_are_deterministic_across_failures(self):
        valid = self.write_mot(b"[A]\nx=1\nx=2\nunknown\n")
        before = parse_mot(valid)
        invalid = self.write_mot(b"[B]\nx=other\n\xff", "invalid.mot")
        with self.assertRaises(MotReadError):
            parse_mot(invalid)
        other = self.write_mot(b"[B]\nx=other", "other.mot")
        self.assertEqual(len(parse_mot(other).query_records(key="x")), 1)
        self.assertEqual(parse_mot(other).diagnostics, ())
        after = parse_mot(valid)
        self.assertEqual(before, after)
        self.assertEqual(before.to_json(), after.to_json())
        obj = json.loads(after.to_json())
        self.assertEqual(obj, json.loads(after.to_json(indent=2)))
        self.assertEqual(obj["format_version"], 1)
        self.assertEqual([r["raw_value"] for r in obj["records"]], ["1", "2"])
        self.assertEqual(obj["records"][0]["file_sha256"], obj["file_sha256"])
        self.assertEqual(obj["diagnostics"][1]["raw_line"], "unknown")
        self.assertEqual(obj["stats"]["diagnostic_count"], 2)
        self.assertNotIn(valid.name, after.to_json())
        self.assertNotIn(str(valid.parent), after.to_json())


if __name__ == "__main__":
    unittest.main()

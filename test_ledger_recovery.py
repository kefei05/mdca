"""账本历史与并发写入回归。"""
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from mdca.provenance import Ledger, LedgerEntry


def entry(value):
    return LedgerEntry("time", "motor", str(value), "AUDIT_PASS", "code", "version")


class LedgerRecoveryTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=Path(__file__).parent.resolve())
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "ledger.jsonl"

    def test_incomplete_lines_are_isolated(self):
        valid = json.dumps(entry(1).as_dict()).encode()
        for tail in (b'{"case_id":"motor","case_hash":"', b'{"name":"\xe4\xb8', b'null', b'[]', b'123'):
            with self.subTest(tail=tail):
                previous = valid + b"\n" + tail
                self.path.write_bytes(previous)
                ledger = Ledger(self.path)
                ledger.append(entry(2))
                self.assertTrue(self.path.read_bytes().startswith(previous + b"\n"))
                self.assertIn("_corrupt", ledger.read()[1])
                self.assertEqual([item["case_hash"] for item in ledger.history("motor")], ["1", "2"])

    def test_valid_final_row_without_newline(self):
        previous = json.dumps(entry(1).as_dict()).encode()
        self.path.write_bytes(previous)
        ledger = Ledger(self.path)
        ledger.append(entry(2))
        self.assertEqual(len(ledger.history("motor")), 2)
        self.assertTrue(self.path.read_bytes().startswith(previous + b"\n"))

    def test_comparison_tracks_external_appends_and_replacement(self):
        ledger = Ledger(self.path)
        ledger.append(entry(0))
        Ledger(self.path).append(entry(1))
        self.assertEqual(ledger.last("motor")["case_hash"], "1")
        replacement = self.path.with_suffix(".new")
        Ledger(replacement).append(entry(9))
        replacement.replace(self.path)
        self.assertEqual(ledger.last("motor")["case_hash"], "9")

    def test_concurrent_updates_form_one_chain(self):
        def write(value):
            ledger = Ledger(self.path)
            with ledger.transaction() as stream:
                previous = ledger.last("motor", stream=stream)
                record = entry(value)
                record.extra["previous"] = previous["case_hash"] if previous else None
                ledger.append(record, stream=stream)

        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(write, range(12)))
        rows = Ledger(self.path).read()
        self.assertCountEqual([row["case_hash"] for row in rows], map(str, range(12)))
        self.assertEqual([row["previous"] for row in rows], [None] + [row["case_hash"] for row in rows[:-1]])

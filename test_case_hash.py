"""输入指纹跨封装、旧账本和新判定字段回归。"""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from mdca import audit, cli, load_case
from mdca.case_io import collect_candidates


ROOT = Path(__file__).resolve().parent
AI = ROOT / "cases_ai/AI01.json"
LEGACY = "0afadc959f15550384ffef93203dadcf3e30ec08366df71a3c9541c387aaa744"


class CaseHashTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(folder.cleanup)
        self.out = Path(folder.name)

    def test_new_evidence_fields(self):
        case = load_case(AI)
        before = audit(case, plugins=())["provenance"]
        self.assertEqual(before["case_hash_version"], 2)
        self.assertEqual(before["legacy_case_hash"], LEGACY)
        for key, value in (("reported", {"Tw": 146.752}), ("meta", {"p": 7}),
                           ("operating_points", [{"n_rpm": 1200}]), ("topology_spec", {"name": "alt"}),
                           ("benchmark", "test"), ("contract_errors", ["invalid input"])):
            with self.subTest(key=key):
                changed = deepcopy(case)
                setattr(changed, key, value)
                after = audit(changed, plugins=())["provenance"]
                self.assertEqual(after["legacy_case_hash"], LEGACY)
                self.assertNotEqual(before["case_hash"], after["case_hash"])

    def test_format_and_source(self):
        doc = json.loads(AI.read_text(encoding="utf-8"))
        evidence = self.out / "test.txt"
        evidence.write_text("before", encoding="utf-8")
        doc["sources"] = [{"path": "test.txt"}]
        hashes = []
        for name, wrap in (("a.json", False), ("b.jsonl", False), ("c.json", True)):
            path = self.out / name
            path.write_text(json.dumps([doc] if wrap else doc, sort_keys=wrap), encoding="utf-8")
            records, errors = collect_candidates([str(path)], cli.parse_case_doc, arrays=True)
            self.assertFalse(errors)
            case = records[0].case
            hashes.append(audit(case, plugins=())["provenance"]["case_hash"])
            doc["limits"]["Tw_max"] = float(doc["limits"]["Tw_max"])
        self.assertEqual(len(set(hashes)), 1)
        evidence.write_text("after", encoding="utf-8")
        self.assertNotEqual(audit(case, plugins=())["provenance"]["case_hash"], hashes[0])

    def test_original_and_effective_parameters(self):
        case = load_case(ROOT / "cases/joint_C_stretched_45mm.json")
        first = audit(case, plugins=("thermal", "scaling"))["provenance"]
        case.params["Rws"].value += 0.1
        second = audit(case, plugins=("thermal", "scaling"))["provenance"]
        self.assertEqual(first["legacy_case_hash"], second["legacy_case_hash"])
        self.assertNotEqual(first["case_hash"], second["case_hash"])

    def run_audit(self, source):
        with patch.object(cli, "OUT_DIR", self.out), redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["audit", str(source)]), 0)
        return json.loads((self.out / "audit.json").read_text(encoding="utf-8"))

    def test_migration_then_changed_temperature(self):
        ledger = self.out / "ledger.jsonl"
        doc = json.loads(AI.read_text(encoding="utf-8"))
        entry = {"case_id": doc["case_id"], "case_hash": LEGACY}
        old = (json.dumps(entry) + "\n").encode()
        ledger.write_bytes(old)
        before = self.run_audit(AI)
        self.assertEqual(before["provenance"]["comparison"], "legacy_match")
        self.assertNotIn("input_changed_since_last_audit", before["audit"]["reasons"])
        self.assertTrue(ledger.read_bytes().startswith(old))
        doc.get("reported", doc.get("_ai_reported"))["Tw"] = 146.752
        changed = self.out / "changed.json"
        changed.write_text(json.dumps(doc), encoding="utf-8")
        self.assertIn("input_changed_since_last_audit", self.run_audit(changed)["audit"]["reasons"])
        self.assertNotIn("input_changed_since_last_audit", self.run_audit(changed)["audit"]["reasons"])
        self.assertEqual(json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])["case_hash_version"], 2)

    def test_legacy_change_and_unknown_version(self):
        ledger = self.out / "ledger.jsonl"
        for version, expected in ((1, "legacy_changed"), (999, "incompatible")):
            with self.subTest(version=version):
                entry = {"case_id": load_case(AI).case_id, "case_hash": "a" * 64, "case_hash_version": version}
                ledger.write_text(json.dumps(entry) + "\n", encoding="utf-8")
                result = self.run_audit(AI)
                self.assertEqual(result["provenance"]["comparison"], expected)
                self.assertEqual("input_changed_since_last_audit" in result["audit"]["reasons"], version == 1)

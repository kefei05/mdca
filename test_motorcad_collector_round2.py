"""复现并防止 Astra 复审发现的三类回归。"""

from copy import deepcopy
from dataclasses import replace
import csv
from hashlib import sha256
import json
import unittest

import test_motorcad_collector as fixtures
from mdca.motorcad_collector import CollectionError, verify_bundle


class CollectorRoundTwo(unittest.TestCase):
    setUp = fixtures.CollectorAcceptance.setUp
    _offline = fixtures.CollectorAcceptance._offline
    _collect = fixtures.CollectorAcceptance._collect
    _preview = fixtures.CollectorAcceptance._preview
    _result = fixtures.CollectorAcceptance._result

    def test_manifest_only_changes_fail(self):
        manifest, root = self._collect()
        for path, value in (
            (("sources", 0, "binding", "speed_rpm"), "6000"),
            (("sources", 0, "expected_sha256"), "a" * 64),
            (("status",), "FAILED"),
            (("source_type",), "motorcad_api"),
            (("sources", 0, "row_count"), 1),
            (("sources", 0, "available"), False),
        ):
            with self.subTest(path=path):
                changed = deepcopy(manifest)
                node = changed
                for key in path[:-1]:
                    node = node[key]
                node[path[-1]] = value
                (root / "manifest.json").write_text(json.dumps(changed), encoding="utf-8")
                with self.assertRaises(CollectionError):
                    verify_bundle(root, model_path=self.model)

    def test_solution_type_conflicts_with_analysis(self):
        self.binding = replace(self.binding, solution_type="Transient")
        _, root = self._collect()
        row = self._result(self._preview(root), "Test torque")
        self.assertEqual(row["value_original"], "10")
        self.assertIsNone(row["normalized_value"])

    def test_row_gates_are_preserved_in_json(self):
        for key, value in (("freshness", "stale"), ("solve_status", "not_converged"),
                           ("solution_type", "Transient"), ("analysis", "transient")):
            with self.subTest(key=key):
                self.rows["electromagnetic"][1][key] = value
                _, root = self._collect(self._offline(uniform_format="json"), name=key)
                preview = self._preview(root)
                row = self._result(preview, "Test torque")
                self.assertEqual(row["value_original"], "10")
                self.assertIsNone(row["normalized_value"])
                self.assertEqual(row["declared_binding"][key], value)
                self.assertIn("row_run_conflict", row["reasons"])
                self.assertEqual(self._result(preview, "Test rms")["normalized_value"], "20")
                self.rows["electromagnetic"][1].pop(key)

    def test_csv_row_staleness_is_kept(self):
        sources = list(self._offline(uniform_format="csv")._sources)
        source = sources[0]
        with source.path.open(encoding=source.encoding, newline="") as stream:
            reader = csv.DictReader(stream)
            rows = list(reader)
            fields = [*reader.fieldnames, "freshness"]
        rows[1]["freshness"] = "stale"
        with source.path.open("w", encoding=source.encoding, newline="") as stream:
            writer = csv.DictWriter(stream, fields)
            writer.writeheader()
            writer.writerows(rows)
        sources[0] = replace(source, sha256=sha256(source.path.read_bytes()).hexdigest())
        _, root = self._collect(fixtures.OfflineAdapter(sources))
        row = self._result(self._preview(root), "Test torque")
        self.assertEqual(row["declared_binding"]["freshness"], "stale")
        self.assertIn("freshness_unconfirmed", row["reasons"])
        self.assertIsNone(row["normalized_value"])

    def test_unknown_solution_type_is_unconfirmed(self):
        self.binding = replace(self.binding, solution_type="9000")
        _, root = self._collect()
        row = self._result(self._preview(root), "Test torque")
        self.assertIn("solution_type_unconfirmed", row["reasons"])
        self.assertIsNone(row["normalized_value"])

    def test_updated_normalized_digest_does_not_replace_raw_evidence(self):
        manifest, root = self._collect()
        normalized = self._preview(root)
        normalized["results"][1]["value_original"] = "99"
        normalized["results"][1]["normalized_value"] = "99"
        payload = json.dumps(normalized).encode()
        (root / "normalized.json").write_bytes(payload)
        digest = sha256(payload).hexdigest()
        artifact = next(item for item in manifest["artifacts"] if item["ref"] == "normalized.json")
        artifact["sha256"] = digest
        manifest["fingerprints"]["normalized_sha256"] = digest
        (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(CollectionError, "invalid_normalized"):
            verify_bundle(root, model_path=self.model)

    def test_diagnostic_packages_can_be_reopened(self):
        sources = self._offline()._sources
        for selected, expected in (((), "FAILED"), (sources[:1], "PARTIAL")):
            with self.subTest(status=expected):
                manifest, root = self._collect(fixtures.OfflineAdapter(selected), name=expected)
                self.assertEqual(manifest["status"], expected)
                self.assertEqual(verify_bundle(root, model_path=self.model), manifest)
                self.assertTrue(self._preview(root)["evidence_requests"])

    def test_blank_name_and_placeholder_basis_fail(self):
        for key, value in (("field", ""), ("basis_ref", "TBD"), ("basis_ref", "待确认")):
            with self.subTest(key=key, value=value):
                row = self.rows["electromagnetic"][1]
                original = row[key]
                row[key] = value
                _, root = self._collect(name=f"bundle-{key}-{value}")
                row[key] = original
                self.assertIsNone(self._preview(root)["results"][1]["normalized_value"])

    def test_identity_placeholders_fail(self):
        for key in ("design_id", "design_version", "software_version", "point_id", "load_case", "conditions_id"):
            with self.subTest(key=key):
                original = self.binding
                self.binding = replace(original, **{key: "ＴＢＤ。"})
                _, root = self._collect(name=key)
                self.binding = original
                self.assertIsNone(self._preview(root)["results"][1]["normalized_value"])

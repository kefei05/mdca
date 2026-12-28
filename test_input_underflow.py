"""正式 JSON 录入不把无法表示的物理量当成零。"""

from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from math import copysign
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mdca.audit_core import load_case
from mdca.audit_loop import AuditLoopError, audit_loop
from mdca.cli import main as audit_cli
from mdca.replay import AuditConfig, AuditInput, archive_run, compare_runs, load_manifest, replay_run
from mdca.review import main as review_cli


_MARKER = "SYNTHETIC_NUMERIC_SLOT"
_UNDERFLOW = "-1e-500"
_PLUGINS = ()
_IDENTITY = {"design_id": "SYN", "version": "v1", "point_id": "op"}


def document(case_id, **changes):
    parameters = {key: {"value": value, "unit": unit, "verified": True}
                  for key, value, unit in (
                      ("Pcu", 10, "W"), ("Pfe", 2, "W"), ("Peddy", _MARKER, "W"), ("Ta", 20, "C"),
                      ("Rws", 1, "K/W"), ("Rsa", 2, "K/W"), ("alpha", 0, "1/K"), ("Tref", 20, "C"),
                  )}
    return {"schema": "1.0", "case_id": case_id, "params": parameters,
            "limits": {"Tw_max": 155, "temperature_type": "mean"}, "reported": {"Tw": 54}, **changes}


def text(doc, token=_UNDERFLOW):
    return json.dumps(doc, allow_nan=False).replace(json.dumps(_MARKER), token)


def item(raw):
    return {"text": raw, "sha256": sha256(raw.encode()).hexdigest()}


class InputUnderflowTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def write(self, name, raw):
        path = self.root / name
        path.write_bytes(raw.encode("utf-8"))
        return path

    def request(self, action, **payload):
        return audit_loop(self.root / "session", json.dumps({"action": action, **payload}).encode())

    def test_physical_slots_in_direct_loader_and_legacy_strings(self):
        base = document("SYN-PHYSICAL")
        base["params"]["Peddy"]["value"] = 0
        candidates = (
            document("SYN-PARAM"),
            {**base, "reported": {"Tw": {"value": _MARKER, "unit": "C"}}},
            {**base, "_ai_reported": {"Tw_uncertainty": _MARKER}},
            {**base, "meta": {"n_rpm": _MARKER}},
            {**base, "limits": {"Tw_max": 155, "Tr_max": _MARKER}},
            {**base, "operating_points": [{"Peddy": _MARKER}]},
            {**base, "topology_spec": {"Rew_a": _MARKER}},
            {**base, "domain": {"Ta": {"interval": [_MARKER, 30]}}},
            {**base, "calibration": {"delta_cal_K": _MARKER}},
            {**base, "scaling": {"geometry": {"g": _MARKER}}},
        )
        for index, doc in enumerate(candidates):
            with self.subTest(index=index):
                source = self.write(f"value-{index}.json", text(doc))
                with self.assertRaisesRegex(ValueError, "非零数值下溢为零") as raised:
                    load_case(source)
                self.assertNotIn(_UNDERFLOW, str(raised.exception))
                self.assertNotIn(str(self.root), str(raised.exception))
        alias = {**base, "reported": {"Tw": "54", "Tw_unc": _UNDERFLOW}}
        self.assertEqual(load_case(self.write("legacy.json", json.dumps(alias))).reported["Tw_unc"], _UNDERFLOW)

    def test_scaling_scalar_and_unit_tagged_values_share_the_input_guard(self):
        base = document("SYN-SCALING")
        base["params"]["Peddy"]["value"] = 0
        slots = (
            ("relative_uncertainty", None, "1"), ("max_deviation", None, "1"),
            ("reference_R", "Rws", "K/W"), ("reference_R", "Rsa", "K/W"),
            ("reference_geometry", "g", "mm"), ("geometry", "A_case", "m2"),
        )
        for section, key, unit in slots:
            for value in (_MARKER, {"value": _MARKER, "unit": unit}):
                with self.subTest(section=section, key=key, tagged=isinstance(value, dict)):
                    scaling = {section: value if key is None else {key: value}}
                    raw = text({**base, "scaling": scaling})
                    with self.assertRaisesRegex(ValueError, "非零数值下溢为零"):
                        load_case(self.write("scaling.json", raw))

    def test_context_aliases_at_the_declared_point_or_domain_locations(self):
        base = document("SYN-CONTEXT")
        base["params"]["Peddy"]["value"] = 0
        variants = (
            {"speed_rpm": {"value": _MARKER, "unit": "rpm"}},
            {"meta": {"speed_rpm": _MARKER}},
            {"operating_point": {"id": "op", "ambient_C": _MARKER}},
            {"meta": {"operating_point": {"id": "op", "torque_Nm": {"value": _MARKER, "unit": "N.m"}}}},
            {"operating_points": [{"id": "op", "ambient_C": _MARKER}]},
            {"meta": {"operating_points": [{"id": "op", "I_rms": {"value": _MARKER, "unit": "A"}}]}},
            {"domain": {"speed_rpm": {"interval": [_MARKER, 500]}}},
            {"meta": {"domain": {"ambient_C": [_MARKER, 25]}}},
            {"meta": {"operating_point": {"id": "op", "domain": {"speed_rpm": [_MARKER, 500]}}}},
            {"operating_points": [{"id": "op", "domain": {"torque_Nm": {"interval": [_MARKER, 5]}}}]},
            {"meta": {"operating_points": [{"id": "op", "domain": {"I_peak": [_MARKER, 25]}}]}},
        )
        for index, declaration in enumerate(variants):
            with self.subTest(index=index):
                with self.assertRaisesRegex(ValueError, "非零数值下溢为零"):
                    load_case(self.write("context.json", text({**base, **declaration})))

        off_path = {**base, "metadata": {"speed_rpm": _MARKER},
                    "meta": {"notes": {"operating_point": {"torque_Nm": _MARKER}},
                             "domain": {"log_factor": [_MARKER, 5]}},
                    "scaling": {"relative_uncertainty": {"value": 0.25, "note": _MARKER},
                                "reference_R": {"memo": {"value": _MARKER}}}}
        valid = load_case(self.write("unrelated.json", text(off_path)))
        self.assertIs(type(valid.original_input["metadata"]["speed_rpm"]), float)
        self.assertEqual(copysign(1, valid.original_input["meta"]["domain"]["log_factor"][0]), -1)
        self.assertEqual(valid.scaling["relative_uncertainty"]["value"], .25)

    def test_file_and_jsonl_review_batch_skip_only_bad_case(self):
        good = text(document("SYN-GOOD"), "-0e-500")
        bad = text(document("SYN-BAD"))
        bad_file = self.write("bad.json", bad)
        good_file = self.write("good.json", good)
        stream = self.write("inputs.jsonl", "// synthetic\n" + bad + "\n\n" + good + "\n")
        cases = self.write("batch.json", '{"metadata":{"opaque":-1e-500},"cases":[' + bad + "," + good + "]}")
        # JSONL 兼容注释和空行，失败保留物理行号并继续后续候选。
        for name, main, files, report_name in (
            ("audit-files", audit_cli, [bad_file, good_file], "audit.json"),
            ("audit-jsonl", audit_cli, [stream], "audit.json"),
            ("review-array", review_cli, [cases], "review.json"),
            ("review-jsonl", review_cli, [stream], "review.json"),
        ):
            with self.subTest(name=name):
                output = self.root / name
                capture = StringIO()
                args = [*map(str, files), "--scope", "thermal", "--out-dir", str(output)]
                if main is audit_cli:
                    args.insert(0, "audit")
                with redirect_stdout(capture), redirect_stderr(capture):
                    main(args)
                result = json.loads((output / report_name).read_bytes())
                failures = result["failures"]
                self.assertEqual(len(failures), 1)
                self.assertNotIn(_UNDERFLOW, json.dumps(failures))
                if report_name == "audit.json":
                    reports = result.get("reports") or [result]
                    self.assertEqual([r["case_id"] for r in reports], ["SYN-GOOD"])
                else:
                    self.assertEqual([r["case_id"] for r in result["rows"]], ["SYN-GOOD"])
                    self.assertEqual(failures[0]["case_id"], "SYN-BAD")
                if name.endswith("jsonl"):
                    self.assertTrue(failures[0]["source"].endswith(":2"), failures[0])

    def test_zero_subnormal_and_nonphysical_metadata_keep_effective_values(self):
        for token, sign in (("-0", 1), ("0.0", 1), ("-0.0", -1), ("-0e-10000", -1), ("5e-324", 1), ("10.25", 1)):
            with self.subTest(token=token):
                base = document("SYN-COMPAT", meta={"note": {"opaque": _MARKER}},
                                audit_draft={"fields": {"unrelated": {"opaque": _MARKER}}})
                raw = text(base, token)
                raw = raw.replace('"opaque": ' + token, '"opaque": -1e-500')
                case = load_case(self.write("compat.json", raw))
                value = case.params["Peddy"].value
                self.assertEqual(value, float(token))
                self.assertEqual(copysign(1, value), sign)
                opaque = case.original_input["meta"]["note"]["opaque"]
                self.assertIs(type(opaque), float)
                self.assertEqual(copysign(1, opaque), -1)

    def test_audit_loop_precheck_and_batch_reject_only_the_bad_candidate(self):
        bad = item(text(document("SYN-SAME")))
        good = item(text(document("SYN-SAME", meta={"opaque": _MARKER}), "-0.0"))
        good = item(good["text"].replace('"opaque": -0.0', '"opaque": -1e-500'))
        malformed = item('{"bad":')
        duplicate = item('{"schema":"1.0","schema":"1.0"}')
        cases = [bad, malformed, duplicate, good]
        preview = self.request("inspect_inputs", cases=cases)
        rejected, malformed_row, duplicate_row, accepted = preview["cases"]
        self.assertEqual(rejected["failure"], {"stage": "input", "code": "unrepresentable_case_number"})
        for row in (malformed_row, duplicate_row):
            self.assertEqual(row["failure"], {"stage": "input", "code": "invalid_case_json"})
        self.assertIsNone(accepted["failure"])
        result = self.request("run", confirmed=True, **_IDENTITY, cases=cases)["run"]
        self.assertEqual([case["archive_status"] for case in result["cases"]],
                         ["failed", "failed", "failed", "archived"])
        self.assertEqual(result["cases"][3]["engineering_status"], "PASS")
        self.assertEqual(result["cases"][0]["failure"], rejected["failure"])
        self.assertEqual(self.request("open", ref=result["ref"])["run"]["cases"], result["cases"])

    def test_new_revision_checks_only_the_selected_legacy_source(self):
        # 用旧入口的 float 解码生成实际归档和回执，保留原始数字 token。
        cases = [item(text(document("SYN-LEGACY"))), item(text(document("SYN-CLEAN"), "-0.0"))]
        with patch("mdca.case_io._input_float", side_effect=float):
            source = self.request("run", confirmed=True, **_IDENTITY, cases=cases)["run"]["ref"]
        directory = self.root / "session" / source["run_id"]
        original = {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}
        for index in (1, 2):
            self.assertEqual(self.request("report", ref=source, sequence=index)["report"]["engineering_audit"]["status"],
                             "PASS")
        self.assertTrue(self.request("revision", ref=source, sequence=1)["can_revise"])
        self.assertTrue(self.request("compare", before=source, after=source)["comparison"]["comparable"])
        edit = {"mode": "manual", "value": "54.04", "unit": "C", "method": "analytic",
                "evidence": "SYN-REENTRY"}
        payload = {"ref": source, "sequence": 1, "edits": {"reported.Tw": edit}, "reason": "SYN-EDIT"}
        with self.assertRaises(AuditLoopError) as preview_error:
            self.request("preview_revision", **payload)
        with self.assertRaises(AuditLoopError) as execution_error:
            self.request("run_revision", **payload, preview_token="SYN-OLD-TOKEN", confirmed=True)
        for error in (preview_error.exception, execution_error.exception):
            self.assertEqual((error.status, error.code), (409, "audit_revision_unrepresentable_source"))

        clean_payload = {**payload, "sequence": 2}
        preview = self.request("preview_revision", **clean_payload)
        self.assertTrue(preview["ready"])
        revised = self.request("run_revision", **clean_payload, preview_token=preview["preview_token"],
                               confirmed=True)["run"]
        self.assertEqual(revised["cases"][0]["engineering_status"], "PASS")
        self.assertEqual(original, {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()})

    def test_direct_archive_and_historic_replay_keep_input_boundaries_separate(self):
        storage = self.root / "direct"
        healthy = text(document("SYN-HISTORY"), "-0.0")
        broken = text(document("SYN-HISTORY"))
        a = self.write("bad.json", broken)
        b = self.write("good.json", healthy)
        configuration = AuditConfig(_PLUGINS, "thermal")
        batch = archive_run([AuditInput("bad", a, configuration, retain_input=True),
                             AuditInput("good", b, configuration, retain_input=True)], storage)
        rejected, accepted = load_manifest(batch)["entries"]
        self.assertEqual(rejected["failure"], {"stage": "parse", "code": "unrepresentable_case_number"})
        self.assertEqual(accepted["engineering_status"], "PASS")

        prior = archive_run([AuditInput("legacy", b, configuration, retain_input=True)], storage)
        manifest_path = prior / "manifest.json"
        manifest = json.loads(manifest_path.read_bytes())
        row, = manifest["entries"]
        raw = broken.encode()
        with (prior / row["input"]["file"]).open("wb") as handle:
            handle.write(raw)
        row["input"]["sha256"] = row["input_sha256"] = sha256(raw).hexdigest()
        manifest_path.write_text(json.dumps(manifest, allow_nan=False), encoding="utf-8")
        archived = {p.name: p.read_bytes() for p in prior.iterdir() if p.is_file()}
        same, = compare_runs(prior, prior)["entries"]
        self.assertEqual(same["comparison"], "same_engineering")
        self.assertEqual(same["before"]["engineering_status"], "PASS")

        retry = replay_run(prior, storage)
        failed, = load_manifest(retry)["entries"]
        self.assertEqual(failed["failure"], {"stage": "parse", "code": "unrepresentable_case_number"})
        self.assertEqual({p.name: p.read_bytes() for p in prior.iterdir() if p.is_file()}, archived)


if __name__ == "__main__":
    unittest.main()

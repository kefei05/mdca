"""人工确认后的正式审计闭环回环验收。"""

from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from mdca.audit_loop import MAX_CASE_BYTES, MAX_REQUEST, AuditLoopError, _read
from mdca.local_server import AUDIT_LOOP_ROUTE, create_server
from test_replay import thermal_case


def _case(document, *, bom=False):
    text = ("\ufeff" if bom else "") + json.dumps(document, ensure_ascii=False)
    return {"text": text, "sha256": sha256(text.encode()).hexdigest()}


class AuditLoopTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "audit-runs"
        self.server = create_server(audit_root=self.root)
        thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": .01})
        thread.start()

        def close():
            self.server.shutdown()
            self.server.server_close()
            thread.join()

        self.addCleanup(close)

    def request(self, payload, *, headers=None):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=8)
        try:
            request_headers = {"Host": self.server.host, "Origin": self.server.origin,
                               "Content-Type": "application/json", "X-MDCA-Request": "preview-v1"}
            request_headers.update(headers or {})
            body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            conn.request("POST", AUDIT_LOOP_ROUTE, body, request_headers)
            response = conn.getresponse()
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def start(self, cases, **updates):
        payload = {"action": "run", "confirmed": True, "design_id": "合成设计",
                   "version": "v1", "point_id": "op-01", "cases": cases, **updates}
        status, data = self.request(payload)
        self.assertEqual(status, 200, data)
        return data["run"]

    def test_archive_reader_uses_bounded_blocks_and_inclusive_limit(self):
        self.root.mkdir()
        path = self.root / "artifact.json"
        path.write_bytes(b"{}")
        with path.open("rb") as stream:
            with patch.object(stream, "read", wraps=stream.read) as read, patch.object(Path, "open", return_value=stream):
                self.assertEqual(_read(self.root, path.name), b"{}")
                self.assertTrue(all(0 < call.args[0] <= 64 * 1024 for call in read.call_args_list))

        content = bytes(range(251)) * 400
        limit = len(content)
        path.write_bytes(content)
        self.assertEqual(_read(self.root, path.name, limit), content)

        # 文件在下一块读取前增长，仍应探测到超过上限的字节。
        with path.open("ab") as writer, path.open("rb") as stream:
            original_read = stream.read

            def grow_after_first_read(size):
                block = original_read(size)
                if stream.tell() == len(block):
                    writer.write(b"!")
                    writer.flush()
                return block

            with patch.object(stream, "read", side_effect=grow_after_first_read), patch.object(Path, "open", return_value=stream):
                with self.assertRaises(AuditLoopError) as caught:
                    _read(self.root, path.name, limit)
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "audit_archive_mismatch"))
        self.assertEqual(path.stat().st_size, limit + 1)

        path.write_bytes(b"")
        self.assertEqual(_read(self.root, path.name, 0), b"")

    def test_inspect_inputs_matches_formal_precheck_without_archive_access(self):
        good = thermal_case("good")
        good["description"] = r"C:\synthetic-private\input.json"
        wrong_unit = thermal_case("wrong-unit")
        wrong_unit["params"]["Pcu"]["unit"] = "wrong"
        nonformal = {**thermal_case("nonformal"), "engineering_audit": {}}
        duplicate = _case(thermal_case("duplicate"))
        duplicate_json = _case(thermal_case("duplicated-key"))
        duplicate_json["text"] = duplicate_json["text"].replace('"Tw":', '"Tw": 1, "Tw":')
        duplicate_json["sha256"] = sha256(duplicate_json["text"].encode()).hexdigest()
        forms = [_case(good, bom=True), _case(nonformal), duplicate, duplicate_json,
                 {"read_error": "invalid_case_utf8"}, duplicate,
                 {**_case(thermal_case("wrong-hash")), "sha256": "0" * 64}, _case(wrong_unit)]
        payload = {"action": "inspect_inputs", "cases": forms}
        raw = b"\xef\xbb\xbf" + json.dumps(payload, ensure_ascii=False, indent=2).encode()
        with (patch("mdca.audit_loop._archive_root", side_effect=AssertionError),
              patch("mdca.audit_loop.TemporaryDirectory", side_effect=AssertionError),
              patch("mdca.audit_loop.archive_run", side_effect=AssertionError),
              patch("mdca.audit_loop._load", side_effect=AssertionError)):
            status, result = self.request(raw)
        self.assertEqual(status, 200)
        self.assertEqual(set(result), {"request_sha256", "cases"})
        self.assertEqual(result["request_sha256"], sha256(raw).hexdigest())
        self.assertNotIn("synthetic-private", json.dumps(result))
        self.assertFalse(self.root.exists())
        rows = result["cases"]
        self.assertEqual([row["case_id"] for row in rows],
                         ["good", None, "duplicate", None, None, "duplicate", None, "wrong-unit"])
        self.assertEqual([row["failure"]["code"] if row["failure"] else None for row in rows],
                         [None, "not_formal_case", "duplicate_case_id", "invalid_case_json",
                          "invalid_case_utf8", "duplicate_case_id", "case_hash_mismatch", None])
        self.assertEqual(rows[6]["input_sha256"], sha256(forms[6]["text"].encode()).hexdigest())
        run = self.start(forms)
        for row, archived in zip(rows, run["cases"]):
            self.assertEqual(row, {key: archived[key] for key in ("sequence", "case_id", "input_sha256", "failure")})
        with self.subTest("confirmation cannot use inspection digest"):
            self.assertEqual(self.request({**payload, "action": "run", "request_sha256": result["request_sha256"]}),
                             (400, {"error": "audit_confirmation_required"}))

    def test_inspect_inputs_rejects_extra_fields_and_retains_request_limits(self):
        good = _case(thermal_case())
        payload = {"action": "inspect_inputs", "cases": [good]}
        for invalid in ({**payload, "confirmed": True}, {**payload, "ref": {}},
                        {**payload, "design_id": "test"}, {**payload, "request_sha256": "0" * 64},
                        {**payload, "cases": []}, {**payload, "cases": {}}, {**payload, "cases": [good] * 21}):
            self.assertEqual(self.request(invalid), (400, {"error": "invalid_audit_request"}))
        self.assertEqual(self.request(payload, headers={"Content-Length": str(MAX_REQUEST + 1)}),
                         (413, {"error": "audit_request_too_large"}))
        exactly = good["text"].ljust(MAX_CASE_BYTES)
        over = exactly + " "
        boundary = [{"text": text, "sha256": sha256(text.encode()).hexdigest()} for text in (exactly, over)]
        status, result = self.request({**payload, "cases": boundary})
        self.assertEqual(status, 200)
        self.assertIsNone(result["cases"][0]["failure"])
        self.assertEqual(result["cases"][1]["failure"], {"stage": "input", "code": "case_too_large"})
        self.assertEqual(result["cases"][1]["input_sha256"], boundary[1]["sha256"])
        self.assertEqual(self.request({**payload, "cases": [{"read_error": "invalid_case_utf8"}] * 20})[0], 200)
        self.assertFalse(self.root.exists())

    def test_formal_run_retains_bom_report_and_replays_with_independent_receipt(self):
        form = _case(thermal_case(), bom=True)
        first = self.start([form])
        uri = first["ref"]
        folder = self.root / uri["run_id"]
        receipt = folder / "audit-loop.json"
        self.assertEqual(sha256(receipt.read_bytes()).hexdigest(), uri["sha256"])
        self.assertEqual((folder / "000001.input.json").read_bytes(), form["text"].encode())
        self.assertEqual(first["counts"]["archived"], 1)
        self.assertEqual(first["required_total"], 2)
        self.assertEqual(first["required_executed"], 2)
        self.assertEqual(self.request({"action": "open", "ref": uri}), (200, {"run": first}))
        status, data = self.request({"action": "report", "ref": uri, "sequence": 1})
        self.assertEqual(status, 200)
        self.assertEqual(data["report"]["engineering_audit"]["purpose"], "thermal")
        status, data = self.request({"action": "replay", "ref": uri, "confirmed": True})
        self.assertEqual(status, 200, data)
        self.assertNotEqual(data["run"]["ref"], uri)
        self.assertEqual(data["run"]["replayed_from"], uri)
        self.assertEqual(data["comparison"]["entries"][0]["comparison"], "same_engineering")
        self.assertEqual(sha256(receipt.read_bytes()).hexdigest(), uri["sha256"])

    def test_mixed_failure_is_independent_and_preview_never_runs(self):
        duplicate = _case(thermal_case("duplicate"))
        preview = _case({**thermal_case("preview"), "preview_version": 1})
        wrong_hash = {**_case(thermal_case("bad-hash")), "sha256": "0" * 64}
        source = thermal_case("unbound")
        source["sources"] = [{"path": "C:/synthetic-private-source.txt"}]
        run = self.start([duplicate, preview, wrong_hash, duplicate,
                          _case(source), _case(thermal_case("good"))])
        self.assertEqual(run["archive_status"], "partial")
        self.assertEqual([row["failure"]["code"] for row in run["cases"][:-1]],
                         ["duplicate_case_id", "not_formal_case", "case_hash_mismatch",
                          "duplicate_case_id", "missing_source_binding"])
        self.assertEqual(run["cases"][-1]["case_id"], "good")
        self.assertNotIn("synthetic-private-source", json.dumps(run))
        status, data = self.request({"action": "report", "ref": run["ref"], "sequence": 6})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["report"]["case_id"], "good")
        status, replayed = self.request({"action": "replay", "ref": run["ref"], "confirmed": True})
        self.assertEqual(status, 200, replayed)
        self.assertEqual(replayed["run"]["counts"], run["counts"])
        self.assertEqual(replayed["run"]["cases"][-1]["case_id"], "good")

    def test_user_file_read_failures_allow_following_inputs_and_survive_replay(self):
        run = self.start([{"read_error": "invalid_case_utf8"}, {"read_error": "case_too_large"},
                          {"read_error": "case_read_failed"}, {"read_error": "PASS"}, {"read_error": "case_too_large", "sha256": "a"*64},
                          _case(thermal_case("readable"))])
        self.assertEqual(run["counts"]["archived"], 1)
        self.assertEqual(run["counts"]["failed"], 5)
        codes = ["invalid_case_utf8", "case_too_large", "case_read_failed",
                 "invalid_case_payload", "invalid_case_payload"]
        for case, code in zip(run["cases"], codes):
            self.assertEqual(case["failure"], {"stage": "input", "code": code})
            self.assertIsNone(case["input_sha256"])
            self.assertIsNone(case["entry"])
            self.assertIsNone(case["engineering_status"])
        folder = self.root / run["ref"]["run_id"]
        self.assertEqual([p.name for p in folder.glob("*.input.json")], ["000001.input.json"])
        self.assertEqual(self.request({"action": "open", "ref": run["ref"]}), (200, {"run": run}))
        status, replayed = self.request({"action": "replay", "ref": run["ref"], "confirmed": True})
        self.assertEqual(status, 200, replayed)
        self.assertEqual(replayed["run"]["cases"], run["cases"])

    def test_replay_updates_view_digest_without_changing_case_summary(self):
        times = ("2026-12-25T10:00:00+00:00", "2026-12-25T10:00:01+00:00")
        with patch("mdca.audit_core.now_iso", return_value=times[0]):
            run = self.start([{"read_error": "case_read_failed"}, _case(thermal_case())])
        with patch("mdca.audit_core.now_iso", return_value=times[1]):
            status, replayed = self.request({"action": "replay", "ref": run["ref"], "confirmed": True})
        self.assertEqual(status, 200, replayed)
        after = replayed["run"]
        self.assertEqual(after["cases"], run["cases"])
        for summary, timestamp in zip((run, after), times):
            status, report = self.request({"action": "report", "ref": summary["ref"], "sequence": 2,
                                           "report_format": "json_text"})
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(report["report_json"])["provenance"]["audited_at"], timestamp)
            digest = sha256(report["report_json"].encode()).hexdigest()
            self.assertEqual(summary["report_view_sha256"], [None, digest])
            self.assertEqual(report["binding"]["report_view_sha256"], digest)
        self.assertNotEqual(run["report_view_sha256"], after["report_view_sha256"])

    def test_comparison_lost_coverage_and_cross_context_no_value_comparison(self):
        first = self.start([_case(thermal_case(tw=50))])
        second = self.start([_case(thermal_case(tw=None))], version="v2")
        status, data = self.request({"action": "compare", "before": first["ref"], "after": second["ref"]})
        self.assertEqual(status, 200)
        row = data["comparison"]["entries"][0]
        self.assertTrue(any(x["code"] == "coverage_lost" and x["path"].startswith("/checks/")
                            for x in row["coverage_events"]))
        self.assertFalse(any(x["code"] == "anomaly_resolved" for x in row["coverage_events"]))
        other = self.start([_case(thermal_case(tw=None))], point_id="other")
        status, data = self.request({"action": "compare", "before": first["ref"], "after": other["ref"]})
        self.assertEqual(status, 200)
        self.assertFalse(data["comparison"]["comparable"])
        self.assertEqual(data["comparison"]["entries"][0]["changes"], [])
        self.assertEqual(data["comparison"]["entries"][0]["engineering_comparability"], "operating_context_changed")

    def test_compare_unavailable_cases_preserve_executed_node_coverage(self):
        full = thermal_case("with-source")
        partial = thermal_case("partial")
        partial["reported"]["Tr"] = 55
        retained = _case(thermal_case("retained"))
        before = self.start([_case(full), _case(partial), retained])
        report_status, result = self.request({"action": "report", "ref": before["ref"], "sequence": 2})
        self.assertEqual(report_status, 200)
        checks = {row["check"]: row for row in result["report"]["engineering_audit"]["checks"]}
        thermal = checks["I1_thermal_kcl"]
        self.assertEqual((thermal["status"], thermal["nodes"]["Tw"]["status"]), ("PARTIAL", "EXECUTED"))
        self.assertEqual(thermal["nodes"]["Tr"]["status"], "SKIPPED")

        missing_source = {**full, "sources": [{"path": "synthetic-missing.csv", "sha256": "0" * 64}]}
        after = self.start([_case(missing_source), retained])
        self.assertEqual(after["cases"][0]["failure"]["code"], "missing_source_binding")
        status, response = self.request({"action": "compare", "before": before["ref"], "after": after["ref"]})
        self.assertEqual(status, 200)
        entries = {e["comparison"]: e for e in response["comparison"]["entries"]}
        for outcome, i1_status in (("unavailable", "EXECUTED"), ("unpaired", "PARTIAL")):
            with self.subTest(outcome=outcome):
                base1, base2 = "/checks/I1_thermal_kcl", "/checks/I2_implied_resistance"
                expected = [(base1, i1_status), (base1 + "/nodes/Tw", "EXECUTED"),
                            (base2, "EXECUTED"), (base2 + "/nodes/Tw", "EXECUTED")]
                self.assertEqual(entries[outcome]["coverage_events"], [
                    {"code": "coverage_lost", "path": path, "before": prior, "after": None}
                    for path, prior in expected
                ])
        self.assertEqual(entries["same_engineering"]["coverage_events"], [])

    def test_compare_serves_thermal_method_and_load_case_evidence(self):
        def start(tw, method, load_case):
            case = thermal_case(tw=tw)
            case["params"]["Pcu"]["palette"]["load_case"] = "continuous"
            case["reported"]["Tw"] = {"value": tw, "unit": "C",
                                      "palette": {"method": method, "load_case": load_case}}
            return self.start([_case(case)])["ref"]

        before = start(50, "measured", "continuous")
        for load_case in ("continuous", "peak"):
            after = start(53.333333333333336, "analytic", load_case)
            status, data = self.request({"action": "compare", "before": before, "after": after})
            self.assertEqual(status, 200)
            entry, = data["comparison"]["entries"]
            if load_case == "peak":
                self.assertEqual(entry["engineering_comparability"], "operating_context_changed")
                self.assertEqual(entry["comparability_paths"],
                                 ["/params/Pcu/palette/load_case", "/reported/Tw/palette/load_case"])
                self.assertFalse(entry["coverage_events"])
            else:
                event, = entry["coverage_events"]
                self.assertEqual(event["code"], "anomaly_resolution_needs_review")
                self.assertEqual(event["reason"], "measurement_basis_changed")
                evidence, = event["measurement_basis_changes"]
                self.assertEqual(evidence["before"],
                                 [{"path": "/input/reported/Tw/palette/method", "value": "measured"}])
                self.assertEqual(evidence["after"],
                                 [{"path": "/input/reported/Tw/palette/method", "value": "analytic"}])

    def test_compare_limits_thermal_resolution_after_declaration_changes(self):
        def start(tw, palette, *, meta_load=None):
            case = thermal_case(tw=tw)
            if palette is not None:
                case["reported"]["Tw"] = {"value": tw, "unit": "C", "palette": palette}
            if meta_load:
                case["meta"] = {"load_case": meta_load}
            return self.start([_case(case)])["ref"]

        measured = {"method": "measured"}
        missing_method = {}
        corrected = 53.333333333333336
        before = start(50, measured)
        old_scalar = start(50, None)
        for label, prior, palette, reason in (
            ("omitted method", before, missing_method, "input_basis_weakened"),
            ("scalar replacement", before, None, "input_basis_weakened"),
            ("legacy pair", old_scalar, None, None),
            ("first method declaration", old_scalar, measured, None),
            ("conflicting temperature type", before, {**measured, "temp_basis": "hotspot"},
             "measurement_basis_changed"),
        ):
            with self.subTest(label=label):
                after = start(corrected, palette)
                status, data = self.request({"action": "compare", "before": prior, "after": after})
                self.assertEqual(status, 200)
                event, = data["comparison"]["entries"][0]["coverage_events"]
                code = "anomaly_resolution_needs_review" if reason else "anomaly_resolved"
                self.assertEqual((event["code"], event.get("reason")), (code, reason))
                if reason == "input_basis_weakened":
                    self.assertEqual(event["measurement_basis_changes"], [{
                        "before": [{"path": "/input/reported/Tw/palette/method", "value": "measured"}],
                        "after": [],
                    }])
                if reason == "measurement_basis_changed":
                    evidence, = event["measurement_basis_changes"]
                    self.assertIn({"path": "/input/limits/temperature_type", "value": "mean"}, evidence["after"])
                    self.assertIn({"path": "/input/reported/Tw/palette/temp_basis", "value": "hotspot"},
                                  evidence["after"])

        for meta_load, next_load, paths in (
            (None, "peak", ["/reported/Tw/palette/load_case"]),
            ("peak", "continuous", ["/meta", "/reported/Tw/palette/load_case"]),
        ):
            with self.subTest(meta_load=meta_load, next_load=next_load):
                prior = start(50, {**measured, "load_case": "continuous"}, meta_load=meta_load)
                after = start(corrected, {**measured, "load_case": next_load}, meta_load=meta_load)
                status, data = self.request({"action": "compare", "before": prior, "after": after})
                self.assertEqual(status, 200)
                entry, = data["comparison"]["entries"]
                self.assertEqual(entry["engineering_comparability"], "operating_context_changed")
                self.assertEqual(entry["comparability_paths"], paths)
                self.assertFalse(entry["coverage_events"])

    def test_load_case_conflict_paths_survive_open_and_replay(self):
        conflicting = thermal_case("conflicting")
        ordinary = thermal_case("ordinary")
        for case, load in ((conflicting, "peak"), (ordinary, "continuous")):
            case["params"]["Pcu"]["palette"]["load_case"] = "continuous"
            case["reported"]["Tw"] = {"value": case["reported"]["Tw"], "unit": "C",
                                      "palette": {"load_case": load}}
        run = self.start([_case(conflicting), _case(ordinary)])
        paths = ["/params/Pcu/palette/load_case", "/reported/Tw/palette/load_case"]
        self.assertEqual(run["cases"][0]["load_case_conflict_paths"], paths)
        self.assertEqual(run["cases"][0]["engineering_status"], "PASS")
        self.assertNotIn("load_case_conflict_paths", run["cases"][1])
        self.assertEqual(self.request({"action": "open", "ref": run["ref"]}), (200, {"run": run}))

        status, replayed = self.request({"action": "replay", "ref": run["ref"], "confirmed": True})
        self.assertEqual(status, 200)
        self.assertEqual(replayed["run"]["cases"], run["cases"])
        compared, control = replayed["comparison"]["entries"]
        self.assertEqual(compared["engineering_comparability"], "operating_context_changed")
        self.assertEqual(compared["comparability_paths"], paths)
        self.assertEqual(control["engineering_comparability"], "comparable")
        self.assertEqual(self.request({"action": "open", "ref": replayed["run"]["ref"]}),
                         (200, {"run": replayed["run"]}))

    def test_explicit_load_case_changes_and_withdrawals_limit_comparison(self):
        def start(tw, field, load):
            case = thermal_case(tw=tw)
            if field == "Tw":
                case["reported"]["Tw"] = {"value": tw, "unit": "C", "palette": {"load_case": load}}
            elif field:
                case["params"][field]["palette"]["load_case"] = load
            return self.start([_case(case)])["ref"]

        reported = start(50, "Tw", "continuous")
        params = start(50, "Pcu", "continuous")
        corrected = 53.333333333333336
        reported_path = "/reported/Tw/palette/load_case"
        pcu_path = "/params/Pcu/palette/load_case"
        for before, field, load, reason, paths in (
            (reported, "Tw", "rated", "operating_context_changed", [reported_path]),
            (reported, "Tw", "short_circuit", "operating_context_changed", [reported_path]),
            (params, "Pfe", "peak", "operating_context_changed", [pcu_path, "/params/Pfe/palette/load_case"]),
            (reported, None, None, "context_unavailable", [reported_path]),
            (params, None, None, "context_unavailable", [pcu_path]),
        ):
            with self.subTest(field=field, load=load, paths=paths):
                after = start(corrected, field, load)
                status, response = self.request({"action": "compare", "before": before, "after": after})
                self.assertEqual(status, 200)
                entry, = response["comparison"]["entries"]
                self.assertEqual(entry["engineering_comparability"], reason)
                self.assertEqual(entry["comparability_paths"], paths)
                self.assertFalse(entry["coverage_events"])

    def test_compare_explains_incomparable_paths_for_matching_batch_only(self):
        initial = thermal_case("same-case", tw=50)
        changed = thermal_case("same-case", tw=None)
        changed["params"]["Ta"]["value"] += 1
        changed["limits"]["temperature_type"] = "hotspot"
        changed["meta"] = {"synthetic/private~field": "C:/synthetic-private"}
        before = self.start([_case(initial)])
        for updates, reason, paths in (
            ({}, "operating_context_changed", ["/limits/temperature_type", "/meta", "/params/Ta/value"]),
            ({"point_id": "other"}, "operating_context_changed", None),
            ({"design_id": "other"}, "design_changed", None),
        ):
            with self.subTest(updates=updates):
                after = self.start([_case(changed)], **updates)
                status, response = self.request({"action": "compare", "before": before["ref"], "after": after["ref"]})
                self.assertEqual(status, 200)
                row, = response["comparison"]["entries"]
                self.assertEqual(row["engineering_comparability"], reason)
                self.assertEqual(row.get("comparability_paths"), paths)
                self.assertFalse(any(item["path"].startswith("/input/fields") for item in row["changes"]))
                events = {event["code"] for event in row["coverage_events"]}
                self.assertIn("coverage_lost", events)
                self.assertNotIn("anomaly_resolved", events)

    def test_replay_projects_only_comparison_entry_paths(self):
        from mdca.audit_loop import _comparison

        original = self.start([_case(thermal_case())])
        public = ["/meta", "/params/Pcu/unit"]
        hidden = ["[本地或外部引用已隐藏]"] * 2

        def compare_with_paths(before, after):
            comparison = _comparison(before, after)
            comparison["comparability_paths"] = public
            comparison["entries"][0].update(
                comparability_paths=[*public, "/private/to-drop"],
                changes=[{"before": {"comparability_paths": public}}]
            )
            return comparison

        with patch("mdca.audit_loop._comparison", side_effect=compare_with_paths):
            status, result = self.request({"action": "replay", "ref": original["ref"], "confirmed": True})
        self.assertEqual(status, 200)
        comparison = result["comparison"]
        self.assertEqual(comparison["comparability_paths"], hidden)
        entry, = comparison["entries"]
        self.assertEqual(entry["comparability_paths"], public)
        self.assertEqual(entry["changes"][0]["before"]["comparability_paths"], hidden)

    def test_compare_mixed_and_empty_runs_preserves_original_sequence(self):
        failed = _case({"schema": "1.0", "case_id": "not-formal", "preview_version": 1})
        mixed = self.start([failed, _case(thermal_case())])
        complete = self.start([_case(thermal_case())])
        empty = self.start([failed])
        self.assertIsNone(mixed["cases"][0]["entry"])
        self.assertEqual(mixed["cases"][1]["entry"], 1)
        for previous, subsequent in ((mixed, complete), (complete, empty), (empty, empty)):
            with self.subTest(before=previous["archive_status"], after=subsequent["archive_status"]):
                status, data = self.request({"action": "compare", "before": previous["ref"],
                                             "after": subsequent["ref"]})
                self.assertEqual(status, 200)
                self.assertFalse(data["comparison"]["comparable"])
                if previous is mixed:
                    trace = data["comparison"]["entries"][0]["before"]
                    self.assertEqual((trace["sequence"], trace["case_sequence"]), (1, 2))
                if previous is complete and subsequent is empty:
                    self.assertIn("coverage_lost", {
                        event["code"] for row in data["comparison"]["entries"]
                        for event in row["coverage_events"]
                    })

    def test_report_binding_tracks_same_case_across_reordered_runs_and_failures(self):
        failed = _case({"schema": "1.0", "case_id": "not-formal", "preview_version": 1})
        before_input = _case(thermal_case("same-case", tw=50), bom=True)
        after_input = _case(thermal_case("same-case", tw=50.15))
        other = _case(thermal_case("other-case", tw=None))
        before = self.start([failed, before_input, other])
        after = self.start([other, failed, after_input])
        status, comparison = self.request({"action": "compare", "before": before["ref"], "after": after["ref"]})
        self.assertEqual(status, 200)
        paired = next(row for row in comparison["comparison"]["entries"]
                      if (row["before"] or {}).get("case_id") == "same-case")
        hashes = []
        for side, run, source, sequence, entry, failed_sequence in (
            ("before", before, before_input, 2, 1, 1), ("after", after, after_input, 3, 2, 2)
        ):
            ref = run["ref"]
            self.assertEqual((paired[side]["case_sequence"], paired[side]["sequence"]), (sequence, entry))
            status, opened = self.request({"action": "open", "ref": ref})
            self.assertEqual(status, 200)
            status, payload = self.request({"action": "report", "ref": ref, "sequence": sequence})
            self.assertEqual(status, 200)
            body_hash = payload["report"]["engineering_audit"]["case_hash"]
            hashes.append(body_hash)
            self.assertEqual(payload["binding"], {
                "ref": ref, "sequence": sequence, "case_id": "same-case",
                "input_sha256": source["sha256"], "case_hash": body_hash,
                "report_view_sha256": sha256(json.dumps(payload["report"], ensure_ascii=False,
                                                        separators=(",", ":")).encode()).hexdigest(),
            })
            self.assertNotEqual(body_hash, source["sha256"])
            for summary in (run, opened["run"], comparison[side]):
                self.assertEqual(summary["cases"][sequence - 1]["case_hash"], body_hash)
                self.assertIsNone(summary["cases"][failed_sequence - 1]["case_hash"])
                self.assertIsNone(summary["report_view_sha256"][failed_sequence - 1])
                self.assertEqual(summary["report_view_sha256"][sequence - 1],
                                 payload["binding"]["report_view_sha256"])
            self.assertEqual(self.request({"action": "report", "ref": ref, "sequence": failed_sequence}),
                             (404, {"error": "audit_report_not_found"}))
        self.assertNotEqual(*hashes)

    def test_report_binding_preserves_legacy_report_without_case_hash(self):
        from mdca.replay import _audit

        def legacy_audit(*args, **kwargs):
            report, view, metadata = _audit(*args, **kwargs)
            report["engineering_audit"].pop("case_hash")
            return report, view, metadata

        with patch("mdca.replay._audit", side_effect=legacy_audit):
            run = self.start([_case(thermal_case())])
        ref = run["ref"]
        folder = self.root / ref["run_id"]
        original_files = {path: path.read_bytes() for path in folder.iterdir() if path.is_file()}
        status, data = self.request({"action": "report", "ref": ref, "sequence": 1})
        self.assertEqual(status, 200)
        self.assertNotIn("case_hash", data["report"]["engineering_audit"])
        self.assertIsNone(data["binding"]["case_hash"])
        self.assertIsNone(run["cases"][0]["case_hash"])
        status, text = self.request({"action": "report", "ref": ref, "sequence": 1,
                                     "report_format": "json_text"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(text["report_json"]), data["report"])
        self.assertEqual(text["binding"], data["binding"])
        self.assertIsNone(text["binding"]["case_hash"])
        self.assertEqual(original_files, {path: path.read_bytes() for path in original_files})

    def test_report_text_digest_distinguishes_different_views_with_same_case_hash(self):
        runs = []
        for suffix, desc in (("A", "试验 A"), ("B", r"C:\synthetic-private\description.txt")):
            doc = thermal_case("same-case", tw=50)
            doc["description"] = desc
            doc["audit_draft"] = {"fields": {"reported.Tw": {"evidence": f"SYN-EVIDENCE-{suffix}"}}}
            run = self.start([_case(doc)])
            request = {"action": "report", "ref": run["ref"], "sequence": 1}
            status, json_text = self.request({**request, "report_format": "json_text"})
            self.assertEqual(status, 200)
            self.assertEqual(set(json_text), {"report_json", "binding"})
            status, legacy = self.request(request)
            self.assertEqual(status, 200)
            self.assertEqual(legacy["report"], json.loads(json_text["report_json"]))
            self.assertEqual(legacy["binding"], json_text["binding"])
            digest = sha256(json_text["report_json"].encode("utf-8")).hexdigest()
            self.assertEqual(digest, json_text["binding"]["report_view_sha256"])
            self.assertEqual(run["report_view_sha256"], [digest])
            self.assertNotIn("synthetic-private", json_text["report_json"])
            runs.append((run, json_text))
        ((before, first), (after, second)) = runs
        self.assertEqual((before["cases"][0]["engineering_status"], after["cases"][0]["engineering_status"]),
                         ("BLOCK", "BLOCK"))
        self.assertEqual(first["binding"]["case_hash"], second["binding"]["case_hash"])
        self.assertNotEqual(first["binding"]["report_view_sha256"], second["binding"]["report_view_sha256"])
        self.assertNotEqual(sha256(first["report_json"].encode()).hexdigest(),
                            second["binding"]["report_view_sha256"])
        self.assertEqual(json.loads(second["report_json"])["description"], "[本地或外部引用已隐藏]")
        for bad_format in (None, "", "json", True, 1, [], {}):
            with self.subTest(report_format=bad_format):
                self.assertEqual(self.request({**request, "report_format": bad_format}),
                                 (400, {"error": "invalid_audit_request"}))
        self.assertEqual(self.request({"action": "open", "ref": after["ref"], "report_format": "json_text"}),
                         (400, {"error": "invalid_audit_request"}))

    def test_evidence_is_unverified_and_replayed_separately(self):
        form = _case(thermal_case())
        claim = {"result_type": "SteadyState", "sha256": "b" * 64, "line": 2, "section": "合成",
                 "field": "温度", "value": "0.00", "unit": "C", "result_origin": "existing_solution",
                 "recalculation_evidence_ref": "log#2"}
        first = self.start([form], evidence={"results": [claim]})
        row = first["evidence"]["results"][0]
        self.assertEqual(first["evidence"]["status"], "unverified")
        self.assertEqual(row["value"], "0.00")
        self.assertIn("result_origin_conflict", row["origin"]["reasons"])
        second = self.start([form], version="v2")
        self.assertEqual(first["cases"], second["cases"])
        status, data = self.request({"action": "compare", "before": first["ref"], "after": second["ref"]})
        self.assertEqual(status, 200)
        self.assertTrue(data["comparison"]["evidence_changed"])
        status, data = self.request({"action": "replay", "ref": first["ref"], "confirmed": True})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["run"]["evidence"], first["evidence"])

    def test_http_validation_limits_and_archive_tampering(self):
        payload = {"action": "run", "confirmed": True, "design_id": "test", "version": "v1",
                   "point_id": "point", "cases": [_case(thermal_case())]}
        for request, status, error in (
            ({**payload, "confirmed": 1}, 400, "audit_confirmation_required"),
            ({**payload, "root": "C:/synthetic-private"}, 400, "invalid_audit_request"),
            ({"action": "open", "ref": {"run_id": "../outside", "sha256": "a" * 64}}, 400, "invalid_audit_request"),
            ({"action": "open", "ref": {"run_id": "a" * 32, "sha256": "a" * 64}}, 404, "audit_run_not_found"),
        ):
            self.assertEqual(self.request(request), (status, {"error": error}))
        self.assertEqual(self.request(payload, headers={"Origin": "null"})[0], 403)
        self.assertEqual(self.request(payload, headers={"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.request(payload, headers={"Content-Length": str(MAX_REQUEST + 1)}),
                         (413, {"error": "audit_request_too_large"}))
        run = self.start(payload["cases"])
        opened = {"action": "open", "ref": run["ref"]}
        with patch("mdca.local_server.MAX_AUDIT_RESPONSE", 5):
            self.assertEqual(self.request(opened), (413, {"error": "audit_response_too_large"}))
        folder = self.root / run["ref"]["run_id"]
        artifact = folder / "000001.input.json"
        artifact.write_bytes(artifact.read_bytes() + b" ")
        self.assertEqual(self.request(opened), (409, {"error": "audit_archive_mismatch"}))

    def test_open_rejects_reissued_receipt_swapping_formal_case_identity(self):
        first = _case(thermal_case("case-A", tw=50))
        second = _case(thermal_case("case-B", tw=None))
        run = self.start([first, second])
        self.assertEqual([case["engineering_status"] for case in run["cases"]], ["BLOCK", "INCOMPLETE"])
        folder = self.root / run["ref"]["run_id"]
        path = folder / "audit-loop.json"
        receipt = json.loads(path.read_bytes())
        receipt["cases"][0]["entry"], receipt["cases"][1]["entry"] = 2, 1
        raw = json.dumps(receipt).encode()
        path.write_bytes(raw)
        ref = {**run["ref"], "sha256": sha256(raw).hexdigest()}
        self.assertEqual(self.request({"action": "open", "ref": ref}),
                         (409, {"error": "audit_archive_mismatch"}))

        # 即使完成标记也被替换，归档清单和正式输入仍能排除身份错配。
        original = {"case_id": "case-A", "input_sha256": first["sha256"], "entry": 1, "failure": None}
        other = {"case_id": "case-B", "input_sha256": second["sha256"], "entry": 2, "failure": None}
        for mutation in (
            [{**original, "entry": 2}, {**other, "entry": 1}],
            [{**original, "case_id": "case-X"}, other],
            [{**original, "input_sha256": second["sha256"]}, other],
            [original, {**other, "entry": 1}],
            [original],
            [{**original, "entry": True}, other],
        ):
            with self.subTest(cases=mutation):
                raw = json.dumps({**receipt, "cases": mutation}).encode()
                path.write_bytes(raw)
                digest = sha256(raw).hexdigest()
                (folder / ".audit-loop.complete").write_text(digest, encoding="ascii")
                self.assertEqual(self.request({"action": "open", "ref": {**ref, "sha256": digest}}),
                                 (409, {"error": "audit_archive_mismatch"}))

    def test_archive_rejects_directory_link(self):
        run = self.start([_case(thermal_case())])
        folder = self.root / run["ref"]["run_id"]
        moved = self.root / "synthetic-alias-target"
        folder.rename(moved)
        try:
            folder.symlink_to(moved, target_is_directory=True)
        except OSError:
            self.skipTest("当前系统没有创建测试符号链接的权限")
        self.assertEqual(self.request({"action": "open", "ref": run["ref"]}),
                         (409, {"error": "audit_archive_mismatch"}))

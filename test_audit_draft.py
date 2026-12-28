"""用合成案例验收浏览器草稿编制和既有正式归档入口。"""
from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from mdca import local_server, model_sessions

_MODEL = b"[Miscellaneous]\nT_Ambient=2.50e1\nAmbient_Temperature=30\n"


def case_request():
    fields = {}
    for field, value, unit in (
        ("params.Pcu", "50", "W"), ("params.Pfe", "10", "W"), ("params.Ta", "25", "C"),
        ("params.Rws", ".2", "K/W"), ("params.Rsa", ".3", "K/W"),
        ("reported.Tw", "55", "C"), ("limits.Tw_max", "155", "C"),
    ):
        fields[field] = dict(mode="manual", value=value, unit=unit, method="analytic", evidence="合成报告表3")
    for field in ("params.Peddy", "params.Tref", "params.alpha"):
        fields[field] = dict(mode="assumption", evidence="合成依据 D1")
    return dict(action="preview", case_id="SYN", design_id="设计-1",
                version="v1", point_id="P1", temperature_type="mean", fields=fields)


class DraftApiTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "audit"
        self.server = local_server.create_server(audit_root=self.root)
        worker = Thread(target=self.server.serve_forever, kwargs={"poll_interval": .01})
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)
        self.payload = case_request()

    def request(self, payload, route=local_server.AUDIT_DRAFT_ROUTE, token=None, revision=None, *, headers=None):
        headers = {"Origin": self.server.origin, "X-MDCA-Request": "preview-v1", "Content-Type": "application/json",
                   **(headers or {})}
        if token is not None:
            headers["X-MDCA-Session"] = token
        if revision is not None:
            headers["If-Match"] = revision
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=8)
        try:
            conn.request("POST", route, raw, headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read()), dict(response.getheaders())
        finally:
            conn.close()

    def upload(self, raw=_MODEL, token="create", revision=None):
        result = self.request(raw, local_server.PREVIEW_ROUTE, token, revision,
                              headers={"Content-Type": "application/octet-stream"})
        self.assertEqual(result[0], 200, result[1])
        return result[2]["X-MDCA-Session"], result[2]["ETag"], result[1]

    def confirm(self, token, revision, preview, *, line=2, references=None):
        claim = dict(file_sha256=preview["file_sha256"], mapping_version=preview["mapping_version"],
                     target="params.Ta", line_number=line, key="T_Ambient" if line == 2 else "Ambient_Temperature",
                     disambiguates=[3 if line == 2 else 2], source_unit="C", role="input", operating_point="P1",
                     basis="thermal_ambient_boundary", physical_definition="环境温度",
                     evidence_refs=references or [r"D:\private\evidence.csv"], palette=[["method", "measured"]])
        status, result, headers = self.request(dict(action="confirm", confirmation=claim),
                                               local_server.SESSION_ROUTE, token, revision)
        self.assertEqual(status, 200, result)
        return headers["ETag"]

    def preview(self, **kwargs):
        status, result, _ = self.request(self.payload, **kwargs)
        self.assertEqual(status, 200, result)
        return result

    def test_paste_preserves_original_values_without_session_or_archive(self):
        text = ("\ufefffield\tvalue\tunit\tmethod\tevidence\r\n"
                "Pcu\t+1.000e-1\tW\tanalytic\t合成报告表3\r\n"
                "params.Ta\t-25.00\tC\tmeasured\tSYN-01\r\n\r\n")
        with (patch.object(self.server.sessions, "get", side_effect=AssertionError),
              patch.object(self.server.sessions, "current_for_audit", side_effect=AssertionError),
              patch.object(self.server, "audit_lock", None),
              patch.object(local_server, "audit_loop", side_effect=AssertionError)):
            status, result, headers = self.request(dict(action="paste", text=text))
        self.assertEqual(status, 200)
        self.assertEqual(result, {"ready": True, "issues": [], "fields": {
            "params.Pcu": dict(mode="manual", value="+1.000e-1", unit="W", method="analytic",
                               evidence="合成报告表3"),
            "params.Ta": dict(mode="manual", value="-25.00", unit="C", method="measured",
                              evidence="SYN-01"),
        }})
        self.assertNotIn("X-MDCA-Session", headers)
        self.assertFalse(self.root.exists())

    def test_evidence_requires_declared_content_without_rewriting_valid_originals(self):
        bad = ("待补充", "待\u200b确\u2060认", "\u115f\u3164\u2800", "Ｎ．Ａ．", "T.B.D.",
               "\u034f\ufe0f", "not-available", "\u200b \u3000", "\ufff0", "\u0300", "T.\ufff0B.D.")
        for evidence in bad:
            with self.subTest(evidence=evidence):
                for field in ("params.Pcu", "params.Peddy"):
                    self.payload["fields"][field]["evidence"] = evidence
                result = self.preview()
                self.assertFalse(result["ready"])
                for field in ("params.Pcu", "params.Peddy"):
                    self.assertIn((field, "missing_evidence"),
                                  [(issue["field"], issue["code"]) for issue in result["issues"]])
                text = f"Pcu\t50\tW\tmeasured\t{evidence}\n"
                _, pasted, _ = self.request(dict(action="paste", text=text))
                self.assertFalse(pasted["ready"])
                self.assertEqual(pasted["issues"][0]["code"], "missing_evidence")
        for evidence in ("N.A.042", "TBD-74", "暂无-003", " 无载测量　试验 3.2 ", "Cafe\u0300-001", "Cafè-002"):
            with self.subTest(evidence=evidence):
                text = f"Pcu\t50\tW\tmeasured\t{evidence}\n"
                _, pasted, _ = self.request(dict(action="paste", text=text))
                self.assertTrue(pasted["ready"], pasted)
                self.assertEqual(pasted["fields"]["params.Pcu"]["evidence"], evidence)

    def test_paste_rejects_batch_and_reports_physical_lines(self):
        lines = [
            "field\tvalue\tunit\tmethod\tevidence",
            "Pcu\t10.00\tW\tanalytic\tSYN-01",
            "params.Pcu\t10\tW\tanalytic\tSYN-02",
            "Tw_max\t0\tC\tanalytic\tSYN-03",
            "Pfe\t=SUM(A1)\tW\tanalytic\tSYN-04",
            "Ta\t21\tC\tmeasured\t  =PRIVATE_PAYLOAD()",
            "Tw\t44\tK\tanalytic\tSYN-06",
            "Ts\t41\tC\tmapped\tSYN-07",
            "Tr\t42\tC\tanalytic\tD:/PRIVATE_PAYLOAD/a",
            "PCU_PRIVATE_PAYLOAD\t11\tW\tanalytic\tSYN-09",
            "",
            "alpha\tinvalid",
        ]
        status, result, _ = self.request(dict(action="paste", text="\n".join(lines)))
        self.assertEqual(status, 200)
        self.assertFalse(result["ready"])
        self.assertEqual(result["fields"], {})
        self.assertEqual([(issue["line"], issue["field"], issue["code"]) for issue in result["issues"]], [
            (3, "params.Pcu", "duplicate_field"),
            (4, "limits.Tw_max", "invalid_limit"),
            (5, "params.Pfe", "invalid_value"),
            (6, "params.Ta", "missing_evidence"),
            (7, "reported.Tw", "invalid_unit"),
            (8, "reported.Ts", "invalid_method"),
            (9, "reported.Tr", "missing_evidence"),
            (10, "", "unknown_field"),
            (11, "", "invalid_columns"),
            (12, "params.alpha", "invalid_columns"),
        ])
        self.assertNotIn("PRIVATE_PAYLOAD", json.dumps(result))
        self.assertFalse(self.root.exists())

    def test_paste_rejects_binding_and_limits_bytes_and_rows(self):
        row = "Pcu\t10\tW\tanalytic\tSYN-01"
        paste = dict(action="paste", text=row)
        self.assertEqual(self.request(dict(paste, model_sha256="0" * 64))[0], 400)
        self.assertEqual(self.request(dict(paste, text=1))[0], 400)
        self.assertEqual(self.request(dict(paste, text="\ud800"))[0], 400)
        self.assertEqual(self.request(paste, token="create")[0], 400)
        self.assertEqual(self.request(paste, revision='"1"')[0], 400)
        self.assertEqual(self.request(paste, headers={"Origin": "https://example.invalid"})[0], 403)
        status, result, _ = self.request(dict(paste, text=row + "\n" * (65536 - len(row))))
        self.assertEqual(status, 200)
        self.assertTrue(result["ready"])
        self.assertEqual(self.request(dict(paste, text="证" * 21846))[:2],
                         (413, {"error": "paste_text_too_large"}))
        status, result, _ = self.request(dict(paste, text="\n".join([row] * 13)))
        self.assertEqual(status, 200)
        self.assertEqual([(issue["line"], issue["code"]) for issue in result["issues"]],
                         [(13, "too_many_rows")])
        self.assertEqual(result["fields"], {})
        self.assertFalse(self.root.exists())

    def test_manual_preview_run_open_replay_and_defaults(self):
        result = self.preview()
        self.assertTrue(result["ready"], result)
        self.assertEqual(result, self.preview())
        text = result["text"]
        self.assertEqual(result["sha256"], sha256(text.encode()).hexdigest())
        document = json.loads(text)
        self.assertNotIn("sources", document)
        self.assertEqual(document["audit_draft"]["fields"]["params.Rws"]["value"], ".2")
        self.assertEqual(document["params"]["Pcu"]["palette"], {"method": "analytic"})
        for field in ("Peddy", "alpha", "Tref"):
            self.assertNotIn(field, document["params"])
            self.assertTrue(document["audit_draft"]["fields"][f"params.{field}"]["accepted"])
        self.assertFalse(self.root.exists())
        run = dict(self.payload, action="run", confirmed=False, sha256=result["sha256"])
        self.assertEqual(self.request(run)[0], 428)
        run["confirmed"] = True
        self.assertEqual(self.request(dict(run, point_id="P2"))[:2], (409, {"error": "draft_hash_mismatch"}))
        self.assertFalse(self.root.exists())
        status, archive, _ = self.request(run)
        self.assertEqual(status, 200, archive)
        summary = archive["run"]
        ref = summary["ref"]
        self.assertEqual((self.root / ref["run_id"] / "000001.input.json").read_bytes(), text.encode())
        self.assertEqual(self.request({"action": "open", "ref": ref}, local_server.AUDIT_LOOP_ROUTE)[:2],
                         (200, archive))
        status, replay, _ = self.request({"action": "replay", "ref": ref, "confirmed": True},
                                         local_server.AUDIT_LOOP_ROUTE)
        self.assertEqual(status, 200, replay)
        self.assertEqual(replay["comparison"]["entries"][0]["comparison"], "same_engineering")

    def test_invalid_records_and_private_data(self):
        original = self.payload["fields"]["params.Pcu"]
        cases = (
            ({"value": "NaN"}, "invalid_value"), ({"value": 10}, "invalid_value"),
            ({"value": "1e1000"}, "invalid_value"), ({"value": "1e-1000"}, "invalid_value"),
            ({"unit": "kW"}, "invalid_unit"), ({"evidence": "待确认"}, "missing_evidence"),
            ({"evidence": r"D:\private-secret\out.csv"}, "missing_evidence"),
            ({"verified": True}, "invalid_record"), ({"method": []}, "invalid_method"),
        )
        for update, code in cases:
            with self.subTest(code=code, update=update):
                self.payload["fields"]["params.Pcu"] = {**original, **update}
                result = self.preview()
                self.assertEqual([issue["code"] for issue in result["issues"]], [code])
                self.assertIsNone(result["text"])
                self.assertIsNone(result["sha256"])
                self.assertNotIn("private-secret", str(result))
        self.payload["fields"]["unknown"] = {}
        self.assertEqual(self.request(self.payload)[:2], (400, {"error": "invalid_draft_request"}))
        self.assertEqual(self.request(b'{"fields":{},"fields":{}}')[:2], (400, {"error": "invalid_json"}))

    def test_csv_is_unverified_and_explicit_zero_remains_declared(self):
        field = self.payload["fields"]["params.Peddy"] = dict(
            mode="manual", value="0", unit="W", evidence="表 1", method="fem",
            csv=dict(result_type="EMagnetic", sha256="a" * 64, line=3, field="Eddy",
                     value="0.0", unit="W", result_origin="unknown",
                     recalculation_run_id="", recalculation_evidence_ref=""),
        )
        preview = self.preview()
        self.assertTrue(preview["ready"], preview)
        document = json.loads(preview["text"])
        self.assertEqual(document["params"]["Peddy"]["value"], 0)
        self.assertEqual(document["audit_draft"]["fields"]["params.Peddy"]["csv"]["status"], "unverified")
        field["csv"]["recalculation_evidence_ref"] = "log-3"
        proof = json.loads(self.preview()["text"])["audit_draft"]["fields"]["params.Peddy"]["csv"]
        self.assertEqual((proof["status"], proof["result_origin"]), ("unverified", "unknown"))
        self.assertEqual(proof["origin"]["status"], "export_recalculation")
        self.assertIn("export_recalculation_isolated", proof["origin"]["reasons"])
        self.assertIn("recalculation_run_id", proof["origin"]["missing"])
        field["csv"]["recalculation_evidence_ref"] = ""
        field["csv"].update(result_origin="existing_solution", recalculation_run_id="run1")
        self.assertEqual(self.preview()["issues"][0]["code"], "invalid_csv_reference")
        field["csv"].update(result_origin="unknown", recalculation_run_id="", value="1")
        self.assertEqual(self.preview()["issues"][0]["code"], "csv_value_mismatch")

    def test_model_confirmed_pending_conflict_point_revoke_switch_and_expiry(self):
        manual = self.preview()
        token, revision, model = self.upload()
        self.payload["model_sha256"] = model["file_sha256"]
        self.payload["fields"]["params.Ta"] = {"mode": "mapped"}

        def preview():
            return self.preview(token=token, revision=revision)

        self.assertEqual(preview()["issues"][0]["code"], "mapping_unavailable")
        revision = self.confirm(token, revision, model)
        confirmed = preview()
        document = json.loads(confirmed["text"])
        proof = document["audit_draft"]["fields"]["params.Ta"]
        self.assertEqual(document["params"]["Ta"]["value"], 25)
        self.assertNotEqual(manual["sha256"], confirmed["sha256"])
        self.assertEqual((proof["raw_value"], proof["source"]["line_number"]), ("2.50e1", 2))
        self.assertEqual(proof["evidence_refs"], ["confirmation/1/evidence_refs/1"])
        self.assertNotIn("private", confirmed["text"])
        self.assertNotIn(token, confirmed["text"])
        self.payload["point_id"] = "P2"
        self.assertEqual(preview()["issues"][0]["code"], "mapping_point_mismatch")
        self.payload["point_id"] = "P1"
        old_revision = revision
        revision = self.confirm(token, revision, model, line=3)
        self.assertEqual(preview()["issues"][0]["code"], "mapping_conflict")
        run = dict(self.payload, action="run", confirmed=True, sha256=confirmed["sha256"])
        self.assertEqual(self.request(run, token=token, revision=old_revision)[:2],
                         (412, {"error": "stale_revision"}))
        self.assertEqual(self.request(run, token=token, revision=revision)[:2],
                         (409, {"error": "draft_not_ready"}))
        status, _, headers = self.request({"action": "revoke", "confirmation_id": 1},
                                          local_server.SESSION_ROUTE, token, revision)
        self.assertEqual(status, 200)
        revision = headers["ETag"]
        self.assertEqual(json.loads(preview()["text"])["params"]["Ta"]["value"], 30)
        self.assertEqual(self.request(run, token=token, revision=revision)[:2],
                         (409, {"error": "draft_hash_mismatch"}))
        current = preview()
        status, archive, _ = self.request(dict(run, sha256=current["sha256"]), token=token, revision=revision)
        self.assertEqual(status, 200, archive)
        _, revision, _ = self.upload(_MODEL.replace(b"30", b"31"), token, revision)
        self.assertEqual(self.request(self.payload, token=token, revision=revision)[:2],
                         (409, {"error": "draft_model_mismatch"}))
        with patch.object(model_sessions, "SESSION_IDLE_SECONDS", -1):
            expired, expired_revision, new_model = self.upload()
            self.payload["model_sha256"] = new_model["file_sha256"]
            self.assertEqual(self.request(self.payload, token=expired, revision=expired_revision)[:2],
                             (404, {"error": "session_not_found"}))

    def test_source_identity_survives_close_and_binds_all_confirmations(self):
        token_a, rev_a, model = self.upload()
        token_b, rev_b, _ = self.upload()
        rev_a = self.confirm(token_a, rev_a, model, references=["SYN-BOOK-A"])
        rev_b = self.confirm(token_b, rev_b, model, references=["SYN-BOOK-B"])
        self.payload["model_sha256"] = model["file_sha256"]
        self.payload["fields"]["params.Ta"] = {"mode": "mapped"}
        a = self.preview(token=token_a, revision=rev_a)
        b = self.preview(token=token_b, revision=rev_b)
        self.assertNotEqual(a["sha256"], b["sha256"])
        wrong = dict(self.payload, action="run", confirmed=True, sha256=a["sha256"])
        self.assertEqual(self.request(wrong, token=token_b, revision=rev_b)[:2],
                         (409, {"error": "draft_hash_mismatch"}))
        rev_b = self.confirm(token_b, rev_b, model, references=["SYN-BOOK-C", "/tmp/private"])
        both = self.preview(token=token_b, revision=rev_b)
        run = dict(wrong, sha256=both["sha256"])
        status, data, _ = self.request(run, token=token_b, revision=rev_b)
        self.assertEqual(status, 200, data)
        self.assertEqual(self.request({"action": "close"}, local_server.SESSION_ROUTE, token_b, rev_b)[0], 200)
        self.assertEqual(self.request(run, token=token_b, revision=rev_b)[:2], (404, {"error": "session_not_found"}))
        ref = data["run"]["ref"]
        stored = (self.root / ref["run_id"] / "000001.input.json").read_text(encoding="utf-8")
        self.assertNotIn("private", stored)
        records = json.loads(stored)["audit_draft"]["fields"]["params.Ta"]["confirmations"]
        self.assertEqual([record["evidence_ids"] for record in records], [["SYN-BOOK-B"], ["SYN-BOOK-C"]])
        self.assertEqual(len({record["sha256"] for record in records}), 2)
        self.assertEqual(self.request({"action": "open", "ref": ref}, local_server.AUDIT_LOOP_ROUTE)[:2],
                         (200, data))

    def test_request_boundary(self):
        self.assertEqual(self.request(self.payload, token="f" * 64)[:2],
                         (400, {"error": "unexpected_model_binding"}))
        self.assertEqual(self.request(self.payload, headers={"Origin": "https://example.test"})[0], 403)
        self.assertEqual(self.request(self.payload, headers={"Content-Type": "text/plain"})[0], 415)
        self.payload["model_sha256"] = "b" * 64
        self.assertEqual(self.request(self.payload, token="f" * 64)[:2],
                         (428, {"error": "revision_required"}))


if __name__ == "__main__":
    unittest.main()

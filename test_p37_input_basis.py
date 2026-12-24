"""从正式 HTTP 闭环验证 I1/I2 实际采用的申报与对比事件。"""

from copy import deepcopy
from hashlib import sha256
import unittest
from unittest.mock import patch

from mdca.audit_core import audit
import test_audit_loop as http_fixture
from test_replay import thermal_case


I1 = "I1_thermal_kcl"
I2 = "I2_implied_resistance"
DEFAULTS = {"Peddy": 0, "Tref": 20, "alpha": .00393}
PAIRS = (
    ("eddy50", "Peddy", 1.5, 50), ("eddy53", "Peddy", 1.5, 160 / 3),
    ("ref53", "Tref", 40, 160 / 3), ("ref51", "Tref", 40, 460 / 9),
    ("alphaLow", "alpha", .004, 52.8), ("alphaHigh", "alpha", .004, 53.8),
    ("zero", "Peddy", 0, 50), ("ref20", "Tref", 20, 160 / 3),
    ("cu", "alpha", .00393, 160 / 3),
)


def paired_documents():
    first, second = [], []
    for name, field, value, tw in PAIRS:
        case = thermal_case(name, tw)
        case["params"][field]["value"] = value
        changed = deepcopy(case)
        del changed["params"][field]
        first.append(case)
        second.append(changed)
    return first, second


def _basis(rows):
    return {(row["check"], row["field"]): row for row in rows}


class InputBasisTests(unittest.TestCase):
    setUp = http_fixture.AuditLoopTests.setUp
    request = http_fixture.AuditLoopTests.request
    start = http_fixture.AuditLoopTests.start

    def call(self, action, **kwargs):
        status, result = self.request(dict(action=action, **kwargs))
        self.assertEqual(status, 200, result)
        return result

    def batch(self, cases, **identity):
        return self.start([http_fixture._case(case) for case in cases], **identity)

    def report(self, run, sequence=1):
        return self.call("report", ref=run["ref"], sequence=sequence)["report"]

    def compare(self, before, after):
        return self.call("compare", before=before["ref"], after=after["ref"])

    def test_nine_source_transitions_preserve_states_and_full_precision(self):
        first, second = paired_documents()
        a, b = self.batch(first), self.batch(second, version="v2")
        compared = self.compare(a, b)
        for side, run in (("before", a), ("after", b)):
            self.assertEqual(compared[side], run)
        by_id = {entry["after"]["case_id"]: entry for entry in compared["comparison"]["entries"]}
        for index, (name, field, value, tw) in enumerate(PAIRS, 1):
            with self.subTest(case=name):
                entry = by_id[name]
                expected = {(check, field) for check in (I1, I2)}
                self.assertEqual({(row["check"], row["field"]) for row in entry["basis_changes"]}, expected)
                events = {(item["code"], item["path"]) for item in entry["coverage_events"]}
                path = "/checks/" + I1
                self.assertNotIn(("anomaly_resolved", path), events)
                self.assertEqual(("anomaly_resolution_needs_review", path) in events,
                                 name in ("eddy50", "ref53", "alphaLow"))
                for run, omitted in ((a, False), (b, True)):
                    result = self.report(run, index)["engineering_audit"]
                    self.assertEqual(result["input_basis"], run["cases"][index - 1]["input_basis"])
                    self.assertEqual((field in result["original_input"]["params"]), not omitted)
                    recorded = _basis(result["input_basis"])
                    for check in (I1, I2):
                        row = recorded[check, field]
                        self.assertEqual(row["path"], f"params.{field}")
                        self.assertEqual(row["source"], "default" if omitted else "explicit")
                        self.assertEqual(row["declared"], None if omitted else value)
                        self.assertEqual(row["effective"], DEFAULTS[field] if omitted else value)
                        change = next(item for item in entry["basis_changes"] if item["check"] == check)
                        self.assertEqual(change["kind"], "weakened")
                        self.assertEqual(change["after" if omitted else "before"], row)
                    x = dict(Peddy=1.5, alpha=.004, Tref=20)
                    x[field] = DEFAULTS[field] if omitted else value
                    model = (20 + 2 * (1 + x["Peddy"]) + 25 * (1 - x["alpha"] * x["Tref"])) / (1 - 25 * x["alpha"])
                    check = next(row for row in result["checks"] if row["check"] == I1)
                    self.assertAlmostEqual(check["nodes"]["Tw"]["evidence"]["Tw_model_C"], model, places=9)
                    self.assertEqual(result["status"], "BLOCK" if abs(tw - model) > .5 else "PASS")
        reverse = self.compare(b, a)["comparison"]["entries"]
        self.assertEqual({change["kind"] for entry in reverse for change in entry["basis_changes"]},
                         {"strengthened"})

    def test_six_controls_keep_repair_loss_and_explicit_zero(self):
        names = ("repair", "lost", "unit", "no_change", "alpha_rejected", "explicit_zero")
        original = [thermal_case(name, 50) for name in names]
        changed = deepcopy(original)
        changed[0]["reported"]["Tw"] = 160 / 3
        del changed[1]["reported"]["Tw"]
        changed[2]["params"]["Pcu"]["unit"] = "kW"
        changed[4]["params"]["alpha"]["unit"] = "W"
        changed[5]["params"]["Peddy"]["value"] = 0
        a, b = self.batch(original), self.batch(changed, version="v2")
        rows = {entry["after"]["case_id"]: entry for entry in self.compare(a, b)["comparison"]["entries"]}
        for name in names:
            with self.subTest(case=name):
                row = rows[name]
                events = {event["code"] for event in row["coverage_events"]}
                if name in ("repair", "explicit_zero"):
                    self.assertIn("anomaly_resolved", events)
                    self.assertEqual(row["basis_changes"], [])
                elif name == "no_change":
                    self.assertEqual(events, set())
                    self.assertEqual(row["comparison"], "same_engineering")
                    self.assertEqual(row["basis_changes"], [])
                else:
                    self.assertIn("coverage_lost", events)
                    self.assertNotIn("anomaly_resolved", events)
        gate = _basis(b["cases"][4]["input_basis"])[I1, "alpha"]
        self.assertEqual((gate["source"], gate["declared"], gate["effective"]), ("rejected", .004, None))
        self.assertEqual((gate["unit"], gate["declared_unit"], gate["reason"]), ("1/K", "W", "invalid_unit"))
        zero = _basis(b["cases"][5]["input_basis"])[I1, "Peddy"]
        self.assertEqual((zero["source"], zero["declared"], zero["effective"]), ("explicit", 0, 0))

    def test_thirteen_missing_field_controls(self):
        keys = ("control", "Pcu", "Pfe", "Peddy", "Tref", "Rws", "Rsa", "alpha",
                "Ta", "Tw", "Tw_max", "temperature_type", "zero_eddy")
        cases = []
        for key in keys:
            doc = thermal_case(key)
            if key == "zero_eddy":
                doc["params"]["Peddy"]["value"] = 0
            elif key != "control":
                for section in ("params", "reported", "limits"):
                    doc[section].pop(key, None)
            cases.append(doc)
        rows = self.batch(cases)["cases"]
        self.assertEqual([row["engineering_status"] for row in rows],
                         "PASS INCOMPLETE INCOMPLETE BLOCK PASS INCOMPLETE INCOMPLETE PASS INCOMPLETE "
                         "INCOMPLETE INCOMPLETE PASS BLOCK".split())
        for key, case in zip(keys, rows):
            basis = _basis(case["input_basis"])
            self.assertEqual(set(basis), {(check, field) for check in (I1, I2) for field in DEFAULTS})
            if key in DEFAULTS:
                for check in (I1, I2):
                    self.assertEqual(basis[check, key]["effective"], DEFAULTS[key])
                    self.assertEqual(basis[check, key]["source"], "default")
            if key in ("Pcu", "Pfe", "Rws", "Rsa", "Ta", "Tw"):
                self.assertEqual({basis[I1, field]["source"] for field in DEFAULTS}, {"not_used"})
                self.assertTrue(all(basis[I1, field]["effective"] is None for field in DEFAULTS))
        self.assertEqual(rows[0]["input_basis"], rows[-2]["input_basis"])

    def test_feedback_and_partial_execution_record_only_inputs_actually_used(self):
        unstable, partial = thermal_case("unstable"), thermal_case("partial")
        unstable["params"]["Pcu"]["value"] = 100
        for field in ("Peddy", "Tref"):
            del unstable["params"][field]
        partial["reported"]["Tr"] = 60
        run = self.batch([unstable, partial])
        reports = [self.report(run, index)["engineering_audit"] for index in (1, 2)]
        first, second = (_basis(report["input_basis"]) for report in reports)
        for field in ("Peddy", "Tref"):
            self.assertEqual(first[I1, field]["source"], "not_used")
            self.assertEqual(first[I1, field]["reason"], "no_steady_state")
            self.assertIsNone(first[I1, field]["effective"])
            self.assertEqual(first[I2, field]["source"], "default")
        self.assertEqual(first[I1, "alpha"]["effective"], .004)
        row = next(check for check in reports[1]["checks"] if check["check"] == I1)
        self.assertEqual(row["status"], "PARTIAL")
        self.assertEqual(second[I1, "Peddy"]["effective"], 1.5)

    def test_shared_i2_resolution_is_qualified_even_when_i1_did_not_run(self):
        names = ("joint", "onlyI2", "loss", "tr")
        original = [thermal_case(name, 50) for name in names]
        for case in original:
            case["params"]["Peddy"]["value"] = 3.5
        del original[1]["params"]["Rws"]
        original[3]["reported"]["Tr"] = 50
        original[3]["params"]["Peddy"]["value"] = 0
        changed = deepcopy(original)
        for case in changed:
            del case["params"]["Peddy"]
        del changed[2]["reported"]["Tw"]
        a, b = self.batch(original), self.batch(changed, version="v2")
        entries = {row["after"]["case_id"]: row for row in self.compare(a, b)["comparison"]["entries"]}
        for name, checks in (("joint", {I1, I2}), ("onlyI2", {I2})):
            row = entries[name]
            self.assertEqual({change["check"] for change in row["basis_changes"] if change["kind"] == "weakened"}, checks)
            for event in row["coverage_events"]:
                self.assertEqual(event["code"], "anomaly_resolution_needs_review")
                self.assertEqual(event["original_code"], "anomaly_resolved")
                self.assertEqual(event["reason"], "input_basis_weakened")
            self.assertEqual({event["path"] for event in row["coverage_events"]}, {"/checks/" + ck for ck in checks})
        for run, expected in ((a, -.125), (b, .5)):
            for index in (1, 2):
                i2 = next(check for check in self.report(run, index)["engineering_audit"]["checks"] if check["check"] == I2)
                self.assertAlmostEqual(i2["evidence"]["comparison"]["Rws_given_Rsa"], expected)
        for name, paths in (
            ("loss", {"/checks/" + I1, "/checks/" + I2}),
            ("tr", {f"/checks/{I1}/nodes/Tr"}),
        ):
            self.assertTrue(paths <= {event["path"] for event in entries[name]["coverage_events"]
                                      if event["code"] == "coverage_lost"})

    def test_i2_only_weakened_leaves_independent_i1_resolution(self):
        # A 的 I1 在失稳门槛停止，Peddy 只由 I2 实际读取。
        before, after = thermal_case("isolated", 50), thermal_case("isolated", 50)
        before["params"]["Pcu"]["value"] = 100
        del after["params"]["Peddy"]
        a, b = self.batch([before]), self.batch([after], version="v2")
        row, = self.compare(a, b)["comparison"]["entries"]
        self.assertEqual({change["check"] for change in row["basis_changes"] if change["kind"] == "weakened"},
                         {I2})
        self.assertIn("anomaly_resolved", {event["code"] for event in row["coverage_events"]
                                           if event["path"] == "/checks/" + I1})
        self.assertIn("anomaly_resolution_needs_review", {event["code"] for event in row["coverage_events"]
                                                          if event["path"] == "/checks/" + I2})

    def test_open_replay_and_context_redaction(self):
        initial, changed = paired_documents()
        a = self.batch(initial[:1])
        self.assertEqual(self.call("open", ref=a["ref"])["run"], a)
        replay = self.call("replay", ref=a["ref"], confirmed=True)
        self.assertEqual(replay["run"]["cases"], a["cases"])
        self.assertEqual(replay["comparison"]["entries"][0]["basis_changes"], [])
        other = self.batch(changed[:1], point_id="another")
        contextual = deepcopy(changed[0])
        contextual["params"]["Ta"]["value"] = 21
        for b in (other, self.batch([contextual], version="v2")):
            comparison = self.compare(a, b)
            self.assertIsNone(comparison["before"]["cases"][0]["input_basis"])
            self.assertIsNone(comparison["after"]["cases"][0]["input_basis"])
            row = comparison["comparison"]["entries"][0]
            self.assertIsNone(row["basis_changes"])
            self.assertFalse(comparison["comparison"]["comparable"])
            self.assertFalse(any("evidence" in change["path"] for change in row["changes"]))

    def test_old_archive_stays_unknown_and_keeps_hashes_after_replay(self):
        def without_basis(*args, **kwargs):
            report = audit(*args, **kwargs)
            del report["engineering_audit"]["input_basis"]
            return report
        with patch("mdca.replay.audit", side_effect=without_basis):
            old = self.batch([thermal_case()])
        root = self.root / old["ref"]["run_id"]
        def digests():
            return {path.name: sha256(path.read_bytes()).hexdigest() for path in root.iterdir()}
        before = digests()
        self.assertIsNone(self.call("open", ref=old["ref"])["run"]["cases"][0]["input_basis"])
        self.assertNotIn("input_basis", self.report(old)["engineering_audit"])
        replay = self.call("replay", ref=old["ref"], confirmed=True)
        self.assertIsNone(replay["comparison"]["entries"][0]["basis_changes"])
        self.assertEqual(len(replay["run"]["cases"][0]["input_basis"]), 6)
        self.assertEqual(replay["comparison"]["entries"][0]["comparison"], "same_engineering")
        self.assertEqual(digests(), before)

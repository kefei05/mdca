"""电热账面与正向电动审查保留各自的证据。"""
import json
import unittest
from unittest.mock import patch

from mdca.em_heat_trace import trace_em_heat
from mdca.em_review import review_em_request
from test_em_heat_trace import CROSS_HEAT, CROSS_REJECTED, EM, FIVE, THERMAL, _binding, _request


DC_LABEL = "电枢直流铜耗 （带载）"
TOTAL_LABEL = "总损耗(额定)"
SCOPE = "forward_motoring_review"


def _run(em=EM, **request_options):
    first, second = _request(em, **request_options), _request(THERMAL)
    return trace_em_heat(first, second, _binding(first, second))


def _set_losses(dc, total):
    return EM.replace(f"{DC_LABEL};12.5;", f"{DC_LABEL};{dc};").replace(
        f"{TOTAL_LABEL};12.565;", f"{TOTAL_LABEL};{total};",
    )


class EMHeatReviewScopeTest(unittest.TestCase):
    def test_zero_positive_and_negative_use_distinct_scopes(self):
        for dc, total, five, cross_heat, cross_rejected in (
            ("12.5", "12.565", "12.57", "0.01", "-0.002"),
            ("0", "0", "0.07", "12.575", "12.498"),
            ("-12.5", "12.565", "-12.43", "0.01", "24.998"),
            ("12.5", "-12.565", "12.57", "25.14", "-0.002"),
            ("-12.5", "-12.565", "-12.43", "25.14", "24.998"),
        ):
            with self.subTest(dc=dc, total=total):
                report = _run(_set_losses(dc, total))
                self.assertTrue(report["em"]["ready"])
                self.assertEqual(report["binding"]["status"], "bound")
                self.assertEqual(report["em"]["fields"]["dc_copper"]["records"][0]["raw_value"], dc)
                self.assertEqual(report["em"]["fields"]["total"]["records"][0]["raw_value"], total)
                self.assertEqual(report["balances"][FIVE]["value_W"], five)
                self.assertEqual(report["balances"][CROSS_HEAT]["value_W"], cross_heat)
                self.assertEqual(report["balances"][CROSS_REJECTED]["value_W"], cross_rejected)

                evidence = report["em"][SCOPE]
                for label, field, check, value in (("dc_copper", "Pcu", "C2a", dc),
                                                    ("total", "P_loss", "C3b", total)):
                    accepted = not value.startswith("-")
                    reasons = [] if accepted else ["invalid_value"]
                    self.assertEqual(evidence["fields"][label], {
                        "review_field": field, "state": "VALID" if accepted else "REJECTED", "reasons": reasons,
                    })
                    self.assertEqual(evidence["checks"][check], {
                        "status": "EXECUTED" if accepted else "SKIPPED", "reasons": reasons,
                    })

    def test_valid_shared_fields_do_not_imply_execution_or_no_findings(self):
        source = EM.replace("相电阻;0.25;Ohms;", "相电阻;0.25;Watts;").replace(
            "输出功率;6.283185307179586;Watts;", "输出功率;6.283185307179586;Ohms;",
        )
        with patch("mdca.em_heat_trace.review_em_request", wraps=review_em_request) as review:
            report = _run(source)
        review.assert_called_once()
        scope = report["em"][SCOPE]
        self.assertTrue(report["em"]["ready"])
        self.assertEqual(report["binding"]["status"], "bound")
        self.assertEqual(report["balances"][FIVE]["value_W"], "12.57")
        self.assertEqual(report["balances"][CROSS_HEAT]["value_W"], "0.01")
        self.assertEqual({name: row["state"] for name, row in scope["fields"].items()},
                         {"dc_copper": "VALID", "total": "VALID"})
        self.assertEqual(scope["checks"], {
            name: {"status": "SKIPPED", "reasons": ["invalid_unit"]} for name in ("C2a", "C3b")
        })
        formal = review_em_request(_request(EM))
        self.assertTrue(next(check for check in formal["checks"] if check["id"] == "C2a")["findings"])
        self.assertEqual(_run()["em"][SCOPE]["checks"]["C2a"], {"status": "EXECUTED", "reasons": []})

    def test_missing_or_wrong_unit_stays_local_to_dependent_operations(self):
        for source, field, review_field, check, state, reason, lost, retained in (
            (EM.replace(f"{DC_LABEL};12.5;Watts;\n", ""), "dc_copper", "Pcu", "C2a", "MISSING",
             "missing_field", FIVE, CROSS_HEAT),
            (EM.replace(f"{TOTAL_LABEL};12.565;Watts;", f"{TOTAL_LABEL};12.565;Ohms;"),
             "total", "P_loss", "C3b", "REJECTED", "invalid_unit", CROSS_HEAT, FIVE),
        ):
            with self.subTest(field=field):
                report = _run(source)
                scope = report["em"][SCOPE]
                self.assertEqual(scope["fields"][field], {
                    "review_field": review_field, "state": state, "reasons": [reason],
                })
                self.assertEqual(scope["checks"][check], {"status": "SKIPPED", "reasons": [reason]})
                self.assertIsNone(report["balances"][lost]["value_W"])
                self.assertIsNotNone(report["balances"][retained]["value_W"])

    def test_unconfirmed_or_rejected_source_retains_original_gate(self):
        for options in ({"result_origin": "unknown"}, {"same_solution": False},
                        {"basis_confirmed": False}, {"result_origin": "export_recalculation"}):
            with self.subTest(options=options):
                report = _run(**options)
                old = review_em_request(_request(EM, **options))
                scope = report["em"][SCOPE]
                self.assertFalse(report["em"]["ready"])
                self.assertEqual(report["binding"]["status"], "unavailable")
                self.assertEqual(report["balances"][FIVE]["value_W"], "12.57")
                self.assertIsNone(report["balances"][CROSS_HEAT]["value_W"])
                self.assertEqual({name: row["state"] for name, row in scope["fields"].items()},
                                 {"dc_copper": "VALID", "total": "VALID"})
                self.assertEqual(scope["checks"], {row["id"]: {"status": "SKIPPED", "reasons": row["reasons"]}
                                                  for row in old["checks"] if row["id"] in ("C2a", "C3b")})
        for options in ({"result_origin": "INVALID"}, {"sha256": "f" * 64}):
            with self.subTest(options=options):
                report = json.loads(json.dumps(_run(**options), allow_nan=False))
                self.assertEqual(report["em"]["status"], "rejected")
                self.assertNotIn(SCOPE, report["em"])
                self.assertNotIn(SCOPE, report["thermal"])
                self.assertEqual(report["balances"]["thermal_heat_minus_rejection"]["value_W"], "0.007")


if __name__ == "__main__":
    unittest.main()

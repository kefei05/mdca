"""反证固定电磁预期会发现内核和对照响应退化。"""
from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from mdca import em_compare, em_review, em_verification
from mdca.em_verification import run_em_verification


def _indexed():
    rows = run_em_verification()
    return {row["id"]: row for row in rows}


class EMVerificationTests(unittest.TestCase):
    def test_fixed_cases_match_and_are_deterministic(self):
        rows = run_em_verification()
        self.assertEqual(len(rows), 26)
        self.assertEqual(len({row["id"] for row in rows}), len(rows))
        self.assertEqual({row["scope"] for row in rows}, {"single", "compare"})
        self.assertTrue(all(row["status"] == "passed" and not row["changes"] for row in rows),
                        [row for row in rows if row["status"] != "passed"])
        self.assertEqual(rows, run_em_verification())
        json.dumps(rows, allow_nan=False)

    def test_injected_kernel_threshold_change_is_detected_as_engine_result_error(self):
        # 在内核生成比较量时注入，适配器必须以固定短码拒收。
        real = em_review.audit_electromagnetic_chain

        def loosen_threshold(*args, **kwargs):
            report, findings = real(*args, **kwargs)
            detail = report["details"].get("C2a_copper_loss_ohm")
            if detail is not None:
                detail["comparison"]["threshold"] = 0.09
            return report, findings

        with patch("mdca.em_review.audit_electromagnetic_chain", side_effect=loosen_threshold):
            row = _indexed()["EM-single-native-evidence"]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["actual"], {"error": {"code": "invalid_em_engine_result", "status": 500}})
        self.assertIn("/actual/error", {change["path"] for change in row["changes"]})

    def test_injected_kernel_threshold_change_is_detected_at_metric_path(self):
        # 保留 P4.76 的测试 ID。在适配器返回响应后注入，验收器必须定位到阈值字段。
        real = em_verification.review_em_request

        def loosen_threshold(request):
            result = real(request)
            check = next(item for item in result["checks"] if item["id"] == "C2a")
            if check["comparison"] is not None:
                check["comparison"]["metric"]["threshold"] = 0.09
            return result

        with patch.object(em_verification, "review_em_request", side_effect=loosen_threshold):
            row = _indexed()["EM-single-native-evidence"]
        self.assertEqual(row["status"], "failed")
        self.assertIn({"case_id": row["id"], "path": "/actual/checks/C2a/comparison/metric/threshold",
                       "kind": "field_changed", "before": 0.03, "after": 0.09}, row["changes"])

    def test_injected_repair_for_skipped_check_is_detected(self):
        real = em_compare.compare_em_request

        def confuse_withdrawal_with_repair(request):
            response = real(request)
            old = response["before"]["checks"][0]
            new = response["after"]["checks"][0]
            if old["findings"] and new["status"] == "SKIPPED":
                response["events"] = [{"code": "anomaly_resolved", "check_id": "C2a"}]
                metric = next(row for row in response["metrics"] if row["field"] == "P_out")
                metric["delta"] = 0.0
            return response

        with patch("mdca.em_verification.compare_em_request", side_effect=confuse_withdrawal_with_repair):
            row = _indexed()["EM-compare-anomaly-to-unreviewed"]
        self.assertEqual(row["status"], "failed")
        self.assertIn("/actual/reported_repair", {change["path"] for change in row["changes"]})
        self.assertIn("/actual/delta_fields/0", {change["path"] for change in row["changes"]})
        self.assertEqual(row["actual"]["after"]["checks"]["C2a"]["status"], "SKIPPED")

    def test_injected_digest_bypass_is_detected(self):
        real = em_review.review_em_request

        def trust_own_digest(request):
            return real({**request, "sha256": sha256(request["text"].encode("utf-8")).hexdigest()})

        with patch("mdca.em_verification.review_em_request", side_effect=trust_own_digest):
            row = _indexed()["EM-single-digest-invalid"]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["actual"], {"error": None})
        self.assertIn("/actual/error", {change["path"] for change in row["changes"]})

    def test_response_binding_and_duplicate_metrics_cannot_pass(self):
        single = "EM-single-native-evidence"
        compare = "EM-compare-same-current-deltas"
        mutations = (
            ("review_em_request", lambda row: row.update(sha256="0" * 64), single, "/actual/sha256"),
            ("compare_em_request", lambda row: row["after"].update(sha256="0" * 64),
             compare, "/actual/after/sha256"),
            ("compare_em_request", lambda row: row["metrics"].append(row["metrics"][0]),
             compare, "/actual/metric_inventory/Pcu"),
            ("compare_em_request", lambda row: row.update(mode="bogus"), compare, "/actual/mode"),
        )
        for operation, corrupt, label, path in mutations:
            with self.subTest(path=path):
                real = getattr(em_verification, operation)

                def alter(request):
                    response = real(request)
                    corrupt(response)
                    return response

                with patch.object(em_verification, operation, alter):
                    row = _indexed()[label]
                self.assertEqual(row["status"], "failed")
                self.assertIn(path, {change["path"] for change in row["changes"]})

    def test_confirmation_and_applicable_inventories_are_checked(self):
        real = em_compare.compare_em_request

        def alter(request):
            response = real(request)
            response["context_confirmed"] = not response["context_confirmed"]
            response["before"]["fields"][0]["key"] = "replacement"
            response["comparability"]["conditions"].append(response["comparability"]["conditions"][0])
            return response

        with patch.object(em_verification, "compare_em_request", alter):
            row = _indexed()["EM-compare-same-current-deltas"]
        self.assertEqual(row["status"], "failed")
        self.assertTrue({
            "/actual/context_confirmed", "/actual/before/field_inventory/Pcu",
            "/actual/before/field_inventory/replacement", "/actual/condition_inventory/n_rpm",
        } <= {change["path"] for change in row["changes"]})

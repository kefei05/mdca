"""核对判据目录兼容出口、静态重复保护和读者的独立导入。"""

from pathlib import Path
import subprocess
import sys
import unittest

from mdca import check_catalog as catalog, inverter
from mdca.audit_result import finding_is_anomaly
from mdca.locate import _finding_check


_ORDER = (
    "C1a_flux_linkage", "C1b_kt_flux", "C1c_back_emf", "C1d_bus_voltage_margin",
    "C2a_copper_loss_ohm", "C2b_turn_scaling_R", "C2c_slot_fill_factor",
    "C3a_mech_power", "C3b_efficiency_closure", "I1_thermal_kcl", "I2_implied_resistance",
    "I3_multipoint_consistency", "I4_topology_reduction",
)


class CheckCatalogTests(unittest.TestCase):
    def test_static_catalog_and_report_readers_do_not_load_inverter(self):
        done = subprocess.run(
            [sys.executable, "-B", "-c",
             "import sys; import mdca.check_catalog; "
             "assert {n for n in sys.modules if n.startswith('mdca.')} == {'mdca.check_catalog'}; "
             "from mdca import audit_result, locate; assert 'mdca.inverter' not in sys.modules"],
            cwd=Path(__file__).resolve().parent, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_legacy_order_type_and_aliases(self):
        self.assertIsInstance(catalog.CHECK_CATALOG, tuple)
        self.assertEqual(tuple(row.check_id for row in catalog.CHECK_CATALOG), _ORDER)
        with self.assertRaises(AttributeError):
            catalog.CHECK_CATALOG[0].check_id = "replaced"
        self.assertEqual(tuple(catalog.CHECK_REQUIREMENTS), _ORDER[:11])
        self.assertEqual(tuple(catalog.CHECK_DESC), _ORDER[:11])
        self.assertEqual(tuple(catalog.OPTIONAL_CHECK_REQUIREMENTS), _ORDER[11:])
        self.assertEqual(catalog.OPTIONAL_CHECK_REQUIREMENTS, {
            "I3_multipoint_consistency": ("Tw/Ts/Ta/Pcu", "Tw_calc/Tw_exp", "R/x"),
            "I4_topology_reduction": ("Req_w", "Req_sr", "Rfc"),
        })
        for name in ("CHECK_REQUIREMENTS", "CHECK_DESC", "FINDING_OWNERS"):
            with self.subTest(name=name):
                value = getattr(catalog, name)
                self.assertIs(type(value), dict)
                self.assertIs(getattr(inverter, name), value)
        self.assertEqual(len(catalog.FINDING_OWNERS), 30)
        self.assertEqual(tuple(catalog.FINDING_OWNERS), tuple(code for row in catalog.CHECK_CATALOG for code in row.findings))
        self.assertIs(inverter.REVIEW_ANOMALY_CODES, catalog.REVIEW_ANOMALY_CODES)
        self.assertIs(type(catalog.REVIEW_ANOMALY_CODES), frozenset)
        self.assertIs(inverter._finding_check, catalog.finding_check)
        self.assertIs(_finding_check, catalog.finding_check)
        self.assertIs(inverter.finding_is_anomaly, catalog.finding_is_anomaly)
        self.assertIs(finding_is_anomaly, catalog.finding_is_anomaly)
        self.assertIsNone(catalog.finding_check("V6_positive"))
        self.assertTrue(catalog.finding_is_anomaly("V6_positive", "BLOCK"))
        self.assertTrue(catalog.finding_is_anomaly("C3_efficiency_denom_bug", "REVIEW"))
        self.assertFalse(catalog.finding_is_anomaly("C3_efficiency_mismatch", "REVIEW"))

    def test_missing_legacy_description_does_not_drop_a_check_from_coverage(self):
        self.assertEqual(catalog.LEGACY_COVERAGE_CHECKS, catalog.CHECK_CATALOG[:11])
        self.assertEqual(catalog.OPTIONAL_CHECKS, catalog.CHECK_CATALOG[11:])
        first, *remaining = catalog.LEGACY_COVERAGE_CHECKS
        for description in (None, "", " \t"):
            with self.subTest(description=description):
                broken = first._replace(legacy_description=description)
                with self.assertRaisesRegex(ValueError, first.check_id):
                    catalog._legacy_coverage_tables((broken, *remaining))
        self.assertEqual(len(catalog.CHECK_REQUIREMENTS), 11)
        self.assertEqual(len(catalog.OPTIONAL_CHECK_REQUIREMENTS), 2)

    def test_duplicate_check_ids_and_finding_owners_are_rejected(self):
        first, second = catalog.CHECK_CATALOG[:2]
        code = first.findings[0]
        with self.assertRaisesRegex(ValueError, first.check_id):
            catalog._index_finding_owners((first, second._replace(check_id=first.check_id)))
        with self.assertRaisesRegex(ValueError, code):
            catalog._index_finding_owners((first, second._replace(findings=(code,))))
        with self.assertRaisesRegex(ValueError, code):
            catalog._index_finding_owners((first._replace(findings=(code, code)),))


if __name__ == "__main__":
    unittest.main()

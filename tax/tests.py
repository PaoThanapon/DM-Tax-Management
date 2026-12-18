from decimal import Decimal as D

from django.test import SimpleTestCase

from .calc import calculate_import_tax, calculate_sale_tax


class ImportTaxTests(SimpleTestCase):
    def test_assignment_example(self):
        """The worked example from the brief: FOB 100,000 / freight 10,000 / insurance 1,000."""
        r = calculate_import_tax(100_000, 10_000, 1_000, duty_rate=10, vat_rate=7)
        self.assertEqual(r.cif, D("111000.00"))
        self.assertEqual(r.duty, D("11100.00"))
        self.assertEqual(r.vat, D("8547.00"))
        self.assertEqual(r.total_tax, D("19647.00"))
        self.assertEqual(r.landed_cost, D("130647.00"))

    def test_krw_converted_to_thb_before_tax(self):
        # 4,000,000 KRW at 0.025 THB/KRW = 100,000 THB -> same result as the example
        r = calculate_import_tax(4_000_000, 400_000, 40_000, 10, 7, exchange_rate=D("0.025"))
        self.assertEqual(r.cif, D("111000.00"))
        self.assertEqual(r.total_tax, D("19647.00"))

    def test_rounds_half_up_to_satang(self):
        r = calculate_import_tax(D("100.05"), 0, 0, duty_rate=10, vat_rate=0)
        self.assertEqual(r.duty, D("10.01"))  # 10.005 -> 10.01


class SaleTaxTests(SimpleTestCase):
    def test_domestic_sale_charges_vat(self):
        r = calculate_sale_tax(1_000, vat_rate=7, is_export=False)
        self.assertEqual(r.vat, D("70.00"))
        self.assertEqual(r.total, D("1070.00"))

    def test_export_is_zero_rated(self):
        r = calculate_sale_tax(1_000, vat_rate=7, is_export=True)
        self.assertEqual(r.vat_rate, D("0"))
        self.assertEqual(r.vat, D("0.00"))
        self.assertEqual(r.total, D("1000.00"))

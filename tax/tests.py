import datetime
from decimal import Decimal as D

from django.test import SimpleTestCase, TestCase

from .calc import calculate_import_tax, calculate_sale_tax
from .models import ImportEntry, Product, SaleEntry, VatRate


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


class RateSnapshotTests(TestCase):
    """Changing settings must not change entries that were already saved."""

    def setUp(self):
        self.album = Product.objects.create(sku="ALB-001", name="Album", duty_rate=10)
        self.day = datetime.date(2026, 12, 1)

    def make_import(self, **kw):
        return ImportEntry.objects.create(
            date=kw.pop("date", self.day), invoice_no="INV-1", product=self.album,
            fob=100_000, freight=10_000, insurance=1_000, **kw,
        )

    def test_brief_example_through_the_model(self):
        e = self.make_import()
        self.assertEqual((e.cif, e.duty, e.vat, e.total_tax), (111000, 11100, 8547, 19647))

    def test_old_import_keeps_its_numbers_after_rates_change(self):
        old = self.make_import()

        self.album.duty_rate = 20
        self.album.save()
        VatRate.objects.create(rate=10, effective_from=datetime.date(2026, 12, 15))

        old.refresh_from_db()
        self.assertEqual((old.duty_rate, old.vat_rate, old.total_tax), (10, 7, 19647))

        old.note = "edited"
        old.save()  # editing an entry keeps its own rates too
        old.refresh_from_db()
        self.assertEqual(old.total_tax, 19647)

        new = self.make_import(date=datetime.date(2026, 12, 20))
        self.assertEqual((new.duty_rate, new.vat_rate), (20, 10))

    def test_vat_rate_follows_entry_date(self):
        VatRate.objects.create(rate=10, effective_from=datetime.date(2026, 12, 15))
        self.assertEqual(self.make_import(date=datetime.date(2026, 12, 14)).vat_rate, 7)
        self.assertEqual(self.make_import(date=datetime.date(2026, 12, 15)).vat_rate, 10)

    def test_krw_import(self):
        e = self.make_import(currency="KRW", exchange_rate="0.025")
        self.assertEqual(e.fob_thb, 2500)

    def test_export_sale_is_zero_rated(self):
        s = SaleEntry.objects.create(
            date=self.day, invoice_no="S-1", product=self.album, sale_type="EXPORT", amount=1000
        )
        self.assertEqual((s.vat_rate, s.effective_vat_rate, s.vat, s.total), (7, 0, 0, 1000))

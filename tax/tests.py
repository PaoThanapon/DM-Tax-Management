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
        self.assertEqual(r.landed_cost, D("122100.00"))  # import VAT is reclaimable, so not a cost
        self.assertEqual(r.total_paid, D("130647.00"))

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


class PageTests(TestCase):
    def setUp(self):
        self.album = Product.objects.create(sku="ALB-001", name="Album", duty_rate=10)
        self.form = {
            "date": "2026-12-01", "invoice_no": "INV-1", "product": self.album.pk, "quantity": 1,
            "currency": "THB", "exchange_rate": "1", "fob": "100000", "freight": "10000", "insurance": "1000",
        }

    def test_preview_shows_tax_without_saving(self):
        r = self.client.post("/imports/new/", {**self.form, "preview": ""})
        self.assertContains(r, "111,000.00")
        self.assertContains(r, "8,547.00")
        self.assertContains(r, "19,647.00")
        self.assertContains(r, "122,100.00")  # landed cost
        self.assertContains(r, "130,647.00")  # total paid
        self.assertEqual(ImportEntry.objects.count(), 0)

    def test_save_import_redirects_to_detail(self):
        r = self.client.post("/imports/new/", {**self.form, "save": ""}, follow=True)
        self.assertEqual(ImportEntry.objects.get().total_tax, 19647)
        self.assertContains(r, "19,647.00")

    def test_thb_must_use_rate_1(self):
        r = self.client.post("/imports/new/", {**self.form, "exchange_rate": "2", "save": ""})
        self.assertContains(r, "Exchange rate must be 1 for THB.")
        self.assertEqual(ImportEntry.objects.count(), 0)

    def test_krw_rate_entered_backwards_is_rejected(self):
        r = self.client.post("/imports/new/", {**self.form, "currency": "KRW", "exchange_rate": "40", "save": ""})
        self.assertContains(r, "Did you enter THB→KRW")
        self.assertEqual(ImportEntry.objects.count(), 0)

    def test_monthly_summary_and_csv(self):
        day = datetime.date(2026, 12, 5)
        ImportEntry.objects.create(date=day, invoice_no="I", product=self.album, fob=100_000, freight=10_000, insurance=1_000)
        SaleEntry.objects.create(date=day, invoice_no="D", product=self.album, amount=200_000)
        SaleEntry.objects.create(date=day, invoice_no="E", product=self.album, amount=50_000, sale_type="EXPORT")
        ImportEntry.objects.create(date=datetime.date(2026, 11, 5), invoice_no="OLD", product=self.album, fob=1)

        r = self.client.get("/summary/?month=2026-12")
        self.assertEqual(r.context["imp"]["total_tax"], 19647)
        self.assertEqual(r.context["dom"]["vat"], 14000)
        self.assertEqual(r.context["exp"]["amount_thb"], 50000)
        self.assertEqual(r.context["net_vat"], 14000 - 8547)
        self.assertNotContains(r, "OLD")

        csv_text = self.client.get("/summary/csv/?month=2026-12").content.decode("utf-8-sig")
        self.assertIn("Net VAT payable (output - input),5453.00", csv_text)
        self.assertIn("Export sales (VAT 0%),50000.00", csv_text)

    def test_all_pages_render(self):
        for url in ["/", "/summary/", "/imports/", "/imports/new/", "/sales/", "/sales/new/", "/imports/?month=2026-12"]:
            self.assertIn(self.client.get(url, follow=True).status_code, [200], url)

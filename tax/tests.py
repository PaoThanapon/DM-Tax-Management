import datetime
import os
from decimal import Decimal as D

from django.test import SimpleTestCase, TestCase, override_settings

from .calc import calculate_import_tax, calculate_sale_tax
from .models import DutyRate, EntryChange, ImportEntry, Product, SaleEntry, VatRate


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


def make_album():
    album = Product.objects.create(sku="ALB-001", name="Album")
    DutyRate.objects.create(product=album, rate=10, effective_from=datetime.date(2000, 1, 1))
    return album


class RateByDateTests(TestCase):
    """Rates come from the entry's date. Saved entries never change when settings change;
    a corrected entry gets the rates in force on its (new) date / for its (new) product."""

    def setUp(self):
        self.album = make_album()
        self.day = datetime.date(2026, 12, 1)
        self.change_day = datetime.date(2026, 12, 15)

    def make_import(self, **kw):
        return ImportEntry.objects.create(
            date=kw.pop("date", self.day), invoice_no="INV-1", product=kw.pop("product", self.album),
            fob=100_000, freight=10_000, insurance=1_000, **kw,
        )

    def raise_rates(self):
        DutyRate.objects.create(product=self.album, rate=20, effective_from=self.change_day)
        VatRate.objects.create(rate=10, effective_from=self.change_day)

    def test_brief_example_through_the_model(self):
        e = self.make_import()
        self.assertEqual((e.cif, e.duty, e.vat, e.total_tax), (111000, 11100, 8547, 19647))

    def test_saved_entries_do_not_change_when_rates_change(self):
        before = self.make_import()
        after = self.make_import(date=datetime.date(2026, 12, 20))  # saved before the new rates existed
        self.raise_rates()
        for e in (before, after):
            e.refresh_from_db()
            self.assertEqual((e.duty_rate, e.vat_rate, e.total_tax), (10, 7, 19647))

    def test_new_entries_use_rates_for_their_date(self):
        self.raise_rates()
        self.assertEqual(self.make_import(date=datetime.date(2026, 12, 14)).duty_rate, 10)
        e = self.make_import(date=self.change_day)
        self.assertEqual((e.duty_rate, e.vat_rate), (20, 10))

    def test_editing_an_old_entry_keeps_the_rates_of_its_date(self):
        e = self.make_import()
        self.raise_rates()
        e.note = "fixed typo"
        e.save()
        e.refresh_from_db()
        self.assertEqual((e.duty_rate, e.vat_rate, e.total_tax), (10, 7, 19647))

    def test_correcting_the_product_uses_that_products_rate(self):
        hoodie = Product.objects.create(sku="HOD", name="Hoodie")
        DutyRate.objects.create(product=hoodie, rate=30, effective_from=datetime.date(2000, 1, 1))
        e = self.make_import()
        e.product = hoodie
        e.save()
        self.assertEqual((e.duty_rate, e.duty), (30, 33300))

    def test_correcting_the_date_uses_the_rates_of_the_new_date(self):
        e = self.make_import()
        self.raise_rates()
        e.date = datetime.date(2026, 12, 20)
        e.save()
        self.assertEqual((e.duty_rate, e.vat_rate), (20, 10))

    def test_krw_import(self):
        e = self.make_import(currency="KRW", exchange_rate="0.025")
        self.assertEqual(e.fob_thb, 2500)

    def test_export_sale_is_zero_rated(self):
        s = SaleEntry.objects.create(
            date=self.day, invoice_no="S-1", product=self.album, sale_type="EXPORT", amount=1000
        )
        self.assertEqual((s.vat_rate, s.effective_vat_rate, s.vat, s.total), (7, 0, 0, 1000))


@override_settings(LANGUAGE_CODE="en")
class PageTests(TestCase):
    def setUp(self):
        self.album = make_album()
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


@override_settings(LANGUAGE_CODE="en")
class EditTests(TestCase):
    def setUp(self):
        self.album = make_album()
        self.entry = ImportEntry.objects.create(
            date=datetime.date(2026, 12, 1), invoice_no="INV-1", product=self.album,
            fob=100_000, freight=10_000, insurance=1_000,
        )
        self.url = f"/imports/{self.entry.pk}/edit/"
        self.form = {
            "date": "2026-12-01", "invoice_no": "INV-1", "product": self.album.pk, "quantity": 1,
            "currency": "THB", "exchange_rate": "1", "fob": "100000", "freight": "10000", "insurance": "1000",
        }

    def test_edit_needs_a_reason(self):
        r = self.client.post(self.url, {**self.form, "fob": "200000", "save": ""})
        self.assertFormError(r.context["form"], "reason", "This field is required.")
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.fob, 100000)

    def test_edit_recalculates_and_records_history(self):
        r = self.client.post(self.url, {**self.form, "freight": "20000", "reason": "Freight bill was 20,000", "save": ""}, follow=True)
        self.entry.refresh_from_db()
        self.assertEqual((self.entry.cif, self.entry.total_tax), (121000, 21417))  # duty 12,100 + VAT 133,100 x 7% = 9,317
        change = EntryChange.objects.get()
        self.assertEqual((change.entry_type, change.entry_id, change.reason), ("import", self.entry.pk, "Freight bill was 20,000"))
        fields = {row[0]: (row[1], row[2]) for row in change.changes}
        self.assertEqual(fields["freight"], ("10000.00", "20000"))
        self.assertEqual(fields["cif"], ("111000.00", "121000.00"))
        self.assertNotIn("exchange_rate", fields)  # "1" vs "1.000000" is not a change
        self.assertContains(r, "Freight bill was 20,000")

    def test_no_change_writes_no_history(self):
        self.client.post(self.url, {**self.form, "reason": "just checking", "save": ""})
        self.assertEqual(EntryChange.objects.count(), 0)

    def test_preview_on_edit_saves_nothing(self):
        r = self.client.post(self.url, {**self.form, "fob": "200000", "reason": "x", "preview": ""})
        self.assertContains(r, "211,000.00")
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.fob, 100000)
        self.assertEqual(EntryChange.objects.count(), 0)

    def test_admin_cannot_change_entries(self):
        from django.contrib.auth.models import User
        self.client.force_login(User.objects.create_superuser("a", password="a"))
        self.assertEqual(self.client.get(f"/admin/tax/importentry/{self.entry.pk}/change/").status_code, 200)  # view only
        self.client.post(f"/admin/tax/importentry/{self.entry.pk}/change/", {"note": "sneaky"})
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.note, "")


class LanguageTests(TestCase):
    def setUp(self):
        self.album = make_album()
        ImportEntry.objects.create(date=datetime.date(2026, 12, 1), invoice_no="INV-1", product=self.album,
                                   fob=100_000, freight=10_000, insurance=1_000)

    def test_thai_by_default(self):
        r = self.client.get("/summary/?month=2026-12")
        self.assertContains(r, "Tax summary รายเดือน")
        self.assertContains(r, "19,647.00")

    def test_switch_to_english_and_back(self):
        r = self.client.post("/i18n/setlang/", {"language": "en", "next": "/summary/?month=2026-12"}, follow=True)
        self.assertContains(r, "Monthly tax summary")
        self.assertContains(r, "19,647.00")
        r = self.client.post("/i18n/setlang/", {"language": "th", "next": "/summary/"}, follow=True)
        self.assertContains(r, "Tax summary รายเดือน")

    def test_validation_messages_are_translated(self):
        r = self.client.post("/imports/new/", {
            "date": "2026-12-01", "invoice_no": "X", "product": self.album.pk, "quantity": 1,
            "currency": "KRW", "exchange_rate": "40", "fob": "1", "freight": "0", "insurance": "0", "save": "",
        })
        self.assertContains(r, "กรอก Exchange rate กลับด้าน")


@override_settings(LANGUAGE_CODE="en")
class YearlySummaryTests(TestCase):
    def setUp(self):
        album = make_album()
        imp = dict(product=album, fob=100_000, freight=10_000, insurance=1_000)
        ImportEntry.objects.create(date=datetime.date(2026, 1, 10), invoice_no="I1", **imp)   # VAT 8,547
        ImportEntry.objects.create(date=datetime.date(2026, 3, 10), invoice_no="I3", **imp)   # VAT 8,547
        SaleEntry.objects.create(date=datetime.date(2026, 3, 20), invoice_no="S3", product=album, amount=200_000)  # VAT 14,000
        SaleEntry.objects.create(date=datetime.date(2026, 3, 21), invoice_no="E3", product=album, amount=50_000, sale_type="EXPORT")
        ImportEntry.objects.create(date=datetime.date(2025, 12, 10), invoice_no="OLD", **imp)  # other year

    def test_rows_totals_and_cumulative(self):
        r = self.client.get("/summary/year/?year=2026")
        rows, total = r.context["rows"], r.context["total"]
        self.assertEqual(len(rows), 12)
        jan, feb, mar = rows[0], rows[1], rows[2]
        self.assertEqual((jan["imports"], jan["duty"], jan["net_vat"]), (1, 11100, -8547))
        self.assertEqual((feb["net_vat"], feb["net_vat_cumulative"]), (0, -8547))
        self.assertEqual((mar["output_vat"], mar["net_vat"], mar["export"]), (14000, 14000 - 8547, 50000))
        self.assertEqual(mar["net_vat_cumulative"], 14000 - 2 * 8547)
        self.assertEqual((total["imports"], total["duty"], total["input_vat"]), (2, 22200, 17094))
        self.assertEqual(total["net_vat"], total["net_vat_cumulative"])
        self.assertContains(r, 'href="/summary/?month=2026-03"')

    def test_yearly_csv(self):
        text = self.client.get("/summary/year/csv/?year=2026").content.decode("utf-8-sig")
        self.assertIn("2026-03,1,11100.00,8547.00,200000.00,14000.00,5453.00,-3094.00,50000.00", text)
        self.assertIn("Total,2,22200.00,17094.00,200000.00,14000.00,-3094.00,-3094.00,50000.00", text)

    def test_bad_year_falls_back_to_current(self):
        r = self.client.get("/summary/year/?year=abc")
        self.assertEqual(r.context["year"], datetime.date.today().year)

    def test_period_switch_links(self):
        self.assertContains(self.client.get("/summary/?month=2026-03"), 'href="/summary/year/?year=2026"')
        self.assertContains(self.client.get("/summary/year/?year=2026"), 'href="/summary/"')


class AdminLanguageSwitchTests(TestCase):
    def test_admin_has_language_switch_and_back_link(self):
        from django.contrib.auth.models import User
        self.client.force_login(User.objects.create_superuser("a", password="a"))
        for url in ["/admin/", "/admin/tax/product/"]:
            r = self.client.get(url)
            self.assertContains(r, 'name="language" value="en"')
            self.assertContains(r, 'href="/summary/"')
        r = self.client.post("/i18n/setlang/", {"language": "en", "next": "/admin/"}, follow=True)
        self.assertContains(r, "Back to the app")

    def test_login_page_has_language_switch(self):
        self.assertContains(self.client.get("/admin/login/"), 'name="language" value="th"')


@override_settings(LANGUAGE_CODE="en")
class ExportCustomsDocTests(TestCase):
    def setUp(self):
        self.album = make_album()
        self.day = datetime.date(2026, 12, 5)

    def sale(self, **kw):
        return SaleEntry.objects.create(date=self.day, invoice_no=kw.pop("no", "S"), product=self.album, amount=1000, **kw)

    def test_export_without_doc_is_flagged_but_allowed(self):
        e = self.sale(sale_type="EXPORT")
        self.assertTrue(e.missing_customs_doc)
        self.assertContains(self.client.get(f"/sales/{e.pk}/"), "No customs doc yet")
        self.assertContains(self.client.get("/sales/"), "Customs doc missing")

    def test_domestic_never_keeps_a_customs_doc(self):
        e = self.sale(customs_doc="customs/x.pdf")
        self.assertEqual(e.customs_doc.name, "")
        self.assertFalse(e.missing_customs_doc)

    def test_export_with_doc_is_not_flagged(self):
        e = self.sale(sale_type="EXPORT", customs_doc="customs/x.pdf")
        self.assertFalse(e.missing_customs_doc)
        self.assertNotContains(self.client.get("/sales/"), "Customs doc missing")

    def test_summary_counts_exports_missing_doc(self):
        self.sale(no="E1", sale_type="EXPORT")
        self.sale(no="E2", sale_type="EXPORT")
        self.sale(no="E3", sale_type="EXPORT", customs_doc="customs/x.pdf")
        self.sale(no="D1")
        r = self.client.get("/summary/?month=2026-12")
        self.assertEqual(r.context["exports_missing_doc"], 2)
        self.assertContains(r, "2 exports this month have no customs doc yet")

    def test_sale_form_has_customs_doc_field(self):
        self.assertContains(self.client.get("/sales/new/"), 'id="id_customs_doc"')


@override_settings(LANGUAGE_CODE="en")
class RequiredMarkerTests(TestCase):
    def test_only_required_fields_get_a_red_star(self):
        html = self.client.get("/imports/new/").content.decode()
        star = ' <span class="text-danger">*</span></label>'
        self.assertIn(f'for="id_invoice_no">Invoice no.{star}', html)
        self.assertIn(f'for="id_supplier">Supplier</label>', html)


class ProductionSettingsTests(SimpleTestCase):
    def load(self, **env):
        import importlib, os
        from unittest import mock
        import config.settings as s
        with mock.patch.dict(os.environ, env, clear=True):
            return importlib.reload(s)

    def tearDown(self):
        self.load()  # back to development values

    def test_production_reads_env_and_refuses_without_key(self):
        s = self.load(DJANGO_ENV="production", DJANGO_SECRET_KEY="k", DJANGO_ALLOWED_HOSTS="a.com,b.com")
        self.assertEqual((s.SECRET_KEY, s.DEBUG, s.ALLOWED_HOSTS), ("k", False, ["a.com", "b.com"]))
        with self.assertRaises(KeyError):
            self.load(DJANGO_ENV="production", DJANGO_ALLOWED_HOSTS="a.com")

    def test_development_needs_no_setup(self):
        s = self.load()
        self.assertTrue(s.DEBUG)


class ResetDataTests(TestCase):
    def test_reset_keeps_users_and_default_vat(self):
        import tempfile
        from pathlib import Path
        from django.contrib.auth.models import User
        from django.core.management import call_command

        User.objects.create_user("keep")
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            (Path(media) / "customs").mkdir()
            (Path(media) / "customs" / "old.pdf").write_text("x")
            call_command("reset_data", "--seed", "--noinput", stdout=open(os.devnull, "w"))
            self.assertEqual(list(Path(media).iterdir()), [])
            call_command("reset_data", "--noinput", stdout=open(os.devnull, "w"))
        self.assertFalse(ImportEntry.objects.exists() or SaleEntry.objects.exists() or Product.objects.exists())
        self.assertEqual(list(VatRate.objects.values_list("rate", flat=True)), [D("7.00")])
        self.assertTrue(User.objects.filter(username="keep").exists())

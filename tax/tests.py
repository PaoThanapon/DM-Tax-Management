import datetime
import os
import re
import threading
from unittest.mock import patch
from decimal import Decimal as D

from django.db import connection
from django.db.models import F
from django.utils import timezone
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase, override_settings

from .calc import allocate, calculate_import_invoice, calculate_import_tax, calculate_sale_invoice, calculate_sale_tax
from .models import (Customer, DutyRate, EditLock, EntryChange, ExchangeRate, ImportDetail, ImportHead, Product,
                     SaleDetail, SaleHead, Supplier, VatRate)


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


class CsvSafetyTests(SimpleTestCase):
    def test_formula_after_spaces_is_kept_as_text(self):
        import io
        from .reports import SafeCsvWriter
        out = io.StringIO()
        SafeCsvWriter(out).writerow(["=1+1", "  =1+1", "@a", "ok", D("-5")])
        self.assertEqual(out.getvalue().strip(), "'=1+1,'  =1+1,'@a,ok,-5")

    def test_export_vat_percent_has_two_decimals_like_domestic(self):
        self.assertEqual(str(SaleHead(sale_type=SaleHead.SaleType.EXPORT, vat_rate=D("7.00")).effective_vat_rate), "0.00")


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


LINE_FIELDS = {"import": ("product", "quantity", "fob"), "sale": ("product", "quantity", "amount")}


def make_import(lines=None, **kw):
    """An import saved the way the app saves it. One product can be given flat (product=, quantity=,
    fob=), as most tests need one; lines=[ImportDetail(...), ...] for an invoice with several."""
    flat = {k: kw.pop(k) for k in LINE_FIELDS["import"] if k in kw}
    return ImportHead(**kw).save_with_lines(lines or [ImportDetail(**flat)])


def make_sale(lines=None, **kw):
    flat = {k: kw.pop(k) for k in LINE_FIELDS["sale"] if k in kw}
    return SaleHead(**kw).save_with_lines(lines or [SaleDetail(**flat)])


def errors(r):
    """The page's form errors: the head form's and its product lines' (a line field by its name)."""
    out = dict(r.context["form"].errors)
    for f in r.context["formset"].forms:
        out.update(f.errors)
    return out


def has_error(r, field, code=None):
    return any(f.has_error(field, code) for f in [r.context["form"], *r.context["formset"].forms])


def line(entry):
    """The only line of a one-product entry, fresh from the database."""
    return type(entry).objects.get(pk=entry.pk).lines.get()


class EntryClient(Client):
    """Most tests post an entry with one product, written flat as before invoices had lines
    ({"product": .., "fob": ..}). This turns those fields into the form's first line (formset fields);
    on an edit the line is the entry's saved one. Posts that already carry lines go as they are."""

    def post(self, path, data=None, *args, raw=False, **kwargs):
        m = re.fullmatch(r"/(imports|sales)/(?:new|(\d+)/edit)/", path)
        if m and data and "lines-TOTAL_FORMS" not in data and not raw:
            kind = "import" if m[1] == "imports" else "sale"
            data, head = dict(data), m[2]
            first = ImportDetail if kind == "import" else SaleDetail
            saved = first.objects.filter(head_id=head).first() if head else None
            data.update({f"lines-0-{k}": data.pop(k) for k in LINE_FIELDS[kind] if k in data})
            data.update({"lines-TOTAL_FORMS": "1", "lines-INITIAL_FORMS": "1" if saved else "0",
                         "lines-MIN_NUM_FORMS": "1", "lines-MAX_NUM_FORMS": "100"})
            if saved:
                data["lines-0-id"] = str(saved.pk)
        return super().post(path, data, *args, **kwargs)


def post_edit(client, url, data, **kw):
    """Save an edit the way a browser does: open the form first, then send it back with its version."""
    version = client.get(url).context["version"]
    return client.post(url, {**data, "version": version}, **kw)


def sup(name):
    return Supplier.objects.get_or_create(name=name)[0]


def cust(name):
    return Customer.objects.get_or_create(name=name)[0]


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
        return make_import(
            date=kw.pop("date", self.day), invoice_no=f"INV-{ImportHead.objects.count() + 1}",
            supplier=sup("Seoul Music"), product=kw.pop("product", self.album), fob=100_000, freight=10_000, insurance=1_000, **kw,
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
            self.assertEqual((line(e).duty_rate, e.vat_rate, e.total_tax), (10, 7, 19647))

    def test_new_entries_use_rates_for_their_date(self):
        self.raise_rates()
        self.assertEqual(line(self.make_import(date=datetime.date(2026, 12, 14))).duty_rate, 10)
        e = self.make_import(date=self.change_day)
        self.assertEqual((line(e).duty_rate, e.vat_rate), (20, 10))

    def test_editing_an_old_entry_keeps_the_rates_of_its_date(self):
        e = self.make_import()
        self.raise_rates()
        e = ImportHead.objects.get(pk=e.pk)
        e.note = "fixed typo"
        e.save_with_lines(e.line_list())
        e.refresh_from_db()
        self.assertEqual((line(e).duty_rate, e.vat_rate, e.total_tax), (10, 7, 19647))

    def test_correcting_the_product_uses_that_products_rate(self):
        hoodie = Product.objects.create(sku="HOD", name="Hoodie")
        DutyRate.objects.create(product=hoodie, rate=30, effective_from=datetime.date(2000, 1, 1))
        e = ImportHead.objects.get(pk=self.make_import().pk)
        lines = e.line_list()
        lines[0].product = hoodie
        e.save_with_lines(lines)
        self.assertEqual((line(e).duty_rate, e.duty), (30, 33300))

    def test_correcting_the_date_uses_the_rates_of_the_new_date(self):
        e = ImportHead.objects.get(pk=self.make_import().pk)
        self.raise_rates()
        e.date = datetime.date(2026, 12, 20)
        e.save_with_lines(e.line_list())  # every line gets the new date's duty, not only a changed one
        self.assertEqual((line(e).duty_rate, e.vat_rate), (20, 10))

    def test_krw_import(self):
        e = self.make_import(currency="KRW", exchange_rate="0.025")
        self.assertEqual(e.fob_thb, 2500)

    def test_export_sale_is_zero_rated(self):
        s = make_sale(
            date=self.day, invoice_no="S-1", product=self.album, sale_type="EXPORT", amount=1000
        )
        self.assertEqual((s.vat_rate, s.effective_vat_rate, s.vat, s.total), (7, 0, 0, 1000))


@override_settings(LANGUAGE_CODE="en")
class PageTests(TestCase):
    def setUp(self):
        self.album = make_album()
        self.form = {
            "date": "2026-12-01", "invoice_no": "INV-1", "supplier": sup("Seoul Music").pk, "product": self.album.pk, "quantity": 1,
            "currency": "THB", "exchange_rate": "1", "fob": "100000", "freight": "10000", "insurance": "1000",
        }

    def test_preview_shows_tax_without_saving(self):
        r = self.client.post("/imports/new/", {**self.form, "preview": ""})
        self.assertContains(r, "111,000.00")
        self.assertContains(r, "8,547.00")
        self.assertContains(r, "19,647.00")
        self.assertContains(r, "122,100.00")  # landed cost
        self.assertContains(r, "130,647.00")  # total paid
        self.assertEqual(ImportHead.objects.count(), 0)

    def test_save_import_redirects_to_detail(self):
        r = self.client.post("/imports/new/", {**self.form, "save": ""}, follow=True)
        self.assertEqual(ImportHead.objects.get().total_tax, 19647)
        self.assertContains(r, "19,647.00")

    def test_thb_must_use_rate_1(self):
        r = self.client.post("/imports/new/", {**self.form, "exchange_rate": "2", "save": ""})
        self.assertContains(r, "Exchange rate must be 1 for THB.")
        self.assertEqual(ImportHead.objects.count(), 0)

    def test_krw_rate_entered_backwards_is_rejected(self):
        r = self.client.post("/imports/new/", {**self.form, "currency": "KRW", "exchange_rate": "40", "save": ""})
        self.assertContains(r, "Did you enter THB→KRW")
        self.assertEqual(ImportHead.objects.count(), 0)

    def test_monthly_summary_and_csv(self):
        day = datetime.date(2026, 12, 5)
        make_import(supplier=sup("S"), date=day, invoice_no="I", product=self.album, fob=100_000, freight=10_000, insurance=1_000)
        make_sale(date=day, invoice_no="D", product=self.album, amount=200_000)
        make_sale(date=day, invoice_no="E", product=self.album, amount=50_000, sale_type="EXPORT")
        make_import(supplier=sup("S"), date=datetime.date(2026, 11, 5), invoice_no="OLD", product=self.album, fob=1)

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
        self.entry = make_import(
            date=datetime.date(2026, 12, 1), invoice_no="INV-1", supplier=sup("Seoul Music"), product=self.album,
            fob=100_000, freight=10_000, insurance=1_000,
        )
        self.url = f"/imports/{self.entry.pk}/edit/"
        self.form = {
            "date": "2026-12-01", "invoice_no": "INV-1", "supplier": sup("Seoul Music").pk, "product": self.album.pk, "quantity": 1,
            "currency": "THB", "exchange_rate": "1", "fob": "100000", "freight": "10000", "insurance": "1000",
        }

    def test_edit_needs_a_reason(self):
        r = post_edit(self.client, self.url, {**self.form, "fob": "200000", "save": ""})
        self.assertFormError(r.context["form"], "reason", "This field is required.")
        self.entry.refresh_from_db()
        self.assertEqual(line(self.entry).fob, 100000)

    def test_edit_recalculates_and_records_history(self):
        r = post_edit(self.client, self.url, {**self.form, "freight": "20000", "reason": "Freight bill was 20,000", "save": ""}, follow=True)
        self.entry.refresh_from_db()
        self.assertEqual((self.entry.cif, self.entry.total_tax), (121000, 21417))  # duty 12,100 + VAT 133,100 x 7% = 9,317
        change = EntryChange.objects.get()
        self.assertEqual((change.entry_type, change.entry_id, change.reason), ("import", self.entry.pk, "Freight bill was 20,000"))
        fields = {row[0]: (row[1], row[2]) for row in change.changes}
        self.assertEqual(fields["freight"], ("10000.00", "20000.00"))
        self.assertEqual(fields["cif"], ("111000.00", "121000.00"))
        self.assertNotIn("exchange_rate", fields)  # "1" vs "1.000000" is not a change
        self.assertContains(r, "Freight bill was 20,000")

    def test_no_change_writes_no_history(self):
        post_edit(self.client, self.url, {**self.form, "reason": "just checking", "save": ""})
        self.assertEqual(EntryChange.objects.count(), 0)

    def test_preview_on_edit_saves_nothing(self):
        r = self.client.post(self.url, {**self.form, "fob": "200000", "reason": "x", "preview": ""})
        self.assertContains(r, "211,000.00")
        self.entry.refresh_from_db()
        self.assertEqual(line(self.entry).fob, 100000)
        self.assertEqual(EntryChange.objects.count(), 0)

    def test_admin_cannot_change_entries(self):
        from django.contrib.auth.models import User
        self.client.force_login(User.objects.create_superuser("a", password="a"))
        self.assertEqual(self.client.get(f"/admin/tax/importhead/{self.entry.pk}/change/").status_code, 200)  # view only
        self.client.post(f"/admin/tax/importhead/{self.entry.pk}/change/", {"note": "sneaky"})
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.note, "")


class LanguageTests(TestCase):
    def setUp(self):
        self.album = make_album()
        make_import(supplier=sup("S"), date=datetime.date(2026, 12, 1), invoice_no="INV-1", product=self.album,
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
        imp = dict(product=album, supplier=sup("S"), fob=100_000, freight=10_000, insurance=1_000)
        make_import(date=datetime.date(2026, 1, 10), invoice_no="I1", **imp)   # VAT 8,547
        make_import(date=datetime.date(2026, 3, 10), invoice_no="I3", **imp)   # VAT 8,547
        make_sale(date=datetime.date(2026, 3, 20), invoice_no="S3", product=album, amount=200_000)  # VAT 14,000
        make_sale(date=datetime.date(2026, 3, 21), invoice_no="E3", product=album, amount=50_000, sale_type="EXPORT")
        make_import(date=datetime.date(2025, 12, 10), invoice_no="OLD", **imp)  # other year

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

    def test_settings_forms_have_no_save_and_continue_and_no_groups(self):
        from django.contrib.auth.models import User
        admin_user = User.objects.create_superuser("a", password="a")
        self.client.force_login(admin_user)
        self.client.cookies["django_language"] = "en"
        p = Product.objects.create(sku="A", name="A")
        for url in ["/admin/tax/product/add/", f"/admin/tax/product/{p.pk}/change/", "/admin/tax/vatrate/add/",
                    "/admin/tax/exchangerate/add/", "/admin/tax/supplier/add/", "/admin/tax/customer/add/",
                    f"/admin/auth/user/{admin_user.pk}/change/"]:
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, url)
            self.assertNotContains(r, 'name="_continue"', msg_prefix=url)
            self.assertContains(r, 'name="_save"', msg_prefix=url)
        r = self.client.get(f"/admin/auth/user/{admin_user.pk}/change/")
        self.assertNotContains(r, 'name="groups"')
        self.assertNotContains(r, 'name="user_permissions"')
        self.assertNotContains(self.client.get("/admin/"), "/admin/auth/group/")
        self.assertEqual(self.client.get("/admin/auth/group/").status_code, 404)
        r = self.client.post("/admin/auth/user/add/", {"username": "clerk", "password1": "S3cure-pass-91", "password2": "S3cure-pass-91", "usable_password": "true"})
        self.assertTrue(User.objects.filter(username="clerk").exists())  # adding a user still works

    def test_login_page_has_language_switch(self):
        self.assertContains(self.client.get("/admin/login/"), 'name="language" value="th"')


@override_settings(LANGUAGE_CODE="en")
class ExportCustomsDocTests(TestCase):
    def setUp(self):
        self.album = make_album()
        self.day = datetime.date(2026, 12, 5)

    def sale(self, **kw):
        return make_sale(date=self.day, invoice_no=kw.pop("no", "S"), product=self.album, amount=1000, **kw)

    def test_export_without_doc_is_flagged_but_allowed(self):
        e = self.sale(sale_type="EXPORT")
        self.assertTrue(e.missing_customs_doc)
        self.assertContains(self.client.get(f"/sales/{e.pk}/"), "No export customs declaration yet")
        self.assertContains(self.client.get("/sales/"), "Export customs doc missing")

    def test_labels_name_the_direction(self):
        self.assertContains(self.client.get("/imports/new/"), "Import customs declaration")
        self.assertContains(self.client.get("/sales/new/"), "Export customs declaration")
        self.sale(sale_type="EXPORT", customs_doc="customs/x.pdf")
        make_import(date=self.day, invoice_no="I", supplier=sup("S"), product=self.album, fob=100,
                                   freight=0, insurance=0, customs_doc="customs/y.pdf")
        self.assertContains(self.client.get("/sales/"), 'title="Export customs declaration"')
        self.assertContains(self.client.get("/imports/"), 'title="Import customs declaration"')

    def test_domestic_never_keeps_a_customs_doc(self):
        e = self.sale(customs_doc="customs/x.pdf")
        self.assertEqual(e.customs_doc.name, "")
        self.assertFalse(e.missing_customs_doc)

    def test_export_with_doc_is_not_flagged(self):
        e = self.sale(sale_type="EXPORT", customs_doc="customs/x.pdf")
        self.assertFalse(e.missing_customs_doc)
        self.assertNotContains(self.client.get("/sales/"), "Export customs doc missing")

    def test_summary_counts_exports_missing_doc(self):
        self.sale(no="E1", sale_type="EXPORT")
        self.sale(no="E2", sale_type="EXPORT")
        self.sale(no="E3", sale_type="EXPORT", customs_doc="customs/x.pdf")
        self.sale(no="D1")
        r = self.client.get("/summary/?month=2026-12")
        self.assertEqual(r.context["exports_missing_doc"], 2)
        self.assertContains(r, "2 exports this month have no export customs declaration yet")

    def test_sale_form_has_customs_doc_field(self):
        self.assertContains(self.client.get("/sales/new/"), 'id="id_customs_doc"')


@override_settings(LANGUAGE_CODE="en")
class RequiredMarkerTests(TestCase):
    def test_only_required_fields_get_a_red_star(self):
        html = self.client.get("/imports/new/").content.decode()
        star = ' <span class="text-danger">*</span></label>'
        self.assertIn(f'for="id_invoice_no">Invoice no.{star}', html)
        self.assertIn(f'for="id_supplier">Supplier{star}', html)
        self.assertIn('for="id_note">Note</label>', html)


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
        self.assertFalse(ImportHead.objects.exists() or SaleHead.objects.exists() or Product.objects.exists())
        self.assertEqual(list(VatRate.objects.values_list("rate", flat=True)), [D("7.00")])
        self.assertTrue(User.objects.filter(username="keep").exists())
        self.assertEqual(list(VatRate.objects.values_list("id", flat=True)), [1])  # ids start again

    def test_reset_starts_ids_from_one(self):
        from django.core.management import call_command
        quiet = open(os.devnull, "w")
        call_command("seed_demo", stdout=quiet)
        call_command("reset_data", "--seed", "--noinput", stdout=quiet)
        for model in (Supplier, Customer, Product, ImportHead, ImportDetail, SaleHead, SaleDetail):
            ids = sorted(model.objects.values_list("id", flat=True))
            self.assertEqual(ids, list(range(1, len(ids) + 1)), model.__name__)

    def test_seed_admin_adds_only_the_login(self):
        from django.contrib.auth.models import User
        from django.core.management import call_command
        quiet = open(os.devnull, "w")
        call_command("seed_admin", stdout=quiet)
        call_command("seed_admin", stdout=quiet)  # again: nothing changes
        call_command("seed_admin", "--username", "boss", "--password", "s3cret-pass", stdout=quiet)
        self.assertTrue(User.objects.get(username="admin").is_superuser)
        self.assertTrue(User.objects.get(username="boss").check_password("s3cret-pass"))
        self.assertFalse(Product.objects.exists() or ImportHead.objects.exists())


@override_settings(LANGUAGE_CODE="en")
class InputValidationTests(TestCase):
    """Values that cannot be right are refused, in the app and in Settings."""

    def setUp(self):
        self.album = make_album()
        self.imp = {
            "date": "2026-12-01", "invoice_no": "INV-1", "supplier": sup("Seoul Music").pk, "product": self.album.pk,
            "quantity": 1, "currency": "THB", "exchange_rate": "1", "fob": "100000", "freight": "0", "insurance": "0",
            "save": "",
        }

    def assert_import_refused(self, field, **bad):
        r = self.client.post("/imports/new/", {**self.imp, **bad})
        self.assertTrue(errors(r).get(field), (field, bad))
        self.assertEqual(ImportHead.objects.count(), 0)

    def test_bad_import_values_are_refused(self):
        self.assert_import_refused("fob", fob="0")
        self.assert_import_refused("fob", fob="-100")
        self.assert_import_refused("freight", freight="-1")
        self.assert_import_refused("insurance", insurance="-1")
        self.assert_import_refused("quantity", quantity="0")
        self.assert_import_refused("supplier", supplier="")  # none picked (an empty name can no longer be saved)
        self.assert_import_refused("supplier", supplier=sup("999999"))

    def test_bad_sale_amount_is_refused(self):
        sale = {"date": "2026-12-01", "sale_type": "DOMESTIC", "product": self.album.pk, "quantity": 1,
                "currency": "THB", "exchange_rate": "1", "save": ""}
        for amount in ("0", "-500"):
            r = self.client.post("/sales/new/", {**sale, "amount": amount})
            self.assertTrue(errors(r).get("amount"))
        self.assertEqual(SaleHead.objects.count(), 0)

    def test_only_documents_and_images_up_to_10_mb_are_accepted(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.assert_import_refused("invoice_file", invoice_file=SimpleUploadedFile("x.exe", b"MZ"))
        big = SimpleUploadedFile("big.pdf", b"0" * (10 * 1024 * 1024 + 1))
        self.assert_import_refused("customs_doc", customs_doc=big)

    def test_rates_must_be_between_0_and_100(self):
        from django.core.exceptions import ValidationError
        for rate in (-7, 150):
            with self.assertRaises(ValidationError):
                VatRate(rate=rate, effective_from=datetime.date(2030, 1, 1)).full_clean()
            with self.assertRaises(ValidationError):
                DutyRate(product=self.album, rate=rate, effective_from=datetime.date(2030, 1, 1)).full_clean()

    def test_invoice_no_is_unique_per_supplier(self):
        self.client.post("/imports/new/", self.imp)
        r = self.client.post("/imports/new/", {**self.imp, "invoice_no": "inv-1"})
        self.assertContains(r, "This supplier already has an import with this invoice no.")
        self.client.post("/imports/new/", {**self.imp, "supplier": sup("Hanbit Goods").pk})  # another supplier: fine
        self.assertEqual(ImportHead.objects.count(), 2)


class SaleInvoiceNumberTests(TestCase):
    def setUp(self):
        self.album = make_album()

    def sale(self, **kw):
        return make_sale(date=datetime.date(2026, 12, 1), product=self.album, amount=1000, **kw)

    def test_numbers_run_in_order_and_survive_an_edit(self):
        first, second = self.sale(), self.sale()
        self.assertEqual((first.invoice_no, second.invoice_no), ("K-INV-00001", "K-INV-00002"))
        first.note = "edited"
        first.save()
        first.refresh_from_db()
        self.assertEqual(first.invoice_no, "K-INV-00001")

    def test_five_digits_is_a_minimum_not_a_limit(self):
        self.sale(invoice_seq=99_999)
        self.assertEqual(self.sale().invoice_no, "K-INV-100000")
        self.assertEqual(self.sale().invoice_no, "K-INV-100001")  # 100000 > 99999 as a number, not as text

    def test_sale_form_saves_with_an_assigned_number(self):
        r = self.client.post("/sales/new/", {
            "date": "2026-12-01", "sale_type": "DOMESTIC", "product": self.album.pk, "quantity": 3,
            "currency": "THB", "exchange_rate": "1", "amount": "100000", "save": "",
        })
        s = SaleHead.objects.get()
        self.assertRedirects(r, f"/sales/{s.pk}/")
        self.assertEqual((s.invoice_no, line(s).quantity, s.vat, s.total), ("K-INV-00001", 3, 7000, 107000))

    def test_a_typed_number_is_replaced(self):
        self.assertEqual(self.sale(invoice_no="whatever").invoice_no, "K-INV-00001")


@override_settings(LANGUAGE_CODE="en")
class RateRulesTests(TestCase):
    """Every save looks the rates up by the invoice date; Settings may not move the rate an active
    invoice falls under (change / delete a row it uses, or start a new row over it)."""

    def setUp(self):
        from django.contrib.auth.models import User
        self.album = make_album()  # 10% from 2000-01-01
        self.entry = make_import(date=datetime.date(2026, 12, 10), invoice_no="I", supplier=sup("S"),
                                 product=self.album, fob=100_000, freight=10_000, insurance=1_000)
        self.vat = VatRate.objects.get()
        self.client.force_login(User.objects.create_superuser("boss", password="x"))

    def product_post(self, rows, deleted=()):
        """Save the product page with its duty rows: rows = [(pk or None, rate, date)]."""
        data = {"sku": self.album.sku, "name": self.album.name, "duty_rates-TOTAL_FORMS": str(len(rows)),
                "duty_rates-INITIAL_FORMS": str(sum(1 for r in rows if r[0])), "duty_rates-MIN_NUM_FORMS": "0",
                "duty_rates-MAX_NUM_FORMS": "1000", "_save": ""}
        for i, (pk, rate, date) in enumerate(rows):
            data.update({f"duty_rates-{i}-id": pk or "", f"duty_rates-{i}-product": self.album.pk,
                         f"duty_rates-{i}-rate": rate, f"duty_rates-{i}-effective_from": date})
            if pk in deleted:
                data[f"duty_rates-{i}-DELETE"] = "on"
        return self.client.post(f"/admin/tax/product/{self.album.pk}/change/", data)

    def vat_post(self, rate, date, pk=None):
        url = f"/admin/tax/vatrate/{pk}/change/" if pk else "/admin/tax/vatrate/add/"
        return self.client.post(url, {"rate": rate, "effective_from": date, "_save": ""})

    def test_rows_in_use_show_it(self):
        DutyRate.objects.create(product=self.album, rate=20, effective_from=datetime.date(2027, 1, 1))
        r = self.client.get(f"/admin/tax/product/{self.album.pk}/change/")
        self.assertContains(r, "1 invoice (locked)")  # the 10% row: the December import
        self.assertContains(self.client.get("/admin/tax/vatrate/"), "1 invoice (locked)")
        self.assertNotContains(r, "Save anyway")

    def test_a_vat_row_in_use_cannot_be_changed_or_deleted(self):
        r = self.vat_post("10", "2000-01-01", pk=self.vat.pk)
        self.assertContains(r, "1 saved invoice uses this rate, so it cannot be changed.")
        r = self.vat_post("7", "1999-01-01", pk=self.vat.pk)  # moving its date is a change too
        self.assertContains(r, "cannot be changed")
        self.assertEqual(self.client.get(f"/admin/tax/vatrate/{self.vat.pk}/delete/").status_code, 403)
        r = self.client.post("/admin/tax/vatrate/", {"action": "delete_selected", "_selected_action": [self.vat.pk], "post": "yes"})
        self.assertTrue(VatRate.objects.filter(pk=self.vat.pk).exists())
        self.assertEqual(VatRate.objects.get().rate, 7)

    def test_a_new_row_cannot_start_over_saved_invoices(self):
        r = self.vat_post("10", "2026-12-01")  # the 10 Dec import already uses 7%
        self.assertContains(r, "1 saved invoice from this date on already uses the rate before it.")
        self.assertEqual(self.vat_post("10", "2026-12-11").status_code, 302)  # after the invoice: fine
        r = self.product_post([(self.album.duty_rates.get().pk, "10.00", "2000-01-01"), (None, "15", "2026-12-01")])
        self.assertContains(r, "already uses the rate before it")
        self.assertEqual(self.album.duty_rates.count(), 1)

    def test_a_duty_row_in_use_cannot_be_changed_or_deleted(self):
        row = self.album.duty_rates.get()
        r = self.product_post([(row.pk, "15", "2000-01-01")])
        self.assertContains(r, "cannot be changed")
        later = DutyRate.objects.create(product=self.album, rate=20, effective_from=datetime.date(2027, 1, 1))
        r = self.product_post([(row.pk, "10.00", "2000-01-01"), (later.pk, "20.00", "2027-01-01")], deleted=[row.pk])
        self.assertContains(r, "cannot be deleted: 1 saved invoice uses it.")
        self.assertEqual(self.album.duty_rates.count(), 2)

    def test_rows_nobody_uses_can_be_changed_and_deleted(self):
        row = self.album.duty_rates.get()
        later = DutyRate.objects.create(product=self.album, rate=20, effective_from=datetime.date(2027, 1, 1))
        self.assertEqual(self.product_post([(row.pk, "10.00", "2000-01-01"), (later.pk, "25", "2027-02-01")]).status_code, 302)
        self.assertEqual(DutyRate.objects.get(pk=later.pk).rate, 25)
        self.assertEqual(self.product_post([(row.pk, "10.00", "2000-01-01"), (later.pk, "25.00", "2027-02-01")],
                                           deleted=[later.pk]).status_code, 302)
        self.assertFalse(DutyRate.objects.filter(pk=later.pk).exists())

    def test_voided_invoices_do_not_lock_a_row(self):
        ImportHead.objects.update(voided_at=timezone.now())
        self.assertEqual(self.vat_post("8", "2000-01-01", pk=self.vat.pk).status_code, 302)

    def test_restore_recalculates_with_the_rates_of_its_date(self):
        ImportHead.objects.update(voided_at=timezone.now())
        self.assertEqual(self.vat_post("10", "2026-12-01").status_code, 302)  # allowed: the invoice is voided
        r = self.client.post(f"/imports/{self.entry.pk}/restore/", {"reason": "voided by mistake"}, follow=True)
        self.assertContains(r, "it was recalculated with the rates in force on its date")
        e = ImportHead.objects.get()
        self.assertEqual((e.voided_at, e.vat_rate, e.vat), (None, 10, D("12210.00")))
        rows = EntryChange.objects.first().rows
        self.assertIn(("status", "voided", "active"), rows)
        self.assertIn(("VAT %", "7.00", "10.00"), rows)

    def test_restore_is_refused_when_its_date_has_no_rate(self):
        ImportHead.objects.update(voided_at=timezone.now())
        DutyRate.objects.all().delete()  # nobody active used it
        r = self.client.post(f"/imports/{self.entry.pk}/restore/", {"reason": "x"}, follow=True)
        self.assertContains(r, "Cannot restore:")
        self.assertIsNotNone(ImportHead.objects.get().voided_at)

    def test_every_save_looks_the_rates_up_by_date(self):
        hoodie = Product.objects.create(sku="HOD", name="Hoodie")
        DutyRate.objects.create(product=hoodie, rate=30, effective_from=datetime.date(2000, 1, 1))
        e = make_import(date=datetime.date(2026, 12, 12), invoice_no="J", supplier=sup("S"),
                        lines=[ImportDetail(product=self.album, fob=1000), ImportDetail(product=hoodie, fob=1000)])
        a, b = e.lines.all()
        a.product, b.product = hoodie, self.album  # swap the products of the two rows
        e.save_with_lines([a, b])
        self.assertEqual([l.duty_rate for l in e.lines.all()], [30, 10])  # each product's rate on that date


@override_settings(LANGUAGE_CODE="en")
class BugFixTests(TestCase):
    def setUp(self):
        self.album = make_album()

    def test_huge_amounts_are_stored_and_listed(self):
        make_import(date=datetime.date(2026, 12, 1), invoice_no="BIG", supplier=sup("S"), product=self.album,
                                   fob=D("999999999999.99"), freight=D("999999999999.99"), insurance=D("999999999999.99"))
        self.assertEqual(self.client.get("/imports/").status_code, 200)
        self.assertEqual(ImportHead.objects.get().cif, D("2999999999999.97"))

    def test_csv_does_not_run_typed_formulas(self):
        make_sale(date=datetime.date(2026, 12, 1), product=self.album, amount=1000,
                                 customer=cust('=HYPERLINK("http://x")'))
        text = self.client.get("/summary/csv/?month=2026-12").content.decode("utf-8-sig")
        self.assertIn("'=HYPERLINK", text)
        self.assertNotIn(",=HYPERLINK", text.replace('"', ""))

    def test_admin_current_duty_ignores_future_rows(self):
        from django.contrib.auth.models import User
        DutyRate.objects.create(product=self.album, rate=50, effective_from=datetime.date.today() + datetime.timedelta(days=30))
        self.client.force_login(User.objects.create_superuser("boss", password="x"))
        r = self.client.get("/admin/tax/product/")
        self.assertContains(r, ">10.00<")
        self.assertNotContains(r, ">50.00<")

    def test_invalid_month_shows_the_month_used(self):
        r = self.client.get("/imports/?month=2026-13")
        self.assertEqual(r.context["month"], f"{datetime.date.today():%Y-%m}")


@override_settings(LANGUAGE_CODE="en")
class ReviewFixTests(TestCase):
    """Bugs found in the full happy / negative case review."""

    def setUp(self):
        self.album = make_album()
        self.imp = {
            "date": "2026-12-01", "invoice_no": "INV-1", "supplier": sup("S").pk, "product": self.album.pk, "quantity": 1,
            "currency": "THB", "exchange_rate": "1", "fob": "100000", "freight": "0", "insurance": "0", "save": "",
        }

    def test_edit_works_when_stored_file_is_gone(self):
        import tempfile
        from django.core.files.uploadedfile import SimpleUploadedFile
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            self.client.post("/imports/new/", {**self.imp, "invoice_file": SimpleUploadedFile("scan.pdf", b"%PDF")})
            e = ImportHead.objects.get()
            os.remove(e.invoice_file.path)
            r = post_edit(self.client, f"/imports/{e.pk}/edit/", {**self.imp, "note": "n", "reason": "note"})
            self.assertEqual(r.status_code, 302)

    def test_history_logs_the_stored_file_name(self):
        import tempfile
        from django.core.files.uploadedfile import SimpleUploadedFile
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            self.client.post("/imports/new/", {**self.imp, "invoice_file": SimpleUploadedFile("scan.pdf", b"%PDF")})
            e = ImportHead.objects.get()
            post_edit(self.client, f"/imports/{e.pk}/edit/", {**self.imp, "reason": "new scan",
                                                       "invoice_file": SimpleUploadedFile("scan.pdf", b"%PDF2")})
            e.refresh_from_db()
            logged = [c for c in EntryChange.objects.get().changes if c[0] == "invoice_file"][0]
            self.assertEqual(logged[2], e.invoice_file.name)

    def test_amount_rounding_to_zero_thb_is_refused(self):
        r = self.client.post("/imports/new/", {**self.imp, "currency": "KRW", "exchange_rate": "0.025", "fob": "0.01"})
        self.assertTrue(errors(r).get("fob"))
        self.assertEqual(ImportHead.objects.count(), 0)

    def test_missing_duty_rate_is_shown_on_product(self):
        bare = Product.objects.create(sku="NEW", name="No rate yet")
        r = self.client.post("/imports/new/", {**self.imp, "product": bare.pk})
        self.assertTrue(errors(r).get("product"))
        self.assertFalse(errors(r).get("date"))

    def test_far_future_year_is_shown(self):
        make_import(date=datetime.date(2150, 1, 5), invoice_no="F", supplier=sup("S"), product=self.album, fob=100)
        r = self.client.get("/summary/year/?year=2150")
        self.assertEqual(r.context["year"], 2150)
        self.assertEqual(r.context["total"]["imports"], 1)

    def test_csv_sale_type_is_not_translated(self):
        make_sale(date=datetime.date(2026, 12, 1), product=self.album, amount=100, sale_type="EXPORT")
        self.client.cookies["django_language"] = "th"
        text = self.client.get("/summary/csv/?month=2026-12").content.decode("utf-8-sig")
        self.assertIn(",EXPORT,", text)

    def test_quantity_above_int32_is_refused(self):
        r = self.client.post("/imports/new/", {**self.imp, "quantity": str(2**31)})
        self.assertTrue(errors(r).get("quantity"))


@override_settings(LANGUAGE_CODE="en")
class CustomsExchangeRateTests(TestCase):
    """Customs rates are typed in Settings; the entry form gets them to fill in the rate for the date."""

    def setUp(self):
        ExchangeRate.objects.create(effective_from=datetime.date(2026, 1, 1), import_rate="0.0213", export_rate="0.0210")
        ExchangeRate.objects.create(effective_from=datetime.date(2026, 12, 1), import_rate="0.0255", export_rate="0.0252")

    def fx(self, url):
        import json
        r = self.client.get(url)
        return json.loads(r.content.decode().split('id="fx-rates" type="application/json">')[1].split("</script>")[0])

    def test_imports_get_import_rates_and_sales_export_rates_newest_first(self):
        self.assertEqual([r["rate"] for r in self.fx("/imports/new/")["rates"]], ["0.025500", "0.021300"])
        self.assertEqual([r["rate"] for r in self.fx("/sales/new/")["rates"]], ["0.025200", "0.021000"])
        self.assertEqual(self.fx("/sales/new/")["rates"][0]["from"], "2026-12-01")

    def test_edit_page_has_the_rates_too(self):
        album = make_album()
        e = make_import(date=datetime.date(2026, 12, 2), invoice_no="I", supplier=sup("S"), product=album,
                                       currency="KRW", exchange_rate="0.0240", fob=1000)
        self.assertEqual(len(self.fx(f"/imports/{e.pk}/edit/")["rates"]), 2)

    def test_rate_must_be_below_one_and_one_row_per_day(self):
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            ExchangeRate(effective_from=datetime.date(2026, 6, 1), import_rate="40", export_rate="0.02").full_clean()
        with self.assertRaises(ValidationError):
            ExchangeRate(effective_from=datetime.date(2026, 12, 1), import_rate="0.02", export_rate="0.02").full_clean()

    def test_changing_a_rate_row_does_not_change_saved_entries(self):
        album = make_album()
        e = make_import(date=datetime.date(2026, 12, 2), invoice_no="I", supplier=sup("S"), product=album,
                                       currency="KRW", exchange_rate="0.0255", fob=1_000_000)
        ExchangeRate.objects.filter(effective_from=datetime.date(2026, 12, 1)).update(import_rate="0.0300")
        e.refresh_from_db()
        self.assertEqual((e.exchange_rate, e.fob_thb), (D("0.0255"), D("25500.00")))


@override_settings(LANGUAGE_CODE="en")
class ListFilterTests(TestCase):
    """Imports / sales lists: month, single day and invoice-number search."""

    def setUp(self):
        album = make_album()
        for day, no in [(1, "INV-A100"), (1, "inv-b200"), (2, "INV-A300")]:
            make_import(date=datetime.date(2026, 12, day), invoice_no=no, supplier=sup("S"), product=album,
                                       fob=100_000, freight=0, insurance=0)

    def shown(self, query):
        return sorted(e.invoice_no for e in self.client.get("/imports/" + query).context["entries"])

    def test_invoice_search_is_partial_and_ignores_case(self):
        self.assertEqual(self.shown("?q=a"), ["INV-A100", "INV-A300"])
        self.assertEqual(self.shown("?q=B2"), ["inv-b200"])

    def test_open_ends_one_day_and_search(self):
        self.assertEqual(self.shown("?from=2026-12-02"), ["INV-A300"])  # that day onwards
        self.assertEqual(self.shown("?from=2026-11-30"), ["INV-A100", "INV-A300", "inv-b200"])
        self.assertEqual(self.shown("?to=2026-12-01"), ["INV-A100", "inv-b200"])  # up to that day
        self.assertEqual(self.shown("?from=2026-12-01&to=2026-12-01"), ["INV-A100", "inv-b200"])  # one day
        self.assertEqual(self.shown("?to=2026-12-01&q=a"), ["INV-A100"])
        self.assertEqual(self.client.get("/imports/?to=2026-12-01").context["mode"], "day")

    def test_range_either_order(self):
        self.assertEqual(self.shown("?from=2026-12-01&to=2026-12-02"), ["INV-A100", "INV-A300", "inv-b200"])
        self.assertEqual(self.shown("?from=2026-12-02&to=2026-12-01&q=a"), ["INV-A100", "INV-A300"])
        r = self.client.get("/imports/?from=2026-12-02&to=2026-12-01")
        self.assertEqual((r.context["start"], r.context["end"]), (datetime.date(2026, 12, 1), datetime.date(2026, 12, 2)))
        self.assertEqual(r.context["mode"], "day")

    def test_day_wins_over_month(self):
        r = self.client.get("/imports/?month=2026-11&from=2026-12-02&to=2026-12-02")
        self.assertEqual([e.invoice_no for e in r.context["entries"]], ["INV-A300"])
        self.assertEqual(r.context["month"], "")

    def test_month_still_works(self):
        self.assertEqual(len(self.shown("?month=2026-12")), 3)
        self.assertEqual(self.client.get("/imports/?month=2026-12").context["mode"], "month")

    def test_no_match_and_broken_day(self):
        r = self.client.get("/imports/?q=nothing")
        self.assertContains(r, "No matching entries.")
        self.assertContains(r, "Show all")
        self.assertEqual(len(self.shown("?from=2026-02-31&to=nope")), 3)
        self.assertEqual(self.client.get("/imports/").context["mode"], "")

    def test_sales_list_has_the_filters(self):
        r = self.client.get("/sales/?q=K-INV&from=2026-12-01")
        self.assertContains(r, 'name="q"')
        self.assertContains(r, "No matching entries.")


@override_settings(LANGUAGE_CODE="en")
class MoneyInputTests(TestCase):
    """Money boxes take and show thousands commas and name the chosen currency."""

    def setUp(self):
        self.album = make_album()
        self.form = {
            "date": "2026-12-01", "invoice_no": "INV-1", "supplier": sup("S").pk, "product": self.album.pk, "quantity": 1,
            "currency": "THB", "exchange_rate": "1", "fob": "100,000", "freight": "10,000", "insurance": "1,000",
        }

    def test_commas_are_accepted(self):
        self.assertContains(self.client.post("/imports/new/", {**self.form, "preview": ""}), "111,000.00")
        self.client.post("/imports/new/", {**self.form, "save": ""})
        self.assertEqual(line(ImportHead.objects.get()).fob, 100000)
        sale = {"date": "2026-12-01", "sale_type": "DOMESTIC", "customer": cust("C").pk, "product": self.album.pk,
                "quantity": 1, "currency": "THB", "exchange_rate": "1", "amount": "1,234.50", "save": ""}
        self.client.post("/sales/new/", sale)
        self.assertEqual(line(SaleHead.objects.get()).amount, D("1234.50"))

    def test_bad_text_is_an_error_and_kept(self):
        r = self.client.post("/imports/new/", {**self.form, "fob": "1,0a0", "save": ""})
        self.assertFalse(ImportHead.objects.exists())
        self.assertContains(r, "Enter a number.")
        self.assertContains(r, 'value="1,0a0"')

    def test_form_shows_commas_and_currency(self):
        self.client.post("/imports/new/", {**self.form, "currency": "KRW", "exchange_rate": "0.0255", "save": ""})
        r = self.client.get(f"/imports/{ImportHead.objects.get().pk}/edit/")
        self.assertContains(r, 'value="100,000.00"')
        self.assertContains(r, "data-currency-tag>KRW<")
        self.assertContains(r, "shared over the products by their FOB")
        self.assertContains(self.client.get("/sales/new/"), "data-currency-tag>THB<")

    def test_history_keeps_places_and_shows_commas(self):
        self.client.post("/imports/new/", {**self.form, "save": ""})
        e = ImportHead.objects.get()
        post_edit(self.client, f"/imports/{e.pk}/edit/", {**self.form, "fob": "200,000", "reason": "price fix", "save": ""})
        change = EntryChange.objects.get()
        self.assertIn(["line:1:fob", "100000.00", "200000.00"], change.changes)  # stored like the saved value
        self.assertIn(("Line 1: FOB (goods price)", "100,000.00", "200,000.00"), change.rows)
        r = self.client.get(f"/imports/{e.pk}/")
        self.assertContains(r, '<td class="text-danger">100,000.00</td><td class="text-success">200,000.00</td>')
        old = EntryChange.objects.create(entry_type="import", entry_id=e.pk, reason="old row",
                                         changes=[["fob", "1", "2000"], ["note", "a", "b"], ["gone", "x", "y"]])
        self.assertEqual(old.rows[0][1:], ("1", "2,000"))   # rows saved before this fix get commas too
        self.assertEqual(old.rows[1][1:], ("a", "b"))       # text is shown as is

    def test_quantity_takes_commas(self):
        self.client.post("/imports/new/", {**self.form, "quantity": "1,200", "save": ""})
        e = ImportHead.objects.get()
        self.assertEqual(line(e).quantity, 1200)
        self.assertContains(self.client.get(f"/imports/{e.pk}/"), "1,200")
        self.assertContains(self.client.post("/imports/new/", {**self.form, "invoice_no": "INV-9", "quantity": "1,200", "preview": ""}), '<td class="num">1,200</td>')
        r = self.client.get(f"/imports/{e.pk}/edit/")
        self.assertContains(r, 'value="1,200"')
        self.assertContains(r, 'data-money="whole"')
        r = self.client.post("/imports/new/", {**self.form, "invoice_no": "INV-2", "quantity": "0", "save": ""})
        self.assertEqual(ImportHead.objects.count(), 1)

    def test_preview_is_in_page_and_keeps_files(self):
        r = self.client.post("/imports/new/", {**self.form, "preview": ""})
        self.assertContains(r, '<div id="preview">')
        self.assertContains(r, 'data-errors="lines-0-fob"')
        self.assertNotContains(r, "chosen again")
        self.assertFalse(ImportHead.objects.exists())
        r = self.client.post("/imports/new/", {**self.form, "fob": "", "preview": ""})
        self.assertContains(r, 'data-errors="lines-0-fob"><div class="text-danger small">')


@override_settings(LANGUAGE_CODE="en")
class PartyTests(TestCase):
    """Suppliers / customers: picked from a dropdown, added from the form's popup or in Settings."""

    def setUp(self):
        self.album = make_album()

    def test_popup_adds_and_reuses_names(self):
        r = self.client.post("/suppliers/new/", {"name": "  Seoul   Music "})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()["name"], "Seoul Music")
        again = self.client.post("/suppliers/new/", {"name": "seoul music"}).json()
        self.assertEqual((again["id"], again["existed"]), (r.json()["id"], True))
        self.assertEqual(Supplier.objects.count(), 1)
        self.assertEqual(self.client.post("/customers/new/", {"name": "Bangkok Fan Shop"}).status_code, 201)
        self.assertEqual(Customer.objects.count(), 1)

    def test_popup_refuses_blank_and_get(self):
        r = self.client.post("/suppliers/new/", {"name": "   "})
        self.assertEqual(r.status_code, 400)
        self.assertIn("error", r.json())
        self.assertEqual(self.client.get("/suppliers/new/").status_code, 405)
        self.assertFalse(Supplier.objects.exists())

    def test_unique_name_ignores_case(self):
        from django.core.exceptions import ValidationError
        sup("Hanbit")
        with self.assertRaises(ValidationError):
            Supplier(name="HANBIT ").full_clean()

    def test_forms_have_dropdown_and_add_button(self):
        sup("Zeta"); sup("alpha")
        r = self.client.get("/imports/new/")
        self.assertContains(r, 'data-add-party="/suppliers/new/"')
        self.assertContains(r, '<dialog id="party-dialog"')
        html = r.content.decode()
        self.assertGreater(html.index('<dialog id="party-dialog"'), html.index("</form>"))  # never nested in the entry form
        self.assertNotIn('<button value=', html[html.index('<dialog'):])
        html = r.content.decode()
        self.assertLess(html.index(">alpha<"), html.index(">Zeta<"))  # A-Z, ignoring case
        self.assertContains(self.client.get("/sales/new/"), 'data-add-party="/customers/new/"')

    def test_used_party_cannot_be_deleted_and_detail_shows_it(self):
        from django.db.models import ProtectedError
        e = make_import(date=datetime.date(2026, 12, 1), invoice_no="I", supplier=sup("Seoul Music"),
                                       product=self.album, fob=100)
        with self.assertRaises(ProtectedError):
            e.supplier.delete()
        self.assertContains(self.client.get(f"/imports/{e.pk}/"), 'fact-value fw-semibold">Seoul Music<')
        self.assertContains(self.client.get("/imports/"), 'title="Seoul Music">Seoul Music<')

    def test_sale_customer_is_optional_and_logged_by_name(self):
        sale = {"date": "2026-12-01", "sale_type": "DOMESTIC", "product": self.album.pk, "quantity": 1,
                "currency": "THB", "exchange_rate": "1", "amount": "1000", "save": ""}
        self.client.post("/sales/new/", sale)
        e = SaleHead.objects.get()
        self.assertIsNone(e.customer)
        post_edit(self.client, f"/sales/{e.pk}/edit/", {**sale, "customer": cust("Busan Pop").pk, "reason": "fix"})
        self.assertIn(["customer", "", "Busan Pop"], EntryChange.objects.get().changes)


class EditLockTests(TestCase):
    """One person edits an entry at a time; the next one waits until it is saved, cancelled or left."""

    def setUp(self):
        EditTests.setUp(self)
        self.other = self.client_class()
        for c in (self.client, self.other):
            c.cookies["django_language"] = "en"

    def test_second_editor_waits(self):
        self.assertContains(self.client.get(self.url), 'name="save"')
        r = self.other.get(self.url)
        self.assertEqual(r.status_code, 423)
        self.assertContains(r, "Someone else has been editing this entry since", status_code=423)
        self.assertContains(r, 'http-equiv="refresh" content="15"', status_code=423)
        self.assertNotContains(r, 'name="save"', status_code=423)
        self.assertContains(self.client.get(self.url), 'name="save"')  # the holder can reopen it

    def test_save_gives_the_lock_back(self):
        self.client.get(self.url)
        post_edit(self.client, self.url, {**self.form, "fob": "200,000", "reason": "fix", "save": ""})
        self.assertFalse(EditLock.objects.exists())
        self.assertContains(self.other.get(self.url), 'name="save"')

    def test_cancel_gives_the_lock_back(self):
        r = self.client.get(self.url)
        self.assertContains(r, 'form="unlock-form"')
        self.assertRedirects(self.client.post(f"/imports/{self.entry.pk}/unlock/"), f"/imports/{self.entry.pk}/")
        self.assertContains(self.other.get(self.url), 'name="save"')

    def test_lock_runs_out(self):
        self.client.get(self.url)
        EditLock.objects.update(expires_at=timezone.now() - datetime.timedelta(seconds=1))
        self.assertContains(self.other.get(self.url), 'name="save"')
        self.assertEqual(self.client.post(f"/imports/{self.entry.pk}/lock/").status_code, 409)  # lost
        self.assertEqual(self.other.post(f"/imports/{self.entry.pk}/lock/").status_code, 200)   # renewed

    def test_save_refused_when_someone_else_holds_it(self):
        self.client.get(self.url)
        EditLock.objects.update(expires_at=timezone.now() - datetime.timedelta(seconds=1))
        self.other.get(self.url)
        r = self.client.post(self.url, {**self.form, "fob": "999,999", "reason": "late", "save": "", "version": "0"})
        self.assertContains(r, "Not saved: someone else is editing this entry now.")
        self.assertContains(r, 'value="999,999"')  # what was typed stays in the form
        self.entry.refresh_from_db()
        self.assertEqual(line(self.entry).fob, 100000)
        self.assertFalse(EntryChange.objects.exists())

    def test_stale_form_cannot_undo_a_newer_save(self):
        """A opens the form and leaves it past the lock; B edits and saves; A's old form is refused."""
        stale = self.client.get(self.url).context["version"]
        EditLock.objects.update(expires_at=timezone.now() - datetime.timedelta(seconds=1))
        post_edit(self.other, self.url, {**self.form, "fob": "5,000", "reason": "B", "save": ""})
        self.assertFalse(EditLock.objects.exists())  # B saved and let go, so A could take the lock again
        r = self.client.post(self.url, {**self.form, "fob": "1,000", "reason": "A", "save": "", "version": stale})
        self.assertContains(r, "Not saved: someone else saved this entry after you opened the form.")
        self.assertContains(r, 'value="1,000"')  # A's typing is kept
        self.entry.refresh_from_db()
        self.assertEqual(line(self.entry).fob, 5000)
        self.assertEqual(EntryChange.objects.count(), 1)

    def test_take_never_claims_a_lock_it_does_not_hold(self):
        from unittest import mock
        EditLock.take("import", self.entry.pk, "other")
        calls = {"n": 0}

        def vanishing_first(qs):  # the holder lets go right after our INSERT fails, every time
            calls["n"] += 1
            return None
        with mock.patch.object(type(EditLock.objects.none()), "first", vanishing_first):
            got = EditLock.take("import", self.entry.pk, "me")
        self.assertIsNotNone(got)  # reported busy, not "yours"
        self.assertEqual(calls["n"], 2)
        self.assertEqual(EditLock.objects.get().holder, "other")

    def test_preview_needs_no_lock_and_no_reason(self):
        self.other.get(self.url)
        r = self.client.post(self.url, {**self.form, "fob": "200,000", "preview": ""})
        self.assertEqual(r.status_code, 200)
        self.assertIsNotNone(r.context["preview"])
        self.assertContains(r, "211,000.00")  # CIF with the new FOB


class ListTableTests(TestCase):
    """Entry lists: amounts are THB (a foreign currency is a tag, not a column) and a totals row sums the rows shown."""

    def setUp(self):
        self.album = make_album()
        self.client.cookies["django_language"] = "en"
        for no, day, cur, rate in [("A", 1, "THB", 1), ("B", 2, "KRW", "0.025"), ("C", 40, "THB", 1)]:
            make_import(date=datetime.date(2026, 11, 30) + datetime.timedelta(days=day), invoice_no=no,
                                       supplier=sup("Seoul Music"), product=self.album, currency=cur,
                                       exchange_rate=rate, fob=100_000, freight=10_000, insurance=1_000)

    def test_currency_is_a_tag_and_amounts_say_thb(self):
        r = self.client.get("/imports/?month=2026-12")
        self.assertContains(r, "All amounts are in THB.")
        self.assertNotContains(r, "Cur.")
        self.assertContains(r, 'fw-normal">KRW</span>', count=1)  # only the KRW entry carries a tag
        self.assertContains(r, "01/12/2026")

    def test_totals_follow_the_filter(self):
        r = self.client.get("/imports/?month=2026-12")
        self.assertEqual(r.context["totals"]["n"], 2)
        self.assertEqual(r.context["totals"]["cif"], D("111000") + D("2775"))  # 111,000 KRW x 0.025
        self.assertContains(r, "Total of 2 entries")
        self.assertContains(r, "113,775.00")
        self.assertNotContains(self.client.get("/imports/?q=zzz"), "<tfoot>")

    def test_sales_list_has_totals(self):
        make_sale(date=datetime.date(2026, 12, 1), product=self.album, amount=1000, customer=cust("Shop"))
        r = self.client.get("/sales/")
        self.assertContains(r, "Total of 1 entry")
        self.assertContains(r, "1,070.00")


class VoidTests(TestCase):
    """Void instead of delete: kept and shown, never counted; restore puts it back; both need a reason."""

    def setUp(self):
        self.album = make_album()
        self.client.cookies["django_language"] = "en"
        self.imp = make_import(date=datetime.date(2026, 12, 1), invoice_no="INV-1", supplier=sup("Seoul Music"),
                                              product=self.album, fob=100_000, freight=10_000, insurance=1_000)
        self.sale = make_sale(date=datetime.date(2026, 12, 1), product=self.album, amount=1000,
                                             sale_type="EXPORT", customer=cust("Shop"))
        self.base = f"/imports/{self.imp.pk}/"

    def void(self, url, reason="typed twice"):
        return self.client.post(url, {"reason": reason}, follow=True)

    def test_void_needs_a_reason_and_post(self):
        self.assertContains(self.void(self.base + "void/", " "), "Please give a reason.")
        self.assertEqual(self.client.get(self.base + "void/").status_code, 405)
        self.imp.refresh_from_db()
        self.assertFalse(self.imp.is_voided)

    def test_voided_entry_is_kept_shown_and_not_counted(self):
        r = self.void(self.base + "void/")
        self.assertContains(r, "Voided on")
        self.assertContains(r, "typed twice")
        self.assertNotContains(r, f'href="{self.base}edit/"')  # no Edit button
        self.assertContains(r, ">Restore<")
        self.assertEqual(EntryChange.objects.get().changes, [["status", "active", "voided"]])
        self.assertIn(("status", "active", "voided"), EntryChange.objects.get().rows)
        lst = self.client.get("/imports/")
        self.assertContains(lst, 'class="voided"')
        self.assertContains(lst, "(1 voided entry not counted)")
        self.assertEqual(lst.context["totals"]["n"], 0)
        summary = self.client.get("/summary/?month=2026-12").context
        self.assertEqual(summary["imp"]["count"], 0)
        self.assertRedirects(self.client.get(self.base + "edit/"), self.base)

    def test_voided_export_needs_no_customs_doc_and_keeps_its_number(self):
        self.void(f"/sales/{self.sale.pk}/void/")
        self.sale.refresh_from_db()
        self.assertFalse(self.sale.missing_customs_doc)
        self.assertEqual(self.client.get("/summary/?month=2026-12").context["exports_missing_doc"], 0)
        new = make_sale(date=datetime.date(2026, 12, 2), product=self.album, amount=5)
        self.assertEqual(new.invoice_no, "K-INV-00002")  # 00001 stays with the voided sale

    def test_restore(self):
        self.void(self.base + "void/")
        r = self.void(self.base + "restore/", "voided by mistake")
        self.assertContains(r, "Restored.")
        self.imp.refresh_from_db()
        self.assertFalse(self.imp.is_voided)
        self.assertEqual(self.client.get("/summary/?month=2026-12").context["imp"]["count"], 1)

    def test_voided_invoice_no_can_be_used_again_but_not_restored_over(self):
        self.void(self.base + "void/")
        form = {"date": "2026-12-01", "invoice_no": "inv-1", "supplier": sup("Seoul Music").pk, "product": self.album.pk,
                "quantity": 1, "currency": "THB", "exchange_rate": "1", "fob": "100", "freight": "0", "insurance": "0", "save": ""}
        self.client.post("/imports/new/", form)
        self.assertEqual(ImportHead.objects.filter(voided_at=None).count(), 1)  # the corrected entry
        r = self.void(self.base + "restore/", "oops")
        self.assertContains(r, "Cannot restore: this supplier already has another import with this invoice no.")
        self.imp.refresh_from_db()
        self.assertTrue(self.imp.is_voided)
        r = self.client.post("/imports/new/", {**form, "invoice_no": "INV-1"})  # still refused among active ones
        self.assertContains(r, "This supplier already has an import with this invoice no.")

    def test_void_logs_once_and_reason_is_limited(self):
        self.assertContains(self.void(self.base + "void/", "x" * 501), "Please keep the reason under 500 characters.")
        self.void(self.base + "void/")
        from unittest import mock
        # A second click whose request read the entry before the first one saved: it still sees "active".
        with mock.patch.object(ImportHead, "is_voided", new_callable=mock.PropertyMock, return_value=False):
            self.void(self.base + "void/")  # the conditional update finds nothing to change
        self.assertEqual(EntryChange.objects.count(), 1)

    def test_not_while_someone_else_edits(self):
        other = self.client_class()
        other.get(self.base + "edit/")
        self.assertContains(self.void(self.base + "void/"), "Someone else is editing this entry now.")
        self.imp.refresh_from_db()
        self.assertFalse(self.imp.is_voided)


class BugSweepTests(TestCase):
    """Fixes from the full bug check (2026-12-20)."""

    def setUp(self):
        self.album = make_album()
        self.form = {
            "date": "2026-12-01", "invoice_no": "INV-1", "supplier": sup("S").pk, "product": self.album.pk, "quantity": "1",
            "currency": "THB", "exchange_rate": "1", "fob": "100,000", "freight": "0", "insurance": "0",
        }

    def test_money_takes_only_plain_numbers(self):
        for text in ["1e3", "1_000", "1.2.3", "0x10", "--5"]:
            r = self.client.post("/imports/new/", {**self.form, "fob": text, "preview": ""})
            self.assertTrue(has_error(r, "fob", "invalid"), text)
        r = self.client.post("/imports/new/", {**self.form, "fob": "-5", "freight": "-1,000", "preview": ""})
        self.assertTrue(has_error(r, "fob", "min_value"))  # says it must be more, not "enter a number"
        self.assertTrue(has_error(r, "freight", "min_value"))
        r = self.client.post("/imports/new/", {**self.form, "fob": "๑๐๐,๐๐๐", "quantity": "๑,๒๐๐", "save": ""})
        e = ImportHead.objects.get()
        self.assertEqual((line(e).fob, line(e).quantity), (100000, 1200))

    def test_commas_only_as_thousands(self):
        for text in ["1,50", "12,34,567", ",100"]:
            r = self.client.post("/imports/new/", {**self.form, "fob": text, "preview": ""})
            self.assertTrue(has_error(r, "fob", "invalid"), text)
        r = self.client.post("/imports/new/", {**self.form, "fob": "1,234,567.5", "preview": ""})
        self.assertFalse(has_error(r, "fob"))

    def test_invisible_characters_are_dropped_from_names(self):
        sup("ab")
        r = self.client.post("/suppliers/new/", {"name": "a\u200bb"})
        self.assertEqual(r.json()["existed"], True)
        self.assertEqual(self.client.post("/suppliers/new/", {"name": "\u200b\x00"}).status_code, 400)

    def test_cleared_customer_shows_a_dash_in_history(self):
        change = EntryChange(entry_type="sale", entry_id=1, reason="r",
                             changes=[["customer", "Shop", ""], ["customer", "None", "Shop"]])
        self.assertEqual([row[1:] for row in change.rows], [("Shop", "–"), ("–", "Shop")])

    def test_new_entry_date_is_bangkok_today(self):
        with patch("django.utils.timezone.now", return_value=datetime.datetime(2026, 12, 31, 18, 0, tzinfo=datetime.UTC)):
            r = self.client.get("/imports/new/")  # 01:00 on 1 Jan in Bangkok
        self.assertContains(r, 'value="2027-01-01"')


class PartyMigrationTests(TransactionTestCase):
    """0014 turns the typed names into rows; names that differ only in case or spaces share one row."""

    def test_names_become_rows(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        ex = MigrationExecutor(connection)
        ex.migrate([("tax", "0013_customs_doc_labels")])
        apps = ex.loader.project_state([("tax", "0013_customs_doc_labels")]).apps
        P, I, S = (apps.get_model("tax", m) for m in ("Product", "ImportEntry", "SaleEntry"))
        p = P.objects.create(sku="A", name="A")
        common = dict(date=datetime.date(2026, 12, 1), product=p, quantity=1, currency="THB", exchange_rate=1,
                      vat_rate=7)
        money = dict(fob=1, freight=0, insurance=0, fob_thb=1, freight_thb=0, insurance_thb=0, cif=1, duty=0,
                     vat=0, total_tax=0, landed_cost=1, total_paid=1, duty_rate=0)
        I.objects.create(invoice_no="1", supplier="Seoul Music", **common, **money)
        I.objects.create(invoice_no="2", supplier=" seoul  music", **common, **money)
        I.objects.create(invoice_no="3", supplier="Hanbit", **common, **money)
        sale = dict(amount=1, amount_thb=1, vat=0, total=1, sale_type="DOMESTIC")
        S.objects.create(invoice_no="K-INV-00001", invoice_seq=1, customer="", **common, **sale)
        S.objects.create(invoice_no="K-INV-00002", invoice_seq=2, customer="Shop", **common, **sale)
        ex = MigrationExecutor(connection)
        ex.migrate(ex.loader.graph.leaf_nodes())
        self.assertEqual(sorted(Supplier.objects.values_list("name", flat=True)), ["Hanbit", "Seoul Music"])
        self.assertEqual(ImportHead.objects.get(invoice_no="2").supplier.name, "Seoul Music")
        self.assertEqual([str(e.customer) for e in SaleHead.objects.order_by("invoice_seq")], ["None", "Shop"])
        # 0018: each old entry is a head with one line holding its product, quantity and amount.
        self.assertEqual([(l.product.sku, l.quantity, l.fob, l.cif) for l in ImportDetail.objects.order_by("head__invoice_no")],
                         [("A", 1, 1, 1)] * 3)
        self.assertEqual(SaleDetail.objects.filter(amount=1, amount_thb=1).count(), 2)

    def test_merged_names_with_the_same_invoice(self):
        """'Seoul Music' and 'Seoul  Music' both had INV-1: merged, the later one becomes 'INV-1 (2)'."""
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        ex = MigrationExecutor(connection)
        ex.migrate([("tax", "0013_customs_doc_labels")])
        apps = ex.loader.project_state([("tax", "0013_customs_doc_labels")]).apps
        P, I = apps.get_model("tax", "Product"), apps.get_model("tax", "ImportEntry")
        p = P.objects.create(sku="A", name="A")
        row = dict(date=datetime.date(2026, 12, 1), product=p, quantity=1, currency="THB", exchange_rate=1, vat_rate=7,
                   fob=1, freight=0, insurance=0, fob_thb=1, freight_thb=0, insurance_thb=0, cif=1, duty=0,
                   vat=0, total_tax=0, landed_cost=1, total_paid=1, duty_rate=0)
        I.objects.create(invoice_no="INV-1", supplier="Seoul Music", **row)
        I.objects.create(invoice_no="inv-1", supplier="Seoul  Music", **row)
        I.objects.create(invoice_no="X", supplier="   ", **row)
        ex = MigrationExecutor(connection)
        ex.migrate(ex.loader.graph.leaf_nodes())
        self.assertEqual(sorted(ImportHead.objects.values_list("invoice_no", flat=True)), ["INV-1", "X", "inv-1 (2)"])
        self.assertEqual(ImportHead.objects.get(invoice_no="X").supplier.name, "-")



def at_once(n, fn):
    """Run fn(i) n times at the same moment, each in its own thread and database connection."""
    out, start = [None] * n, threading.Barrier(n)

    def run(i):
        try:
            start.wait()
            out[i] = fn(i)
        finally:
            connection.close()
    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


class ConcurrencyTests(TransactionTestCase):
    """Double clicks, resent forms and several people at once: nothing saved twice, nothing lost, no 500."""

    def setUp(self):
        VatRate.objects.get_or_create(effective_from=datetime.date(2000, 1, 1), defaults={"rate": 7})
        self.album = make_album()
        self.sale = {"date": "2026-12-01", "sale_type": "DOMESTIC", "product": self.album.pk, "quantity": 1,
                     "currency": "THB", "exchange_rate": "1", "amount": "1000", "save": ""}
        self.client.cookies["django_language"] = "en"

    def entry(self):
        return make_import(date=datetime.date(2026, 12, 1), invoice_no="A", supplier=sup("S"),
                                          product=self.album, currency="THB", exchange_rate=1, fob=1000, freight=0, insurance=0)

    def edit_form(self, e, version, **kw):
        return {"date": "2026-12-01", "invoice_no": "A", "supplier": e.supplier_id, "product": self.album.pk,
                "quantity": 1, "currency": "THB", "exchange_rate": "1", "fob": "2,000", "freight": "0",
                "insurance": "0", "reason": "r", "save": "", "version": version, **kw}

    def test_sales_saved_at_once_get_their_own_numbers(self):
        codes = at_once(6, lambda i: self.client_class().post("/sales/new/", self.sale).status_code)
        self.assertEqual(codes, [302] * 6)
        self.assertEqual(sorted(SaleHead.objects.values_list("invoice_seq", flat=True)), [1, 2, 3, 4, 5, 6])

    def test_new_entry_form_sent_again_saves_once(self):
        token = self.client.get("/sales/new/").context["form_token"]
        r = self.client.post("/sales/new/", {**self.sale, "form_token": token})
        r2 = self.client.post("/sales/new/", {**self.sale, "form_token": token}, follow=True)
        self.assertRedirects(r2, r.url)
        self.assertContains(r2, "This form was already saved")
        codes = at_once(4, lambda i: self.client_class().post("/sales/new/", {**self.sale, "form_token": token}).status_code)
        self.assertEqual(codes, [302] * 4)
        self.assertEqual(SaleHead.objects.count(), 1)

    def test_edit_saved_twice_at_once_is_logged_once(self):
        e = self.entry()
        version = self.client.get(f"/imports/{e.pk}/edit/").context["version"]
        cookies = self.client.cookies

        def save(i):
            c = self.client_class()
            c.cookies = cookies  # the same browser: a double click
            return c.post(f"/imports/{e.pk}/edit/", self.edit_form(e, version)).status_code
        self.assertEqual(sorted(at_once(2, save)), [200, 302])
        self.assertEqual(EntryChange.objects.count(), 1)
        e.refresh_from_db()
        self.assertEqual((line(e).fob, e.version), (2000, 1))

    def test_edit_and_void_at_once_never_undo_the_void(self):
        e = self.entry()
        version = self.client.get(f"/imports/{e.pk}/edit/").context["version"]
        cookies = self.client.cookies

        def act(i):  # two tabs of one browser: one saves the edit, the other voids
            c = self.client_class()
            c.cookies = cookies
            if i == 0:
                return c.post(f"/imports/{e.pk}/edit/", self.edit_form(e, version)).status_code
            return c.post(f"/imports/{e.pk}/void/", {"reason": "duplicate"}).status_code
        at_once(2, act)
        e.refresh_from_db()
        voids = [c for c in EntryChange.objects.values_list("changes", flat=True) if c[0][0] == "status"]
        self.assertEqual(e.is_voided, bool(voids))  # the history and the row agree
        self.assertEqual(e.version, EntryChange.objects.count())

    def test_void_pressed_at_once_logs_once(self):
        e = self.entry()
        at_once(4, lambda i: self.client_class().post(f"/imports/{e.pk}/void/", {"reason": "x"}).status_code)
        self.assertEqual(EntryChange.objects.count(), 1)

    def test_one_editor_when_many_open_at_once(self):
        e = self.entry()
        codes = at_once(6, lambda i: self.client_class().get(f"/imports/{e.pk}/edit/").status_code)
        self.assertEqual(sorted(codes), [200] + [423] * 5)

    def test_same_name_added_at_once_is_one_supplier_and_no_error(self):
        codes = at_once(5, lambda i: self.client_class().post("/suppliers/new/", {"name": "New Co"}).status_code)
        self.assertEqual(sorted(codes), [200] * 4 + [201])
        self.assertEqual(Supplier.objects.filter(name="New Co").count(), 1)



class AllocateTests(SimpleTestCase):
    """Freight and insurance of one shipment are shared over its products by FOB, to the satang."""

    def test_shares_add_up_exactly(self):
        for total, weights in [("100.00", [1, 1, 1]), ("0.05", [3, 3, 3, 3]), ("10000.00", ["147000", "73500", "73500"]),
                               ("999.99", ["0.01", "5000", "1234.56"])]:
            shares = allocate(D(total), weights)
            self.assertEqual(sum(shares), D(total), (total, weights))
            self.assertTrue(all(x >= 0 for x in shares))

    def test_in_proportion_to_fob(self):
        self.assertEqual(allocate(D("10000"), [60000, 40000]), [D("6000.00"), D("4000.00")])
        self.assertEqual(allocate(D("100.00"), [1, 1, 1]), [D("33.34"), D("33.33"), D("33.33")])  # the spare satang: first line

    def test_one_line_invoice_is_the_brief_example(self):
        r = calculate_import_invoice([(100_000, 10)], 10_000, 1_000, vat_rate=7)
        self.assertEqual((r.total.cif, r.total.duty, r.total.vat, r.total.total_tax), (111000, 11100, 8547, 19647))

    def test_each_product_pays_its_own_duty(self):
        r = calculate_import_invoice([(60_000, 10), (40_000, 30)], 10_000, 1_000, vat_rate=7)
        a, b = r.lines
        self.assertEqual((a.freight, a.insurance, a.cif, a.duty), (6000, 600, 66600, 6660))
        self.assertEqual((b.freight, b.insurance, b.cif, b.duty), (4000, 400, 44400, 13320))
        self.assertEqual(r.total.cif, 111000)
        self.assertEqual(r.total.duty, a.duty + b.duty)
        self.assertEqual(r.total.vat, a.vat + b.vat)

    def test_sale_vat_on_the_invoice_total(self):
        r = calculate_sale_invoice(["0.05", "0.05", "0.05"], vat_rate=7, is_export=False)
        self.assertEqual((r.total.amount, r.total.vat), (D("0.15"), D("0.01")))  # not 3 x 0.00


@override_settings(LANGUAGE_CODE="en")
class MultiProductTests(TestCase):
    """One invoice, several products: a head (ImportHead / SaleHead) with Detail lines."""

    def setUp(self):
        self.client.cookies["django_language"] = "en"
        self.album = make_album()
        self.hoodie = Product.objects.create(sku="HOD", name="Hoodie")
        DutyRate.objects.create(product=self.hoodie, rate=30, effective_from=datetime.date(2000, 1, 1))
        self.head = {"date": "2026-12-01", "invoice_no": "INV-M", "supplier": sup("S").pk, "currency": "THB",
                     "exchange_rate": "1", "freight": "10,000", "insurance": "1,000"}

    def lines(self, *rows, initial=0):
        """Formset fields for rows of (product, quantity, fob) or dicts of extra fields."""
        data = {"lines-TOTAL_FORMS": str(len(rows)), "lines-INITIAL_FORMS": str(initial),
                "lines-MIN_NUM_FORMS": "1", "lines-MAX_NUM_FORMS": "100"}
        for i, row in enumerate(rows):
            if isinstance(row, tuple):
                row = dict(zip(("product", "quantity", "fob"), row))
            data.update({f"lines-{i}-{k}": v for k, v in row.items()})
        return data

    def test_import_with_two_products(self):
        r = self.client.post("/imports/new/", {**self.head, **self.lines((self.album.pk, "10", "60,000"),
                                                                           (self.hoodie.pk, "5", "40,000")), "save": ""})
        e = ImportHead.objects.get()
        self.assertRedirects(r, f"/imports/{e.pk}/")
        a, b = e.lines.all()
        self.assertEqual((a.duty_rate, a.freight_thb, a.cif, a.duty), (10, 6000, 66600, 6660))
        self.assertEqual((b.duty_rate, b.freight_thb, b.cif, b.duty), (30, 4000, 44400, 13320))
        self.assertEqual((e.cif, e.duty, e.vat), (111000, 19980, a.vat + b.vat))
        page = self.client.get(f"/imports/{e.pk}/")
        self.assertContains(page, "Import duty (each product at its own rate)")
        self.assertContains(page, "Hoodie")
        self.assertContains(self.client.get("/imports/"), "+1</span>")  # the list: first product +1 more

    def test_blank_row_is_skipped_and_none_at_all_is_refused(self):
        self.client.post("/imports/new/", {**self.head, **self.lines((self.album.pk, "1", "100,000"),
                                                                     {"quantity": "1"}), "save": ""})
        self.assertEqual(ImportHead.objects.get().lines.count(), 1)
        r = self.client.post("/imports/new/", {**self.head, "invoice_no": "INV-N", **self.lines({"quantity": "1"}), "save": ""})
        self.assertContains(r, "Add at least one product.")
        self.assertEqual(ImportHead.objects.count(), 1)

    def test_missing_duty_rate_is_shown_on_that_line(self):
        no_rate = Product.objects.create(sku="NEW", name="New thing")
        r = self.client.post("/imports/new/", {**self.head, **self.lines((self.album.pk, "1", "1000"),
                                                                           (no_rate.pk, "1", "1000")), "save": ""})
        lines = r.context["formset"].forms
        self.assertFalse(lines[0].errors)
        self.assertTrue(lines[1].has_error("product"))
        self.assertFalse(ImportHead.objects.exists())

    def test_edit_adds_and_removes_lines_with_history(self):
        e = make_import(date=datetime.date(2026, 12, 1), invoice_no="INV-M", supplier=sup("S"), freight=10_000,
                        insurance=1_000, lines=[ImportDetail(product=self.album, quantity=1, fob=100_000)])
        first = e.lines.get()
        version = self.client.get(f"/imports/{e.pk}/edit/").context["version"]
        data = {**self.head, "version": version, "reason": "second product was missed", "save": "",
                **self.lines({"id": first.pk, "product": self.album.pk, "quantity": "1", "fob": "60,000"},
                             (self.hoodie.pk, "5", "40,000"), initial=1)}
        self.client.post(f"/imports/{e.pk}/edit/", data)
        e.refresh_from_db()
        self.assertEqual([l.product.sku for l in e.lines.all()], ["ALB-001", "HOD"])
        self.assertEqual(e.lines.first().pk, first.pk)  # the saved line was updated, not replaced
        rows = EntryChange.objects.get().rows
        self.assertIn(("Line 1: FOB (goods price)", "100,000.00", "60,000.00"), rows)
        self.assertIn(("Line 2 (added): product", "–", "HOD – Hoodie"), rows)

        version = self.client.get(f"/imports/{e.pk}/edit/").context["version"]
        second = e.lines.last()
        data = {**self.head, "version": version, "reason": "hoodies were another shipment", "save": "",
                **self.lines({"id": first.pk, "product": self.album.pk, "quantity": "1", "fob": "60,000"},
                             {"id": second.pk, "product": self.hoodie.pk, "quantity": "5", "fob": "40,000", "DELETE": "on"},
                             initial=2)}
        self.client.post(f"/imports/{e.pk}/edit/", data)
        e.refresh_from_db()
        self.assertEqual(e.lines.count(), 1)
        self.assertEqual((e.cif, e.duty), (71000, 7100))  # all freight and insurance now on the one product
        self.assertIn(("Line 2 (removed): product", "HOD – Hoodie", "–"), EntryChange.objects.first().rows)

    def _two_line_import(self):
        e = make_import(date=datetime.date(2026, 12, 1), invoice_no="INV-M", supplier=sup("S"), freight=100,
                        lines=[ImportDetail(product=self.album, fob=1000), ImportDetail(product=self.hoodie, fob=1000)])
        return e, list(e.lines.all())

    def test_edit_must_send_every_saved_line(self):
        e, (a, b) = self._two_line_import()
        version = self.client.get(f"/imports/{e.pk}/edit/").context["version"]
        base = {**self.head, "version": version, "reason": "x", "save": ""}
        forged = [
            self.lines((self.album.pk, "1", "10")),  # saved lines left out
            self.lines({"id": a.pk, "product": self.album.pk, "quantity": "1", "fob": "10"}, initial=1),  # one left out
            self.lines({"id": a.pk, "product": self.album.pk, "quantity": "1", "fob": "10"},
                       {"id": a.pk, "product": self.album.pk, "quantity": "1", "fob": "10"}, initial=2),  # one twice
        ]
        other = make_import(date=datetime.date(2026, 12, 1), invoice_no="INV-O", supplier=sup("S"), product=self.album, fob=5)
        forged.append(self.lines({"id": a.pk, "product": self.album.pk, "quantity": "1", "fob": "1000"},
                                 {"id": b.pk, "product": self.hoodie.pk, "quantity": "1", "fob": "1000"},
                                 {"id": other.lines.get().pk, "product": self.album.pk, "quantity": "1", "fob": "7"},
                                 initial=3))  # a line of another invoice
        for data in forged:
            r = self.client.post(f"/imports/{e.pk}/edit/", {**base, **data})
            self.assertContains(r, "The products of this invoice changed meanwhile.")
        self.assertEqual(sorted(e.lines.values_list("pk", flat=True)), [a.pk, b.pk])
        self.assertEqual(other.lines.count(), 1)
        self.assertFalse(EntryChange.objects.exists())

    def test_missing_management_form_says_so(self):
        r = self.client.post("/imports/new/", {**self.head, "save": "", "lines-0-product": self.album.pk,
                                               "lines-0-quantity": "1", "lines-0-fob": "1000"}, raw=True)
        self.assertContains(r, "The product rows were not sent.")
        self.assertNotContains(r, "Add at least one product.")

    def test_bad_hidden_field_error_is_shown(self):
        e, (a, b) = self._two_line_import()
        version = self.client.get(f"/imports/{e.pk}/edit/").context["version"]
        r = self.client.post(f"/imports/{e.pk}/edit/", {**self.head, "version": version, "reason": "x", "save": "",
                             **self.lines({"id": a.pk, "head": "999", "product": self.album.pk, "quantity": "1", "fob": "5"},
                                          {"id": b.pk, "product": self.hoodie.pk, "quantity": "1", "fob": "1000"}, initial=2)})
        self.assertEqual(r.status_code, 200)
        self.assertIn('text-danger', r.content.decode().split('id="line-template"')[0])

    def test_bad_exchange_rate_shows_one_error(self):
        r = self.client.post("/imports/new/", {**self.head, "currency": "KRW", "exchange_rate": "abc",
                                               **self.lines((self.album.pk, "1", "1000")), "save": ""})
        self.assertEqual(r.context["form"].errors["exchange_rate"], ["Enter a number."])

    def test_rate_usage_leaves_out_voided_imports(self):
        e, _lines = self._two_line_import()
        rate = DutyRate.objects.get(product=self.album)
        self.assertEqual(rate.entry_count(), 1)
        ImportHead.objects.filter(pk=e.pk).update(voided_at=timezone.now())
        self.assertEqual(rate.entry_count(), 0)
        self.assertEqual(VatRate.objects.get().entry_count(), 0)

    def test_invoice_no_taken_during_the_edit_is_a_form_error(self):
        from unittest import mock
        from django.db import IntegrityError
        e, (a, b) = self._two_line_import()
        version = self.client.get(f"/imports/{e.pk}/edit/").context["version"]
        with mock.patch.object(ImportHead, "save_with_lines", side_effect=IntegrityError("unique")):
            r = self.client.post(f"/imports/{e.pk}/edit/", {**self.head, "invoice_no": "INV-NEW", "version": version,
                                 "reason": "x", "save": "",
                                 **self.lines({"id": a.pk, "product": self.album.pk, "quantity": "1", "fob": "1000"},
                                              {"id": b.pk, "product": self.hoodie.pk, "quantity": "1", "fob": "1000"}, initial=2)})
        self.assertContains(r, "This supplier already has an import with this invoice no.")
        e.refresh_from_db()
        self.assertEqual((e.invoice_no, e.version), ("INV-M", version))  # nothing saved, version not used up
        self.assertFalse(EntryChange.objects.exists())

    def test_admin_product_list_does_not_query_per_product(self):
        from django.contrib.auth.models import User
        User.objects.create_superuser("boss", password="pw-12345678")
        self.client.login(username="boss", password="pw-12345678")
        self.client.get("/admin/tax/product/")
        for i in range(5):
            p = Product.objects.create(sku=f"X{i}", name=f"X{i}")
            DutyRate.objects.create(product=p, rate=5, effective_from=datetime.date(2000, 1, 1))
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as few:
            r = self.client.get("/admin/tax/product/")
        self.assertContains(r, "30")  # hoodie's rate shows
        self.assertLessEqual(len(few), 7)  # was one more query per product (12 here)

    def _preview_then_save(self, change, **head):
        data = {**self.head, **head, **self.lines((self.album.pk, "10", "60,000"), (self.hoodie.pk, "5", "40,000"))}
        r = self.client.post("/imports/new/", {**data, "preview": ""})
        seen = r.context["preview"].rates_seen
        from django.utils.html import escape
        self.assertContains(r, f'data-preview-rates="{escape(seen)}"')
        change()
        return self.client.post("/imports/new/", {**data, "preview_rates": seen, "save": ""})

    def test_save_refused_when_a_rate_changed_after_the_preview(self):
        for i, change in enumerate([
            lambda: VatRate.objects.create(rate=10, effective_from=datetime.date(2026, 11, 1)),
            lambda: DutyRate.objects.create(product=self.hoodie, rate=40, effective_from=datetime.date(2026, 11, 1)),
        ]):
            r = self._preview_then_save(change, invoice_no=f"INV-R{i}")
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.context["rates_changed"])
            self.assertContains(r, "Rates changed: not saved")
            self.assertIsNone(r.context["preview"])        # the old preview is gone
            self.assertNotContains(r, "Preview (not saved)")
            self.assertContains(r, 'name="preview_rates" value=""')
            self.assertFalse(ImportHead.objects.exists())

    def test_save_goes_through_when_rates_are_as_previewed(self):
        r = self._preview_then_save(lambda: None)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(ImportHead.objects.count(), 1)

    def test_new_date_after_the_preview_is_not_a_rate_change(self):
        data = {**self.head, **self.lines((self.album.pk, "1", "1000"))}
        seen = self.client.post("/imports/new/", {**data, "preview": ""}).context["preview"].rates_seen
        VatRate.objects.create(rate=10, effective_from=datetime.date(2026, 12, 15))
        r = self.client.post("/imports/new/", {**data, "date": "2026-12-20", "preview_rates": seen, "save": ""})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(ImportHead.objects.get().vat_rate, 10)

    def test_voided_meanwhile_keeps_the_typed_values(self):
        e, (a, b) = self._two_line_import()
        version = self.client.get(f"/imports/{e.pk}/edit/").context["version"]
        ImportHead.objects.filter(pk=e.pk).update(voided_at=timezone.now())  # voided from another tab
        r = self.client.post(f"/imports/{e.pk}/lock/")
        self.assertEqual((r.status_code, r.json()), (409, {"ok": False, "voided": True}))
        data = {**self.head, "version": version, "reason": "x", "note": "typed before the void",
                **self.lines({"id": a.pk, "product": self.album.pk, "quantity": "1", "fob": "777"},
                             {"id": b.pk, "product": self.hoodie.pk, "quantity": "1", "fob": "1000"}, initial=2)}
        for button in ("save", "preview"):
            r = self.client.post(f"/imports/{e.pk}/edit/", {**data, button: ""})
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, "This entry was voided meanwhile")
            self.assertContains(r, "typed before the void")
            self.assertContains(r, 'value="777"')
            self.assertIsNone(r.context["preview"])
        self.assertEqual(e.lines.get(pk=a.pk).fob, 1000)

    def test_export_sale_is_not_refused_when_domestic_vat_changes(self):
        data = {"date": "2026-12-01", "sale_type": "EXPORT", "currency": "THB", "exchange_rate": "1",
                "lines-TOTAL_FORMS": "1", "lines-INITIAL_FORMS": "0", "lines-MIN_NUM_FORMS": "1",
                "lines-MAX_NUM_FORMS": "100", "lines-0-product": self.album.pk, "lines-0-quantity": "1",
                "lines-0-amount": "1000"}
        seen = self.client.post("/sales/new/", {**data, "preview": ""}).context["preview"].rates_seen
        VatRate.objects.create(rate=12, effective_from=datetime.date(2026, 11, 1))
        r = self.client.post("/sales/new/", {**data, "preview_rates": seen, "save": ""})
        self.assertEqual(r.status_code, 302)  # export VAT is 0% either way

    def test_party_name_of_invisible_characters_is_empty(self):
        r = self.client.post("/suppliers/new/", {"name": "\u200b \u200b"})
        self.assertEqual(r.status_code, 400)
        Supplier.objects.create(name="A B")
        r = self.client.post("/suppliers/new/", {"name": "A \u200b B"})
        self.assertEqual((r.status_code, r.json()["existed"]), (200, True))
        self.assertEqual(Supplier.objects.filter(name="A B").count(), 1)

    def test_voided_meanwhile_shows_one_message(self):
        e, (a, b) = self._two_line_import()
        version = self.client.get(f"/imports/{e.pk}/edit/").context["version"]
        ImportHead.objects.filter(pk=e.pk).update(voided_at=timezone.now(), version=F("version") + 1)
        data = {**self.head, "version": version, "reason": "x", "save": "",
                **self.lines({"id": a.pk, "product": self.album.pk, "quantity": "1", "fob": "1000"},
                             {"id": b.pk, "product": self.hoodie.pk, "quantity": "1", "fob": "1000"}, initial=2)}
        r = self.client.post(f"/imports/{e.pk}/edit/", data)
        self.assertContains(r, "This entry was voided meanwhile")
        self.assertNotContains(r, "someone else saved this entry")

    def test_invoice_no_that_only_looks_different_is_a_duplicate(self):
        self.client.post("/imports/new/", {**self.head, "invoice_no": "INV-1",
                                           **self.lines((self.album.pk, "1", "1000")), "save": ""})
        for twin in ["INV-1\u200b", "\u200bINV-1", "INV-1\u00ad", "\uff29\uff2e\uff36-1", "INV\u20111", " inv-1 "]:
            r = self.client.post("/imports/new/", {**self.head, "invoice_no": twin,
                                                   **self.lines((self.album.pk, "1", "1000")), "save": ""})
            self.assertTrue(errors(r).get("invoice_no"), repr(twin))
        self.assertEqual(list(ImportHead.objects.values_list("invoice_no", flat=True)), ["INV-1"])

    def test_rates_are_looked_up_inside_the_saving_transaction(self):
        seen = []
        real = ImportHead.price
        def spy(entry, lines):
            seen.append(connection.in_atomic_block)  # a rate row cannot change between lookup and save
            return real(entry, lines)
        e, _ = self._two_line_import()
        ImportHead.objects.filter(pk=e.pk).update(voided_at=timezone.now())
        with patch.object(ImportHead, "price", spy):
            self.client.post(f"/imports/{e.pk}/restore/", {"reason": "back"})
            self.client.post("/imports/new/", {**self.head, "invoice_no": "INV-T",
                                               **self.lines((self.album.pk, "1", "1000")), "save": ""})
        self.assertTrue(seen and all(seen[i] for i in (0, -1)), seen)  # restore, and the save of a new one
        self.assertIsNone(ImportHead.objects.get(pk=e.pk).voided_at)

    def test_invoice_no_taken_while_saving_is_a_form_error(self):
        def take_it(*args):  # runs after the form was checked, just before saving
            make_import(date=datetime.date(2026, 12, 1), invoice_no="race", supplier=sup("S"),
                        lines=[ImportDetail(product=self.album, fob=1000)])
            return False
        with patch("tax.views._rates_changed", take_it):
            r = self.client.post("/imports/new/", {**self.head, "invoice_no": "RACE",
                                                   **self.lines((self.album.pk, "1", "1000")), "save": ""})
        self.assertEqual(r.status_code, 200)  # not a 500
        self.assertTrue(errors(r).get("invoice_no"))
        self.assertEqual(ImportHead.objects.count(), 1)

    def test_refused_amount_is_shown_as_typed(self):
        for typed in ["12,34", "1,00", "1e3"]:
            r = self.client.post("/imports/new/", {**self.head, "freight": typed,
                                                   **self.lines((self.album.pk, "1", "1000")), "preview": ""})
            self.assertTrue(has_error(r, "freight", "invalid"), typed)
            self.assertContains(r, f'value="{typed}"')
        r = self.client.post("/imports/new/", {**self.head, "freight": "1234.5",
                                               **self.lines((self.album.pk, "1", "1000")), "preview": ""})
        self.assertContains(r, 'value="1,234.5"')  # a valid number still gets its commas

    def test_stale_edit_page_does_not_hold_the_lock(self):
        e, (a, b) = self._two_line_import()
        browser_b, browser_a = Client(), Client()
        old = browser_b.get(f"/imports/{e.pk}/edit/").context["version"]
        browser_b.post(f"/imports/{e.pk}/unlock/")  # B cancels
        new = browser_a.get(f"/imports/{e.pk}/edit/").context["version"]
        form = {**self.head, "reason": "x", "save": "",
                **self.lines({"id": a.pk, "product": self.album.pk, "quantity": "1", "fob": "2000"},
                             {"id": b.pk, "product": self.hoodie.pk, "quantity": "1", "fob": "1000"}, initial=2)}
        self.assertEqual(browser_a.post(f"/imports/{e.pk}/edit/", {**form, "version": new}).status_code, 302)
        r = browser_b.post(f"/imports/{e.pk}/edit/", {**form, "version": old})  # B's stale page saves
        self.assertContains(r, "someone else saved this entry")
        self.assertEqual(browser_b.post(f"/imports/{e.pk}/lock/", {"version": old}).status_code, 409)
        self.assertFalse(EditLock.objects.exists())
        self.assertEqual(browser_a.get(f"/imports/{e.pk}/edit/").status_code, 200)  # A is not locked out

    def test_no_lock_for_a_missing_entry(self):
        self.assertEqual(self.client.post("/imports/99999/lock/").status_code, 404)
        self.assertFalse(EditLock.objects.exists())

    def test_removing_every_line_is_refused(self):
        e = make_import(date=datetime.date(2026, 12, 1), invoice_no="INV-M", supplier=sup("S"), product=self.album, fob=1000)
        first = e.lines.get()
        version = self.client.get(f"/imports/{e.pk}/edit/").context["version"]
        r = self.client.post(f"/imports/{e.pk}/edit/", {**self.head, "version": version, "reason": "x", "save": "",
                             **self.lines({"id": first.pk, "product": self.album.pk, "quantity": "1", "fob": "1000",
                                           "DELETE": "on"}, initial=1)})
        self.assertContains(r, "Add at least one product.")
        self.assertEqual(e.lines.count(), 1)

    def test_preview_shows_every_line_and_saves_nothing(self):
        r = self.client.post("/imports/new/", {**self.head, **self.lines((self.album.pk, "10", "60,000"),
                                                                           (self.hoodie.pk, "5", "40,000")), "preview": ""})
        self.assertContains(r, "Preview (not saved)")
        self.assertContains(r, "66,600.00")
        self.assertContains(r, "44,400.00")
        self.assertFalse(ImportHead.objects.exists() or ImportDetail.objects.exists())

    def test_sale_with_several_products(self):
        data = {"date": "2026-12-01", "sale_type": "DOMESTIC", "currency": "THB", "exchange_rate": "1",
                "lines-TOTAL_FORMS": "2", "lines-INITIAL_FORMS": "0", "lines-MIN_NUM_FORMS": "1",
                "lines-MAX_NUM_FORMS": "100", "lines-0-product": self.album.pk, "lines-0-quantity": "2",
                "lines-0-amount": "1,000", "lines-1-product": self.hoodie.pk, "lines-1-quantity": "1",
                "lines-1-amount": "500", "save": ""}
        self.client.post("/sales/new/", data)
        s = SaleHead.objects.get()
        self.assertEqual((s.invoice_no, s.amount_thb, s.vat, s.total), ("K-INV-00001", 1500, 105, 1605))
        self.assertEqual([l.amount_thb for l in s.lines.all()], [1000, 500])

    def test_csv_has_one_import_row_per_product(self):
        make_import(date=datetime.date(2026, 12, 1), invoice_no="INV-M", supplier=sup("S"), freight=10_000, insurance=1_000,
                    lines=[ImportDetail(product=self.album, quantity=10, fob=60_000),
                           ImportDetail(product=self.hoodie, quantity=5, fob=40_000)])
        csv_text = self.client.get("/summary/csv/?month=2026-12").content.decode()
        self.assertIn("INV-M,S,1,Album,10", csv_text)
        self.assertIn("INV-M,S,2,Hoodie,5", csv_text)

    def test_duty_rate_usage_counts_invoices_with_that_product(self):
        make_import(date=datetime.date(2026, 12, 1), invoice_no="INV-M", supplier=sup("S"),
                    lines=[ImportDetail(product=self.album, fob=1), ImportDetail(product=self.album, fob=2)])
        self.assertEqual(DutyRate.objects.get(product=self.album).entry_count(), 1)
        self.assertEqual(DutyRate.objects.get(product=self.hoodie).entry_count(), 0)



for _test in list(globals().values()):
    if isinstance(_test, type) and issubclass(_test, SimpleTestCase):
        _test.client_class = EntryClient

"""Demo data: products, the worked example from the brief, KRW imports, domestic sales and exports.

Safe to run more than once (entries are matched by invoice number).
"""
import datetime

from django.utils import timezone

from django.core.management import call_command
from django.core.management.base import BaseCommand

from tax.models import Customer, DutyRate, ExchangeRate, ImportDetail, ImportHead, Product, SaleDetail, SaleHead, Supplier

# Simulated duty rates for the demo, editable in Settings.
PRODUCTS = [
    ("ALB", "K-POP Album", 10),
    ("LST", "Official Lightstick", 20),
    ("PCS", "Photocard Set", 5),
    ("HOD", "Concert Hoodie", 30),
]

# Customs KRW rates (THB per 1 KRW) as shown on the Customs Department's rate page for these dates.
# Real data is typed in Settings by the user; these are a sample so the form has rates to fill in.
KRW_RATES = [  # (effective from, import, export)
    (datetime.date(2025, 12, 20), "0.0222", "0.0220"),
    (datetime.date(2026, 1, 15), "0.0213", "0.0210"),
    (datetime.date(2026, 12, 20), "0.0255", "0.0252"),
]


class Command(BaseCommand):
    help = "Load demo data and a demo admin user (admin / admin)."

    def handle(self, *args, **options):
        p = {}
        for sku, name, rate in PRODUCTS:
            p[sku] = Product.objects.get_or_create(sku=sku, defaults={"name": name})[0]
            DutyRate.objects.get_or_create(
                product=p[sku], effective_from=datetime.date(2000, 1, 1), defaults={"rate": rate}
            )

        for start, imp, exp in KRW_RATES:
            ExchangeRate.objects.get_or_create(
                currency="KRW", effective_from=start, defaults={"import_rate": imp, "export_rate": exp}
            )

        today = timezone.localdate()  # Bangkok date, not the server clock's
        this_month = today.replace(day=1)
        last_month = (this_month - datetime.timedelta(days=1)).replace(day=1)

        def day(month_start, d):
            return month_start.replace(day=d)

        # lines: (product, quantity, FOB or amount in the invoice currency)
        imports = [
            # The worked example from the brief: 111,000 / 11,100 / 8,547 / 19,647
            dict(invoice_no="IMP-DEMO-001", date=day(this_month, 2), supplier="Seoul Music Distribution",
                 freight=10_000, insurance=1_000, note="Worked example from the brief",
                 lines=[("ALB", 1000, 100_000)]),
            dict(invoice_no="IMP-DEMO-002", date=day(this_month, 5), supplier="Hanbit Goods Co.",
                 currency="KRW", exchange_rate="0.0245", freight=600_000, insurance=80_000,
                 lines=[("LST", 200, 8_000_000)]),
            dict(invoice_no="IMP-DEMO-003", date=day(last_month, 10), supplier="Seoul Music Distribution",
                 currency="KRW", exchange_rate="0.0251", freight=200_000, insurance=25_000,
                 lines=[("PCS", 500, 2_500_000)]),
            # One shipment, three products with different duty rates: freight and insurance are shared by FOB.
            dict(invoice_no="IMP-DEMO-004", date=day(this_month, 9), supplier="Hanbit Goods Co.",
                 currency="KRW", exchange_rate="0.0245", freight=900_000, insurance=90_000,
                 note="Several products on one invoice",
                 lines=[("ALB", 400, 6_000_000), ("PCS", 1000, 3_000_000), ("HOD", 100, 3_000_000)]),
        ]
        sales = [
            dict(invoice_seq=1, date=day(this_month, 8), customer="Bangkok Fan Shop", lines=[("ALB", 300, 60_000)]),
            dict(invoice_seq=2, date=day(this_month, 12), customer="Chiang Mai K-Store", lines=[("LST", 50, 45_000)]),
            dict(invoice_seq=3, date=day(this_month, 15), customer="Busan Pop Market", sale_type="EXPORT",
                 currency="KRW", exchange_rate="0.0248", lines=[("HOD", 100, 3_000_000)]),
            dict(invoice_seq=4, date=day(last_month, 20), customer="Bangkok Fan Shop", lines=[("PCS", 200, 40_000)]),
            dict(invoice_seq=5, date=day(this_month, 18), customer="Bangkok Fan Shop",
                 lines=[("ALB", 100, 25_000), ("PCS", 300, 18_000), ("LST", 20, 20_000)]),
        ]
        for row in imports:
            if ImportHead.objects.filter(invoice_no=row["invoice_no"]).exists():
                continue
            lines = [ImportDetail(product=p[sku], quantity=q, fob=fob) for sku, q, fob in row.pop("lines")]
            row["supplier"] = Supplier.objects.get_or_create(name=row["supplier"])[0]
            ImportHead(**row).save_with_lines(lines)
        for row in sales:  # numbered K-INV-00001 ... by SaleHead.save()
            if SaleHead.objects.filter(invoice_seq=row["invoice_seq"]).exists():
                continue
            lines = [SaleDetail(product=p[sku], quantity=q, amount=amount) for sku, q, amount in row.pop("lines")]
            row["customer"] = Customer.objects.get_or_create(name=row["customer"])[0]
            SaleHead(**row).save_with_lines(lines)

        call_command("seed_admin", stdout=self.stdout)  # admin / admin, local demo only
        self.stdout.write(self.style.SUCCESS(
            f"Demo data ready: {ImportHead.objects.count()} imports, {SaleHead.objects.count()} sales."
        ))

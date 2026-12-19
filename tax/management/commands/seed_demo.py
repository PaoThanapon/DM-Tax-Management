"""Demo data: products, the worked example from the brief, KRW imports, domestic sales and exports.

Safe to run more than once (entries are matched by invoice number).
"""
import datetime

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand

from tax.models import Customer, DutyRate, ExchangeRate, ImportEntry, Product, SaleEntry, Supplier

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

        today = datetime.date.today()
        this_month = today.replace(day=1)
        last_month = (this_month - datetime.timedelta(days=1)).replace(day=1)

        def day(month_start, d):
            return month_start.replace(day=d)

        imports = [
            # The worked example from the brief: 111,000 / 11,100 / 8,547 / 19,647
            dict(invoice_no="IMP-DEMO-001", date=day(this_month, 2), product=p["ALB"], quantity=1000,
                 supplier="Seoul Music Distribution", fob=100_000, freight=10_000, insurance=1_000,
                 note="Worked example from the brief"),
            dict(invoice_no="IMP-DEMO-002", date=day(this_month, 5), product=p["LST"], quantity=200,
                 supplier="Hanbit Goods Co.", currency="KRW", exchange_rate="0.0245",
                 fob=8_000_000, freight=600_000, insurance=80_000),
            dict(invoice_no="IMP-DEMO-003", date=day(last_month, 10), product=p["PCS"], quantity=500,
                 supplier="Seoul Music Distribution", currency="KRW", exchange_rate="0.0251",
                 fob=2_500_000, freight=200_000, insurance=25_000),
        ]
        sales = [
            dict(invoice_seq=1, date=day(this_month, 8), product=p["ALB"], quantity=300,
                 customer="Bangkok Fan Shop", amount=60_000),
            dict(invoice_seq=2, date=day(this_month, 12), product=p["LST"], quantity=50,
                 customer="Chiang Mai K-Store", amount=45_000),
            dict(invoice_seq=3, date=day(this_month, 15), product=p["HOD"], quantity=100,
                 customer="Busan Pop Market", sale_type="EXPORT", currency="KRW",
                 exchange_rate="0.0248", amount=3_000_000),
            dict(invoice_seq=4, date=day(last_month, 20), product=p["PCS"], quantity=200,
                 customer="Bangkok Fan Shop", amount=40_000),
        ]
        for row in imports:
            row["supplier"] = Supplier.objects.get_or_create(name=row["supplier"])[0]
            ImportEntry.objects.get_or_create(invoice_no=row.pop("invoice_no"), defaults=row)
        for row in sales:  # numbered K-INV-00001 ... by SaleEntry.save()
            row["customer"] = Customer.objects.get_or_create(name=row["customer"])[0]
            SaleEntry.objects.get_or_create(invoice_seq=row.pop("invoice_seq"), defaults=row)

        if not User.objects.filter(username="admin").exists():
            User.objects.create_superuser("admin", password="admin")  # local demo only
            self.stdout.write("Created demo user admin / admin")
        self.stdout.write(self.style.SUCCESS(
            f"Demo data ready: {ImportEntry.objects.count()} imports, {SaleEntry.objects.count()} sales."
        ))

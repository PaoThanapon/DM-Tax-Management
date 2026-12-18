"""Monthly tax summary, shared by the summary page and the CSV download."""
import csv

from django.db.models import Sum

from .calc import money
from .models import ImportEntry, SaleEntry


def _sums(qs, *fields):
    totals = qs.aggregate(**{f: Sum(f) for f in fields})
    # SQLite returns sums without a fixed scale; normalise to satang.
    return {"count": qs.count(), **{k: money(v or 0) for k, v in totals.items()}}


def monthly_summary(year, month):
    imports = ImportEntry.objects.filter(date__year=year, date__month=month).select_related("product")
    sales = SaleEntry.objects.filter(date__year=year, date__month=month).select_related("product")
    domestic = sales.filter(sale_type=SaleEntry.SaleType.DOMESTIC)
    export = sales.filter(sale_type=SaleEntry.SaleType.EXPORT)

    imp = _sums(imports, "cif", "duty", "vat", "total_tax", "landed_cost", "total_paid")
    dom = _sums(domestic, "amount_thb", "vat", "total")
    exp = _sums(export, "amount_thb", "vat", "total")
    return {
        "imports": imports,
        "sales": sales,
        "imp": imp,
        "dom": dom,
        "exp": exp,
        "sales_total": dom["amount_thb"] + exp["amount_thb"],
        # Output VAT (domestic sales) minus input VAT (paid at customs) = VAT to pay (+) or reclaim (-).
        "net_vat": dom["vat"] - imp["vat"],
    }


def write_monthly_csv(out, year, month):
    s = monthly_summary(year, month)
    w = csv.writer(out)
    w.writerow([f"Monthly tax report {year}-{month:02d}", "Amount (THB)"])
    w.writerow(["Imports (count)", s["imp"]["count"]])
    w.writerow(["Customs value (CIF)", s["imp"]["cif"]])
    w.writerow(["Import duty", s["imp"]["duty"]])
    w.writerow(["Import VAT (input VAT)", s["imp"]["vat"]])
    w.writerow(["Total import tax", s["imp"]["total_tax"]])
    w.writerow(["Landed cost (CIF + duty)", s["imp"]["landed_cost"]])
    w.writerow(["Total paid at import (CIF + duty + VAT)", s["imp"]["total_paid"]])
    w.writerow(["Domestic sales (before VAT)", s["dom"]["amount_thb"]])
    w.writerow(["Output VAT (domestic sales)", s["dom"]["vat"]])
    w.writerow(["Export sales (VAT 0%)", s["exp"]["amount_thb"]])
    w.writerow(["Net VAT payable (output - input)", s["net_vat"]])
    w.writerow([])

    w.writerow(["IMPORTS"])
    w.writerow([
        "Date", "Invoice", "Supplier", "Product", "Qty", "Currency", "Exchange rate",
        "FOB (THB)", "Freight (THB)", "Insurance (THB)", "CIF", "Duty %", "Duty",
        "VAT %", "VAT", "Total tax", "Landed cost", "Total paid",
    ])
    for e in s["imports"]:
        w.writerow([
            e.date, e.invoice_no, e.supplier, e.product.name, e.quantity, e.currency, e.exchange_rate,
            e.fob_thb, e.freight_thb, e.insurance_thb, e.cif, e.duty_rate, e.duty,
            e.vat_rate, e.vat, e.total_tax, e.landed_cost, e.total_paid,
        ])
    w.writerow([])

    w.writerow(["SALES"])
    w.writerow([
        "Date", "Invoice", "Type", "Customer", "Product", "Qty", "Currency", "Exchange rate",
        "Amount (THB)", "VAT %", "VAT", "Total",
    ])
    for e in s["sales"]:
        w.writerow([
            e.date, e.invoice_no, e.get_sale_type_display(), e.customer, e.product.name, e.quantity,
            e.currency, e.exchange_rate, e.amount_thb, e.effective_vat_rate, e.vat, e.total,
        ])

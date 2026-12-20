"""Monthly and yearly tax summaries, shared by the summary pages and the CSV downloads."""
import csv
import datetime

from django.db.models import Sum

from .calc import money
from .models import ImportHead, SaleHead


class SafeCsvWriter:
    """csv.writer that keeps Excel from running typed text as a formula (CSV injection):
    text starting with = + - @ (or a tab / CR), after any spaces, gets a leading apostrophe. Numbers are untouched."""

    def __init__(self, out):
        self.writer = csv.writer(out)

    def writerow(self, row):
        self.writer.writerow(["'" + v if isinstance(v, str) and v.lstrip(" ")[:1] in ("=", "+", "-", "@", "\t", "\r") else v
                              for v in row])


def _sums(qs, *fields):
    totals = qs.aggregate(**{f: Sum(f) for f in fields})
    # SQLite returns sums without a fixed scale; normalise to satang.
    return {"count": qs.count(), **{k: money(v or 0) for k, v in totals.items()}}


def monthly_summary(year, month):
    imports = (ImportHead.objects.filter(date__year=year, date__month=month, voided_at=None)
               .select_related("supplier").prefetch_related("lines__product"))
    sales = (SaleHead.objects.filter(date__year=year, date__month=month, voided_at=None)
             .select_related("customer").prefetch_related("lines__product"))
    domestic = sales.filter(sale_type=SaleHead.SaleType.DOMESTIC)
    export = sales.filter(sale_type=SaleHead.SaleType.EXPORT)

    imp = _sums(imports, "cif", "duty", "vat", "total_tax", "landed_cost", "total_paid")
    dom = _sums(domestic, "amount_thb", "vat", "total")
    exp = _sums(export, "amount_thb", "vat", "total")
    return {
        "imports": imports,
        "sales": sales,
        "imp": imp,
        "dom": dom,
        "exp": exp,
        "exports_missing_doc": export.filter(customs_doc="").count(),
        "sales_total": dom["amount_thb"] + exp["amount_thb"],
        # Output VAT (domestic sales) minus input VAT (paid at customs) = VAT to pay (+) or reclaim (-).
        "net_vat": dom["vat"] - imp["vat"],
    }


def write_monthly_csv(out, year, month):
    s = monthly_summary(year, month)
    w = SafeCsvWriter(out)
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

    # One row per product line: each line has its own duty %. Freight and insurance are the line's
    # share; the lines of an invoice add up to its totals above.
    w.writerow(["IMPORTS"])
    w.writerow([
        "Date", "Invoice", "Supplier", "Line", "Product", "Qty", "Currency", "Exchange rate",
        "FOB (THB)", "Freight (THB)", "Insurance (THB)", "CIF", "Duty %", "Duty",
        "VAT %", "VAT", "Total tax", "Landed cost", "Total paid",
    ])
    for e in s["imports"]:
        for n, l in enumerate(e.lines.all(), 1):
            w.writerow([
                e.date, e.invoice_no, e.supplier.name, n, l.product.name, l.quantity, e.currency, e.exchange_rate,
                l.fob_thb, l.freight_thb, l.insurance_thb, l.cif, l.duty_rate, l.duty,
                e.vat_rate, l.vat, l.duty + l.vat, l.landed_cost, l.landed_cost + l.vat,
            ])
    w.writerow([])

    # One row per invoice: VAT is charged on the invoice total, not per line.
    w.writerow(["SALES"])
    w.writerow([
        "Date", "Invoice", "Type", "Customer", "Products", "Qty", "Currency", "Exchange rate",
        "Amount (THB)", "VAT %", "VAT", "Total",
    ])
    for e in s["sales"]:
        lines = list(e.lines.all())
        w.writerow([
            e.date, e.invoice_no, e.sale_type, e.customer.name if e.customer else "",
            "; ".join(f"{l.product.name} x {l.quantity}" for l in lines), sum(l.quantity for l in lines),
            e.currency, e.exchange_rate, e.amount_thb, e.effective_vat_rate, e.vat, e.total,
        ])


YEAR_COLUMNS = [  # (key, CSV header)
    ("imports", "Imports (count)"),
    ("duty", "Import duty"),
    ("input_vat", "Import VAT (input VAT)"),
    ("domestic", "Domestic sales (before VAT)"),
    ("output_vat", "Output VAT"),
    ("net_vat", "Net VAT (output - input)"),
    ("net_vat_cumulative", "Net VAT cumulative"),
    ("export", "Export sales (VAT 0%)"),
]


def yearly_summary(year):
    """One row per month (Jan-Dec) plus a total row. Net VAT cumulative shows how much
    VAT credit has built up (negative) or is owed (positive) over the year so far."""
    rows, running = [], money(0)
    for month in range(1, 13):
        s = monthly_summary(year, month)  # 12 x a few queries: fine for one company's volume; one GROUP BY month query if it grows
        running += s["net_vat"]
        rows.append({
            "month": datetime.date(year, month, 1),
            "imports": s["imp"]["count"],
            "duty": s["imp"]["duty"],
            "input_vat": s["imp"]["vat"],
            "domestic": s["dom"]["amount_thb"],
            "output_vat": s["dom"]["vat"],
            "net_vat": s["net_vat"],
            "net_vat_cumulative": running,
            "export": s["exp"]["amount_thb"],
        })
    total = {k: sum(r[k] for r in rows) for k, _ in YEAR_COLUMNS if k != "net_vat_cumulative"}
    total["net_vat_cumulative"] = running
    return {"rows": rows, "total": total}


def write_yearly_csv(out, year):
    s = yearly_summary(year)
    w = SafeCsvWriter(out)
    w.writerow([f"Yearly tax report {year}", *(h for _, h in YEAR_COLUMNS)])
    for r in s["rows"]:
        w.writerow([r["month"].strftime("%Y-%m"), *(r[k] for k, _ in YEAR_COLUMNS)])
    w.writerow(["Total", *(s["total"][k] for k, _ in YEAR_COLUMNS)])

import datetime

from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render

from .forms import ImportEntryForm, SaleEntryForm
from .models import ImportEntry, SaleEntry
from .reports import monthly_summary, write_monthly_csv

KINDS = {
    "import": (ImportEntry, ImportEntryForm, "tax/import_detail.html"),
    "sale": (SaleEntry, SaleEntryForm, "tax/sale_detail.html"),
}


def parse_month(value):
    """'2026-12' -> (2026, 12); anything else -> current month."""
    try:
        d = datetime.datetime.strptime(value or "", "%Y-%m")
        return d.year, d.month
    except ValueError:
        today = datetime.date.today()
        return today.year, today.month


def entry_list(request, kind):
    model = KINDS[kind][0]
    entries = model.objects.select_related("product")
    month = request.GET.get("month", "")
    if month:
        year, m = parse_month(month)
        entries = entries.filter(date__year=year, date__month=m)
    return render(request, f"tax/{kind}_list.html", {"entries": entries, "month": month})


def entry_create(request, kind):
    model, form_class, _ = KINDS[kind]
    preview = None
    form = form_class(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        entry = form.save(commit=False)
        if "preview" in request.POST:
            entry.prepare()  # compute with today's rates, nothing saved
            preview = entry
        else:
            entry.save()
            return redirect(f"{kind}_detail", pk=entry.pk)
    elif request.method == "GET":
        form.initial.setdefault("date", datetime.date.today())
    return render(request, f"tax/{kind}_form.html", {"form": form, "preview": preview})


def entry_detail(request, kind, pk):
    model, _, template = KINDS[kind]
    return render(request, template, {"e": get_object_or_404(model, pk=pk)})


def summary(request):
    year, month = parse_month(request.GET.get("month"))
    ctx = monthly_summary(year, month)
    ctx["month"] = f"{year}-{month:02d}"
    return render(request, "tax/summary.html", ctx)


def summary_csv(request):
    year, month = parse_month(request.GET.get("month"))
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="tax-report-{year}-{month:02d}.csv"'
    response.write("\ufeff")  # BOM so Excel opens UTF-8 (Thai text) correctly
    write_monthly_csv(response, year, month)
    return response

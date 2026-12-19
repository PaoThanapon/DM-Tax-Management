import copy
import datetime

from django.contrib import messages
from django.db import transaction
from django.core.exceptions import ValidationError
from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_POST
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _

from .forms import ImportEditForm, ImportEntryForm, SaleEditForm, SaleEntryForm
from .models import Customer, EntryChange, ExchangeRate, ImportEntry, SaleEntry, Supplier
from .reports import monthly_summary, write_monthly_csv, write_yearly_csv, yearly_summary

KINDS = {
    "import": (ImportEntry, ImportEntryForm, ImportEditForm),
    "sale": (SaleEntry, SaleEntryForm, SaleEditForm),
}


def parse_month(value):
    """'2026-12' -> (2026, 12); anything else -> current month."""
    try:
        d = datetime.datetime.strptime(value or "", "%Y-%m")
        return d.year, d.month
    except ValueError:
        today = datetime.date.today()
        return today.year, today.month


def parse_day(value):
    """'2026-12-01' -> date; blank or invalid -> None."""
    try:
        return datetime.date.fromisoformat((value or "").strip())
    except ValueError:
        return None


def parse_year(value):
    """'2026' -> 2026; anything else -> current year."""
    try:
        year = int(value)
        if 1 <= year <= 9999:
            return year
    except (TypeError, ValueError):
        pass
    return datetime.date.today().year


def entry_list(request, kind):
    model = KINDS[kind][0]
    entries = model.objects.select_related("product", "supplier" if kind == "import" else "customer")
    month, q = request.GET.get("month", "").strip(), request.GET.get("q", "").strip()
    start, end = (parse_day(request.GET.get(k)) for k in ("from", "to"))
    if start or end:
        if start and end and start > end:
            start, end = end, start  # a range typed in reverse
        if start:
            entries = entries.filter(date__gte=start)  # From alone: that day onwards
        if end:
            entries = entries.filter(date__lte=end)  # To alone: up to that day
        month = ""  # a date filter wins over a month
    elif month:
        year, m = parse_month(month)
        entries = entries.filter(date__year=year, date__month=m)
        month = f"{year}-{m:02d}"  # the month actually shown, also when the input was invalid
    if q:
        entries = entries.filter(invoice_no__icontains=q)
    mode = "day" if start or end else "month" if month else ""
    return render(request, f"tax/{kind}_list.html", {"entries": entries, "month": month, "start": start,
                                                      "end": end, "q": q, "mode": mode,
                                                      "filtered": bool(mode or q)})


def entry_create(request, kind):
    return _entry_form(request, kind, None)


def entry_edit(request, kind, pk):
    return _entry_form(request, kind, get_object_or_404(KINDS[kind][0], pk=pk))


def _entry_form(request, kind, original):
    """Create (original=None) or edit an entry. 'Preview' computes without saving.
    An edit stores the reason and every changed value in EntryChange."""
    model, create_form, edit_form = KINDS[kind]
    form_class = edit_form if original else create_form
    instance = copy.deepcopy(original) if original else None  # keep original untouched for the diff
    form = form_class(request.POST or None, request.FILES or None, instance=instance)
    preview = None

    if request.method == "POST" and form.is_valid():
        entry = form.save(commit=False)
        entry.prepare()  # rates for the entry's date + computed amounts
        if "preview" in request.POST:
            preview = entry
        elif original is None:
            entry.save()
            return redirect(f"{kind}_detail", pk=entry.pk)
        else:
            changes = EntryChange.diff(original, entry)
            if not changes:
                messages.info(request, _("Nothing changed."))
                return redirect(f"{kind}_detail", pk=entry.pk)
            with transaction.atomic():
                entry.save()
                changes = EntryChange.diff(original, entry)  # again: an upload gets its stored name on save
                EntryChange.objects.create(
                    entry_type=kind, entry_id=entry.pk, reason=form.cleaned_data["reason"], changes=changes
                )
            messages.success(request, _("Saved. %(n)d value(s) changed; see the change history below.") % {"n": len(changes)})
            return redirect(f"{kind}_detail", pk=entry.pk)
    elif request.method == "GET" and original is None:
        form.initial.setdefault("date", datetime.date.today())

    return render(request, f"tax/{kind}_form.html", {
        "form": form, "preview": preview, "original": original, "fx": customs_rates(kind),
        "party_msgs": {"existed": _("This name already exists, so it was picked.")},
    })


def customs_rates(kind):
    """Rates from Settings for the form's script (newest first): imports use the import rate, sales the export rate."""
    rate = "import_rate" if kind == "import" else "export_rate"
    return {
        "rates": [{"currency": c, "from": d.isoformat(), "rate": str(r)}
                  for c, d, r in ExchangeRate.objects.values_list("currency", "effective_from", rate)],
        "found": _("Customs rate in force from %(date)s (Settings). You can change it.") % {"date": "__D__"},
        "missing": _("No customs rate in Settings for this date. Please type the rate."),
    }


def entry_detail(request, kind, pk):
    entry = get_object_or_404(KINDS[kind][0], pk=pk)
    history = EntryChange.objects.filter(entry_type=kind, entry_id=pk)
    return render(request, f"tax/{kind}_detail.html", {"e": entry, "history": history})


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


def summary_year(request):
    year = parse_year(request.GET.get("year"))
    return render(request, "tax/summary_year.html", {"year": year, **yearly_summary(year)})


def summary_year_csv(request):
    year = parse_year(request.GET.get("year"))
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="tax-report-{year}.csv"'
    response.write("\ufeff")
    write_yearly_csv(response, year)
    return response


@require_POST
def party_add(request, kind):
    """The entry form's "+ Add" popup: add a supplier / customer and answer with its id, so the
    page can pick it in the dropdown without reloading. An existing name (any case) is reused."""
    model = {"supplier": Supplier, "customer": Customer}[kind]
    party = model(name=request.POST.get("name", ""))
    party.clean()
    if not party.name:
        return JsonResponse({"error": _("Please type a name.")}, status=400)
    existing = model.objects.filter(name__iexact=party.name).first()
    if existing:
        return JsonResponse({"id": existing.pk, "name": existing.name, "existed": True})
    try:
        party.full_clean()
    except ValidationError as e:
        return JsonResponse({"error": " ".join(e.messages)}, status=400)
    party.save()
    return JsonResponse({"id": party.pk, "name": party.name, "existed": False}, status=201)


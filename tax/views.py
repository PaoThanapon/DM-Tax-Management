import copy
import datetime
import uuid

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models import Count, Sum
from django.core.exceptions import ValidationError
from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_POST
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _

from .forms import ImportEditForm, ImportEntryForm, SaleEditForm, SaleEntryForm
from .models import Customer, EditLock, EntryChange, ExchangeRate, ImportEntry, SaleEntry, Supplier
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
        today = timezone.localdate()  # Bangkok, not the server clock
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
    return timezone.localdate().year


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
    money = ["cif", "duty", "vat", "total_tax", "landed_cost"] if kind == "import" else ["amount_thb", "vat", "total"]
    # The rows shown, after the filters; voided ones are listed but not added up.
    totals = entries.filter(voided_at=None).aggregate(n=Count("pk"), **{f: Sum(f) for f in money})
    totals["voided"] = entries.exclude(voided_at=None).count()
    return render(request, f"tax/{kind}_list.html", {"entries": entries, "month": month, "start": start,
                                                      "end": end, "q": q, "mode": mode, "totals": totals,
                                                      "filtered": bool(mode or q)})


def entry_create(request, kind):
    return _entry_form(request, kind, None)


def entry_edit(request, kind, pk):
    entry = get_object_or_404(KINDS[kind][0], pk=pk)
    if entry.is_voided:
        messages.info(request, _("This entry is voided, so it cannot be edited. Restore it first."))
        return redirect(f"{kind}_detail", pk=pk)
    if "preview" in request.POST:  # a preview saves nothing, so it needs no lock
        return _entry_form(request, kind, entry)
    other = EditLock.take(kind, pk, editor_id(request))
    if other and request.method == "GET":
        return render(request, "tax/locked.html", {"e": entry, "kind": kind, "lock": other}, status=423)
    if other:  # the page was left open past the lock's time and someone else took the entry
        messages.error(request, _("Not saved: someone else is editing this entry now. Your changes are still in the form; save again when they are done."))
    elif request.method == "POST" and request.POST.get("version") != str(entry_version(kind, pk)):
        # Someone saved (or voided) the entry after this form was opened, e.g. while this page sat
        # past its lock: saving the old form would silently undo their change.
        other = True
        messages.error(request, _("Not saved: someone else saved this entry after you opened the form. Your changes are still in the form; open the entry again to see theirs."))
    return _entry_form(request, kind, entry, blocked=bool(other))


def entry_version(kind, pk):
    """Changes with every saved edit, void or restore of the entry: the newest history row's id."""
    return EntryChange.objects.filter(entry_type=kind, entry_id=pk).order_by("-id").values_list("id", flat=True).first() or 0


def editor_id(request):
    """This browser, for edit locks: a random id kept in its session (the entry pages have no login)."""
    return request.session.setdefault("editor", uuid.uuid4().hex)


@require_POST
def entry_void(request, kind, pk, restore=False):
    """Void an entry (it stays, but no report or total counts it) or restore it. A reason is
    required and logged in the change history. Not while someone else is editing the entry."""
    model = KINDS[kind][0]
    entry = get_object_or_404(model, pk=pk)
    reason = request.POST.get("reason", "").strip()
    if entry.is_voided != restore:
        return redirect(f"{kind}_detail", pk=pk)  # already done (e.g. the button pressed twice)
    if not reason:
        messages.error(request, _("Please give a reason."))
        return redirect(f"{kind}_detail", pk=pk)
    if len(reason) > 500:
        messages.error(request, _("Please keep the reason under 500 characters."))
        return redirect(f"{kind}_detail", pk=pk)
    me = editor_id(request)
    if EditLock.take(kind, pk, me):
        messages.error(request, _("Someone else is editing this entry now. Try again when they are done."))
        return redirect(f"{kind}_detail", pk=pk)
    try:
        with transaction.atomic():
            # Only from the state checked above, so a double click logs one change, not two.
            done = model.objects.filter(pk=pk, voided_at__isnull=not restore).update(
                voided_at=None if restore else timezone.now(), void_reason="" if restore else reason)
            if not done:
                return redirect(f"{kind}_detail", pk=pk)
            EntryChange.objects.create(entry_type=kind, entry_id=pk, reason=reason, changes=[
                ["status", "voided", "active"] if restore else ["status", "active", "voided"]])
        messages.success(request, _("Restored.") if restore else _("Voided. It no longer counts in any total or report."))
    except IntegrityError:  # restoring an import whose invoice no. a newer import of the supplier now uses
        messages.error(request, _("Cannot restore: this supplier already has another import with this invoice no. Void or change that one first."))
    finally:
        EditLock.release(kind, pk, me)
    return redirect(f"{kind}_detail", pk=pk)


@require_POST
def entry_lock(request, kind, pk):
    """The open edit page renews its lock every minute; 409 tells it the lock was lost."""
    other = EditLock.take(kind, pk, editor_id(request))
    return JsonResponse({"ok": not other}, status=409 if other else 200)


@require_POST
def entry_unlock(request, kind, pk):
    """Cancel on the edit page: give the lock back at once and go back to the entry."""
    EditLock.release(kind, pk, editor_id(request))
    return redirect(f"{kind}_detail", pk=pk)


def _entry_form(request, kind, original, blocked=False):
    """Create (original=None) or edit an entry. 'Preview' computes without saving.
    An edit stores the reason and every changed value in EntryChange."""
    model, create_form, edit_form = KINDS[kind]
    form_class = edit_form if original else create_form
    instance = copy.deepcopy(original) if original else None  # keep original untouched for the diff
    form = form_class(request.POST or None, request.FILES or None, instance=instance)
    if "preview" in request.POST and "reason" in form.fields:
        form.fields["reason"].required = False  # the reason is asked for when saving, not to look
    preview = None

    if request.method == "POST" and form.is_valid() and not blocked:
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
                EditLock.release(kind, entry.pk, editor_id(request))
                messages.info(request, _("Nothing changed."))
                return redirect(f"{kind}_detail", pk=entry.pk)
            with transaction.atomic():
                entry.save()
                changes = EntryChange.diff(original, entry)  # again: an upload gets its stored name on save
                EntryChange.objects.create(
                    entry_type=kind, entry_id=entry.pk, reason=form.cleaned_data["reason"], changes=changes
                )
                EditLock.release(kind, entry.pk, editor_id(request))
            messages.success(request, _("Saved. %(n)d value(s) changed; see the change history below.") % {"n": len(changes)})
            return redirect(f"{kind}_detail", pk=entry.pk)
    elif request.method == "GET" and original is None:
        form.initial.setdefault("date", timezone.localdate())

    return render(request, f"tax/{kind}_form.html", {
        "form": form, "preview": preview, "original": original, "kind": kind,
        "version": request.POST.get("version") or (entry_version(kind, original.pk) if original else ""), "fx": customs_rates(kind),
        "party_msgs": {"existed": _("This name already exists, so it was picked."),
                       "failed": _("Could not add the name. Please try again.")},
        "lock_msg": _("Someone else took over this entry; your changes cannot be saved. Copy them, then reload the page.") if original else "",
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
    return render(request, f"tax/{kind}_detail.html", {"e": entry, "history": history, "kind": kind})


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
    try:
        with transaction.atomic():
            party.save()
    except IntegrityError:  # the same name added a moment ago (e.g. Enter pressed twice)
        party = model.objects.get(name__iexact=party.name)
        return JsonResponse({"id": party.pk, "name": party.name, "existed": True})
    return JsonResponse({"id": party.pk, "name": party.name, "existed": False}, status=201)


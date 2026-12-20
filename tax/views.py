import copy
import datetime
import json
from decimal import Decimal, InvalidOperation
import uuid

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Sum
from django.core.exceptions import ValidationError
from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_POST
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _, gettext_lazy

from .forms import ImportEditForm, ImportHeadForm, SaleEditForm, SaleHeadForm, line_formset
from .models import Customer, EditLock, EntryChange, ExchangeRate, ImportHead, SaleHead, Supplier
from .reports import monthly_summary, write_monthly_csv, write_yearly_csv, yearly_summary

KINDS = {
    "import": (ImportHead, ImportHeadForm, ImportEditForm),
    "sale": (SaleHead, SaleHeadForm, SaleEditForm),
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
    entries = model.objects.select_related("supplier" if kind == "import" else "customer").prefetch_related("lines__product")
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
    if entry.is_voided and request.method == "POST":
        # Voided (from another tab) while this form was open: keep what was typed and say why.
        return _entry_form(request, kind, entry, blocked=True, error=VOIDED_MSG)
    if entry.is_voided:
        messages.info(request, _("This entry is voided, so it cannot be edited. Restore it first."))
        return redirect(f"{kind}_detail", pk=pk)
    if "preview" in request.POST:  # a preview saves nothing, so it needs no lock
        return _entry_form(request, kind, entry)
    if request.method == "POST" and request.POST.get("version") != str(entry.version):
        # Opened before a newer save: it can never save, so it must not keep others out either.
        EditLock.release(kind, pk, editor_id(request))
        return _entry_form(request, kind, entry)  # refused there with the "someone else saved" message
    other = EditLock.take(kind, pk, editor_id(request))
    if other and request.method == "GET":
        return render(request, "tax/locked.html", {"e": entry, "kind": kind, "lock": other}, status=423)
    if other:  # the page was left open past the lock's time and someone else took the entry
        messages.error(request, _("Not saved: someone else is editing this entry now. Your changes are still in the form; save again when they are done."))
    return _entry_form(request, kind, entry, blocked=bool(other))


def _price_error(e, form, line_forms):
    """Show a pricing error on the line it is about, or on the form."""
    line = getattr(e, "line", None)
    (line_forms[line] if line is not None else form).add_error(None, e)


def _vat_used(entry):
    """The VAT % the amounts are computed with: 0 for an export, whatever domestic VAT is."""
    return getattr(entry, "effective_vat_rate", entry.vat_rate)


def _rates_seen(entry, lines):
    """The rates a preview was computed with, sent back with Save (see _rates_changed)."""
    return json.dumps({"date": str(entry.date), "vat": str(_vat_used(entry)),
                       "duty": {str(l.product_id): str(l.duty_rate) for l in lines if hasattr(l, "duty_rate")}})


def _rates_changed(seen, entry, lines):
    """True when Settings changed a rate between Preview and Save, so the saved amounts would not be
    the ones shown. Only for the same date: a new date rightly gives other rates."""
    try:
        seen = json.loads(seen)
        if seen["date"] != str(entry.date):
            return False
        if Decimal(seen["vat"]) != _vat_used(entry):
            return True
        return any(Decimal(seen["duty"][str(l.product_id)]) != l.duty_rate
                   for l in lines if hasattr(l, "duty_rate") and str(l.product_id) in seen["duty"])
    except (ValueError, KeyError, TypeError, InvalidOperation):
        return False  # nothing usable sent back: no preview to compare with


VOIDED_MSG = gettext_lazy("This entry was voided meanwhile, so nothing can be saved or previewed. Your changes are still in the form; restore the entry first if they are still needed.")
STALE_MSG = gettext_lazy("Not saved: someone else saved this entry after you opened the form. Your changes are still in the form; open the entry again to see theirs.")
SAVED_ONCE_MSG = gettext_lazy("This form was already saved, so it was not saved again.")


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
    repriced = []
    try:
        with transaction.atomic():
            # Only from the state checked above, so a double click logs one change, not two.
            done = model.objects.filter(pk=pk, voided_at__isnull=not restore).update(
                voided_at=None if restore else timezone.now(), void_reason="" if restore else reason,
                version=F("version") + 1)  # an edit form opened before this can no longer save
            if not done:
                return redirect(f"{kind}_detail", pk=pk)
            if restore:
                # While voided, the invoice did not hold its rate rows, so Settings may have changed them:
                # back in the totals it is priced with the rates in force on its date, and any change is
                # logged. Inside this transaction (the write lock), so no rate row changes meanwhile.
                before, old_lines = copy.deepcopy(entry), entry.line_list()
                lines = [copy.deepcopy(line) for line in old_lines]
                entry.price(lines)
                repriced = EntryChange.diff(before, entry) + EntryChange.diff_lines(old_lines, lines)
            if repriced:
                entry.voided_at, entry.void_reason, entry.version = None, "", entry.version + 1
                entry.save_with_lines(lines, update_fields=[
                    f.name for f in model._meta.concrete_fields if f.name not in NOT_EDITED])
            EntryChange.objects.create(entry_type=kind, entry_id=pk, reason=reason, changes=[
                ["status", "voided", "active"] if restore else ["status", "active", "voided"]] + repriced)
        if repriced:
            messages.warning(request, _("Restored. A rate in Settings changed while it was voided, so it was recalculated with the rates in force on its date; the change history lists every value that changed."))
        else:
            messages.success(request, _("Restored.") if restore else _("Voided. It no longer counts in any total or report."))
    except ValidationError as e:  # no rate in force on its date any more: nothing was changed
        messages.error(request, _("Cannot restore: %(why)s") % {"why": " ".join(e.messages)})
    except IntegrityError:  # restoring an import whose invoice no. a newer import of the supplier now uses
        messages.error(request, _("Cannot restore: this supplier already has another import with this invoice no. Void or change that one first."))
    finally:
        EditLock.release(kind, pk, me)
    return redirect(f"{kind}_detail", pk=pk)


@require_POST
def entry_lock(request, kind, pk):
    """The open edit page renews its lock every minute; 409 tells it the lock was lost."""
    entry = get_object_or_404(KINDS[kind][0], pk=pk)
    if entry.is_voided:  # no lock rows for voided entries; the open page says it can no longer save
        return JsonResponse({"ok": False, "voided": True}, status=409)
    if request.POST.get("version") not in (None, str(entry.version)):  # saved by someone else meanwhile
        EditLock.release(kind, pk, editor_id(request))
        return JsonResponse({"ok": False}, status=409)
    other = EditLock.take(kind, pk, editor_id(request))
    return JsonResponse({"ok": not other}, status=409 if other else 200)


@require_POST
def entry_unlock(request, kind, pk):
    """Cancel on the edit page: give the lock back at once and go back to the entry."""
    EditLock.release(kind, pk, editor_id(request))
    return redirect(f"{kind}_detail", pk=pk)


def _entry_form(request, kind, original, blocked=False, error=None):
    """Create (original=None) or edit an entry: the head form plus its product lines. 'Preview'
    computes without saving. An edit stores the reason and every changed value in EntryChange."""
    model, create_form, edit_form = KINDS[kind]
    form_class = edit_form if original else create_form
    instance = copy.deepcopy(original) if original else None  # keep original untouched for the diff
    form = form_class(request.POST or None, request.FILES or None, instance=instance)
    formset = line_formset(kind)(request.POST or None, instance=form.instance, prefix="lines")
    if "preview" in request.POST and "reason" in form.fields:
        form.fields["reason"].required = False  # the reason is asked for when saving, not to look
    preview = None
    # The version this edit form was opened at; a new-entry form carries a one-time token instead.
    version = request.POST.get("version") if request.method == "POST" else (original.version if original else "")
    token = _uuid_or_none(request.POST.get("form_token")) if request.method == "POST" else uuid.uuid4()
    if original and request.method == "POST" and "preview" not in request.POST and version != str(original.version) and not error:
        blocked = True  # quick check; the save below checks again in the same statement that writes
        messages.error(request, STALE_MSG)
    if original is None and token and "save" in request.POST and model.objects.filter(form_token=token).exists():
        return _saved_once(request, kind, token)

    # Both are checked (not "and"), so the errors of the head and of every line show at once.
    valid = request.method == "POST" and all([form.is_valid(), formset.is_valid()]) and not blocked
    if error:
        form.add_error(None, error)  # after validation, which would clear it; shown also by the JS preview
    if valid:
        entry = form.save(commit=False)
        line_forms = formset.lines()
        lines = [f.instance for f in line_forms]
        removed = [f.instance for f in formset.deleted_forms if f.instance.pk]
        try:
            entry.price(lines)  # rates for the entry's date / each product + every amount
        except ValidationError as e:
            _price_error(e, form, line_forms)
            valid = False
    rates_changed = False
    if valid and "save" in request.POST and _rates_changed(request.POST.get("preview_rates"), entry, lines):
        valid, rates_changed = False, True  # not saved: the user previews again and sees the new rates
    if valid:
        if "preview" in request.POST:
            preview, entry.preview_lines, entry.rates_seen = entry, lines, _rates_seen(entry, lines)
        elif original is None:
            entry.form_token = token
            try:
                entry.save_with_lines(lines)
            except IntegrityError:
                if token and model.objects.filter(form_token=token).exists():  # the same form, sent twice at once
                    return _saved_once(request, kind, token)
                if kind != "import":
                    raise
                # Another import of this supplier took the invoice no. after this form was checked.
                form.add_error("invoice_no", model._meta.constraints[0].violation_error_message)
            except ValidationError as e:  # a rate row changed after the check above (priced again on save)
                _price_error(e, form, line_forms)
            else:
                return redirect(f"{kind}_detail", pk=entry.pk)
        else:
            line_changes = EntryChange.diff_lines(original.line_list(), lines)
            if not (EntryChange.diff(original, entry) or line_changes):
                EditLock.release(kind, entry.pk, editor_id(request))
                messages.info(request, _("Nothing changed."))
                return redirect(f"{kind}_detail", pk=entry.pk)
            try:
                with transaction.atomic():
                    # Claim the version in one statement: of two saves of the same form only one gets 1 row
                    # back, and a save from a form opened before a newer edit / void gets 0.
                    claimed = model.objects.filter(pk=entry.pk, version=original.version, voided_at=None).update(
                        version=F("version") + 1)
                    if claimed:
                        entry.version = original.version + 1
                        # Only the form's fields and what is computed from them: never the void columns.
                        entry.save_with_lines(lines, removed, update_fields=[
                            f.name for f in model._meta.concrete_fields if f.name not in NOT_EDITED])
                        # Again after saving: an upload gets its stored name on save.
                        changes = EntryChange.diff(original, entry) + line_changes
                        EntryChange.objects.create(
                            entry_type=kind, entry_id=entry.pk, reason=form.cleaned_data["reason"], changes=changes)
                        EditLock.release(kind, entry.pk, editor_id(request))
            except IntegrityError:
                if kind != "import":
                    raise
                # Another import of this supplier took the invoice no. after this form was checked.
                form.add_error("invoice_no", model._meta.constraints[0].violation_error_message)
            except ValidationError as e:  # a rate row changed after the check above (priced again on save)
                _price_error(e, form, line_forms)
            else:
                if not claimed:
                    messages.error(request, STALE_MSG)
                    return _entry_form(request, kind, original, blocked=True)
                messages.success(request, _("Saved. %(n)d value(s) changed; see the change history below.") % {"n": len(changes)})
                return redirect(f"{kind}_detail", pk=entry.pk)
    elif request.method == "GET" and original is None:
        form.initial.setdefault("date", timezone.localdate())

    return render(request, f"tax/{kind}_form.html", {
        "form": form, "formset": formset, "preview": preview, "original": original, "kind": kind,
        "rates_changed": rates_changed,
        "version": version, "form_token": token or "", "fx": customs_rates(kind),
        "party_msgs": {"existed": _("This name already exists, so it was picked."),
                       "failed": _("Could not add the name. Please try again.")},
        "voided_msg": VOIDED_MSG if original else "",
        "lock_msg": _("Someone else took over this entry; your changes cannot be saved. Copy them, then reload the page.") if original else "",
        "idle_msg": _("No typing or clicks for 15 minutes, so this entry is now free for others to edit. Saving still works if nobody else has saved it meanwhile.") if original else "",
    })


NOT_EDITED = {"id", "created_at", "voided_at", "void_reason", "form_token", "invoice_seq"}


def _uuid_or_none(value):
    try:
        return uuid.UUID(value)
    except (TypeError, ValueError):
        return None


def _saved_once(request, kind, token):
    """The same new-entry form arrived again: show the entry it already made, not a second one."""
    messages.info(request, SAVED_ONCE_MSG)
    return redirect(f"{kind}_detail", pk=KINDS[kind][0].objects.get(form_token=token).pk)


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
    entry = get_object_or_404(KINDS[kind][0].objects.prefetch_related("lines__product"), pk=pk)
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
    try:
        party.clean()  # folds spaces, drops invisible characters, refuses a name left empty
    except ValidationError:
        return JsonResponse({"error": _("Please type a name.")}, status=400)
    existing = model.objects.filter(name__iexact=party.name).first()
    if existing:
        return JsonResponse({"id": existing.pk, "name": existing.name, "existed": True})
    try:
        party.full_clean()
    except ValidationError as e:
        existing = model.objects.filter(name__iexact=party.name).first()
        if existing:  # added by someone else since the check above
            return JsonResponse({"id": existing.pk, "name": existing.name, "existed": True})
        return JsonResponse({"error": " ".join(e.messages)}, status=400)
    try:
        with transaction.atomic():
            party.save()
    except IntegrityError:  # the same name added a moment ago (e.g. Enter pressed twice)
        party = model.objects.get(name__iexact=party.name)
        return JsonResponse({"id": party.pk, "name": party.name, "existed": True})
    return JsonResponse({"id": party.pk, "name": party.name, "existed": False}, status=201)


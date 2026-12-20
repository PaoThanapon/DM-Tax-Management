import datetime
import unicodedata
from decimal import Decimal, InvalidOperation

from django.core.exceptions import NON_FIELD_ERRORS, FieldDoesNotExist, ValidationError
from django.core.validators import FileExtensionValidator, MaxValueValidator, MinValueValidator
from django.db import models
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.translation import gettext_lazy as _, ngettext

from .calc import calculate_import_invoice, calculate_sale_invoice, money, to_thb


NOT_NEGATIVE = [MinValueValidator(0)]
POSITIVE = [MinValueValidator(Decimal("0.01"))]


def money_field(verbose_name, **kw):
    return models.DecimalField(verbose_name, max_digits=14, decimal_places=2, **kw)


def computed_field(verbose_name, **kw):
    """THB amounts computed from the inputs: CIF adds three inputs and tax is added on top,
    so these need more digits than an input (14) or a huge entry could not be read back."""
    return models.DecimalField(verbose_name, max_digits=18, decimal_places=2, editable=False, **kw)


def rate_field(verbose_name, **kw):
    return models.DecimalField(
        verbose_name, max_digits=5, decimal_places=2, help_text=_("Percent, e.g. 7 = 7%"),
        validators=[MinValueValidator(0), MaxValueValidator(100)], **kw
    )


MAX_UPLOAD_MB = 10


def max_upload_size(f):
    if getattr(f, "_committed", False):
        return  # already stored: checked when uploaded, and the file may no longer be on disk
    if f.size > MAX_UPLOAD_MB * 1024 * 1024:
        raise ValidationError(_("File is too large (max %(mb)d MB).") % {"mb": MAX_UPLOAD_MB})


def document_field(verbose_name, upload_to):
    """Invoice / customs document: PDF or image, at most MAX_UPLOAD_MB."""
    return models.FileField(verbose_name, upload_to=upload_to, blank=True, validators=[
        FileExtensionValidator(["pdf", "jpg", "jpeg", "png"]), max_upload_size,
    ])


# THB per 1 KRW: above 0 and below 1 (same rule as Entry.clean).
FX_RATE = {"max_digits": 12, "decimal_places": 6, "help_text": _("THB per 1 KRW, e.g. 0.0255"),
           "validators": [MinValueValidator(Decimal("0.000001")), MaxValueValidator(Decimal("0.999999"))]}


class Currency(models.TextChoices):
    THB = "THB", _("THB (Baht)")
    KRW = "KRW", _("KRW (Won)")


class Product(models.Model):
    sku = models.CharField("SKU", max_length=50, unique=True)
    name = models.CharField(_("name"), max_length=200)

    class Meta:
        ordering = ["sku"]
        verbose_name = _("product")
        verbose_name_plural = _("products")

    def __str__(self):
        return f"{self.sku} – {self.name}"


class Party(models.Model):
    """A supplier or customer: a name picked from a dropdown, added in Settings or from the
    entry form's "+ Add" popup. Names are unique, ignoring case and extra spaces."""
    name = models.CharField(_("name"), max_length=200)

    class Meta:
        abstract = True
        ordering = [Lower("name")]
        constraints = [models.UniqueConstraint(
            Lower("name"), name="one_%(class)s_per_name",
            violation_error_message=_("This name already exists."),
        )]

    def __str__(self):
        return self.name

    def clean(self):
        # "Seoul  Music " is "Seoul Music", before the unique check, so names that look the same are the same.
        self.name = visible_text(self.name)
        if not self.name:
            raise ValidationError({"name": _("Please type a name.")})

    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)


class Supplier(Party):
    class Meta(Party.Meta):
        verbose_name = _("supplier")
        verbose_name_plural = _("suppliers")


class Customer(Party):
    class Meta(Party.Meta):
        verbose_name = _("customer")
        verbose_name_plural = _("customers")


# Rates are histories: a change is a new row with an effective date, old rows stay.
# The rate for an entry is always the one in force on the entry's date, looked up on every save.
# So that a lookup always gives a saved invoice the rate it already stores, Settings may not move
# the rate any active (not voided) invoice falls under:
#   - a row is in force from its date up to the next row's date (its "period");
#   - a row with active invoices in its period cannot be changed or deleted;
#   - a new row (or a row moved to a new date) cannot start where active invoices already are.

class RateRow(models.Model):
    class Meta:
        abstract = True

    def history(self):
        """The rows of the same history (all VAT rows; the duty rows of one product)."""
        raise NotImplementedError

    def invoices_between(self, start, end):
        """Active invoices dated from start up to (not including) end; end None = no end."""
        raise NotImplementedError

    def _period_count(self, start):
        nxt = self.history().filter(effective_from__gt=start).exclude(pk=self.pk).order_by("effective_from").first()
        return self.invoices_between(start, nxt.effective_from if nxt else None)

    def entry_count(self):
        """Active invoices that fall under this row as it is saved (0 for a new row)."""
        if not self.pk:
            return 0
        saved = type(self).objects.get(pk=self.pk)
        return saved._period_count(saved.effective_from)

    def clean(self):
        super().clean()
        if self.effective_from is None or not self.history_ready():
            return
        if self.pk:
            saved = type(self).objects.get(pk=self.pk)
            if all(getattr(saved, f) == getattr(self, f) for f in self.KEY_FIELDS):
                return
            n = saved.entry_count()
            if n:
                raise ValidationError(ngettext(
                    "%(n)d saved invoice uses this rate, so it cannot be changed. To change the rate, add a new row with the date it takes effect.",
                    "%(n)d saved invoices use this rate, so it cannot be changed. To change the rate, add a new row with the date it takes effect.",
                    n) % {"n": n})
        n = self._period_count(self.effective_from)
        if n:
            raise ValidationError({"effective_from": ngettext(
                "%(n)d saved invoice from this date on already uses the rate before it. Pick a date after it, or void it first.",
                "%(n)d saved invoices from this date on already use the rate before it. Pick a date after them, or void them first.",
                n) % {"n": n}})

    def history_ready(self):
        return True


class DutyRate(RateRow):
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="duty_rates", verbose_name=_("product"))
    rate = rate_field(_("import duty %"))
    effective_from = models.DateField(_("effective from"))

    class Meta:
        ordering = ["-effective_from"]
        constraints = [models.UniqueConstraint(fields=["product", "effective_from"], name="one_duty_rate_per_day")]
        verbose_name = _("import duty rate")
        verbose_name_plural = _("import duty rates")

    def __str__(self):
        return f"{self.rate}% ({self.effective_from})"

    @classmethod
    def on(cls, product_id, date):
        duty = cls.objects.filter(product_id=product_id, effective_from__lte=date).first()
        if duty is None:
            raise ValidationError({"product": _("No import duty rate is set for this product on %(date)s.") % {"date": date}})
        return duty.rate

    KEY_FIELDS = ("product_id", "rate", "effective_from")

    def history(self):
        return DutyRate.objects.filter(product_id=self.product_id)

    def history_ready(self):
        return self.product_id is not None  # a product being added has no invoices yet

    def invoices_between(self, start, end):
        qs = ImportHead.objects.filter(voided_at=None, lines__product_id=self.product_id, date__gte=start)
        return (qs.filter(date__lt=end) if end else qs).distinct().count()


class VatRate(RateRow):
    rate = rate_field(_("VAT %"))
    effective_from = models.DateField(_("effective from"), unique=True)

    class Meta:
        ordering = ["-effective_from"]
        verbose_name = _("VAT rate")
        verbose_name_plural = _("VAT rates")

    def __str__(self):
        return f"{self.rate}% ({self.effective_from})"

    @classmethod
    def on(cls, date):
        vat = cls.objects.filter(effective_from__lte=date).first()
        if vat is None:
            raise ValidationError({"date": _("No VAT rate is set for %(date)s.") % {"date": date}})
        return vat.rate

    KEY_FIELDS = ("rate", "effective_from")

    def history(self):
        return VatRate.objects.all()

    def invoices_between(self, start, end):
        total = 0
        for m in (ImportHead, SaleHead):
            qs = m.objects.filter(voided_at=None, date__gte=start)
            total += (qs.filter(date__lt=end) if end else qs).count()
        return total


class ExchangeRate(models.Model):
    """Customs exchange rates, typed in Settings from the Customs Department's table (THB per 1 unit).
    The entry form fills in the rate in force on the entry's date (imports: import rate, sales: export
    rate); the entry keeps its own copy, so changing a row here never changes a saved entry."""
    currency = models.CharField(_("currency"), max_length=3, choices=[(Currency.KRW, Currency.KRW.label)],
                                default=Currency.KRW)
    effective_from = models.DateField(_("effective from"))
    import_rate = models.DecimalField(_("import rate"), **FX_RATE)
    export_rate = models.DecimalField(_("export rate"), **FX_RATE)

    class Meta:
        ordering = ["-effective_from"]
        constraints = [models.UniqueConstraint(fields=["currency", "effective_from"], name="one_exchange_rate_per_day")]
        verbose_name = _("customs exchange rate")
        verbose_name_plural = _("customs exchange rates")

    def __str__(self):
        return f"{self.currency} {self.effective_from}"


DASHES = str.maketrans({c: "-" for c in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe63"})


def visible_text(text):
    """Typed text as it looks: full-width letters as plain ones (NFKC), dash look-alikes as "-",
    invisible characters (zero-width spaces, soft hyphens, control codes) dropped, spaces folded.
    Two values that look the same on screen then compare equal in the unique checks."""
    text = unicodedata.normalize("NFKC", text or "").translate(DASHES)
    return " ".join("".join(ch for ch in text if unicodedata.category(ch)[0] != "C").split())


class Entry(models.Model):
    """Head of an invoice: fields shared by imports and sales. The products are its Detail lines.

    Every save (create, edit, restore) looks up the rates in force on the entry's date (VAT here,
    import duty on each line) and stores them with the computed amounts. Settings cannot change or
    delete a rate row that a saved entry falls under, nor start a row over saved entries (RateRow),
    so for a saved entry the lookup gives the rates it already stores.

    Save an entry with its lines through save_with_lines(), which prices them and stores both."""
    date = models.DateField(_("date"))
    invoice_no = models.CharField(_("invoice no."), max_length=50)
    currency = models.CharField(_("currency"), max_length=3, choices=Currency.choices, default=Currency.THB)
    exchange_rate = models.DecimalField(
        _("exchange rate (THB per 1 KRW)"), max_digits=12, decimal_places=6, default=1,
        help_text=_("1 KRW = ? THB, e.g. 0.025. THB entries use 1."),
    )
    vat_rate = rate_field(_("VAT %"), editable=False)
    invoice_file = document_field(_("invoice file"), "invoices/%Y/%m/")
    note = models.TextField(_("note"), blank=True)
    created_at = models.DateTimeField(_("recorded at"), auto_now_add=True)
    # Void instead of delete: the entry stays (and a sale keeps its invoice no.) but no report counts it.
    voided_at = models.DateTimeField(_("voided at"), null=True, blank=True, editable=False)
    void_reason = models.TextField(_("void reason"), blank=True, editable=False)
    # Optimistic lock: +1 on every saved edit, void and restore. A save names the version its form
    # was opened at and is refused if the row has moved on, so a stale form cannot undo a newer change.
    version = models.PositiveIntegerField(default=0, editable=False)
    # One random id per "new entry" form: the same form sent twice (double click, resend) saves once.
    form_token = models.UUIDField(null=True, blank=True, unique=True, editable=False)

    class Meta:
        abstract = True
        ordering = ["-date", "-id"]

    @property
    def is_voided(self):
        return self.voided_at is not None

    def clean(self):
        # "INV-1" with a zero-width space or in full-width letters is the same invoice no. as INV-1.
        self.invoice_no = visible_text(self.invoice_no)
        if self.currency == Currency.THB and self.exchange_rate != 1:
            raise ValidationError({"exchange_rate": _("Exchange rate must be 1 for THB.")})
        if self.exchange_rate is not None and self.exchange_rate <= 0:
            raise ValidationError({"exchange_rate": _("Exchange rate must be positive.")})
        if self.currency == Currency.KRW and self.exchange_rate is not None and self.exchange_rate >= 1:
            raise ValidationError({"exchange_rate": _(
                "1 KRW is worth less than 1 THB (about 0.025). Did you enter THB→KRW (e.g. 40) instead?"
            )})
        if self.date:
            self.vat_rate = VatRate.on(self.date)  # a missing VAT rate shows on the date field

    def line_list(self):
        """The saved lines, first line first."""
        return list(self.lines.all()) if self.pk else []

    def price(self, lines):
        """Look up the rates in force on the invoice date and compute every line and the invoice
        totals. Settings never changes a rate row that a saved invoice falls under (see RateRow), so
        for a saved invoice the lookup gives the rates it already stores. lines: the Detail rows in
        order, saved or not. A ValidationError names the line it is about (.line)."""
        if not lines:
            raise ValidationError(_("Add at least one product."))
        self.vat_rate = VatRate.on(self.date)
        for i, line in enumerate(lines):
            try:
                line.lookup_rates(self.date)
                amount = getattr(line, line.AMOUNT_FIELD)
                if amount and self.exchange_rate and to_thb(amount, self.exchange_rate) < Decimal("0.01"):
                    raise ValidationError({line.AMOUNT_FIELD: _("This is less than 0.01 THB after conversion.")})
            except ValidationError as e:
                e.line = i
                raise
        self.compute(lines)

    def save_with_lines(self, lines, removed=(), **save_kwargs):
        """Price, then store the head, its lines and the removal of lines taken off, all or nothing.
        The rates are looked up inside the transaction, which holds SQLite's write lock (IMMEDIATE),
        so no rate row can be added or changed between the lookup and the save."""
        with transaction.atomic():
            self.price(lines)
            self.save(**save_kwargs)
            for line in removed:
                line.delete()
            for line in lines:
                line.head = self
                line.save()
        return self


class Detail(models.Model):
    """One product line of an invoice."""
    product = models.ForeignKey(Product, on_delete=models.PROTECT, verbose_name=_("product"))
    quantity = models.PositiveIntegerField(_("quantity"), default=1, validators=[MinValueValidator(1), MaxValueValidator(2_147_483_647)])

    class Meta:
        abstract = True
        ordering = ["id"]

    def lookup_rates(self, date):
        pass


class ImportHead(Entry):
    supplier = models.ForeignKey(Supplier, models.PROTECT, verbose_name=_("supplier"), related_name="imports")
    freight = money_field(_("freight"), default=0, validators=NOT_NEGATIVE,
                          help_text=_("For the whole shipment: shared over the products by their FOB."))
    insurance = money_field(_("insurance"), default=0, validators=NOT_NEGATIVE,
                            help_text=_("For the whole shipment: shared over the products by their FOB."))
    customs_doc = document_field(_("import customs declaration"), "customs/%Y/%m/")

    # Invoice totals in THB (the sums of the lines), stored so reports never depend on today's settings.
    fob_thb = computed_field(_("FOB (THB)"))
    freight_thb = computed_field(_("freight (THB)"))
    insurance_thb = computed_field(_("insurance (THB)"))
    cif = computed_field(_("CIF"))
    duty = computed_field(_("import duty"))
    vat = computed_field(_("import VAT"))
    total_tax = computed_field(_("total import tax"))
    landed_cost = computed_field(_("landed cost"), help_text=_("CIF + duty: real cost (import VAT is reclaimable)"))
    total_paid = computed_field(_("total paid at import"), help_text=_("CIF + duty + import VAT: cash paid out"))

    class Meta(Entry.Meta):
        db_table = "tax_import_head"
        # Invoice numbers come from each supplier, so two suppliers may use the same number.
        constraints = [models.UniqueConstraint(
            "supplier", Lower("invoice_no"), name="one_invoice_no_per_supplier",
            condition=models.Q(voided_at__isnull=True),  # a voided import frees its invoice no. for the corrected one
            violation_error_message=_("This supplier already has an import with this invoice no."),
        )]
        verbose_name = _("import")
        verbose_name_plural = _("imports")

    def validate_constraints(self, exclude=None):
        # voided_at is not on the form, and Django skips a constraint whose condition uses an excluded
        # field; it must still be checked, or a duplicate invoice no. would reach the database.
        try:
            super().validate_constraints(exclude=set(exclude or ()) - {"voided_at"})
        except ValidationError as e:
            # The constraint is on an expression (Lower), so Django files it under no field: show it
            # under the invoice no. box, as an edit that hits the same constraint does.
            if NON_FIELD_ERRORS in getattr(e, "error_dict", {}):
                e.error_dict.setdefault("invoice_no", []).extend(e.error_dict.pop(NON_FIELD_ERRORS))
            raise

    def __str__(self):
        return f"{self.invoice_no} ({self.date})"

    def compute(self, lines):
        r = calculate_import_invoice([(l.fob, l.duty_rate) for l in lines], self.freight, self.insurance,
                                     self.vat_rate, self.exchange_rate)
        for line, t in zip(lines, r.lines):
            line.fob_thb, line.freight_thb, line.insurance_thb, line.cif = t.fob, t.freight, t.insurance, t.cif
            line.duty, line.vat, line.landed_cost = t.duty, t.vat, t.landed_cost
        t = r.total
        self.fob_thb, self.freight_thb, self.insurance_thb = t.fob, t.freight, t.insurance
        self.cif, self.duty, self.vat = t.cif, t.duty, t.vat
        self.total_tax, self.landed_cost, self.total_paid = t.total_tax, t.landed_cost, t.total_paid


class ImportDetail(Detail):
    AMOUNT_FIELD = "fob"
    head = models.ForeignKey(ImportHead, models.CASCADE, related_name="lines", verbose_name=_("import"))
    fob = money_field(_("FOB (goods price)"), validators=POSITIVE)
    duty_rate = rate_field(_("import duty %"), editable=False)
    # This line's share, in THB: freight and insurance are split over the lines by FOB.
    fob_thb = computed_field(_("FOB (THB)"))
    freight_thb = computed_field(_("freight (THB)"))
    insurance_thb = computed_field(_("insurance (THB)"))
    cif = computed_field(_("CIF"))
    duty = computed_field(_("import duty"))
    vat = computed_field(_("import VAT"))
    landed_cost = computed_field(_("landed cost"))

    class Meta(Detail.Meta):
        db_table = "tax_import_detail"
        verbose_name = _("import line")
        verbose_name_plural = _("import lines")

    def __str__(self):
        return f"{self.product} × {self.quantity}"

    @property
    def unit_landed_cost(self):
        return money(self.landed_cost / self.quantity)

    def lookup_rates(self, date):
        if self.product_id:
            self.duty_rate = DutyRate.on(self.product_id, date)


class SaleHead(Entry):
    class SaleType(models.TextChoices):
        DOMESTIC = "DOMESTIC", _("Domestic (Thailand)")
        EXPORT = "EXPORT", _("Export (South Korea) – VAT 0%")

    sale_type = models.CharField(_("sale type"), max_length=10, choices=SaleType.choices, default=SaleType.DOMESTIC)
    customer = models.ForeignKey(Customer, models.PROTECT, null=True, blank=True, verbose_name=_("customer"),
                                 related_name="sales")
    # Export declaration: the evidence for charging VAT 0%. Optional because it often arrives after the sale.
    customs_doc = document_field(_("export customs declaration"), "customs/%Y/%m/")
    # We issue sales invoices, so the number is ours: a running sequence shown as K-INV-00001.
    # Null only for rows saved before numbering existed; they keep the number typed back then.
    invoice_seq = models.PositiveIntegerField(_("invoice sequence"), unique=True, null=True, editable=False)

    amount_thb = computed_field(_("amount (THB)"))
    vat = computed_field(_("VAT"))
    total = computed_field(_("total"))

    class Meta(Entry.Meta):
        db_table = "tax_sale_head"
        verbose_name = _("sale")
        verbose_name_plural = _("sales")

    def __str__(self):
        return f"{self.invoice_no} ({self.date})"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            return super().save(*args, **kwargs)
        # max + 1 and the insert in one transaction: with SQLite's IMMEDIATE mode (settings) the
        # transaction takes the write lock at its start, so two sales saved at once queue here
        # instead of both reading the same max. On PostgreSQL use a sequence or SELECT ... FOR UPDATE.
        with transaction.atomic():
            if self.invoice_seq is None:
                self.invoice_seq = (SaleHead.objects.aggregate(m=Max("invoice_seq"))["m"] or 0) + 1
            self.invoice_no = sale_invoice_no(self.invoice_seq)
            super().save(*args, **kwargs)

    @property
    def is_export(self):
        return self.sale_type == self.SaleType.EXPORT

    @property
    def missing_customs_doc(self):
        return self.is_export and not self.customs_doc and not self.is_voided

    @property
    def effective_vat_rate(self):
        """vat_rate keeps the domestic VAT of that date; exports are zero-rated."""
        return Decimal("0.00") if self.sale_type == self.SaleType.EXPORT else self.vat_rate

    def compute(self, lines):
        if not self.is_export:
            self.customs_doc = ""  # only exports carry an export declaration
        r = calculate_sale_invoice([l.amount for l in lines], self.vat_rate, self.is_export, self.exchange_rate)
        for line, thb in zip(lines, r.lines):
            line.amount_thb = thb
        self.amount_thb, self.vat, self.total = r.total.amount, r.total.vat, r.total.total


class SaleDetail(Detail):
    AMOUNT_FIELD = "amount"
    head = models.ForeignKey(SaleHead, models.CASCADE, related_name="lines", verbose_name=_("sale"))
    amount = money_field(_("amount"), validators=POSITIVE, help_text=_("Before VAT, in the invoice currency"))
    amount_thb = computed_field(_("amount (THB)"))

    class Meta(Detail.Meta):
        db_table = "tax_sale_detail"
        verbose_name = _("sale line")
        verbose_name_plural = _("sale lines")

    def __str__(self):
        return f"{self.product} × {self.quantity}"


def sale_invoice_no(seq):
    """K-INV-00001 ... K-INV-99999, then K-INV-100000: 5 digits is a minimum width, not a limit."""
    return f"K-INV-{seq:05d}"


ENTRY_MODELS = {"import": ImportHead, "sale": SaleHead}
DETAIL_MODELS = {"import": ImportDetail, "sale": SaleDetail}


def _as_text(field, value):
    """A value as stored in the change history. Decimals get the field's places, so a typed
    200000 is kept as 200000.00 like the saved value it replaces."""
    if value in (None, ""):
        return ""  # e.g. a customer taken off a sale
    if isinstance(field, models.DecimalField):
        return str(Decimal(value).quantize(Decimal(1).scaleb(-field.decimal_places)))
    return str(value)


def _with_commas(text):
    """'200000.00' -> '200,000.00' for display; anything that is not a number is shown as is."""
    try:
        return f"{Decimal(text):,}"
    except (InvalidOperation, TypeError, ValueError):
        return text


class EntryChange(models.Model):
    """Audit trail: every edit of an entry, with the reason and old → new values."""
    entry_type = models.CharField(_("entry type"), max_length=10)  # "import" or "sale"
    entry_id = models.PositiveIntegerField(_("entry id"))
    changed_at = models.DateTimeField(_("changed at"), auto_now_add=True)
    reason = models.TextField(_("reason"))
    changes = models.JSONField(_("changes"))  # [[field name, old, new], ...]

    class Meta:
        ordering = ["-changed_at", "-id"]
        indexes = [models.Index(fields=["entry_type", "entry_id"])]
        verbose_name = _("entry change")
        verbose_name_plural = _("entry changes")

    def __str__(self):
        return f"{self.entry_type} #{self.entry_id} {self.changed_at:%Y-%m-%d %H:%M}"

    @property
    def rows(self):
        """changes with each field name shown as its label in the current language."""
        meta, line_meta = ENTRY_MODELS[self.entry_type]._meta, DETAIL_MODELS[self.entry_type]._meta
        out = []
        for name, old, new in self.changes:
            if name == "status":  # written by void / restore
                status = {"active": _("active"), "voided": _("voided")}
                out.append((_("status"), status.get(old, old), status.get(new, new)))
                continue
            label = None
            if name.startswith("line:"):  # "line:2:fob": a field of the invoice's 2nd product line
                _tag, n, name = name.split(":", 2)
                # A line's fields are never blank, so a blank side means the whole line came or went.
                label = (_("Line %(n)s (removed)") if new in ("", "None") else
                         _("Line %(n)s (added)") if old in ("", "None") else _("Line %(n)s")) % {"n": n}
            try:
                # Fields that moved to the lines (product, fob, ...) still have a label for old history.
                field = meta.get_field(name) if label is None and name in {f.name for f in meta.get_fields()} \
                    else line_meta.get_field(name)
            except FieldDoesNotExist:
                out.append((name, old or "–", new or "–"))  # label stored by an older version
                continue
            if isinstance(field, models.DecimalField):
                old, new = _with_commas(old), _with_commas(new)
            blank = ("", "None")  # "None": how a missing value was stored before
            title = f"{label}: {field.verbose_name}" if label else field.verbose_name
            out.append((title, "–" if old in blank else old, "–" if new in blank else new))
        return out

    @staticmethod
    def diff(old, new):
        """Fields whose value differs between two versions of the same entry."""
        skip = {"id", "created_at", "voided_at", "void_reason", "version", "form_token"}  # void / restore log their own row
        rows = []
        for f in new._meta.concrete_fields:
            if f.name in skip:
                continue
            if getattr(old, f.attname) == getattr(new, f.attname):  # Decimal("1") == Decimal("1.000000")
                continue
            rows.append([f.name, _as_text(f, getattr(old, f.name)), _as_text(f, getattr(new, f.name))])
        return rows

    # What a line's history shows: what was typed and the duty % it got. Its computed THB amounts
    # change whenever another line does (shared freight), so the head's totals show those instead.
    LINE_FIELDS = ("product", "quantity", "fob", "amount", "duty_rate")

    @classmethod
    def diff_lines(cls, old_lines, new_lines):
        """Rows for lines added, removed or changed. Lines are matched by id and numbered as on the
        invoice (a removed line by where it was): ["line:2:fob", "1000.00", "2000.00"]."""
        rows, old_by_id = [], {l.pk: l for l in old_lines}
        kept = {l.pk for l in new_lines if l.pk}
        for n, line in enumerate(old_lines, 1):
            if line.pk not in kept:
                rows += [[f"line:{n}:{f.name}", _as_text(f, getattr(line, f.name)), ""]
                         for f in line._meta.concrete_fields if f.name in cls.LINE_FIELDS]
        for n, line in enumerate(new_lines, 1):
            before = old_by_id.get(line.pk)
            for f in line._meta.concrete_fields:
                if f.name not in cls.LINE_FIELDS:
                    continue
                if before is not None and getattr(before, f.attname) == getattr(line, f.attname):
                    continue
                rows.append([f"line:{n}:{f.name}", _as_text(f, getattr(before, f.name)) if before else "",
                             _as_text(f, getattr(line, f.name))])
        return rows


class EditLock(models.Model):
    """One person edits an entry at a time. Opening the edit page takes the lock; the open page renews
    it every minute, Save or Cancel gives it back, and a closed tab lets it run out after LOCK_TTL.
    There is no login on the entry pages, so the holder is a browser (a random id in its session)."""
    LOCK_TTL = datetime.timedelta(minutes=5)

    entry_type = models.CharField(max_length=10)
    entry_id = models.PositiveIntegerField()
    holder = models.CharField(max_length=32)
    since = models.DateTimeField()
    expires_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["entry_type", "entry_id"], name="one_lock_per_entry")]

    @classmethod
    def take(cls, kind, pk, holder):
        """Take or renew the lock. Returns None when it is ours, else the other browser's lock.
        Each step is one UPDATE or INSERT, so two browsers can never both get it."""
        mine = cls.objects.filter(entry_type=kind, entry_id=pk)
        for _try in range(2):
            now = timezone.now()
            if mine.filter(holder=holder).update(expires_at=now + cls.LOCK_TTL):
                return None  # renewed
            if mine.filter(expires_at__lte=now).update(holder=holder, since=now, expires_at=now + cls.LOCK_TTL):
                return None  # the last holder's lock ran out
            try:
                with transaction.atomic():  # a savepoint, so a clash does not spoil an outer transaction
                    cls.objects.create(entry_type=kind, entry_id=pk, holder=holder, since=now, expires_at=now + cls.LOCK_TTL)
                return None
            except IntegrityError:
                other = mine.first()
                if other:
                    return other  # someone else holds it
                # released between our INSERT and this read: try once more
        return cls(entry_type=kind, entry_id=pk, holder="", since=timezone.now(), expires_at=timezone.now())  # busy

    @classmethod
    def release(cls, kind, pk, holder):
        cls.objects.filter(entry_type=kind, entry_id=pk, holder=holder).delete()

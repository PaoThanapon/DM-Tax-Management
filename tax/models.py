from decimal import Decimal

from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _

from .calc import calculate_import_tax, calculate_sale_tax, money


def money_field(verbose_name, **kw):
    return models.DecimalField(verbose_name, max_digits=14, decimal_places=2, **kw)


def rate_field(verbose_name, **kw):
    return models.DecimalField(
        verbose_name, max_digits=5, decimal_places=2, help_text=_("Percent, e.g. 7 = 7%"), **kw
    )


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


# Rates are histories: a change is a new row with an effective date, old rows stay.
# The rate for an entry is always the one in force on the entry's date.

class DutyRate(models.Model):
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
            raise ValidationError(_("No import duty rate is set for this product on %(date)s.") % {"date": date})
        return duty.rate


class VatRate(models.Model):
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
            raise ValidationError(_("No VAT rate is set for %(date)s.") % {"date": date})
        return vat.rate


class Entry(models.Model):
    """Fields shared by imports and sales.

    On every save the rates in force on the entry's date are looked up and stored with the
    entry, together with the computed amounts. A saved entry therefore never changes when
    settings change; if the entry itself is corrected, it gets the right rates for its date."""
    date = models.DateField(_("date"))
    invoice_no = models.CharField(_("invoice no."), max_length=50)
    product = models.ForeignKey(Product, on_delete=models.PROTECT, verbose_name=_("product"))
    quantity = models.PositiveIntegerField(_("quantity"), default=1)
    currency = models.CharField(_("currency"), max_length=3, choices=Currency.choices, default=Currency.THB)
    exchange_rate = models.DecimalField(
        _("exchange rate (THB per 1 KRW)"), max_digits=12, decimal_places=6, default=1,
        help_text=_("1 KRW = ? THB, e.g. 0.025. THB entries use 1."),
    )
    vat_rate = rate_field(_("VAT %"), editable=False)
    invoice_file = models.FileField(_("invoice file"), upload_to="invoices/%Y/%m/", blank=True)
    note = models.TextField(_("note"), blank=True)
    created_at = models.DateTimeField(_("recorded at"), auto_now_add=True)

    class Meta:
        abstract = True
        ordering = ["-date", "-id"]

    def clean(self):
        if self.currency == Currency.THB and self.exchange_rate != 1:
            raise ValidationError({"exchange_rate": _("Exchange rate must be 1 for THB.")})
        if self.exchange_rate is not None and self.exchange_rate <= 0:
            raise ValidationError({"exchange_rate": _("Exchange rate must be positive.")})
        if self.currency == Currency.KRW and self.exchange_rate is not None and self.exchange_rate >= 1:
            raise ValidationError({"exchange_rate": _(
                "1 KRW is worth less than 1 THB (about 0.025). Did you enter THB→KRW (e.g. 40) instead?"
            )})
        if self.date:
            try:
                self.lookup_rates()
            except ValidationError as e:
                raise ValidationError({"date": e.messages})

    def lookup_rates(self):
        self.vat_rate = VatRate.on(self.date)

    def prepare(self):
        """Rates for the entry's date + computed amounts. Used by save() and by preview."""
        self.lookup_rates()
        self.compute()

    def save(self, *args, **kwargs):
        self.prepare()
        super().save(*args, **kwargs)


class ImportEntry(Entry):
    supplier = models.CharField(_("supplier"), max_length=200, blank=True)
    fob = money_field(_("FOB (goods price)"))
    freight = money_field(_("freight"), default=0)
    insurance = money_field(_("insurance"), default=0)
    customs_doc = models.FileField(_("customs document"), upload_to="customs/%Y/%m/", blank=True)

    duty_rate = rate_field(_("import duty %"), editable=False)
    # Computed in THB, stored so reports and history never depend on today's settings.
    fob_thb = money_field(_("FOB (THB)"), editable=False)
    freight_thb = money_field(_("freight (THB)"), editable=False)
    insurance_thb = money_field(_("insurance (THB)"), editable=False)
    cif = money_field(_("CIF"), editable=False)
    duty = money_field(_("import duty"), editable=False)
    vat = money_field(_("import VAT"), editable=False)
    total_tax = money_field(_("total import tax"), editable=False)
    landed_cost = money_field(_("landed cost"), editable=False, help_text=_("CIF + duty: real cost (import VAT is reclaimable)"))
    total_paid = money_field(_("total paid at import"), editable=False, help_text=_("CIF + duty + import VAT: cash paid out"))

    class Meta(Entry.Meta):
        verbose_name = _("import entry")
        verbose_name_plural = _("import entries")

    def __str__(self):
        return f"{self.invoice_no} ({self.date})"

    @property
    def unit_landed_cost(self):
        return money(self.landed_cost / self.quantity)

    def lookup_rates(self):
        super().lookup_rates()
        if self.product_id:
            self.duty_rate = DutyRate.on(self.product_id, self.date)

    def compute(self):
        r = calculate_import_tax(
            self.fob, self.freight, self.insurance, self.duty_rate, self.vat_rate, self.exchange_rate
        )
        self.fob_thb, self.freight_thb, self.insurance_thb = r.fob, r.freight, r.insurance
        self.cif, self.duty, self.vat = r.cif, r.duty, r.vat
        self.total_tax, self.landed_cost, self.total_paid = r.total_tax, r.landed_cost, r.total_paid


class SaleEntry(Entry):
    class SaleType(models.TextChoices):
        DOMESTIC = "DOMESTIC", _("Domestic (Thailand)")
        EXPORT = "EXPORT", _("Export (South Korea) – VAT 0%")

    sale_type = models.CharField(_("sale type"), max_length=10, choices=SaleType.choices, default=SaleType.DOMESTIC)
    customer = models.CharField(_("customer"), max_length=200, blank=True)
    amount = money_field(_("amount"), help_text=_("Sale amount before VAT, in the chosen currency"))
    # Export declaration: the evidence for charging VAT 0%. Optional because it often arrives after the sale.
    customs_doc = models.FileField(_("customs document"), upload_to="customs/%Y/%m/", blank=True)

    amount_thb = money_field(_("amount (THB)"), editable=False)
    vat = money_field(_("VAT"), editable=False)
    total = money_field(_("total"), editable=False)

    class Meta(Entry.Meta):
        verbose_name = _("sale entry")
        verbose_name_plural = _("sale entries")

    def __str__(self):
        return f"{self.invoice_no} ({self.date})"

    @property
    def is_export(self):
        return self.sale_type == self.SaleType.EXPORT

    @property
    def missing_customs_doc(self):
        return self.is_export and not self.customs_doc

    @property
    def effective_vat_rate(self):
        """vat_rate keeps the domestic VAT of that date; exports are zero-rated."""
        return Decimal(0) if self.sale_type == self.SaleType.EXPORT else self.vat_rate

    def compute(self):
        if not self.is_export:
            self.customs_doc = ""  # only exports carry an export declaration
        r = calculate_sale_tax(
            self.amount, self.vat_rate, self.sale_type == self.SaleType.EXPORT, self.exchange_rate
        )
        self.amount_thb, self.vat, self.total = r.amount, r.vat, r.total


ENTRY_MODELS = {"import": ImportEntry, "sale": SaleEntry}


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
        meta = ENTRY_MODELS[self.entry_type]._meta
        out = []
        for name, old, new in self.changes:
            try:
                name = meta.get_field(name).verbose_name
            except FieldDoesNotExist:
                pass  # label stored by an older version
            out.append((name, old, new))
        return out

    @staticmethod
    def diff(old, new):
        """Fields whose value differs between two versions of the same entry."""
        skip = {"id", "created_at"}
        rows = []
        for f in new._meta.concrete_fields:
            if f.name in skip:
                continue
            if getattr(old, f.attname) == getattr(new, f.attname):  # Decimal("1") == Decimal("1.000000")
                continue
            rows.append([f.name, str(getattr(old, f.name)), str(getattr(new, f.name))])
        return rows

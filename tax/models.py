from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import models

from .calc import calculate_import_tax, calculate_sale_tax, money


def money_field(**kw):
    return models.DecimalField(max_digits=14, decimal_places=2, **kw)


def rate_field(**kw):
    return models.DecimalField(max_digits=5, decimal_places=2, help_text="Percent, e.g. 7 = 7%", **kw)


class Currency(models.TextChoices):
    THB = "THB", "THB (Baht)"
    KRW = "KRW", "KRW (Won)"


class Product(models.Model):
    sku = models.CharField(max_length=50, unique=True)
    name = models.CharField(max_length=200)
    duty_rate = rate_field(verbose_name="import duty %")

    class Meta:
        ordering = ["sku"]

    def __str__(self):
        return f"{self.sku} – {self.name}"


class VatRate(models.Model):
    """VAT history. Changing VAT = add a row with a new effective date; old rows stay."""
    rate = rate_field()
    effective_from = models.DateField(unique=True)

    class Meta:
        ordering = ["-effective_from"]

    def __str__(self):
        return f"{self.rate}% from {self.effective_from}"

    @classmethod
    def on(cls, date):
        vat = cls.objects.filter(effective_from__lte=date).first()
        if vat is None:
            raise ValidationError(f"No VAT rate is set for {date}.")
        return vat.rate


class Entry(models.Model):
    """Fields shared by imports and sales. Rates are copied in when the entry is created,
    so later changes to settings never alter a saved entry."""
    date = models.DateField()
    invoice_no = models.CharField(max_length=50)
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    quantity = models.PositiveIntegerField(default=1)
    currency = models.CharField(max_length=3, choices=Currency.choices, default=Currency.THB)
    exchange_rate = models.DecimalField(
        max_digits=12, decimal_places=6, default=1, verbose_name="exchange rate (THB per 1 KRW)",
        help_text="1 KRW = ? THB, e.g. 0.025. THB entries use 1."
    )
    vat_rate = rate_field(editable=False)
    invoice_file = models.FileField(upload_to="invoices/%Y/%m/", blank=True)
    note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True
        ordering = ["-date", "-id"]

    def clean(self):
        if self.currency == Currency.THB and self.exchange_rate != 1:
            raise ValidationError({"exchange_rate": "Exchange rate must be 1 for THB."})
        if self.exchange_rate is not None and self.exchange_rate <= 0:
            raise ValidationError({"exchange_rate": "Exchange rate must be positive."})
        if self.currency == Currency.KRW and self.exchange_rate is not None and self.exchange_rate >= 1:
            raise ValidationError({"exchange_rate":
                "1 KRW is worth less than 1 THB (about 0.025). Did you enter THB→KRW (e.g. 40) instead?"})
        if self.date and self._state.adding:
            try:
                VatRate.on(self.date)
            except ValidationError as e:
                raise ValidationError({"date": e.messages})

    def snapshot_rates(self):
        self.vat_rate = VatRate.on(self.date)

    def prepare(self):
        """Fill rates (new entries only) and computed amounts. Used by save() and by preview."""
        if self._state.adding:
            self.snapshot_rates()
        self.compute()

    def save(self, *args, **kwargs):
        self.prepare()
        super().save(*args, **kwargs)


class ImportEntry(Entry):
    supplier = models.CharField(max_length=200, blank=True)
    fob = money_field(verbose_name="FOB (goods price)")
    freight = money_field(default=0)
    insurance = money_field(default=0)
    customs_doc = models.FileField(upload_to="customs/%Y/%m/", blank=True, verbose_name="customs document")

    duty_rate = rate_field(editable=False)
    # Computed in THB, stored so reports and history never depend on today's settings.
    fob_thb = money_field(editable=False)
    freight_thb = money_field(editable=False)
    insurance_thb = money_field(editable=False)
    cif = money_field(editable=False)
    duty = money_field(editable=False)
    vat = money_field(editable=False)
    total_tax = money_field(editable=False)
    landed_cost = money_field(editable=False, help_text="CIF + duty: real cost (import VAT is reclaimable)")
    total_paid = money_field(editable=False, help_text="CIF + duty + import VAT: cash paid out")

    class Meta(Entry.Meta):
        verbose_name_plural = "import entries"

    def __str__(self):
        return f"Import {self.invoice_no} ({self.date})"

    @property
    def unit_landed_cost(self):
        return money(self.landed_cost / self.quantity)

    def snapshot_rates(self):
        super().snapshot_rates()
        self.duty_rate = self.product.duty_rate

    def compute(self):
        r = calculate_import_tax(
            self.fob, self.freight, self.insurance, self.duty_rate, self.vat_rate, self.exchange_rate
        )
        self.fob_thb, self.freight_thb, self.insurance_thb = r.fob, r.freight, r.insurance
        self.cif, self.duty, self.vat = r.cif, r.duty, r.vat
        self.total_tax, self.landed_cost, self.total_paid = r.total_tax, r.landed_cost, r.total_paid


class SaleEntry(Entry):
    class SaleType(models.TextChoices):
        DOMESTIC = "DOMESTIC", "Domestic (Thailand)"
        EXPORT = "EXPORT", "Export (South Korea) – VAT 0%"

    sale_type = models.CharField(max_length=10, choices=SaleType.choices, default=SaleType.DOMESTIC)
    customer = models.CharField(max_length=200, blank=True)
    amount = money_field(help_text="Sale amount before VAT, in the chosen currency")

    amount_thb = money_field(editable=False)
    vat = money_field(editable=False)
    total = money_field(editable=False)

    class Meta(Entry.Meta):
        verbose_name_plural = "sale entries"

    def __str__(self):
        return f"Sale {self.invoice_no} ({self.date})"

    @property
    def effective_vat_rate(self):
        """vat_rate keeps the domestic VAT of that date; exports are zero-rated."""
        return Decimal(0) if self.sale_type == self.SaleType.EXPORT else self.vat_rate

    def compute(self):
        r = calculate_sale_tax(
            self.amount, self.vat_rate, self.sale_type == self.SaleType.EXPORT, self.exchange_rate
        )
        self.amount_thb, self.vat, self.total = r.amount, r.vat, r.total

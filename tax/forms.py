import re
from decimal import Decimal, InvalidOperation

from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from .models import ImportEntry, SaleEntry


class EntryForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            css = "form-select" if isinstance(field.widget, forms.Select) else "form-control"
            field.widget.attrs.setdefault("class", css)


class MoneyInput(forms.TextInput):
    """Text box (a number box cannot show commas) that shows 1,234,567.50, or 1,200 when whole."""

    def __init__(self, whole=False):
        super().__init__(attrs={"inputmode": "numeric" if whole else "decimal", "data-money": "whole" if whole else ""})

    def format_value(self, value):
        try:
            return f"{Decimal(str(value).replace(',', '')):,}"
        except InvalidOperation:
            return super().format_value(value)  # blank, or the invalid text the user typed


THAI_DIGITS = str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789")
PLAIN_NUMBER = re.compile(r"(\d{1,3}(,\d{3})+|\d+)(\.\d*)?|\.\d+")  # commas only as thousands separators


def plain_number(field, value):
    """'1,234.50' or '๑,๒๓๔' -> '1234.50'. Only digits, thousands commas and one point are a number
    here: '1e3' or '1_000' would be read as 1000 by Python and '1,50' as 150, so they are refused."""
    if not isinstance(value, str):
        return value
    value = value.strip().translate(THAI_DIGITS)
    if value and not PLAIN_NUMBER.fullmatch(value):
        raise ValidationError(field.error_messages["invalid"], code="invalid")
    return value.replace(",", "")


class MoneyField(forms.DecimalField):
    """Accepts 1,000.50 as well as 1000.50."""
    widget = MoneyInput
    money = True  # the form template adds the currency tag

    def to_python(self, value):
        return super().to_python(plain_number(self, value))


class CountField(forms.IntegerField):
    """Quantity: accepts 1,200 as well as 1200."""

    def __init__(self, **kwargs):
        kwargs["widget"] = MoneyInput(whole=True)
        super().__init__(**kwargs)

    def to_python(self, value):
        return super().to_python(plain_number(self, value))


SAME_CURRENCY = _("FOB, freight and insurance use the same currency and rate; all three are converted to THB.")
DATE = forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
NOTE = forms.Textarea(attrs={"rows": 2})


class ImportEntryForm(EntryForm):
    class Meta:
        model = ImportEntry
        fields = [
            "date", "invoice_no", "supplier", "product", "quantity", "currency", "exchange_rate",
            "fob", "freight", "insurance", "invoice_file", "customs_doc", "note",
        ]
        widgets = {"date": DATE, "note": NOTE}
        field_classes = {"quantity": CountField, "fob": MoneyField, "freight": MoneyField, "insurance": MoneyField}
        help_texts = {"fob": SAME_CURRENCY}


class SaleEntryForm(EntryForm):
    class Meta:
        model = SaleEntry
        fields = [
            # invoice_no is not here: SaleEntry.save() assigns K-INV-xxxxx
            "date", "sale_type", "customer", "product", "quantity",
            "currency", "exchange_rate", "amount", "invoice_file", "customs_doc", "note",
        ]
        widgets = {"date": DATE, "note": NOTE}
        field_classes = {"quantity": CountField, "amount": MoneyField}


class EditMixin(forms.Form):
    reason = forms.CharField(
        label=_("Reason for this change"), widget=forms.Textarea(attrs={"rows": 2, "class": "form-control"}),
        help_text=_("Required. Kept in the entry's change history."),
    )


class ImportEditForm(ImportEntryForm, EditMixin):
    pass


class SaleEditForm(SaleEntryForm, EditMixin):
    pass

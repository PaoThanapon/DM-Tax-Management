import re
from decimal import Decimal, InvalidOperation

from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from .models import ImportDetail, ImportHead, SaleDetail, SaleHead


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


DATE = forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
NOTE = forms.Textarea(attrs={"rows": 2})


class ImportHeadForm(EntryForm):
    class Meta:
        model = ImportHead
        fields = ["date", "invoice_no", "supplier", "currency", "exchange_rate", "freight", "insurance",
                  "invoice_file", "customs_doc", "note"]
        widgets = {"date": DATE, "note": NOTE}
        field_classes = {"freight": MoneyField, "insurance": MoneyField}


class SaleHeadForm(EntryForm):
    class Meta:
        model = SaleHead
        # invoice_no is not here: SaleHead.save() assigns K-INV-xxxxx
        fields = ["date", "sale_type", "customer", "currency", "exchange_rate", "invoice_file", "customs_doc", "note"]
        widgets = {"date": DATE, "note": NOTE}


class EditMixin(forms.Form):
    reason = forms.CharField(
        label=_("Reason for this change"), widget=forms.Textarea(attrs={"rows": 2, "class": "form-control"}),
        help_text=_("Required. Kept in the entry's change history."),
    )


class ImportEditForm(ImportHeadForm, EditMixin):
    pass


class SaleEditForm(SaleHeadForm, EditMixin):
    pass


class LineForm(EntryForm):
    """One product line. A line left as the page shows it (nothing typed) is skipped, not an error."""


class ImportLineForm(LineForm):
    class Meta:
        model = ImportDetail
        fields = ["product", "quantity", "fob"]
        field_classes = {"quantity": CountField, "fob": MoneyField}


class SaleLineForm(LineForm):
    class Meta:
        model = SaleDetail
        fields = ["product", "quantity", "amount"]
        field_classes = {"quantity": CountField, "amount": MoneyField}


class LineFormSet(forms.BaseInlineFormSet):
    default_error_messages = {
        "too_few_forms": _("Add at least one product."),
        "too_many_forms": _("At most %(num)d products per invoice."),
    }

    def lines(self):
        """The lines to keep, in the order shown: not removed, and not a blank row."""
        return [f for f in self.forms if f not in self.deleted_forms and (f.instance.pk or f.has_changed())]


MAX_LINES = 100


def line_formset(kind):
    head, line, form = {"import": (ImportHead, ImportDetail, ImportLineForm),
                        "sale": (SaleHead, SaleDetail, SaleLineForm)}[kind]
    return forms.inlineformset_factory(
        head, line, form=form, formset=LineFormSet, extra=0, min_num=1, validate_min=True,
        max_num=MAX_LINES, validate_max=True, can_delete=True,
    )

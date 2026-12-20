import re
from decimal import Decimal, InvalidOperation

from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from .models import ImportDetail, ImportHead, SaleDetail, SaleHead


class EntryForm(forms.ModelForm):
    def _update_errors(self, errors):
        """Model checks run on the instance, where a field that failed here still has its default:
        drop their message for that field, so "abc" shows one error, not a second, misleading one."""
        if hasattr(errors, "error_dict"):
            for name in list(errors.error_dict):
                if name in self.errors:
                    del errors.error_dict[name]
            if not errors.error_dict:
                return
        super()._update_errors(errors)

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
        if isinstance(value, str):  # typed text: commas added only to a valid number, never re-read
            text = value.strip().translate(THAI_DIGITS)
            if not PLAIN_NUMBER.fullmatch(text):
                return super().format_value(value)  # blank, or refused text shown as typed ("12,34")
            value = text.replace(",", "")
        try:
            return f"{Decimal(str(value)):,}"
        except InvalidOperation:
            return super().format_value(value)


THAI_DIGITS = str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789")
# Commas only as thousands separators. A minus sign parses, so "-5" gets the "at least 0" message.
PLAIN_NUMBER = re.compile(r"-?(?:(\d{1,3}(,\d{3})+|\d+)(\.\d*)?|\.\d+)")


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

    def full_clean(self):
        super().full_clean()
        if self.is_bound and not self.management_form.is_valid():
            # Django reports this and then replaces it with "too few"; say what really happened.
            self._non_form_errors = self.error_class(
                [_("The product rows were not sent. Please reload the page.")], error_class="nonform",
                renderer=self.renderer)

    def clean(self):
        """The rows must be this invoice's saved lines, each once, plus new rows: a row sent with
        an unknown id, or a saved line left out, would save totals that no longer match the lines."""
        super().clean()
        if any(self.errors):
            return
        initial = self.forms[:self.initial_form_count()]
        sent = [f.instance.pk for f in initial]
        saved = list(self.instance.lines.values_list("pk", flat=True)) if self.instance.pk else []
        if None in sent or len(sent) != len(set(sent)) or sorted(sent) != sorted(saved):
            raise forms.ValidationError(
                _("The products of this invoice changed meanwhile. Reload the page and try again."))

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

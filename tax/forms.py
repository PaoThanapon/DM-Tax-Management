from django import forms
from django.utils.translation import gettext_lazy as _

from .models import ImportEntry, SaleEntry


class EntryForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            css = "form-select" if isinstance(field.widget, forms.Select) else "form-control"
            field.widget.attrs.setdefault("class", css)


DATE = forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
NOTE = forms.Textarea(attrs={"rows": 2})
QTY = forms.NumberInput(attrs={"min": 1})


class ImportEntryForm(EntryForm):
    class Meta:
        model = ImportEntry
        fields = [
            "date", "invoice_no", "supplier", "product", "quantity", "currency", "exchange_rate",
            "fob", "freight", "insurance", "invoice_file", "customs_doc", "note",
        ]
        widgets = {"date": DATE, "note": NOTE, "quantity": QTY}


class SaleEntryForm(EntryForm):
    class Meta:
        model = SaleEntry
        fields = [
            # invoice_no is not here: SaleEntry.save() assigns K-INV-xxxxx
            "date", "sale_type", "customer", "product", "quantity",
            "currency", "exchange_rate", "amount", "invoice_file", "customs_doc", "note",
        ]
        widgets = {"date": DATE, "note": NOTE, "quantity": QTY}


class EditMixin(forms.Form):
    reason = forms.CharField(
        label=_("Reason for this change"), widget=forms.Textarea(attrs={"rows": 2, "class": "form-control"}),
        help_text=_("Required. Kept in the entry's change history."),
    )


class ImportEditForm(ImportEntryForm, EditMixin):
    pass


class SaleEditForm(SaleEntryForm, EditMixin):
    pass

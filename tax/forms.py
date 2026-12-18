from django import forms

from .models import ImportEntry, SaleEntry


class EntryForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            css = "form-select" if isinstance(field.widget, forms.Select) else "form-control"
            field.widget.attrs.setdefault("class", css)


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


class SaleEntryForm(EntryForm):
    class Meta:
        model = SaleEntry
        fields = [
            "date", "invoice_no", "sale_type", "customer", "product", "quantity",
            "currency", "exchange_rate", "amount", "invoice_file", "note",
        ]
        widgets = {"date": DATE, "note": NOTE}

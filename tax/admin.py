from django.contrib import admin

from .models import ImportEntry, Product, SaleEntry, VatRate

admin.site.site_header = "K-POP Tax Management – Settings"


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ["sku", "name", "duty_rate"]
    list_editable = ["duty_rate"]
    search_fields = ["sku", "name"]


@admin.register(VatRate)
class VatRateAdmin(admin.ModelAdmin):
    list_display = ["rate", "effective_from"]


class EntryAdmin(admin.ModelAdmin):
    date_hierarchy = "date"
    list_filter = ["currency"]
    search_fields = ["invoice_no", "product__name", "product__sku"]


@admin.register(ImportEntry)
class ImportEntryAdmin(EntryAdmin):
    list_display = ["date", "invoice_no", "product", "currency", "cif", "duty", "vat", "total_tax", "landed_cost", "total_paid"]
    readonly_fields = [
        "duty_rate", "vat_rate", "fob_thb", "freight_thb", "insurance_thb",
        "cif", "duty", "vat", "total_tax", "landed_cost", "total_paid",
    ]


@admin.register(SaleEntry)
class SaleEntryAdmin(EntryAdmin):
    list_display = ["date", "invoice_no", "sale_type", "product", "currency", "amount_thb", "vat", "total"]
    list_filter = ["sale_type", "currency"]
    readonly_fields = ["vat_rate", "amount_thb", "vat", "total"]

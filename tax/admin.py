from django.contrib import admin
from django.utils.translation import gettext_lazy as _

from .models import DutyRate, EntryChange, ImportEntry, Product, SaleEntry, VatRate

admin.site.site_header = _("K-POP Tax Management – Settings")


class DutyRateInline(admin.TabularInline):
    model = DutyRate
    extra = 1
    verbose_name_plural = _("Import duty history (to change the rate, add a row with the date it takes effect)")


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ["sku", "name", "current_duty_rate"]
    search_fields = ["sku", "name"]
    inlines = [DutyRateInline]

    @admin.display(description=_("current import duty %"))
    def current_duty_rate(self, obj):
        latest = obj.duty_rates.first()
        return latest.rate if latest else "-"


@admin.register(VatRate)
class VatRateAdmin(admin.ModelAdmin):
    list_display = ["rate", "effective_from"]


class ReadOnlyAdmin(admin.ModelAdmin):
    """Entries are viewed here but created and edited in the app, where every edit
    needs a reason and is written to the change history."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class EntryAdmin(ReadOnlyAdmin):
    date_hierarchy = "date"
    list_filter = ["currency"]
    search_fields = ["invoice_no", "product__name", "product__sku"]


@admin.register(ImportEntry)
class ImportEntryAdmin(EntryAdmin):
    list_display = ["date", "invoice_no", "product", "currency", "cif", "duty", "vat", "total_tax", "landed_cost", "total_paid"]


@admin.register(SaleEntry)
class SaleEntryAdmin(EntryAdmin):
    list_display = ["date", "invoice_no", "sale_type", "product", "currency", "amount_thb", "vat", "total"]
    list_filter = ["sale_type", "currency"]


@admin.register(EntryChange)
class EntryChangeAdmin(ReadOnlyAdmin):
    list_display = ["changed_at", "kind", "entry_id", "reason"]
    list_filter = ["kind"]

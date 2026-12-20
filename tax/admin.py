from django import forms
from django.utils import timezone
from django.contrib import admin
from django.db import models
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.models import Group, User
from django.utils.translation import gettext_lazy as _, gettext_noop, ngettext

from .models import (Customer, DutyRate, EntryChange, ExchangeRate, ImportDetail, ImportHead, Product, SaleDetail,
                     SaleHead, Supplier, VatRate)

admin.site.site_header = _("Tax Management – Settings")
admin.site.site_title = "Tax"
admin.site.site_url = None  # replaced by the "Back to the app" link in templates/admin/base_site.html


class SettingsAdmin(admin.ModelAdmin):
    """Every Settings form: Save and Save and add another; no "Save and continue editing"."""

    def render_change_form(self, request, context, *args, **kwargs):
        context["show_save_and_continue"] = False
        return super().render_change_form(request, context, *args, **kwargs)


# Groups and per-user permissions are not used yet (no roles in the app): hide them until they are.
admin.site.unregister(Group)
admin.site.unregister(User)


@admin.register(User)
class SettingsUserAdmin(SettingsAdmin, UserAdmin):
    list_filter = ["is_staff", "is_superuser", "is_active"]
    fieldsets = [
        (None, {"fields": ["username", "password"]}),
        (_("Personal info"), {"fields": ["first_name", "last_name", "email"]}),
        (_("Permissions"), {"fields": ["is_active", "is_staff", "is_superuser"]}),
        (_("Important dates"), {"fields": ["last_login", "date_joined"]}),
    ]


# Rate rows that saved invoices fall under cannot be changed (RateRow.clean) or deleted (below).

@admin.display(description=_("used by"))
def in_use(row):
    n = row.entry_count()
    return ngettext("%(n)d invoice (locked)", "%(n)d invoices (locked)", n) % {"n": n} if n else "–"


class DutyRateFormSet(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        for form in self.deleted_forms:
            n = form.instance.entry_count()
            if n:
                raise forms.ValidationError(ngettext(
                    "The %(rate)s%% row from %(date)s cannot be deleted: %(n)d saved invoice uses it.",
                    "The %(rate)s%% row from %(date)s cannot be deleted: %(n)d saved invoices use it.", n)
                    % {"rate": form.instance.rate, "date": form.instance.effective_from, "n": n})


class DutyRateInline(admin.TabularInline):
    model = DutyRate
    formset = DutyRateFormSet
    extra = 1
    fields = ["rate", "effective_from", in_use]
    readonly_fields = [in_use]
    verbose_name_plural = _("Import duty history (to change the rate, add a row with the date it takes effect; rows that saved invoices use are locked)")


@admin.register(Product)
class ProductAdmin(SettingsAdmin):
    list_display = ["sku", "name", "current_duty_rate"]
    search_fields = ["sku", "name"]
    inlines = [DutyRateInline]

    def get_queryset(self, request):
        # The rates in force today, newest first, fetched for all listed products in one query.
        return super().get_queryset(request).prefetch_related(models.Prefetch(
            "duty_rates", DutyRate.objects.filter(effective_from__lte=timezone.localdate()), to_attr="past_rates"))

    @admin.display(description=_("current import duty %"))
    def current_duty_rate(self, obj):
        return obj.past_rates[0].rate if obj.past_rates else "-"  # not a future row


@admin.register(VatRate)
class VatRateAdmin(SettingsAdmin):
    list_display = ["rate", "effective_from", in_use]
    readonly_fields = [in_use]

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj) and not (obj and obj.entry_count())

    def get_deleted_objects(self, objs, request):
        # Rows that saved invoices use are listed as protected, so the delete (also the bulk action) is refused.
        deleted, counts, perms, protected = super().get_deleted_objects(objs, request)
        used = [f"{row} – {in_use(row)}" for row in objs if row.entry_count()]
        return deleted, counts, perms, list(protected) + used


@admin.register(ExchangeRate)
class ExchangeRateAdmin(SettingsAdmin):
    list_display = ["currency", "effective_from", "import_rate", "export_rate"]
    list_filter = ["currency"]
    date_hierarchy = "effective_from"


class ReadOnlyAdmin(SettingsAdmin):
    """Entries are viewed here but created and edited in the app, where every edit
    needs a reason and is written to the change history."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Supplier, Customer)
class PartyAdmin(SettingsAdmin):
    """A supplier or customer that is used by an entry cannot be deleted (PROTECT); rename it instead."""
    list_display = ["name"]
    search_fields = ["name"]


class LineInline(admin.TabularInline):
    """An invoice's product lines, shown on its (read-only) page."""
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class ImportLineInline(LineInline):
    model = ImportDetail
    fields = readonly_fields = ["product", "quantity", "fob", "duty_rate", "fob_thb", "freight_thb", "insurance_thb", "cif", "duty", "vat", "landed_cost"]


class SaleLineInline(LineInline):
    model = SaleDetail
    fields = readonly_fields = ["product", "quantity", "amount", "amount_thb"]


class EntryAdmin(ReadOnlyAdmin):
    date_hierarchy = "date"
    list_filter = ["currency", ("voided_at", admin.EmptyFieldListFilter)]
    search_fields = ["invoice_no", "lines__product__name", "lines__product__sku"]

    @admin.display(description=_("products"))
    def products(self, obj):
        return ", ".join(line.product.sku for line in obj.lines.all())

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("lines__product")


@admin.register(ImportHead)
class ImportHeadAdmin(EntryAdmin):
    search_fields = EntryAdmin.search_fields + ["supplier__name"]
    list_display = ["date", "invoice_no", "supplier", "products", "currency", "cif", "duty", "vat", "total_tax", "landed_cost", "total_paid", "voided_at"]
    inlines = [ImportLineInline]


@admin.register(SaleHead)
class SaleHeadAdmin(EntryAdmin):
    search_fields = EntryAdmin.search_fields + ["customer__name"]
    list_display = ["date", "invoice_no", "sale_type", "customer", "products", "currency", "amount_thb", "vat", "total", "voided_at"]
    inlines = [SaleLineInline]
    list_filter = ["sale_type", "currency", ("voided_at", admin.EmptyFieldListFilter)]


@admin.register(EntryChange)
class EntryChangeAdmin(ReadOnlyAdmin):
    list_display = ["changed_at", "entry_type", "entry_id", "reason"]
    list_filter = ["entry_type"]


# Wording of Django's own admin/auth labels. Listed here so makemessages keeps them in our
# locale file, whose translations take priority over Django's (e.g. Thai "None available").
_DJANGO_LABELS = [
    gettext_noop("Site administration"), gettext_noop("Recent actions"), gettext_noop("My actions"),
    gettext_noop("None available"), gettext_noop("View"), gettext_noop("Add"), gettext_noop("Change"),
    gettext_noop("Authentication and Authorization"),
    gettext_noop("user"), gettext_noop("users"), gettext_noop("group"), gettext_noop("groups"),
]

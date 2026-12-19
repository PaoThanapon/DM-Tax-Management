"""Suppliers and customers become tables picked from a dropdown. Each distinct name already
typed on an entry becomes one row (names differing only in case or spaces are merged)."""
import django.db.models.deletion
import django.db.models.functions.text
from django.db import migrations, models


def to_rows(apps, schema_editor):
    for model, field, party in [("ImportEntry", "supplier", "Supplier"), ("SaleEntry", "customer", "Customer")]:
        Entry, Party = apps.get_model("tax", model), apps.get_model("tax", party)
        rows, invoices = {}, set()
        for e in Entry.objects.order_by("pk"):  # the first spelling typed names the row
            name = " ".join(getattr(e, field).split())
            if not name:
                if field == "customer":
                    continue  # a sale with no customer stays without one
                name = "-"  # an import must have a supplier
            row = rows.get(name.lower())
            if row is None:
                row = rows[name.lower()] = Party.objects.create(name=name)
            setattr(e, f"{field}_ref", row)
            update = [f"{field}_ref"]
            if field == "supplier":
                # "Seoul Music" and "Seoul  Music" could each have an INV-1; merged into one supplier,
                # the later one is renamed INV-1 (2) so the new one-invoice-per-supplier rule holds.
                base, n = e.invoice_no, 1
                while (row.pk, e.invoice_no.lower()) in invoices:
                    n += 1
                    e.invoice_no = f"{base[:45]} ({n})"
                invoices.add((row.pk, e.invoice_no.lower()))
                update.append("invoice_no")
            e.save(update_fields=update)


def party(name, verbose, plural):
    return migrations.CreateModel(
        name=name,
        fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("name", models.CharField(max_length=200, verbose_name="name")),
        ],
        options={
            "verbose_name": verbose, "verbose_name_plural": plural,
            "ordering": [django.db.models.functions.text.Lower("name")], "abstract": False,
            "constraints": [models.UniqueConstraint(
                django.db.models.functions.text.Lower("name"), name=f"one_{name.lower()}_per_name",
                violation_error_message="This name already exists.")],
        },
    )


class Migration(migrations.Migration):
    dependencies = [("tax", "0013_customs_doc_labels")]

    operations = [
        party("Supplier", "supplier", "suppliers"),
        party("Customer", "customer", "customers"),
        migrations.AddField("importentry", "supplier_ref", models.ForeignKey(
            null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="tax.supplier")),
        migrations.AddField("saleentry", "customer_ref", models.ForeignKey(
            null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="tax.customer")),
        migrations.RunPython(to_rows, migrations.RunPython.noop),
        migrations.RemoveConstraint("importentry", "one_invoice_no_per_supplier"),
        migrations.RemoveField("importentry", "supplier"),
        migrations.RemoveField("saleentry", "customer"),
        migrations.RenameField("importentry", "supplier_ref", "supplier"),
        migrations.RenameField("saleentry", "customer_ref", "customer"),
        migrations.AlterField("importentry", "supplier", models.ForeignKey(
            on_delete=django.db.models.deletion.PROTECT, related_name="imports", to="tax.supplier",
            verbose_name="supplier")),
        migrations.AlterField("saleentry", "customer", models.ForeignKey(
            blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="sales",
            to="tax.customer", verbose_name="customer")),
        migrations.AddConstraint("importentry", models.UniqueConstraint(
            models.F("supplier"), django.db.models.functions.text.Lower("invoice_no"),
            name="one_invoice_no_per_supplier",
            violation_error_message="This supplier already has an import with this invoice no.")),
    ]

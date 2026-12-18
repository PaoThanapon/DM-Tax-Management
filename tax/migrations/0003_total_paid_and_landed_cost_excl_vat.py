from django.db import migrations, models


def recompute(apps, schema_editor):
    # Derived from amounts already stored on each entry: no rates are re-read.
    for e in apps.get_model("tax", "ImportEntry").objects.all():
        e.landed_cost = e.cif + e.duty
        e.total_paid = e.cif + e.total_tax
        e.save(update_fields=["landed_cost", "total_paid"])


class Migration(migrations.Migration):
    dependencies = [("tax", "0002_default_vat_rate")]
    operations = [
        migrations.AddField(
            model_name="importentry",
            name="total_paid",
            field=models.DecimalField(decimal_places=2, default=0, editable=False, max_digits=14,
                                      help_text="CIF + duty + import VAT: cash paid out"),
            preserve_default=False,
        ),
        migrations.AlterField(
            model_name="importentry",
            name="landed_cost",
            field=models.DecimalField(decimal_places=2, editable=False, max_digits=14,
                                      help_text="CIF + duty: real cost (import VAT is reclaimable)"),
        ),
        migrations.RunPython(recompute, migrations.RunPython.noop),
    ]

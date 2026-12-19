from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("tax", "0007_sale_customs_doc"),
    ]

    # Index first, so the migration also reverses cleanly.
    operations = [
        migrations.RemoveIndex(model_name="entrychange", name="tax_entrych_kind_f6bc93_idx"),
        migrations.RenameField(model_name="entrychange", old_name="kind", new_name="entry_type"),
        migrations.AlterField(
            model_name="entrychange",
            name="entry_type",
            field=models.CharField(max_length=10, verbose_name="entry type"),
        ),
        migrations.AddIndex(
            model_name="entrychange",
            index=models.Index(fields=["entry_type", "entry_id"], name="tax_entrych_entry_t_885015_idx"),
        ),
    ]

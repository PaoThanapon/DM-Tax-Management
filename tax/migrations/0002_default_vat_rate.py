import datetime

from django.db import migrations


def add_default_vat(apps, schema_editor):
    # Thai VAT 7%, so a fresh database can record entries immediately.
    apps.get_model("tax", "VatRate").objects.get_or_create(
        effective_from=datetime.date(2000, 1, 1), defaults={"rate": 7}
    )


class Migration(migrations.Migration):
    dependencies = [("tax", "0001_initial")]
    operations = [migrations.RunPython(add_default_vat, migrations.RunPython.noop)]

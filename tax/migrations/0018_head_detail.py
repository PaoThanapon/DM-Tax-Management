"""Invoices with several products: ImportEntry / SaleEntry become ImportHead / SaleHead (tables
tax_import_head / tax_sale_head) and their product, quantity and amount move to the new Detail lines
(tax_import_detail / tax_sale_detail). Every existing entry becomes a head with one line holding
what it had, so no amount changes."""
import django.core.validators
import django.db.models.deletion
from decimal import Decimal
from django.db import migrations, models

MONEY = dict(decimal_places=2, max_digits=14)
COMPUTED = dict(decimal_places=2, editable=False, max_digits=18)
RATE = dict(decimal_places=2, editable=False, max_digits=5, help_text="Percent, e.g. 7 = 7%",
            validators=[django.core.validators.MinValueValidator(0), django.core.validators.MaxValueValidator(100)])
QTY = dict(default=1, validators=[django.core.validators.MinValueValidator(1),
                                  django.core.validators.MaxValueValidator(2147483647)])


def to_lines(apps, schema_editor):
    ImportHead, ImportDetail = apps.get_model("tax", "ImportHead"), apps.get_model("tax", "ImportDetail")
    SaleHead, SaleDetail = apps.get_model("tax", "SaleHead"), apps.get_model("tax", "SaleDetail")
    ImportDetail.objects.bulk_create(ImportDetail(
        head=h, product_id=h.product_id, quantity=h.quantity, fob=h.fob, duty_rate=h.duty_rate,
        fob_thb=h.fob_thb, freight_thb=h.freight_thb, insurance_thb=h.insurance_thb, cif=h.cif,
        duty=h.duty, vat=h.vat, landed_cost=h.landed_cost,
    ) for h in ImportHead.objects.order_by("id"))
    SaleDetail.objects.bulk_create(SaleDetail(
        head=h, product_id=h.product_id, quantity=h.quantity, amount=h.amount, amount_thb=h.amount_thb,
    ) for h in SaleHead.objects.order_by("id"))


def to_flat(apps, schema_editor):
    """Back to one product per entry: the first line's (only possible while no invoice has two)."""
    for head_name, fields in (("ImportHead", ("product_id", "quantity", "fob", "duty_rate")),
                              ("SaleHead", ("product_id", "quantity", "amount"))):
        for h in apps.get_model("tax", head_name).objects.all():
            lines = list(h.lines.order_by("id"))
            if len(lines) > 1:
                raise RuntimeError(f"{head_name} {h.invoice_no} has {len(lines)} products; cannot go back to one.")
            for f in fields:
                setattr(h, f, getattr(lines[0], f))
            h.save()


class Migration(migrations.Migration):

    dependencies = [
        ("tax", "0017_entry_version_and_form_token"),
    ]

    operations = [
        migrations.RenameModel("ImportEntry", "ImportHead"),
        migrations.RenameModel("SaleEntry", "SaleHead"),
        migrations.AlterModelTable("importhead", "tax_import_head"),
        migrations.AlterModelTable("salehead", "tax_sale_head"),
        migrations.CreateModel(
            name="ImportDetail",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("quantity", models.PositiveIntegerField(verbose_name="quantity", **QTY)),
                ("fob", models.DecimalField(validators=[django.core.validators.MinValueValidator(Decimal("0.01"))],
                                            verbose_name="FOB (goods price)", **MONEY)),
                ("duty_rate", models.DecimalField(verbose_name="import duty %", **RATE)),
                ("fob_thb", models.DecimalField(verbose_name="FOB (THB)", **COMPUTED)),
                ("freight_thb", models.DecimalField(verbose_name="freight (THB)", **COMPUTED)),
                ("insurance_thb", models.DecimalField(verbose_name="insurance (THB)", **COMPUTED)),
                ("cif", models.DecimalField(verbose_name="CIF", **COMPUTED)),
                ("duty", models.DecimalField(verbose_name="import duty", **COMPUTED)),
                ("vat", models.DecimalField(verbose_name="import VAT", **COMPUTED)),
                ("landed_cost", models.DecimalField(verbose_name="landed cost", **COMPUTED)),
                ("head", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="lines",
                                           to="tax.importhead", verbose_name="import")),
                ("product", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="tax.product",
                                              verbose_name="product")),
            ],
            options={"verbose_name": "import line", "verbose_name_plural": "import lines",
                     "db_table": "tax_import_detail", "ordering": ["id"], "abstract": False},
        ),
        migrations.CreateModel(
            name="SaleDetail",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("quantity", models.PositiveIntegerField(verbose_name="quantity", **QTY)),
                ("amount", models.DecimalField(help_text="Before VAT, in the invoice currency",
                                               validators=[django.core.validators.MinValueValidator(Decimal("0.01"))],
                                               verbose_name="amount", **MONEY)),
                ("amount_thb", models.DecimalField(verbose_name="amount (THB)", **COMPUTED)),
                ("head", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="lines",
                                           to="tax.salehead", verbose_name="sale")),
                ("product", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="tax.product",
                                              verbose_name="product")),
            ],
            options={"verbose_name": "sale line", "verbose_name_plural": "sale lines",
                     "db_table": "tax_sale_detail", "ordering": ["id"], "abstract": False},
        ),
        migrations.RunPython(to_lines, to_flat),
        migrations.RemoveField("importhead", "product"),
        migrations.RemoveField("importhead", "quantity"),
        migrations.RemoveField("importhead", "fob"),
        migrations.RemoveField("importhead", "duty_rate"),
        migrations.RemoveField("salehead", "product"),
        migrations.RemoveField("salehead", "quantity"),
        migrations.RemoveField("salehead", "amount"),
        migrations.AlterModelOptions("importhead", options={
            "ordering": ["-date", "-id"], "verbose_name": "import", "verbose_name_plural": "imports"}),
        migrations.AlterModelOptions("salehead", options={
            "ordering": ["-date", "-id"], "verbose_name": "sale", "verbose_name_plural": "sales"}),
        migrations.AlterField("importhead", "freight", models.DecimalField(
            default=0, help_text="For the whole shipment: shared over the products by their FOB.",
            validators=[django.core.validators.MinValueValidator(0)], verbose_name="freight", **MONEY)),
        migrations.AlterField("importhead", "insurance", models.DecimalField(
            default=0, help_text="For the whole shipment: shared over the products by their FOB.",
            validators=[django.core.validators.MinValueValidator(0)], verbose_name="insurance", **MONEY)),
    ]

import datetime

import django.db.models.deletion
from django.db import migrations, models


def copy_duty_rates(apps, schema_editor):
    # Each product's single duty rate becomes the first row of its history.
    DutyRate = apps.get_model("tax", "DutyRate")
    for p in apps.get_model("tax", "Product").objects.all():
        DutyRate.objects.create(product=p, rate=p.duty_rate, effective_from=datetime.date(2000, 1, 1))


class Migration(migrations.Migration):

    dependencies = [
        ('tax', '0004_exchange_rate_label'),
    ]

    operations = [
        migrations.CreateModel(
            name='EntryChange',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('kind', models.CharField(max_length=10)),
                ('entry_id', models.PositiveIntegerField()),
                ('changed_at', models.DateTimeField(auto_now_add=True)),
                ('reason', models.TextField()),
                ('changes', models.JSONField()),
            ],
            options={
                'ordering': ['-changed_at', '-id'],
                'indexes': [models.Index(fields=['kind', 'entry_id'], name='tax_entrych_kind_f6bc93_idx')],
            },
        ),
        migrations.CreateModel(
            name='DutyRate',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('rate', models.DecimalField(decimal_places=2, help_text='Percent, e.g. 7 = 7%', max_digits=5, verbose_name='import duty %')),
                ('effective_from', models.DateField()),
                ('product', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='duty_rates', to='tax.product')),
            ],
            options={
                'ordering': ['-effective_from'],
                'constraints': [models.UniqueConstraint(fields=('product', 'effective_from'), name='one_duty_rate_per_day')],
            },
        ),
        migrations.RunPython(copy_duty_rates, migrations.RunPython.noop),
        migrations.RemoveField(model_name='product', name='duty_rate'),
    ]

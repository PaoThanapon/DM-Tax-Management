"""Wipe all tax data and attached files, back to a fresh install (VAT 7% from migration 0002).

Users are kept, so the Settings login still works. --seed reloads the demo data afterwards.
"""
import importlib
import shutil
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.core.management.color import no_style
from django.db import connection, transaction

from tax.models import (Customer, DutyRate, EditLock, EntryChange, ExchangeRate, ImportDetail, ImportHead, Product,
                        SaleDetail, SaleHead, Supplier, VatRate)

# Children first: lines and entries protect their product, supplier and customer from deletion.
TABLES = (EntryChange, EditLock, ImportDetail, SaleDetail, ImportHead, SaleHead, DutyRate, Product, VatRate,
          ExchangeRate, Supplier, Customer)

# The fresh-install VAT row comes from the data migration, so both stay the same.
add_default_vat = importlib.import_module("tax.migrations.0002_default_vat_rate").add_default_vat


class Command(BaseCommand):
    help = "Delete all products, rates, entries, change history and attached files; ids start again from 1. Users are kept."

    def add_arguments(self, parser):
        parser.add_argument("--seed", action="store_true", help="Load demo data afterwards (seed_demo).")
        parser.add_argument("--noinput", "--no-input", action="store_false", dest="interactive",
                            help="Do not ask for confirmation.")

    def handle(self, *args, seed, interactive, **options):
        if interactive and input(
            "This deletes ALL tax data and attached files (users are kept). Type 'yes' to continue: "
        ) != "yes":
            raise CommandError("Reset cancelled.")

        with transaction.atomic():
            for model in TABLES:
                model.objects.all().delete()
            # Ids start again from 1 in every table. SQLite never reuses an id by itself (deleted
            # rows leave gaps), which is right while the data lives; after a reset nothing points
            # at the old ids any more.
            with connection.cursor() as cursor:
                for sql in connection.ops.sequence_reset_by_name_sql(
                        no_style(), [{"table": m._meta.db_table, "column": "id"} for m in TABLES]):
                    cursor.execute(sql)
            add_default_vat(apps, None)

        media = Path(settings.MEDIA_ROOT)
        if media.exists():
            for item in media.iterdir():
                shutil.rmtree(item) if item.is_dir() else item.unlink()

        self.stdout.write(self.style.SUCCESS("All tax data and attached files deleted."))
        if seed:
            call_command("seed_demo", stdout=self.stdout)

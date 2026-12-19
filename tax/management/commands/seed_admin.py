"""Create the Settings login only, without demo data: for a fresh install that starts with real data.

Local use: the default is admin / admin, the same as seed_demo. Give --password for anything shared.
"""
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Create an admin user for Settings (default admin / admin). Nothing else is added."

    def add_arguments(self, parser):
        parser.add_argument("--username", default="admin")
        parser.add_argument("--password", default="admin")

    def handle(self, *args, username, password, **options):
        if User.objects.filter(username=username).exists():
            self.stdout.write(f"User {username} already exists; nothing changed.")
            return
        User.objects.create_superuser(username, password=password)
        self.stdout.write(self.style.SUCCESS(f"Created admin user {username}."))

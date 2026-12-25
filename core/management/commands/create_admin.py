"""Create (or update) an administrator account."""
import getpass

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.contrib.auth.password_validation import validate_password
from django.db import transaction

from accounts.models import User


class Command(BaseCommand):
    help = "Create the platform administrator. Prompts for a password if not supplied."

    def add_arguments(self, parser):
        parser.add_argument("--username", required=True, help="Administrator login ID (e.g. admin or email)")
        parser.add_argument("--email", default="", help="Administrator email (receives platform audit digests)")
        parser.add_argument("--name", default="", help="Display name")
        parser.add_argument("--password", default="", help="Password (omit to be prompted securely)")

    def handle(self, *args, **options):
        username = (options["username"] or "").strip().lower()
        email = (options["email"] or "").strip()
        name = (options["name"] or "").strip()
        password = options["password"]

        if not username:
            raise CommandError("--username is required")
        if not password:
            password = getpass.getpass("Password: ")
            confirm = getpass.getpass("Confirm password: ")
            if password != confirm:
                raise CommandError("Passwords do not match")

        user = User.objects.filter(username__iexact=username).first() or User(username=username)
        try:
            validate_password(password, user=user)
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from exc

        with transaction.atomic():
            user.username = username
            user.email = email or user.email
            user.first_name = name or user.first_name
            user.role = User.Role.ADMIN
            user.is_staff = True
            user.is_superuser = True
            user.is_active = True
            user.set_password(password)
            user.save()

        self.stdout.write(self.style.SUCCESS(f"Administrator '{username}' is ready."))

from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from planner import digest


class Command(BaseCommand):
    help = "Show a day's morning email. Add --send to send it now as a test (the 06:45 one still goes out)."

    def add_arguments(self, parser):
        parser.add_argument("day", nargs="?", type=date.fromisoformat, help="YYYY-MM-DD, default today")
        parser.add_argument("--send", action="store_true")

    def handle(self, *args, day=None, send=False, **options):
        email = digest.build(day or timezone.localdate(timezone=digest.TZ))
        if email is None:
            self.stdout.write("Nothing planned, so no email.")
            return
        self.stdout.write(f"Subject: {email[0]}\n\n{email[1]}")
        if send:
            if not digest.configured():
                raise CommandError("Set BREVO_API_KEY and PLANNER_DIGEST_TO first.")
            try:
                digest.send(*email)
            except digest.DigestError as error:
                raise CommandError(str(error)) from error
            self.stdout.write(self.style.SUCCESS("Brevo accepted the email."))

"""Run one background job immediately (useful for cron/Task Scheduler)."""
from django.core.management.base import BaseCommand, CommandError

from core.jobs import get_job, get_jobs, run_job


class Command(BaseCommand):
    help = "Run a single background job now. Use --list to see available jobs."

    def add_arguments(self, parser):
        parser.add_argument("name", nargs="?", help="Job name")
        parser.add_argument("--list", action="store_true", help="List available jobs and their intervals.")

    def handle(self, *args, **options):
        if options["list"] or not options["name"]:
            for job in get_jobs():
                self.stdout.write(f"{job.name:<28} every {job.interval}")
            return
        job = get_job(options["name"])
        if job is None:
            raise CommandError(f"Unknown job '{options['name']}'. Use --list to see available jobs.")
        status, detail = run_job(job)
        if status == "success":
            self.stdout.write(self.style.SUCCESS(f"{job.name}: success {detail}".rstrip()))
        else:
            raise CommandError(f"{job.name}: failed {detail}")

"""Run the background scheduler loop.

Usage:
    python manage.py run_scheduler            # loop forever (dev / Task Scheduler)
    python manage.py run_scheduler --once     # run whichever jobs are due, then exit

Jobs: 4-hourly audit digests, stale-session finalisation, delivery retries,
pending-booking expiry, no-show marking and retention purging.
"""
import time

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from core.jobs import run_due_jobs


class Command(BaseCommand):
    help = "Run due background jobs in a loop (audit digests, session finalisation, retries, purge)."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Run due jobs once and exit.")
        parser.add_argument("--ticks", type=int, default=0, help="Stop after N loop iterations (0 = forever).")

    def handle(self, *args, **options):
        once = options["once"]
        max_ticks = options["ticks"]
        tick = settings.SCHEDULER_TICK_SECONDS
        self.stdout.write(self.style.SUCCESS(f"[scheduler] started at {timezone.localtime():%Y-%m-%d %H:%M:%S} (tick {tick}s)"))

        ticks = 0
        while True:
            started = timezone.localtime()
            try:
                results = run_due_jobs()
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                self.stderr.write(self.style.ERROR(f"[scheduler] tick failed: {exc}"))
                results = []
            for result in results:
                style = self.style.SUCCESS if result["status"] == "success" else self.style.ERROR
                self.stdout.write(
                    f"[scheduler {started:%H:%M:%S}] {result['job']}: {result['status']} {result['detail']}".rstrip()
                )
            ticks += 1
            if once or (max_ticks and ticks >= max_ticks):
                break
            time.sleep(tick)

"""
Check the Categories tree and everything linking to it (see
data/category_integrity.py). Exits with status 1 when there are errors.

    python manage.py check_categories [--project kurdish | --all-projects] [--all-items]
"""

import sys

from django.core.management.base import BaseCommand

from data import category_integrity
from data.management.commands._project_db import add_project_arguments, project_dbs


class Command(BaseCommand):
    help = "Check the Categories tree and the links to it."

    def add_arguments(self, parser):
        add_project_arguments(parser)

    def handle(self, *args, **o):
        failed = False
        for slug, db in project_dbs(o):
            problems = category_integrity.check(db)
            errors = sum(p["count"] for p in problems if p["severity"] == "error")
            failed |= errors > 0
            style = self.style.ERROR if errors else self.style.SUCCESS
            self.stdout.write(style(f"== {slug}: {errors} error(s), "
                                    f"{sum(p['count'] for p in problems) - errors} other finding(s)"))
            for p in problems:
                self.stdout.write(f"[{p['severity']}] {p['code']} ×{p['count']}: {p['message']}")
                for item in p["items"]:
                    label = f"id {item['id']} {item['name'] or ''}".strip() if item["id"] is not None else ""
                    self.stdout.write(f"    {label}  {item['note']}".rstrip())
                if p["more"]:
                    self.stdout.write(f"    … and {p['more']} more")
        if failed:
            sys.exit(1)

"""
Register a language project and create its ArangoDB database.

    python manage.py create_project kurdish --name "Kurdish dialects" --glottocode kurd1259
    python manage.py create_project kurdish --provision-only   # re-run provisioning

The database is named ``rld_<slug>`` unless --db is given. Creating a database
needs an ArangoDB user with that right; pass --arango-user and set the
ARANGO_ADMIN_PASSWORD environment variable if the server's own user lacks it.
"""

import os

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from projects.models import Project
from projects.provision import provision


class Command(BaseCommand):
    help = "Register a language project and create its ArangoDB database."

    def add_arguments(self, parser):
        parser.add_argument("slug")
        parser.add_argument("--name")
        parser.add_argument("--db", help="ArangoDB database name (default rld_<slug>)")
        parser.add_argument("--glottocode", default="")
        parser.add_argument("--family", default="")
        parser.add_argument("--description", default="")
        parser.add_argument("--public", action="store_true")
        parser.add_argument("--provision-only", action="store_true",
                            help="Only (re)provision the database of an existing project.")
        parser.add_argument("--arango-user", help="ArangoDB user allowed to create databases")

    def handle(self, *args, **o):
        slug = o["slug"]
        project = Project.objects.filter(slug=slug).first()
        if o["provision_only"]:
            if project is None:
                raise CommandError(f"No project '{slug}'")
        elif project is not None:
            raise CommandError(f"Project '{slug}' exists; use --provision-only to re-provision it")
        else:
            if not o["name"]:
                raise CommandError("--name is required")
            project = Project(
                slug=slug,
                name=o["name"],
                arango_db=o["db"] or f"rld_{slug.replace('-', '_')}",
                glottocode=o["glottocode"],
                family=o["family"],
                description=o["description"],
                is_public=o["public"],
            )
            try:
                project.full_clean()
            except ValidationError as e:
                raise CommandError(e.message_dict)

        password = os.environ.get("ARANGO_ADMIN_PASSWORD") if o["arango_user"] else None
        provision(project, username=o["arango_user"], password=password, write=self.stdout.write)
        if project.pk is None:
            project.save()
            self.stdout.write(f"project {slug}: registered")
        self.stdout.write(self.style.SUCCESS(f"{project} ready (database {project.db_name})"))

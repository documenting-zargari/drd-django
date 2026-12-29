"""Shared option for commands that work on one project's database (or all)."""

from django.core.management.base import CommandError

from projects.models import Project
from roma.arango import get_db


def add_project_arguments(parser):
    parser.add_argument("--project", default="rlb", help="Project slug (default: rlb).")
    parser.add_argument("--all-projects", action="store_true", help="Every registered project.")


def project_dbs(options):
    """[(slug, db)] for the --project / --all-projects options."""
    if options["all_projects"]:
        projects = list(Project.objects.order_by("slug"))
    else:
        projects = list(Project.objects.filter(slug=options["project"]))
        if not projects:
            raise CommandError(f"No project '{options['project']}'")
    return [(p.slug, get_db(p.db_name)) for p in projects]

"""
Bring a project's Categories up to the editor's data model (idempotent):

- ``order`` on every category that lacks one: appended after its siblings in
  id order, so the order shown today stays exactly as it is;
- the old ``tag`` field becomes an entry of ``aliases`` (former names and
  import strings, used to match uploads);
- the ``Meta/category_seq`` id counter is created, or raised to the highest id.

    python manage.py migrate_categories                 # rlb, dry run
    python manage.py migrate_categories --all-projects --apply
"""

from django.core.management.base import BaseCommand

from data.category_ops import ORDER_STEP, ROOT_ID, allocate_ids, ensure_collections, load_snapshot, sort_key
from data.management.commands._project_db import add_project_arguments, project_dbs


def plan_migration(snap):
    """[(category id, patch)] for the order and aliases changes. A patch
    value None removes the field."""
    patches = {}
    for parent_id, kids in snap._children.items():
        top = max((k["order"] for k in kids if k.get("order") is not None), default=0)
        for k in sorted((k for k in kids if k.get("order") is None and k["id"] != ROOT_ID),
                        key=lambda k: k["id"]):
            top += ORDER_STEP
            patches.setdefault(k["id"], {})["order"] = top
    for d in sorted(snap.nodes.values(), key=sort_key):
        if "tag" in d:
            aliases = list(d.get("aliases") or [])
            if d["tag"] and d["tag"] not in aliases:
                aliases.append(d["tag"])
            patches.setdefault(d["id"], {}).update(aliases=aliases, tag=None)
    return sorted(patches.items())


class Command(BaseCommand):
    help = "Add order, aliases and the id counter to the Categories tree (idempotent)."

    def add_arguments(self, parser):
        add_project_arguments(parser)
        parser.add_argument("--apply", action="store_true", help="Write (default: dry run).")

    def handle(self, *args, **o):
        for slug, db in project_dbs(o):
            patches = plan_migration(load_snapshot(db))
            orders = sum("order" in p for _, p in patches)
            tags = sum("tag" in p for _, p in patches)
            self.stdout.write(f"{slug}: {orders} categories get an order, {tags} tags become aliases")
            if not o["apply"]:
                continue
            ensure_collections(db)
            for start in range(0, len(patches), 1000):
                db.aql.execute(
                    "FOR p IN @patches FOR c IN Categories FILTER c.id == p[0] "
                    "UPDATE c WITH p[1] IN Categories OPTIONS {keepNull: false}",
                    bind_vars={"patches": [[i, p] for i, p in patches[start:start + 1000]]},
                )
            allocate_ids(db, 0)
            counter = db.collection("Meta").get("category_seq")["value"]
            self.stdout.write(self.style.SUCCESS(f"{slug}: done; id counter at {counter}"))
        if not o["apply"]:
            self.stdout.write(self.style.WARNING("Dry run; add --apply to write."))

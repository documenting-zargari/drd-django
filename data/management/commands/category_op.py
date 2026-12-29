"""
CLI for the Categories edits in data/category_ops.py (the same plan
builders the category editor API uses). Prints the plan; writes only with
--apply.

    python manage.py category_op rename --id 471 --name Local [--project kurdish]
    python manage.py category_op create --parent 1 --name Verbs [--leaf] [--position 0]
    python manage.py category_op reorder --id 900 --position 0
    python manage.py category_op undo --edit <CategoryEdits _key>
    ... --apply [--actor you@example.org]
"""

from django.core.management.base import BaseCommand, CommandError

from data import category_ops as ops
from data.management.commands._project_db import project_dbs


class Command(BaseCommand):
    help = "Inspect and apply edits to the Categories tree."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="subcommand", required=True)
        p = {name: sub.add_parser(name) for name in ("rename", "create", "reorder", "undo")}
        p["rename"].add_argument("--id", type=int, required=True)
        p["rename"].add_argument("--name", required=True)
        p["create"].add_argument("--parent", type=int, required=True)
        p["create"].add_argument("--name", required=True)
        p["create"].add_argument("--leaf", action="store_true", help="A research question.")
        p["create"].add_argument("--position", type=int, default=None)
        p["reorder"].add_argument("--id", type=int, required=True)
        p["reorder"].add_argument("--position", type=int, required=True)
        p["undo"].add_argument("--edit", required=True, help="CategoryEdits _key")
        for sp in p.values():
            sp.add_argument("--project", default="rlb")
            sp.add_argument("--apply", action="store_true", help="Write the changes (default: dry run).")
            sp.add_argument("--actor", default=None, help="Recorded in CategoryEdits.")

    def handle(self, *args, **o):
        [(_, db)] = project_dbs({**o, "all_projects": False})
        snap = ops.load_snapshot(db)
        try:
            plan = self._plan(db, snap, o)
        except ops.PlanError as e:
            raise CommandError(str(e))
        self.stdout.write(plan.describe())
        if plan.is_noop():
            return
        if o["apply"]:
            edit = ops.apply_plan(db, plan, actor=o["actor"])
            self.stdout.write(self.style.SUCCESS(f"Applied {len(plan.changes)} change(s); edit {edit['_key']}."))
        else:
            self.stdout.write(self.style.WARNING("Dry run; re-run with --apply to write."))

    def _plan(self, db, snap, o):
        cmd = o["subcommand"]
        if cmd == "rename":
            return ops.plan_rename(snap, o["id"], o["name"])
        if cmd == "create":
            return ops.plan_create(snap, o["parent"], o["name"], is_leaf=o["leaf"], position=o["position"])
        if cmd == "reorder":
            return ops.plan_reorder(snap, o["id"], o["position"])
        edit = db.collection("CategoryEdits").get(o["edit"]) if db.has_collection("CategoryEdits") else None
        if edit is None:
            raise CommandError(f"No edit {o['edit']}")
        created = [c["doc_id"] for c in edit.get("changes") or [] if c["kind"] == "insert"]
        return ops.plan_undo(snap, edit, ops.reference_counts(db, created))

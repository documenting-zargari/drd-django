"""
Category editor API (project admins and global admins).

- GET  /category-edits/tree/             the whole tree in sibling order, its revision, `locked`
- GET  /category-edits/summary/?id=      linked data of a category and its subtree
- GET  /category-edits/table-preview/?id= the automatic table of a category (marked or not)
- GET  /category-edits/integrity/        integrity report (data.category_integrity)
- GET  /category-edits/?limit=50         history, newest first
- POST /category-edits/                  {op, ..., dry_run?, revision?} -> plan (+ edit when applied)
      op "rename":   id, name
      op "create":   parent_id, name, is_leaf?, position?
      op "reorder":  id, position
      op "move":     id, parent_id, position?
      op "delete":   id                (no subcategories, nothing linked)
      op "set_type": id, is_leaf       (nothing linked)
      op "set_table": id, on           (automatic table; tables can't be nested)
      op "suggest_tables":             mark default tables (data.table_auto)
- POST /category-edits/<key>/undo/       {dry_run?}
- GET  /category-edits/outline/          the tree as an indented text file (data.category_outline)
- POST /category-edits/outline/          {text, dry_run?, delete_missing?} -> plan + report;
                                         400 {problems: [{row, message}]} for a bad file

Plans are built by data.category_ops; nothing is written when dry_run is
true. `revision` (from a previous response) makes the edit fail with 409 if
anyone changed the tree since. The Romani project can be viewed and checked
but not edited yet (rms/notes/category_table_editor_plan.md §12.3).
"""

from django.http import HttpResponse
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.viewsets import ViewSet

from data import category_integrity, category_ops, category_outline, table_auto
from projects.models import DEFAULT_PROJECT
from user.permissions import IsGlobalOrProjectAdmin, get_project_from_request

TREE_FIELDS = ("id", "name", "parent_id", "is_leaf", "order", "aliases", "view_slug")


def _int(data, key):
    try:
        return int(data.get(key))
    except (TypeError, ValueError):
        raise category_ops.PlanError(f"`{key}` must be a whole number")


def _opt_int(data, key):
    return _int(data, key) if data.get(key) not in (None, "") else None


def _refs(db, d):
    cid = _int(d, "id")
    return category_ops.reference_counts(db, [cid])


OPS = {
    "rename": lambda db, snap, d: category_ops.plan_rename(snap, _int(d, "id"), d.get("name")),
    "create": lambda db, snap, d: category_ops.plan_create(
        snap, _int(d, "parent_id"), d.get("name"), is_leaf=bool(d.get("is_leaf")),
        position=_opt_int(d, "position")),
    "reorder": lambda db, snap, d: category_ops.plan_reorder(snap, _int(d, "id"), _int(d, "position")),
    "move": lambda db, snap, d: category_ops.plan_move(
        snap, _int(d, "id"), _int(d, "parent_id"), position=_opt_int(d, "position")),
    "delete": lambda db, snap, d: category_ops.plan_delete(snap, _int(d, "id"), _refs(db, d)),
    "set_type": lambda db, snap, d: category_ops.plan_set_type(
        snap, _int(d, "id"), bool(d.get("is_leaf")), _refs(db, d)),
    "set_table": lambda db, snap, d: category_ops.plan_set_table(snap, _int(d, "id"), _flag(d.get("on"))),
    "suggest_tables": lambda db, snap, d: category_ops.plan_suggest_tables(snap),
}


def _flag(value):
    return value is True or str(value).lower() in ("1", "true", "yes")


def _error(message, code=status.HTTP_400_BAD_REQUEST):
    return Response({"error": message}, status=code)


class CategoryEditViewSet(ViewSet):
    permission_classes = [IsGlobalOrProjectAdmin]

    def _is_locked(self, request):
        return get_project_from_request(request) == DEFAULT_PROJECT

    def _locked(self, request):
        if self._is_locked(request):
            return _error("The Romani categories can't be edited here yet.", status.HTTP_403_FORBIDDEN)
        return None

    def _run(self, request, build):
        """Build a plan with `build(snapshot)`, apply it unless dry_run.
        `build` may return (plan, report); the report is passed on."""
        db = request.arangodb
        data = request.data
        snap = category_ops.load_snapshot(db)
        if data.get("revision") and data["revision"] != snap.revision:
            return _error("The categories were changed in the meantime; reload and try again",
                          status.HTTP_409_CONFLICT)
        try:
            built = build(snap)
        except category_outline.OutlineError as e:
            return Response({"error": str(e), "problems": e.problems}, status=status.HTTP_400_BAD_REQUEST)
        except category_ops.PlanError as e:
            return _error(str(e))
        plan, report = built if isinstance(built, tuple) else (built, None)
        result = {"plan": plan.as_dict(), "applied": False, "edit": None, "revision": snap.revision}
        if report is not None:
            result["report"] = report
        if _flag(data.get("dry_run")) or plan.is_noop():
            return Response(result)
        try:
            edit = category_ops.apply_plan(db, plan, actor=request.user.username)
        except category_ops.StaleTree as e:
            return _error(str(e), status.HTTP_409_CONFLICT)
        result.update(plan=plan.as_dict(), applied=True, edit=edit,
                      revision=db.collection("Categories").revision())
        return Response(result)

    def list(self, request):
        try:
            limit = max(1, min(500, int(request.query_params.get("limit", 50))))
        except ValueError:
            limit = 50
        return Response(category_ops.list_edits(request.arangodb, limit))

    def create(self, request):
        locked = self._locked(request)
        if locked:
            return locked
        builder = OPS.get(request.data.get("op"))
        if builder is None:
            return _error(f"`op` must be one of: {', '.join(OPS)}")
        return self._run(request, lambda snap: builder(request.arangodb, snap, request.data))

    @action(detail=True, methods=["post"])
    def undo(self, request, pk=None):
        locked = self._locked(request)
        if locked:
            return locked
        db = request.arangodb
        edit = db.collection("CategoryEdits").get(pk) if db.has_collection("CategoryEdits") else None
        if edit is None:
            return _error("No such edit", status.HTTP_404_NOT_FOUND)

        def build(snap):
            created = [c["doc_id"] for c in edit.get("changes") or [] if c.get("kind") == "insert"]
            refs = category_ops.reference_counts(db, created)
            return category_ops.plan_undo(snap, edit, refs)

        return self._run(request, build)

    @action(detail=False, methods=["get"])
    def tree(self, request):
        snap = category_ops.load_snapshot(request.arangodb)
        nodes = sorted((n for n in snap.nodes.values() if not category_outline.hidden(n)),
                       key=category_ops.sort_key)
        return Response({
            "revision": snap.revision,
            "root_id": category_ops.ROOT_ID,
            "locked": self._is_locked(request),
            "nodes": [{f: n.get(f) for f in TREE_FIELDS} for n in nodes],
        })

    @action(detail=False, methods=["get"])
    def summary(self, request):
        db = request.arangodb
        snap = category_ops.load_snapshot(db)
        try:
            cid = _int(request.query_params, "id")
            snap.get(cid)
        except category_ops.PlanError as e:
            return _error(str(e), status.HTTP_404_NOT_FOUND)
        return Response(category_ops.subtree_summary(db, snap, cid))

    @action(detail=False, methods=["get"], url_path="table-preview")
    def table_preview(self, request):
        snap = category_ops.load_snapshot(request.arangodb)
        try:
            cid = _int(request.query_params, "id")
            snap.get(cid)
        except category_ops.PlanError as e:
            return _error(str(e), status.HTTP_404_NOT_FOUND)
        return Response(table_auto.auto_view(snap, cid))

    @action(detail=False, methods=["get", "post"])
    def outline(self, request):
        db = request.arangodb
        if request.method == "GET":
            text = category_outline.export_outline(category_ops.load_snapshot(db))
            response = HttpResponse(text, content_type="text/plain; charset=utf-8")
            slug = get_project_from_request(request)
            response["Content-Disposition"] = f'attachment; filename="categories-{slug}.txt"'
            return response
        locked = self._locked(request)
        if locked:
            return locked
        text = request.data.get("text")
        if not isinstance(text, str) or not text.strip():
            return _error("Send the outline as `text`")

        def build(snap):
            refs = category_ops.reference_counts(db, [i for i in snap.nodes if i != category_ops.ROOT_ID])
            return category_outline.plan_outline(snap, text, refs,
                                                 delete_missing=_flag(request.data.get("delete_missing")))

        return self._run(request, build)

    @action(detail=False, methods=["get"])
    def integrity(self, request):
        problems = category_integrity.check(request.arangodb)
        return Response({
            "errors": sum(p["count"] for p in problems if p["severity"] == "error"),
            "problems": problems,
        })

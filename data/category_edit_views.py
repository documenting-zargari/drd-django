"""
Category editor API (project admins and global admins).

- GET  /category-edits/integrity/       integrity report (data.category_integrity)
- GET  /category-edits/?limit=50         history, newest first
- POST /category-edits/                  {op, ..., dry_run?, revision?} -> plan (+ edit when applied)
      op "rename":  id, name
      op "create":  parent_id, name, is_leaf?, position?
      op "reorder": id, position
- POST /category-edits/<key>/undo/       {dry_run?}

Plans are built by data.category_ops; nothing is written when dry_run is
true. `revision` (from a previous response) makes the edit fail with 409 if
anyone changed the tree since. The Romani project can be checked but not
edited yet (rms/notes/category_table_editor_plan.md §12.3).
"""

from rest_framework import status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.viewsets import ViewSet

from data import category_integrity, category_ops
from projects.models import DEFAULT_PROJECT
from user.permissions import IsGlobalOrProjectAdmin, get_project_from_request

OPS = {
    "rename": lambda snap, d: category_ops.plan_rename(snap, _int(d, "id"), d.get("name")),
    "create": lambda snap, d: category_ops.plan_create(
        snap, _int(d, "parent_id"), d.get("name"), is_leaf=bool(d.get("is_leaf")),
        position=_int(d, "position") if d.get("position") is not None else None),
    "reorder": lambda snap, d: category_ops.plan_reorder(snap, _int(d, "id"), _int(d, "position")),
}


def _int(data, key):
    try:
        return int(data.get(key))
    except (TypeError, ValueError):
        raise category_ops.PlanError(f"`{key}` must be a whole number")


def _flag(value):
    return value is True or str(value).lower() in ("1", "true", "yes")


def _error(message, code=status.HTTP_400_BAD_REQUEST):
    return Response({"error": message}, status=code)


class CategoryEditViewSet(ViewSet):
    permission_classes = [IsGlobalOrProjectAdmin]

    def _locked(self, request):
        if get_project_from_request(request) == DEFAULT_PROJECT:
            return _error("The Romani categories can't be edited here yet.", status.HTTP_403_FORBIDDEN)
        return None

    def _run(self, request, build):
        """Build a plan with `build(snapshot)`, apply it unless dry_run."""
        db = request.arangodb
        data = request.data
        snap = category_ops.load_snapshot(db)
        if data.get("revision") and data["revision"] != snap.revision:
            return _error("The categories were changed in the meantime; reload and try again",
                          status.HTTP_409_CONFLICT)
        try:
            plan = build(snap)
        except category_ops.PlanError as e:
            return _error(str(e))
        result = {"plan": plan.as_dict(), "applied": False, "edit": None}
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
        return self._run(request, lambda snap: builder(snap, request.data))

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
            created = [c["doc_id"] for c in edit.get("changes") or [] if c["kind"] == "insert"]
            refs = category_ops.reference_counts(db, created)
            return category_ops.plan_undo(snap, edit, refs)

        return self._run(request, build)

    @action(detail=False, methods=["get"])
    def integrity(self, request):
        problems = category_integrity.check(request.arangodb)
        return Response({
            "errors": sum(p["count"] for p in problems if p["severity"] == "error"),
            "problems": problems,
        })

"""
Edits to the Categories tree: plan first, then apply.

``Categories`` holds the whole tree: groups and research questions (the
``is_leaf`` nodes). A node's ancestor chain is computed from ``parent_id``
(``data.category_tree``), so an edit only ever touches the fields of the
nodes it changes.

Every edit is built as a ``Plan`` by a pure function over a ``Snapshot`` of
the tree (no database access, so the builders are easy to test and serve the
API, the CLI and later the outline upload alike). ``apply_plan`` writes a plan
in one ArangoDB stream transaction and logs it to ``CategoryEdits`` with the
before/after of every change, which is what ``plan_undo`` inverts.

Invariants kept by every builder (checked in full by ``category_integrity``):
- ids are never reused: new ids come from the ``Meta/category_seq`` counter;
- siblings have an ``order`` (gaps of ``ORDER_STEP``); lists sort by
  ``(order, id)``;
- a rename keeps the old name in ``aliases`` (with the original import
  string), so uploads still find the category under any name it had.

Ops so far: rename, create, reorder. Move, delete, merge etc. follow in the
next phases (rms/notes/category_table_editor_plan.md §4).
"""

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

ROOT_ID = 1
ORDER_STEP = 1000
MAX_NAME = 200
EDIT_COLLECTIONS = ("Categories", "CategoryEdits", "Meta")
COUNTER_KEY = "category_seq"


class PlanError(ValueError):
    """The requested edit is not possible; the message says why."""


class StaleTree(Exception):
    """The tree changed after the plan was built."""


# ---------------------------------------------------------------------------
# snapshot
# ---------------------------------------------------------------------------


def sort_key(node):
    """Sibling order: by ``order`` (unset first, as in AQL), then id."""
    order = node.get("order")
    return (order is not None, order if order is not None else 0, node["id"])


class Snapshot:
    """The Categories docs (without Arango's _id/_key/_rev) and the
    collection revision they were read at."""

    def __init__(self, docs, revision=None):
        self.nodes = {d["id"]: d for d in docs}
        self.revision = revision
        self._children = {}
        for d in docs:
            self._children.setdefault(d.get("parent_id"), []).append(d)
        for kids in self._children.values():
            kids.sort(key=sort_key)

    def get(self, category_id):
        node = self.nodes.get(category_id)
        if node is None:
            raise PlanError(f"No category with id {category_id}")
        return node

    def children(self, parent_id):
        return list(self._children.get(parent_id, []))


SNAPSHOT_AQL = "FOR c IN Categories RETURN UNSET(c, '_id', '_key', '_rev')"


def load_snapshot(db):
    revision = db.collection("Categories").revision()
    docs = db.aql.execute(SNAPSHOT_AQL)
    return Snapshot(list(docs), revision)


# ---------------------------------------------------------------------------
# plans
# ---------------------------------------------------------------------------


@dataclass
class Change:
    """One write. kind "set": `field` goes from `before` to `after`;
    "insert": `after` is the new doc (its id is assigned on apply if None);
    "remove": `before` is the removed doc."""

    kind: str
    collection: str
    doc_id: int | None
    field: str | None = None
    before: object = None
    after: object = None


@dataclass
class Plan:
    op: str
    target_id: int | None
    summary: str = ""
    changes: list = field(default_factory=list)
    revision: str | None = None
    undoes: str | None = None  # CategoryEdits _key, for undo plans

    def is_noop(self):
        return not self.changes

    def set(self, doc_id, field_name, before, after):
        if before != after:
            self.changes.append(Change("set", "Categories", doc_id, field_name, before, after))

    def describe(self):
        if self.is_noop():
            return f"{self.summary or self.op}: no changes (already up to date)"
        lines = [f"{self.summary or self.op}: {len(self.changes)} change(s)"]
        for c in self.changes:
            if c.kind == "set":
                lines.append(f"  [{c.collection}] id={c.doc_id} {c.field}: {c.before!r} -> {c.after!r}")
            else:
                doc = c.after if c.kind == "insert" else c.before
                lines.append(f"  [{c.collection}] {c.kind} id={c.doc_id} {doc!r}")
        return "\n".join(lines)

    def as_dict(self):
        return {
            "op": self.op,
            "target_id": self.target_id,
            "summary": self.summary,
            "revision": self.revision,
            "undoes": self.undoes,
            "changes": [asdict(c) for c in self.changes],
        }


def _clean_name(name):
    name = " ".join(str(name or "").split())
    if not name:
        raise PlanError("A category needs a name")
    if len(name) > MAX_NAME:
        raise PlanError(f"Names are limited to {MAX_NAME} characters")
    return name


def _check_sibling_names(snap, parent_id, name, except_id=None):
    for s in snap.children(parent_id):
        if s["id"] != except_id and (s.get("name") or "").casefold() == name.casefold():
            raise PlanError(f"“{s.get('name')}” already exists at this level (id {s['id']})")


def _place(plan, siblings, position):
    """The `order` for a node put at `position` among `siblings` (sorted, the
    node itself not among them). Uses the gap between the neighbours; when
    there's none (or orders are unset) the siblings are renumbered, which
    adds their changes to `plan`. Returns the node's order."""
    position = max(0, min(len(siblings), position))
    orders = [s.get("order") for s in siblings]
    if all(o is not None for o in orders):
        if not siblings:
            return ORDER_STEP
        if position == len(siblings):
            return orders[-1] + ORDER_STEP
        if position == 0:
            return orders[0] - ORDER_STEP
        low, high = orders[position - 1], orders[position]
        if high - low > 1:
            return (low + high) // 2
    # Renumber: the node takes slot `position`, everyone else keeps their order.
    for i, s in enumerate(siblings):
        slot = i if i < position else i + 1
        plan.set(s["id"], "order", s.get("order"), (slot + 1) * ORDER_STEP)
    return (position + 1) * ORDER_STEP


def plan_rename(snap, category_id, new_name):
    node = snap.get(category_id)
    if category_id == ROOT_ID:
        raise PlanError("The root category carries the project name; change it in the project details")
    new_name = _clean_name(new_name)
    old_name = node.get("name") or ""
    plan = Plan("rename", category_id, f"Rename “{old_name}” to “{new_name}”", revision=snap.revision)
    if new_name == old_name:
        return plan
    _check_sibling_names(snap, node.get("parent_id"), new_name, except_id=category_id)
    plan.set(category_id, "name", old_name, new_name)
    aliases = list(node.get("aliases") or [])
    if old_name and old_name not in aliases:
        plan.set(category_id, "aliases", node.get("aliases"), aliases + [old_name])
    return plan


def plan_create(snap, parent_id, name, is_leaf=False, position=None):
    """A new category under `parent_id` at `position` among its children
    (default: last). Its id is assigned when the plan is applied."""
    snap.get(parent_id)
    name = _clean_name(name)
    _check_sibling_names(snap, parent_id, name)
    siblings = snap.children(parent_id)
    kind = "research question" if is_leaf else "group"
    plan = Plan("create", None, f"Add {kind} “{name}”", revision=snap.revision)
    order = _place(plan, siblings, len(siblings) if position is None else position)
    doc = {"id": None, "name": name, "parent_id": parent_id, "is_leaf": bool(is_leaf),
           "order": order, "aliases": []}
    plan.changes.insert(0, Change("insert", "Categories", None, after=doc))
    return plan


def plan_reorder(snap, category_id, position):
    """Move a category to `position` among its siblings (0 = first)."""
    node = snap.get(category_id)
    if category_id == ROOT_ID:
        raise PlanError("The root category can't be moved")
    others = [s for s in snap.children(node.get("parent_id")) if s["id"] != category_id]
    plan = Plan("reorder", category_id, f"Move “{node.get('name')}” to position {position + 1}",
                revision=snap.revision)
    current = next((i for i, s in enumerate(snap.children(node.get("parent_id")))
                    if s["id"] == category_id), None)
    if current == max(0, min(len(others), position)) and node.get("order") is not None:
        return plan
    plan.set(category_id, "order", node.get("order"), _place(plan, others, position))
    return plan


def plan_undo(snap, edit, references=None):
    """The inverse of a logged edit (a CategoryEdits doc). Refused when the
    edit was undone already or a later change touched the same fields.
    `references`: {category id: count of links to it}, for removing a node
    the edit created (it must still be unused)."""
    if edit.get("undone_by"):
        raise PlanError("This edit was undone already")
    references = references or {}
    plan = Plan("undo", edit.get("target_id"), f"Undo: {edit.get('summary') or edit.get('op')}",
                revision=snap.revision, undoes=edit.get("_key"))
    for c in reversed(edit.get("changes") or []):
        if c["collection"] != "Categories" or "kind" not in c:  # (pre-2026-12 log entries have no kind)
            raise PlanError("This edit can't be undone automatically")
        cid = c["doc_id"]
        node = snap.nodes.get(cid)
        if c["kind"] == "set":
            if node is None or node.get(c["field"]) != c["after"]:
                raise PlanError(f"Category {cid} was changed again later; undo that first")
            plan.changes.append(Change("set", "Categories", cid, c["field"], c["after"], c["before"]))
        elif c["kind"] == "insert":
            if node is None:
                continue
            if snap.children(cid):
                raise PlanError(f"“{node.get('name')}” has children now; it can't be removed")
            if references.get(cid):
                raise PlanError(f"“{node.get('name')}” is linked to data now; it can't be removed")
            plan.changes.append(Change("remove", "Categories", cid, before=node))
        elif c["kind"] == "remove":
            if node is not None:
                raise PlanError(f"Id {cid} exists again")
            plan.changes.append(Change("insert", "Categories", cid, after=c["before"]))
    return plan


# ---------------------------------------------------------------------------
# applying
# ---------------------------------------------------------------------------


def ensure_collections(db):
    for name in EDIT_COLLECTIONS:
        if not db.has_collection(name):
            db.create_collection(name)


ALLOCATE_AQL = """
LET top = MAX(FOR c IN Categories RETURN c.id) || 0
UPSERT {_key: @key}
  INSERT {_key: @key, value: top + @n}
  UPDATE {value: MAX([OLD.value, top]) + @n}
  IN Meta
  RETURN NEW.value
"""


def allocate_ids(db, n):
    """`n` new category ids from the counter; never below the highest id in
    use, so a counter that's missing or behind (e.g. after an upload) can't
    hand out an id twice."""
    last = next(iter(db.aql.execute(ALLOCATE_AQL, bind_vars={"key": COUNTER_KEY, "n": n})))
    return list(range(last - n + 1, last + 1))


def apply_plan(db, plan, actor=None):
    """Write `plan` in one transaction and log it. Returns the CategoryEdits
    doc (None for a no-op). Raises StaleTree when the tree changed after the
    plan was built."""
    if plan.is_noop():
        return None
    ensure_collections(db)
    txn = db.begin_transaction(write=list(EDIT_COLLECTIONS))
    try:
        if plan.revision is not None and txn.collection("Categories").revision() != plan.revision:
            raise StaleTree("The categories were changed in the meantime; reload and try again")
        new = [c for c in plan.changes if c.kind == "insert" and c.doc_id is None]
        for change, new_id in zip(new, allocate_ids(txn, len(new)) if new else []):
            change.doc_id = new_id
            change.after = {**change.after, "id": new_id}
            if plan.target_id is None:
                plan.target_id = new_id
        for c in plan.changes:
            _write(txn, c)
        edit = _edit_doc(plan, actor)
        meta = txn.collection("CategoryEdits").insert(edit)
        edit["_key"] = meta["_key"]
        if plan.undoes:
            txn.aql.execute(MARK_UNDONE_AQL, bind_vars={"key": plan.undoes, "by": edit["_key"]})
        txn.commit_transaction()
    except BaseException:
        txn.abort_transaction()
        raise
    return edit


MARK_UNDONE_AQL = "UPDATE {_key: @key, undone_by: @by} IN CategoryEdits"
SET_AQL = "FOR d IN @@col FILTER d.id == @id UPDATE d WITH @patch IN @@col OPTIONS {keepNull: false}"
REMOVE_AQL = "FOR d IN @@col FILTER d.id == @id REMOVE d IN @@col"


def _write(db, c):
    if c.kind == "set":
        db.aql.execute(SET_AQL, bind_vars={"@col": c.collection, "id": c.doc_id, "patch": {c.field: c.after}})
    elif c.kind == "insert":
        db.collection(c.collection).insert(c.after)
    elif c.kind == "remove":
        db.aql.execute(REMOVE_AQL, bind_vars={"@col": c.collection, "id": c.doc_id})
    else:
        raise ValueError(f"Unknown change kind {c.kind}")


def _edit_doc(plan, actor):
    doc = plan.as_dict()
    doc.pop("revision")
    doc["actor"] = actor
    doc["timestamp"] = datetime.now(timezone.utc).isoformat()
    return doc


HISTORY_AQL = "FOR e IN CategoryEdits SORT e.timestamp DESC LIMIT @n RETURN UNSET(e, '_id', '_rev')"


def list_edits(db, limit=50):
    """The latest logged edits, newest first."""
    if not db.has_collection("CategoryEdits"):
        return []
    return list(db.aql.execute(HISTORY_AQL, bind_vars={"n": limit}))


def reference_counts(db, ids):
    """{category id: number of documents linking to it} for `ids`, over
    every collection that links to categories."""
    if not ids:
        return {}
    rows = db.aql.execute(
        """
        LET ids = @ids
        FOR row IN UNION(
          (FOR m IN MasterPhrases FOR i IN UNION_DISTINCT(m.question_ids || [], m.category_ids || [])
             FILTER i IN ids RETURN i),
          (FOR t IN Transcriptions FOR i IN UNION_DISTINCT(t.question_ids || [], t.category_ids || [])
             FILTER i IN ids RETURN i),
          (FOR s IN SamplePhrases FILTER s.question_overrides != null OR s.category_overrides != null
             FOR i IN UNION_DISTINCT(s.question_overrides.include || [], s.question_overrides.exclude || [],
                                     s.category_overrides.include || [], s.category_overrides.exclude || [])
             FILTER i IN ids RETURN i),
          (FOR a IN Answers FILTER a.question_id IN ids RETURN a.question_id),
          (FOR c IN Categories FILTER c.id IN ids AND c.view_slug != null RETURN c.id)
        )
        COLLECT id = row WITH COUNT INTO n
        RETURN [id, n]
        """,
        bind_vars={"ids": list(ids)},
    )
    return {i: n for i, n in rows}

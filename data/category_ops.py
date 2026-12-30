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

Ops so far: rename, create, reorder, move, delete (empty and unused only),
set_type (while unused), and the outline upload (data.category_outline),
which combines them. Merge, delete with data etc. follow in the next phase
(rms/notes/category_table_editor_plan.md §4).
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
    (default: last). It carries the temporary id -1 until the plan is
    applied (negative ids are placeholders, see apply_plan)."""
    snap.get(parent_id)
    name = _clean_name(name)
    _check_sibling_names(snap, parent_id, name)
    siblings = snap.children(parent_id)
    kind = "research question" if is_leaf else "group"
    plan = Plan("create", -1, f"Add {kind} “{name}”", revision=snap.revision)
    order = _place(plan, siblings, len(siblings) if position is None else position)
    doc = {"id": -1, "name": name, "parent_id": parent_id, "is_leaf": bool(is_leaf),
           "order": order, "aliases": []}
    plan.changes.insert(0, Change("insert", "Categories", -1, after=doc))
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


def subtree_ids(snap, category_id):
    """`category_id` and all its descendants."""
    ids, stack = [], [category_id]
    while stack:
        cid = stack.pop()
        ids.append(cid)
        stack.extend(c["id"] for c in snap.children(cid))
    return ids


def _ancestor_ids(snap, category_id):
    ids, seen, cur = [], set(), snap.nodes.get(category_id, {}).get("parent_id")
    while cur in snap.nodes and cur not in seen:
        seen.add(cur)
        ids.append(cur)
        cur = snap.nodes[cur].get("parent_id")
    return ids


def _path(snap, category_id):
    names = [snap.nodes[i].get("name") for i in reversed(_ancestor_ids(snap, category_id)) if i != ROOT_ID]
    return " › ".join(names + [snap.nodes[category_id].get("name")]) if category_id in snap.nodes else ""


def plan_move(snap, category_id, parent_id, position=None):
    """Put a category (with its subtree) under `parent_id`, at `position`
    among the new siblings (default: last)."""
    node = snap.get(category_id)
    target = snap.get(parent_id)
    if category_id == ROOT_ID:
        raise PlanError("The root category can't be moved")
    if node.get("parent_id") == parent_id:
        if position is None:
            return Plan("move", category_id, "Nothing to move", revision=snap.revision)
        return plan_reorder(snap, category_id, position)
    moved = subtree_ids(snap, category_id)
    if parent_id in moved:
        raise PlanError("A category can't be moved into itself or one of its subcategories")
    if any(snap.nodes[i].get("view_slug") for i in moved) and any(
            snap.nodes[i].get("view_slug") for i in [parent_id] + _ancestor_ids(snap, parent_id)):
        raise PlanError("That would put a table inside another table")
    _check_sibling_names(snap, parent_id, node.get("name") or "")
    plan = Plan("move", category_id, f"Move “{node.get('name')}” into “{target.get('name')}”",
                revision=snap.revision)
    siblings = snap.children(parent_id)
    order = _place(plan, siblings, len(siblings) if position is None else position)
    plan.set(category_id, "parent_id", node.get("parent_id"), parent_id)
    plan.set(category_id, "order", node.get("order"), order)
    return plan


def plan_delete(snap, category_id, references=None):
    """Remove a category that has no subcategories and nothing linked to it
    (phrases, transcriptions, answers, a table). Deleting with data comes
    with the merge/move dialogs of the next phase."""
    node = snap.get(category_id)
    if category_id == ROOT_ID:
        raise PlanError("The root category can't be deleted")
    if snap.children(category_id):
        raise PlanError(f"“{node.get('name')}” has subcategories; move or delete those first")
    if (references or {}).get(category_id):
        raise PlanError(f"“{node.get('name')}” is linked to {references[category_id]} document(s) "
                        "(phrases, transcriptions, answers or a table); it can't be deleted yet")
    plan = Plan("delete", category_id, f"Delete “{node.get('name')}”", revision=snap.revision)
    plan.changes.append(Change("remove", "Categories", category_id, before=node))
    return plan


def plan_set_type(snap, category_id, is_leaf, references=None):
    """Make a category a research question or a group, while nothing is
    linked to it (links are type-specific: question_ids vs category_ids)."""
    node = snap.get(category_id)
    if category_id == ROOT_ID:
        raise PlanError("The root category is always a group")
    is_leaf = bool(is_leaf)
    kind = "a research question" if is_leaf else "a group"
    plan = Plan("set_type", category_id, f"Make “{node.get('name')}” {kind}", revision=snap.revision)
    if bool(node.get("is_leaf")) == is_leaf:
        return plan
    if (references or {}).get(category_id):
        raise PlanError(f"“{node.get('name')}” is linked to {references[category_id]} document(s); "
                        "changing its type with data comes in the next phase")
    plan.set(category_id, "is_leaf", node.get("is_leaf"), is_leaf)
    return plan


def _table_conflict(snap, category_id):
    """The table category above or below `category_id`, if any (tables
    can't be nested)."""
    for i in _ancestor_ids(snap, category_id) + subtree_ids(snap, category_id)[1:]:
        if snap.nodes[i].get("view_slug"):
            return snap.nodes[i]
    return None


def plan_set_table(snap, category_id, on):
    """Show a category's subtree as an automatic table, or stop doing so.
    Tables can't be nested; tables with a stored layout (the Romani ones)
    aren't switched off here."""
    from data.table_auto import auto_id, auto_slug

    node = snap.get(category_id)
    if category_id == ROOT_ID:
        raise PlanError("The whole project can't be one table; mark its categories instead")
    name = node.get("name")
    plan = Plan("set_table", category_id,
                f"Show “{name}” as a table" if on else f"Stop showing “{name}” as a table",
                revision=snap.revision)
    current = node.get("view_slug")
    if on:
        if current:
            return plan
        other = _table_conflict(snap, category_id)
        if other:
            raise PlanError(f"“{name}” is inside or above the table “{other.get('name')}”; "
                            "tables can't be nested")
        plan.set(category_id, "view_slug", None, auto_slug(category_id))
    else:
        if not current:
            return plan
        if auto_id(current) is None:
            raise PlanError(f"“{name}” has a table with its own layout; it can't be switched off here")
        plan.set(category_id, "view_slug", current, None)
    return plan


def plan_suggest_tables(snap, limit=None):
    """Mark default table categories: each top-level category with at most
    `limit` research questions, bigger ones split at their subcategories.
    Branches that already contain a table, or lie in one, are left alone."""
    from data.table_auto import SUGGEST_LIMIT, auto_slug, count_questions

    limit = limit or SUGGEST_LIMIT
    plan = Plan("suggest_tables", None, "", revision=snap.revision)

    def has_table(cid):
        return any(snap.nodes[i].get("view_slug") for i in subtree_ids(snap, cid))

    def visit(cid):
        n = count_questions(snap, cid) + (1 if snap.nodes[cid].get("is_leaf") else 0)
        if n == 0:
            return
        if not has_table(cid) and (n <= limit or not snap.children(cid)):
            plan.set(cid, "view_slug", None, auto_slug(cid))
            return
        if not snap.nodes[cid].get("view_slug"):
            for child in snap.children(cid):
                if snap.children(child["id"]) or count_questions(snap, child["id"]):
                    visit(child["id"])

    for child in snap.children(ROOT_ID):
        if not child.get("view_slug"):
            visit(child["id"])
    k = len(plan.changes)
    plan.summary = f"Suggest tables: {k} new table{'' if k == 1 else 's'}" if k else "Suggest tables: no changes"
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
    changes = edit.get("changes") or []
    removed = {c.get("doc_id") for c in changes if c.get("kind") == "insert"}
    parent_after = {i: n.get("parent_id") for i, n in snap.nodes.items()}
    for c in changes:
        if c.get("kind") == "set" and c.get("field") == "parent_id":
            parent_after[c["doc_id"]] = c["before"]

    def children_after_undo(cid):
        return [i for i, p in parent_after.items() if p == cid and i not in removed]

    for c in reversed(changes):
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
            if children_after_undo(cid):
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
        _assign_ids(txn, plan)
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


def _assign_ids(db, plan):
    """Replace the placeholder (negative) ids of new categories with ids
    from the counter, everywhere they occur in the plan."""
    temp = [c.doc_id for c in plan.changes if c.kind == "insert" and c.doc_id is not None and c.doc_id < 0]
    if not temp:
        return
    real = dict(zip(temp, allocate_ids(db, len(temp))))

    def fix(value):
        return real.get(value, value) if isinstance(value, int) else value

    for c in plan.changes:
        c.doc_id = fix(c.doc_id)
        if c.kind == "insert":
            c.after = {**c.after, "id": fix(c.after.get("id")), "parent_id": fix(c.after.get("parent_id"))}
        elif c.kind == "set" and c.field == "parent_id":
            c.after = fix(c.after)
    plan.target_id = fix(plan.target_id)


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


SUMMARY_AQL = """
LET ids = @ids
LET qids = @qids
LET masters = (FOR m IN MasterPhrases
                 FILTER (m.question_ids || []) ANY IN ids OR (m.category_ids || []) ANY IN ids
                 RETURN m.phrase_ref)
RETURN {
  master_phrases: LENGTH(masters),
  phrases: LENGTH(FOR s IN SamplePhrases FILTER s.phrase_ref IN masters RETURN 1),
  samples: LENGTH(UNIQUE(FOR s IN SamplePhrases FILTER s.phrase_ref IN masters RETURN s.sample)),
  transcriptions: LENGTH(FOR t IN Transcriptions
                           FILTER (t.question_ids || []) ANY IN ids OR (t.category_ids || []) ANY IN ids
                           RETURN 1),
  answers: LENGTH(FOR a IN Answers FILTER a.question_id IN qids RETURN 1)
}
"""


def subtree_summary(db, snap, category_id):
    """What hangs on a category and everything under it, for the editor's
    side panel: counts of subcategories and linked data, plus the links to
    the category itself (which decide whether it can be deleted or change
    type)."""
    ids = subtree_ids(snap, category_id)
    qids = [i for i in ids if snap.nodes[i].get("is_leaf") is True]
    counts = next(iter(db.aql.execute(SUMMARY_AQL, bind_vars={"ids": ids, "qids": qids})))
    return {
        "id": category_id,
        "path": _path(snap, category_id),
        "groups": len(ids) - len(qids) - (0 if snap.nodes[category_id].get("is_leaf") else 1),
        "questions": len(qids) - (1 if snap.nodes[category_id].get("is_leaf") else 0),
        "direct_links": reference_counts(db, [category_id]).get(category_id, 0),
        **counts,
    }

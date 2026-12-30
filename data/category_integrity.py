"""
Integrity check of the Categories tree and everything that links to it.

``check(db)`` gathers the facts (tree, links, views, counter) and
``check_facts`` turns them into grouped problems, the same shape as the
dataset-upload report (``projects.csv_check``):

    {code, severity: "error"|"warning"|"info", message, count,
     items: [{id, name, note}], more}

Errors break an invariant the editor relies on
(rms/notes/category_table_editor_plan.md §2); warnings are worth fixing;
info is for orientation. Used by ``manage.py check_categories``,
``GET /categories/integrity/`` and the tests.
"""

from dataclasses import dataclass, field

from data.category_ops import COUNTER_KEY, ROOT_ID, Snapshot, load_snapshot
from data.table_auto import auto_id

MAX_ITEMS = 25

# Links to categories: (label, collection, AQL expression for the id list,
# kind the ids must be: "question" | "group").
LINKS = [
    ("MasterPhrases.question_ids", "MasterPhrases", "d.question_ids", "question"),
    ("MasterPhrases.category_ids", "MasterPhrases", "d.category_ids", "group"),
    ("Transcriptions.question_ids", "Transcriptions", "d.question_ids", "question"),
    ("Transcriptions.category_ids", "Transcriptions", "d.category_ids", "group"),
    ("SamplePhrases.question_overrides", "SamplePhrases",
     "UNION_DISTINCT(d.question_overrides.include || [], d.question_overrides.exclude || [])", "question"),
    ("SamplePhrases.category_overrides", "SamplePhrases",
     "UNION_DISTINCT(d.category_overrides.include || [], d.category_overrides.exclude || [])", "group"),
    ("Answers.question_id", "Answers", "[d.question_id]", "question"),
]

_LINK_AQL = """
FOR d IN @@col
  FOR i IN ({expr} || [])
    FILTER i != null
    COLLECT id = i WITH COUNT INTO n
    RETURN [id, n]
"""


@dataclass
class Facts:
    snap: Snapshot
    links: dict = field(default_factory=dict)  # label -> {id: doc count}
    views: list = field(default_factory=list)  # [{slug, spec}]
    counter: int | None = None


def gather(db):
    snap = load_snapshot(db)
    facts = Facts(snap)
    for label, col, expr, _ in LINKS:
        if db.has_collection(col):
            rows = db.aql.execute(_LINK_AQL.format(expr=expr), bind_vars={"@col": col})
            facts.links[label] = {i: n for i, n in rows}
    if db.has_collection("Views"):
        facts.views = list(db.aql.execute("FOR v IN Views RETURN {slug: v.slug, spec: v.spec}"))
    if db.has_collection("Meta"):
        doc = db.collection("Meta").get(COUNTER_KEY)
        facts.counter = doc and doc.get("value")
    return facts


def check(db):
    return check_facts(gather(db))


class _Report:
    def __init__(self, snap):
        self.snap = snap
        self.problems = {}

    def add(self, code, severity, message, category_id=None, note=""):
        p = self.problems.setdefault(code, {"code": code, "severity": severity, "message": message,
                                            "count": 0, "items": [], "more": 0})
        p["count"] += 1
        if len(p["items"]) < MAX_ITEMS:
            node = self.snap.nodes.get(category_id) if category_id is not None else None
            p["items"].append({"id": category_id, "name": node.get("name") if node else None,
                               "note": note})
        else:
            p["more"] += 1

    def result(self):
        rank = {"error": 0, "warning": 1, "info": 2}
        return sorted(self.problems.values(), key=lambda p: (rank[p["severity"]], p["code"]))


def _path(snap, cid):
    names, seen = [], set()
    while cid in snap.nodes and cid not in seen:
        seen.add(cid)
        names.append(snap.nodes[cid].get("name") or "?")
        cid = snap.nodes[cid].get("parent_id")
    return " › ".join(reversed(names))


def _spec_question_ids(spec):
    for section in (spec or {}).get("sections") or []:
        for table in section.get("tables") or []:
            for col in table.get("columns") or []:
                if (col or {}).get("cell") and "questionId" in col["cell"]:
                    yield col["cell"]["questionId"]
            for row in table.get("rows") or []:
                if "questionId" in row:
                    yield row["questionId"]
                for cell in row.get("cells") or []:
                    if cell and "questionId" in cell:
                        yield cell["questionId"]


def check_facts(facts):
    snap = facts.snap
    nodes = snap.nodes
    r = _Report(snap)

    # --- tree -----------------------------------------------------------
    ids = [d["id"] for d in nodes.values()]
    for cid in ids:
        if not isinstance(cid, int) or isinstance(cid, bool) or cid <= 0:
            r.add("tree.bad_id", "error", "Ids must be positive whole numbers", cid, repr(cid))
    roots = [d for d in nodes.values() if d.get("parent_id") is None]
    if [d["id"] for d in roots] != [ROOT_ID]:
        for d in roots:
            if d["id"] != ROOT_ID:
                r.add("tree.extra_root", "error", f"Only category {ROOT_ID} may have no parent", d["id"])
        if ROOT_ID not in nodes or nodes[ROOT_ID].get("parent_id") is not None:
            r.add("tree.root", "error", f"The root category (id {ROOT_ID}, no parent) is missing")
    for d in nodes.values():
        pid = d.get("parent_id")
        if pid is not None and pid not in nodes:
            r.add("tree.missing_parent", "error", "Parent doesn't exist", d["id"], f"parent_id {pid}")
    for d in nodes.values():
        seen, cur = set(), d["id"]
        while cur in nodes and cur not in seen:
            seen.add(cur)
            cur = nodes[cur].get("parent_id")
        if cur in seen and cur == d["id"]:
            r.add("tree.cycle", "error", "Category is its own ancestor", d["id"], _path(snap, d["id"]))

    # --- names, order, aliases -----------------------------------------
    for parent_id, kids in snap._children.items():
        seen_names, seen_orders = {}, {}
        for k in kids:
            name = (k.get("name") or "").strip()
            if not name:
                r.add("names.empty", "error", "Category without a name", k["id"], _path(snap, k["id"]))
            elif name.casefold() in seen_names:
                r.add("names.duplicate_sibling", "warning", "Two categories with the same name at one level",
                      k["id"], f"same as id {seen_names[name.casefold()]}: {_path(snap, k['id'])}")
            else:
                seen_names[name.casefold()] = k["id"]
            order = k.get("order")
            if order is None:
                if k["id"] != ROOT_ID:
                    r.add("order.missing", "warning",
                          "No order set (run manage.py migrate_categories); sorted by id", k["id"])
            elif order in seen_orders:
                r.add("order.duplicate", "warning", "Same order as a sibling; sorted by id between them",
                      k["id"], f"same as id {seen_orders[order]}")
            else:
                seen_orders[order] = k["id"]
    alias_owner = {}
    for d in nodes.values():
        if d.get("tag") is not None:
            r.add("aliases.legacy_tag", "warning",
                  "Old `tag` field (run manage.py migrate_categories to turn it into aliases)", d["id"])
        for a in d.get("aliases") or []:
            other = alias_owner.setdefault(a, d["id"])
            if other != d["id"]:
                r.add("aliases.shared", "warning",
                      "Two categories share a former name; uploads can't tell them apart", d["id"],
                      f"“{a}” also on id {other}")

    # --- counter --------------------------------------------------------
    top = max((i for i in ids if isinstance(i, int)), default=0)
    if facts.counter is not None and facts.counter < top:
        r.add("counter.behind", "error", "The id counter is below the highest id (run migrate_categories)",
              None, f"counter {facts.counter}, highest id {top}")

    # --- links ----------------------------------------------------------
    is_q = {i: d.get("is_leaf") is True for i, d in nodes.items()}
    for label, _, _, kind in LINKS:
        for cid, n in sorted(facts.links.get(label, {}).items(), key=lambda x: str(x[0])):
            if cid not in nodes:
                r.add(f"links.missing:{label}", "error", f"{label} links to a category that doesn't exist",
                      None, f"id {cid} ({n} documents)")
            elif kind == "question" and not is_q[cid]:
                r.add(f"links.not_question:{label}", "error",
                      f"{label} must link to research questions, this is a group", cid, f"{n} documents")
            elif kind == "group" and is_q[cid]:
                r.add(f"links.not_group:{label}", "error",
                      f"{label} must link to groups, this is a research question", cid, f"{n} documents")

    # --- tables ---------------------------------------------------------
    table_nodes = {i for i, d in nodes.items() if d.get("view_slug")}
    views_by_slug = {v.get("slug"): v for v in facts.views}

    def table_ancestor(cid):
        """Nearest table node above `cid` (excluding itself)."""
        seen, cur = {cid}, nodes[cid].get("parent_id")
        while cur in nodes and cur not in seen:
            if cur in table_nodes:
                return cur
            seen.add(cur)
            cur = nodes[cur].get("parent_id")
        return None

    for cid in sorted(table_nodes):
        outer = table_ancestor(cid)
        if outer is not None:
            r.add("tables.nested", "error", "Table inside another table", cid, f"inside id {outer}")
        auto = auto_id(nodes[cid]["view_slug"])
        if auto is not None:  # generated from the tree when opened: nothing stored to check
            if auto != cid:
                r.add("tables.auto_mismatch", "error", "Automatic table named after another category", cid,
                      nodes[cid]["view_slug"])
            continue
        view = views_by_slug.get(nodes[cid]["view_slug"])
        if view is None:
            r.add("tables.view_missing", "error", "Marked as a table, but its view doesn't exist", cid,
                  nodes[cid]["view_slug"])
            continue
        for qid in sorted(set(_spec_question_ids(view.get("spec"))), key=str):
            if qid not in nodes:
                r.add("tables.cell_missing", "error", "A table cell refers to a category that doesn't exist",
                      cid, f"view {view.get('slug')}: id {qid}")
            elif qid != cid and not _under(nodes, qid, cid):
                r.add("tables.cell_outside", "error", "A table cell refers to a question outside the table",
                      cid, f"view {view.get('slug')}: id {qid} ({_path(snap, qid)})")
    shown = {nodes[i]["view_slug"] for i in table_nodes}
    for v in facts.views:  # (Views.parent_id is legacy and unused: the link is view_slug)
        if v.get("slug") not in shown:
            r.add("tables.view_orphan", "warning", "A view no category shows", None,
                  f"view {v.get('slug')}")
    if table_nodes:
        for cid in sorted(nodes):
            if is_q[cid] and cid not in table_nodes and table_ancestor(cid) is None:
                r.add("tables.uncovered", "info", "Research question in no table", cid, _path(snap, cid))
    return r.result()


def _under(nodes, cid, ancestor):
    seen, cur = set(), nodes[cid].get("parent_id")
    while cur in nodes and cur not in seen:
        if cur == ancestor:
            return True
        seen.add(cur)
        cur = nodes[cur].get("parent_id")
    return False

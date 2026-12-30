"""
The category tree as an indented text outline, for download, editing in any
text editor, and upload (rms/notes/category_table_editor_plan.md §9).

    # Categories of Kurdish dialects
    # revision: _mqE_2eW---
    morphs  #2
      comp-fact  #3 ?
      Case
        dat  #5 ?
        Oblique ?

- one line per category; indentation (spaces or tabs, consistently) is the
  level; the root (the project) is not listed;
- ``#12`` at the end: the category's id. Lines without an id are new;
- ``?`` at the end: a research question (otherwise a group);
- ``[table]``: shown on table categories; ignored on upload;
- lines starting with ``#`` and a space are comments.

An upload is compared with the current tree by id and becomes one plan of
the usual changes: create, rename (old name kept as alias), move, reorder,
group <-> question (only while nothing is linked). Categories missing from
the file are listed; with ``delete_missing`` the ones without data are
removed, the others stay where they are.
"""

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone

from data.category_ops import (
    MAX_NAME, ORDER_STEP, ROOT_ID, Change, Plan, PlanError, _path,
)

INDENT = "  "
_TOKEN_RE = re.compile(r"\s+(\?|\[table\]|#\d+)$")
_REVISION_RE = re.compile(r"^#\s*revision:\s*(\S+)\s*$")


class OutlineError(PlanError):
    """The file can't be used; `problems` lists [{row, message}]."""

    def __init__(self, problems):
        self.problems = problems
        super().__init__(f"The outline has {len(problems)} problem(s)")


def hidden(node):
    """Romani's Sample Details / Source meta pages aren't categories."""
    return (node.get("path") or "").startswith("browse/meta/")


def export_outline(snap):
    root = snap.nodes.get(ROOT_ID, {})
    lines = [
        f"# Categories of {root.get('name') or 'this project'}",
        f"# exported {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')} UTC",
        f"# revision: {snap.revision}",
        "# One line per category; indentation = level. #12 = id (keep it), ? = research question.",
        "# New line without an id = new category. Lines starting with '# ' are comments.",
        "",
    ]

    def walk(parent_id, depth):
        for c in snap.children(parent_id):
            if hidden(c):
                continue
            flags = f"  #{c['id']}" + (" ?" if c.get("is_leaf") is True else "") + \
                (" [table]" if c.get("view_slug") else "")
            lines.append(f"{INDENT * depth}{c.get('name') or ''}{flags}")
            walk(c["id"], depth + 1)

    walk(ROOT_ID, 0)
    return "\n".join(lines) + "\n"


@dataclass
class Line:
    row: int
    level: int
    name: str
    id: int | None
    is_leaf: bool
    parent: int | None = None  # index of the parent line


def parse_outline(text):
    """[Line] plus the revision named in the header (or None). Raises
    OutlineError for indentation and syntax problems."""
    lines, problems, revision = [], [], None
    widths = []  # indentation widths of the open levels
    for row, raw in enumerate(text.splitlines(), start=1):
        if not raw.strip():
            continue
        stripped = raw.strip()
        if stripped == "#" or stripped.startswith("# "):
            m = _REVISION_RE.match(stripped)
            if m:
                revision = m.group(1)
            continue
        width = len(raw.expandtabs(4)) - len(raw.expandtabs(4).lstrip())
        rest, cid, is_leaf = stripped, None, False
        while True:
            m = _TOKEN_RE.search(rest)
            if not m:
                break
            token = m.group(1)
            if token == "?":
                is_leaf = True
            elif token.startswith("#"):
                if cid is not None:
                    problems.append({"row": row, "message": "Two ids on one line"})
                cid = int(token[1:])
            rest = rest[:m.start()]
        name = " ".join(rest.split())
        if re.fullmatch(r"#\d+", name):  # a line that is only an id
            name = ""
        if not name:
            problems.append({"row": row, "message": "No name"})
        elif len(name) > MAX_NAME:
            problems.append({"row": row, "message": f"Name longer than {MAX_NAME} characters"})

        if not widths:
            widths = [width]
        elif width > widths[-1]:
            widths.append(width)
        else:
            while widths and width < widths[-1]:
                widths.pop()
            if not widths or width != widths[-1]:
                problems.append({"row": row, "message": "Indentation doesn't line up with any line above"})
                widths = (widths or []) + [width]
        level = len(widths) - 1
        parent = None
        if level > 0:
            parent = next(i for i in range(len(lines) - 1, -1, -1) if lines[i].level == level - 1)
        lines.append(Line(row, level, name, cid, is_leaf, parent))
    if problems:
        raise OutlineError(problems)
    return lines, revision


def plan_outline(snap, text, references=None, delete_missing=False):
    """(Plan, report) turning the current tree into the uploaded outline.
    report: {stale, created, renamed, moved, retyped, reordered, deleted,
    missing: [{id, name, path, links, deletable}]}. Raises OutlineError."""
    references = references or {}
    lines, revision = parse_outline(text)
    problems = []

    seen = {}
    for ln in lines:
        if ln.id is None:
            continue
        if ln.id == ROOT_ID:
            problems.append({"row": ln.row, "message": f"#{ROOT_ID} is the project itself; leave it out"})
        elif ln.id not in snap.nodes or hidden(snap.nodes[ln.id]):
            problems.append({"row": ln.row, "message": f"There is no category #{ln.id} (deleted, or from "
                                                       "another project?). Remove the id to create it anew"})
        elif ln.id in seen:
            problems.append({"row": ln.row, "message": f"#{ln.id} is also on row {seen[ln.id]}"})
        else:
            seen[ln.id] = ln.row

    # Placeholder ids for new lines; the parent of each line in the result.
    temp = iter(range(-1, -len(lines) - 1, -1))
    ids = [ln.id if ln.id is not None else next(temp) for ln in lines]
    parent_of = [ROOT_ID if ln.parent is None else ids[ln.parent] for ln in lines]

    names = defaultdict(dict)
    for i, ln in enumerate(lines):
        key = ln.name.casefold()
        if key in names[parent_of[i]]:
            problems.append({"row": ln.row, "message": f"“{ln.name}” appears twice at this level "
                                                       f"(also row {names[parent_of[i]][key]})"})
        else:
            names[parent_of[i]][key] = ln.row
    for i, ln in enumerate(lines):
        node = snap.nodes.get(ln.id)
        if node is not None and bool(node.get("is_leaf")) != ln.is_leaf and references.get(ln.id):
            kind = "a research question" if node.get("is_leaf") else "a group"
            problems.append({"row": ln.row, "message": f"“{node.get('name')}” is {kind} with linked data; "
                                                       f"{'keep' if node.get('is_leaf') else 'leave out'} the ? "
                                                       "(changing the type with data comes later)"})
    if problems:
        raise OutlineError(sorted(problems, key=lambda p: p["row"]))

    plan = Plan("outline", None, "", revision=snap.revision)
    report = {"stale": bool(revision and revision != snap.revision), "created": [], "renamed": [],
              "moved": [], "retyped": [], "reordered": 0, "deleted": [], "missing": []}
    listed = {ln.id for ln in lines if ln.id is not None}

    # Missing categories: deletable when unused and everything under them
    # goes too (or was moved elsewhere in the file).
    missing = [i for i, n in snap.nodes.items() if i != ROOT_ID and i not in listed and not hidden(n)]
    deletable = {}

    def can_delete(cid):
        if cid not in deletable:
            deletable[cid] = not references.get(cid) and all(
                c["id"] in listed or can_delete(c["id"]) for c in snap.children(cid))
        return deletable[cid]

    for cid in missing:
        can_delete(cid)
    to_delete = {cid for cid in missing if delete_missing and deletable[cid]}
    for cid in sorted(missing, key=lambda i: _path(snap, i)):
        report["missing"].append({"id": cid, "name": snap.nodes[cid].get("name"), "path": _path(snap, cid),
                                  "links": references.get(cid, 0), "deletable": deletable[cid]})

    # New and changed categories.
    for i, ln in enumerate(lines):
        node = snap.nodes.get(ln.id)
        if node is None:
            doc = {"id": ids[i], "name": ln.name, "parent_id": parent_of[i], "is_leaf": ln.is_leaf,
                   "order": None, "aliases": []}
            plan.changes.append(Change("insert", "Categories", ids[i], after=doc))
            report["created"].append({"row": ln.row, "name": ln.name})
            continue
        if node.get("name") != ln.name:
            plan.set(ln.id, "name", node.get("name"), ln.name)
            aliases = list(node.get("aliases") or [])
            if node.get("name") and node["name"] not in aliases:
                plan.set(ln.id, "aliases", node.get("aliases"), aliases + [node["name"]])
            report["renamed"].append({"id": ln.id, "from": node.get("name"), "to": ln.name})
        if node.get("parent_id") != parent_of[i]:
            plan.set(ln.id, "parent_id", node.get("parent_id"), parent_of[i])
            new_parent = lines[ln.parent].name if ln.parent is not None else "(top level)"
            report["moved"].append({"id": ln.id, "name": ln.name, "from": _path(snap, node.get("parent_id"))
                                    or "(top level)", "to": new_parent})
        if bool(node.get("is_leaf")) != ln.is_leaf:
            plan.set(ln.id, "is_leaf", node.get("is_leaf"), ln.is_leaf)
            report["retyped"].append({"id": ln.id, "name": ln.name,
                                      "to": "research question" if ln.is_leaf else "group"})

    # Order: the file's order, then missing categories that stay, as they were.
    inserts = {c.doc_id: c for c in plan.changes if c.kind == "insert"}
    children = defaultdict(list)
    for i in range(len(lines)):
        children[parent_of[i]].append(ids[i])
    for cid in missing:
        if cid not in to_delete:
            children[snap.nodes[cid].get("parent_id")].append(cid)
    for parent, kids in children.items():
        current = [snap.nodes[k].get("order") for k in kids if k not in inserts]
        in_order = not any(k in inserts for k in kids) and None not in current and current == sorted(set(current))
        if in_order:
            continue
        changed = False
        for pos, k in enumerate(kids):
            order = (pos + 1) * ORDER_STEP
            if k in inserts:
                inserts[k].after["order"] = order
            elif snap.nodes[k].get("order") != order:
                plan.set(k, "order", snap.nodes[k].get("order"), order)
                changed = True
        report["reordered"] += changed

    # Deletions, deepest first.
    for cid in sorted(to_delete, key=lambda i: -len(_path(snap, i).split(" › "))):
        plan.changes.append(Change("remove", "Categories", cid, before=snap.nodes[cid]))
        report["deleted"].append({"id": cid, "name": snap.nodes[cid].get("name"), "path": _path(snap, cid)})

    parts = [f"{len(report[k])} {label}" for k, label in
             (("created", "new"), ("renamed", "renamed"), ("moved", "moved"), ("retyped", "type changed"),
              ("deleted", "deleted")) if report[k]]
    if report["reordered"]:
        parts.append(f"order changed in {report['reordered']} place(s)")
    plan.summary = "Upload outline: " + (", ".join(parts) if parts else "no changes")
    return plan, report

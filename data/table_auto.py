"""
Automatic tables: a category marked as a table (``view_slug`` = ``auto-<id>``)
is shown as a table generated from its subtree whenever it is opened, so it
follows every category edit without being stored.

Layout (spec v1, see ``data.table_spec``):

- sections: research questions directly under the table category come first,
  as one untitled section; then every subcategory with research questions
  below it is a section headed by its name (in sibling order). A table
  category that is itself a research question is its own first row.
- rows: one per research question, labelled with its path below the section
  (the renderer merges equal leading labels).
- one column, the answer's ``form``.

Default table categories (``suggest_tables``): each top-level category with at
most SUGGEST_LIMIT research questions becomes a table; bigger ones are split
at their subcategories, recursively.
"""

AUTO_PREFIX = "auto-"
SUGGEST_LIMIT = 80
FORM_FIELD = "form"


def auto_slug(category_id):
    return f"{AUTO_PREFIX}{category_id}"


def auto_id(slug):
    """The category id of an automatic table slug, else None."""
    if isinstance(slug, str) and slug.startswith(AUTO_PREFIX) and slug[len(AUTO_PREFIX):].isdigit():
        return int(slug[len(AUTO_PREFIX):])
    return None


def question_rows(snap, node_id, prefix=()):
    """[(labels, question id)] for every research question in the subtree
    below `node_id` (the node itself excluded), in tree order."""
    rows = []
    for child in snap.children(node_id):
        labels = (*prefix, child.get("name") or "")
        if child.get("is_leaf"):
            rows.append((list(labels), child["id"]))
        rows.extend(question_rows(snap, child["id"], labels))
    return rows


def count_questions(snap, node_id):
    return len(question_rows(snap, node_id))


def _table(rows):
    width = max((len(labels) for labels, _ in rows), default=1)
    corner = {"label": ""} if width == 1 else {"label": "", "colspan": width}
    return {
        "kind": "template",
        "caption": None,
        "rowHeaderWidth": width,
        "columnHeader": [[corner, {"label": "Form"}]],
        "columns": [{"cell": {"field": FORM_FIELD, "layout": "inline"}}],
        "multiAnswer": "rows",
        "rows": [{"labels": labels, "questionId": qid} for labels, qid in rows],
    }


def auto_spec(snap, node_id):
    """The spec of the automatic table of category `node_id`."""
    node = snap.get(node_id)
    loose = [([node.get("name") or ""], node_id)] if node.get("is_leaf") else []
    grouped = []
    for child in snap.children(node_id):
        below = question_rows(snap, child["id"])
        own = [([child.get("name") or ""], child["id"])] if child.get("is_leaf") else []
        if below:
            grouped.append({"heading": child.get("name") or "", "tables": [_table(own + below)]})
        else:
            loose.extend(own)
    # Questions directly under the table first, as one untitled section.
    sections = ([{"heading": None, "tables": [_table(loose)]}] if loose else []) + grouped
    if not sections:  # no research questions yet: an empty table
        sections.append({"heading": None, "tables": [_table([])]})
    return {"schemaVersion": 1, "title": node.get("name") or "", "sections": sections}


def auto_view(snap, node_id):
    """The /views/ representation of an automatic table."""
    return {
        "slug": auto_slug(node_id),
        "title": snap.get(node_id).get("name") or "",
        "mode": "auto",
        "category_id": node_id,
        "schema_version": 1,
        "spec": auto_spec(snap, node_id),
        "content": "",
    }

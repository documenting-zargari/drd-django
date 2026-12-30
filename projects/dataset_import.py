"""
Load a language project from one long-format CSV, one row per (sample,
prompt) answer, e.g. the Kurdish and Arabic dialect files. The first upload
creates everything; later uploads add new samples (see `Existing`).

    sample,lat,lon,location,tag,phrase_text,phrase
    K001,37.1,42.6,Zakho,"pos-pron,verb-past-tr",I saw them,min ew dîtin

From that it builds the whole project:

- Samples        one per `sample` (coordinates from lat/lon, `location`,
                 and the optional ISO alpha-2 `country_code` for the flag)
- Categories     from the comma-separated `tag`s, split into levels at the
                 separator, to any depth; every separator starts a level.
                 With every_level=False, levels holding a single category
                 are merged instead: tags sharing a start ("phon-velar",
                 "phon-lateral") are grouped under a parent category named
                 after it ("phon"); "SR-LOC-H-A" and "SR-LOC-V-C" become
                 SR › LOC › H-A and SR › LOC › V-C. A start used by only one
                 tag isn't a group (the rest of the tag stays in its name),
                 and a level with a single sub-group is folded into it. Every
                 tag category is a research question (is_leaf).
- MasterPhrases  one per distinct `phrase_text` (the English prompt), linked
                 to its tags' categories via question_ids. When a sample has
                 the same prompt more than once, the second occurrence is a
                 separate master phrase (two questionnaire items that share
                 an English text).
- SamplePhrases  one per row with a non-empty `phrase`.

`build_plan` is pure (no database) so a dry run can show exactly what an
import would write; `apply_plan` writes it.
"""

import uuid
from collections import Counter, OrderedDict, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone

from data.category_ops import COUNTER_KEY, ORDER_STEP
from data.country_codes import normalize_country_code
from projects.csv_check import (  # noqa: F401 (DatasetError re-exported)
    DatasetError,
    Problems,
    check_rows,
    read_csv,
)

ROOT_CATEGORY_ID = 1
TARGET_COLLECTIONS = ("Categories", "MasterPhrases", "Samples", "SamplePhrases")


def parse(raw, separator="-", visible=True, existing=None, every_level=True):
    """Read, check and plan an upload in one go. Raises DatasetError with
    row-by-row problems when the file has errors."""
    existing = existing or Existing()
    problems = Problems()
    table = read_csv(raw, problems)
    check_rows(table, problems, existing.samples,
               {ref: m["english"] for ref, m in existing.by_ref.items()})
    problems.raise_if_errors()
    return build_plan(table, problems, separator=separator, visible=visible, existing=existing,
                      every_level=every_level)


def _float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _tags(value):
    return [t.strip() for t in (value or "").split(",") if t.strip()]


@dataclass
class Existing:
    """What a project already holds, so an upload adds to it instead of
    duplicating: prompts are matched by their English text, tags by the
    `aliases` stored on each category (import strings and former names), and
    samples already present are refused."""

    samples: set = field(default_factory=set)
    masters: dict = field(default_factory=dict)  # english -> {"phrase_ref", "question_ids"} (first by text)
    by_ref: dict = field(default_factory=dict)  # phrase_ref -> {"phrase_ref", "english", "question_ids"}
    tags: dict = field(default_factory=dict)  # tag -> category id
    categories: dict = field(default_factory=dict)  # id -> {"name", "parent_id", "is_leaf", "aliases", "order"}
    next_category_id: int = ROOT_CATEGORY_ID + 1
    next_ref: int = 1


def load_existing(db):
    ex = Existing()
    ex.samples = set(db.aql.execute("FOR s IN Samples RETURN s.sample_ref"))
    for m in db.aql.execute("FOR m IN MasterPhrases RETURN {e: m.english, r: m.phrase_ref, q: m.question_ids}"):
        entry = {"phrase_ref": m["r"], "english": m["e"] or "", "question_ids": m["q"] or []}
        ex.by_ref[m["r"]] = entry
        ex.masters.setdefault(entry["english"], entry)
        if str(m["r"]).isdigit():
            ex.next_ref = max(ex.next_ref, int(m["r"]) + 1)
    for c in db.aql.execute("FOR c IN Categories RETURN {id: c.id, name: c.name, p: c.parent_id, "
                            "aliases: APPEND(c.aliases || [], c.tag ? [c.tag] : [], true), "
                            "leaf: c.is_leaf, order: c.order}"):
        ex.next_category_id = max(ex.next_category_id, (c["id"] or 0) + 1)
        for alias in c["aliases"]:
            ex.tags.setdefault(alias, c["id"])
        if c["id"] != ROOT_CATEGORY_ID:
            ex.categories[c["id"]] = {"name": c["name"] or "", "parent_id": c["p"], "is_leaf": bool(c["leaf"]),
                                      "aliases": c["aliases"], "order": c["order"]}
    # Ids of deleted categories are never reused: start above the id counter.
    if db.has_collection("Meta"):
        counter = db.collection("Meta").get(COUNTER_KEY)
        if counter:
            ex.next_category_id = max(ex.next_category_id, counter["value"] + 1)
    return ex


def _path_name(categories, cid):
    """'Semantic Role › Location' for an existing category id."""
    names = []
    while cid in categories:
        names.append(categories[cid]["name"])
        cid = categories[cid]["parent_id"]
    return " › ".join(reversed(names))


def _category_tree(tags, separator, existing, every_level=True):
    """New category docs for the tags the project doesn't have yet, updates
    to existing ones, and {tag: category id} for all `tags`.

    Each tag is split into levels at `separator` and placed level by level.
    With `every_level` (the default) every separator starts a new level.
    Without it, levels that would hold a single category are merged:
    - a start shared by two or more tags becomes a group category; a tag that
      is itself such a start ("AC" next to "AC-M", "AC-T") is that group;
    - a start used by a single tag isn't a group: the tag becomes one
      category named after the rest of it ("pos-pron" stays whole);
    - a group with no tag of its own whose tags all continue the same way is
      folded into that next level ("Form I: Verb inflection" as one level
      rather than Form I › Verb inflection with nothing else under Form I);
    - a level matching an existing category (by name, including folded
      names) is that category, so later uploads add to the same tree."""
    tag_ids = {t: existing.tags[t] for t in tags if t in existing.tags}
    categories, updates, next_id = [], [], existing.next_category_id

    children_of = defaultdict(dict)  # existing parent id -> {name or former name: id}
    last_order = defaultdict(int)  # parent id -> highest sibling order
    for cid, c in existing.categories.items():
        for alias in c["aliases"]:  # a renamed group is still found under its old name
            children_of[c["parent_id"]].setdefault(alias, cid)
        last_order[c["parent_id"]] = max(last_order[c["parent_id"]], c["order"] or 0)
    for cid, c in existing.categories.items():
        children_of[c["parent_id"]][c["name"]] = cid

    def add(name, parent_id, is_leaf, tag=None):
        nonlocal next_id
        last_order[parent_id] += ORDER_STEP
        doc = {"id": next_id, "name": name, "parent_id": parent_id, "is_leaf": is_leaf,
               "order": last_order[parent_id], "aliases": [tag] if tag else []}
        if tag:
            tag_ids[tag] = next_id
        categories.append(doc)
        next_id += 1
        return doc["id"]

    def levels(tag):
        parts = tag.split(separator) if separator else [tag]
        return parts if all(parts) else [tag]  # "a--b", "-a": not split

    def place(parent_id, items):
        """items: [(levels, tag)] to put under parent_id; levels non-empty."""
        # Levels that are an existing category go into it.
        rest = []
        into_existing = defaultdict(list)
        known = children_of.get(parent_id, {})
        for lv, tag in items:
            match = max((n for n in known if lv[:len(levels(n))] == levels(n)),
                        key=lambda n: len(levels(n)), default=None)
            if match is None:
                rest.append((lv, tag))
            else:
                into_existing[match].append((lv[len(levels(match)):], tag))
        for name in sorted(into_existing):
            cid = known[name]
            deeper = []
            for lv, tag in into_existing[name]:
                if lv:
                    deeper.append((lv, tag))
                else:  # the tag is the existing category: make it a question
                    tag_ids[tag] = cid
                    if tag not in existing.categories[cid]["aliases"]:
                        updates.append({"id": cid, "is_leaf": True, "tag": tag})
            if deeper:
                place(cid, deeper)

        by_head = defaultdict(list)
        for lv, tag in rest:
            by_head[lv[0]].append((lv, tag))
        for head in sorted(by_head):
            group = by_head[head]
            own = next((tag for lv, tag in group if len(lv) == 1), None)
            deeper = [(lv[1:], tag) for lv, tag in group if len(lv) > 1]
            if every_level:
                if deeper:
                    place(add(head, parent_id, bool(own), own), deeper)
                else:
                    add(head, parent_id, True, own)
            elif len(deeper) < 2:
                if own:
                    add(head, parent_id, True, own)
                for lv, tag in deeper:  # a start used once: keep the rest whole
                    add(separator.join([head] + lv), parent_id, True, tag)
            elif not own and len({lv[0] for lv, _ in deeper}) == 1:
                place(parent_id, [([separator.join([head, lv[0]])] + lv[1:], tag) for lv, tag in deeper])
            else:
                place(add(head, parent_id, bool(own), own), deeper)

    place(ROOT_CATEGORY_ID, [(levels(t), t) for t in tags if t not in existing.tags])
    return categories, updates, tag_ids


def build_plan(table, problems, separator="-", visible=True, existing=None, every_level=True):
    """Everything an upload of the (already checked) `table` would write,
    plus grouped warnings and stats. `existing` (see load_existing) makes it
    an addition to a project that has data."""
    existing = existing or Existing()
    rows = [r for r in table.rows if not r.get("_duplicate")]

    samples = OrderedDict()
    for r in rows:
        samples.setdefault(r["sample"], r)
    sample_docs = []
    for ref, r in samples.items():
        lat_f, lon_f = _float(r.get("lat")), _float(r.get("lon"))
        location = r.get("location", "")
        doc = {
            "_key": ref, "sample_ref": ref, "location": location, "dialect_name": location,
            "visible": "Yes" if visible else "No", "migrant": "No", "source_type": "Dataset import",
        }
        country_code = normalize_country_code(r.get("country_code"))
        if country_code:
            doc["country_code"] = country_code
        if lat_f is not None and lon_f is not None:
            doc["coordinates"] = {"latitude": lat_f, "longitude": lon_f}
        sample_docs.append(doc)

    # Master phrases. With a phrase_ref column the file numbers them itself;
    # otherwise one per prompt, numbered here, where a prompt repeated within
    # a sample is a further item ("text #2").
    explicit = "phrase_ref" in table.columns
    occurrence = Counter()
    row_master = []
    masters = OrderedDict()  # key -> set of tag strings
    first_row, english_of = {}, {}
    for r in rows:
        if explicit:
            key = ("ref", r["phrase_ref"])
            english_of.setdefault(key, r["phrase_text"])
        else:
            occurrence[(r["sample"], r["phrase_text"])] += 1
            n = occurrence[(r["sample"], r["phrase_text"])]
            key = (r["phrase_text"], n)
            english_of.setdefault(key, r["phrase_text"] if n == 1 else f"{r['phrase_text']} #{n}")
            if n > 1:
                problems.warn(
                    "prompt_repeated",
                    "The same phrase text occurs more than once for a sample (with different phrases). Each further "
                    "occurrence becomes its own master phrase, numbered #2, #3 … If they are different questionnaire "
                    "items, add a phrase_ref column with their numbers; if they are the same question, keep only "
                    "one row.",
                    row=r["_row"], column="phrase_text", value=r["phrase_text"], note=f"sample {r['sample']}, #{n}",
                )
        masters.setdefault(key, set()).add(r.get("tag", ""))
        first_row.setdefault(key, r["_row"])
        row_master.append(key)
    for key, tags in masters.items():
        if len(tags) > 1:
            problems.warn(
                "prompt_mixed_tags",
                "A master phrase has different tags in different rows. It gets all of them; if that's not intended, "
                "make the tag column the same in all its rows.",
                row=first_row[key], column="tag", value=english_of[key],
                note=" | ".join(sorted(t or "(empty)" for t in tags)),
            )

    all_tags = sorted({t for tags in masters.values() for s in tags for t in _tags(s)})
    categories, category_updates, tag_ids = _category_tree(all_tags, separator, existing, every_level)

    master_docs, master_updates, ref_of = [], [], {}
    matched, next_ref = 0, existing.next_ref
    by_ref = existing.by_ref or {m["phrase_ref"]: m for m in existing.masters.values()}
    for key, tag_strings in masters.items():
        english = english_of[key]
        qids = sorted({tag_ids[t] for s in tag_strings for t in _tags(s)})
        # The checks guarantee a given number matches the project's prompt.
        old = by_ref.get(key[1]) if explicit else existing.masters.get(english)
        if old:
            matched += 1
            ref_of[key] = old["phrase_ref"]
            merged = sorted(set(old["question_ids"]) | set(qids))
            if merged != sorted(old["question_ids"]):
                master_updates.append({"phrase_ref": old["phrase_ref"], "question_ids": merged,
                                       "previous": old["question_ids"]})
            continue
        if explicit:
            ref = key[1]
        else:
            ref = str(next_ref)
            next_ref += 1
        ref_of[key] = ref
        if not qids:
            problems.warn("prompt_untagged",
                          "These master phrases have no tag, so they won't appear under any category. Add a tag if they "
                          "should.", row=first_row[key], column="tag", value=english)
        master_docs.append({
            "_key": ref, "phrase_ref": ref, "english": english,
            "conjugated": False, "question_ids": qids, "category_ids": [],
        })

    phrase_docs, empty = [], 0
    for r, key in zip(rows, row_master):
        if not r["phrase"]:
            empty += 1
            continue
        ref = ref_of[key]
        phrase_docs.append({
            "_key": f"{r['sample']}_{ref}", "sample": r["sample"], "phrase_ref": ref, "phrase": r["phrase"],
            "question_overrides": {"include": [], "exclude": []},
            "category_overrides": {"include": [], "exclude": []},
        })

    return {
        "categories": categories,
        "category_updates": category_updates,
        "master_phrases": master_docs,
        "master_updates": master_updates,
        "samples": sample_docs,
        "sample_phrases": phrase_docs,
        "warnings": problems.warnings,
        "stats": {
            "rows": len(table.rows),
            "samples": len(sample_docs),
            "categories": len(categories),
            "research_questions": sum(1 for c in categories if c["is_leaf"]),
            "master_phrases": len(master_docs),
            "matched_master_phrases": matched,
            "sample_phrases": len(phrase_docs),
            "skipped_empty": empty,
        },
    }


def category_outline(plan, existing=None):
    """The new categories as nested {name, tag, under, children} for a
    preview; `under` names the existing parent a new branch is added to."""
    known = existing.categories if existing else {}
    nodes = {c["id"]: {"name": c["name"], "tag": (c.get("aliases") or [None])[0], "under": None, "children": []}
             for c in plan["categories"]}
    roots = []
    for c in plan["categories"]:
        parent = nodes.get(c["parent_id"])
        if parent:
            parent["children"].append(nodes[c["id"]])
        else:
            nodes[c["id"]]["under"] = _path_name(known, c["parent_id"]) or None
            roots.append(nodes[c["id"]])
    return roots


def existing_data(db):
    """{collection: count} of the target collections that already hold data
    (the root category alone doesn't count)."""
    found = {}
    for name in TARGET_COLLECTIONS:
        count = db.collection(name).count()
        if name == "Categories":
            count -= db.collection(name).find({"id": ROOT_CATEGORY_ID}).count()
        if count > 0:
            found[name] = count
    return found


def apply_plan(db, plan, username=""):
    """Write the plan. Every new document carries the batch id; on a failed
    write everything of this batch is removed and updated documents are
    restored."""
    batch_id = str(uuid.uuid4())
    writes = (
        ("Categories", plan["categories"]),
        ("MasterPhrases", plan["master_phrases"]),
        ("Samples", plan["samples"]),
        ("SamplePhrases", plan["sample_phrases"]),
    )
    done_updates = []
    try:
        for name, docs in writes:
            stamped = [dict(d, import_batch_id=batch_id) for d in docs]
            for start in range(0, len(stamped), 5000):
                result = db.collection(name).insert_many(stamped[start:start + 5000])
                failed = [r for r in result if isinstance(r, Exception)]
                if failed:
                    raise failed[0]
        for u in plan.get("master_updates", []):
            _set_question_ids(db, u["phrase_ref"], u["question_ids"])
            done_updates.append(u)
        for u in plan.get("category_updates", []):
            db.aql.execute("FOR c IN Categories FILTER c.id == @id "
                           "UPDATE c WITH {is_leaf: true, aliases: APPEND(c.aliases || [], [@tag], true)} "
                           "IN Categories", bind_vars={"id": u["id"], "tag": u["tag"]})
    except Exception:
        for u in done_updates:
            _set_question_ids(db, u["phrase_ref"], u["previous"])
        remove_batch(db, batch_id)
        raise

    db.collection("ImportBatches").insert({
        "batch_id": batch_id,
        "kind": "dataset",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "created_by": username,
        "stats": plan["stats"],
        "warnings": plan["warnings"],
        "rolled_back": False,
    })
    return batch_id


def _set_question_ids(db, phrase_ref, question_ids):
    db.aql.execute("FOR m IN MasterPhrases FILTER m.phrase_ref == @r UPDATE m WITH {question_ids: @q} "
                   "IN MasterPhrases", bind_vars={"r": phrase_ref, "q": question_ids})


def remove_batch(db, batch_id):
    for name in TARGET_COLLECTIONS:
        db.aql.execute(
            f"FOR d IN {name} FILTER d.import_batch_id == @b REMOVE d IN {name}",
            bind_vars={"b": batch_id},
        )

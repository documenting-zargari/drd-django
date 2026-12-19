"""
Load a language project from one long-format CSV, one row per (sample,
prompt) answer, e.g. the Kurdish and Arabic dialect files. The first upload
creates everything; later uploads add new samples (see `Existing`).

    sample,lat,lon,location,tag,phrase_text,phrase
    K001,37.1,42.6,Zakho,"pos-pron,verb-past-tr",I saw them,min ew dîtin

From that it builds the whole project:

- Samples        one per `sample` (coordinates from lat/lon, `location`,
                 and the optional ISO alpha-2 `country_code` for the flag)
- Categories     from the comma-separated `tag`s. Tags sharing a prefix
                 ("phon-velar", "phon-lateral") are grouped under a parent
                 category named after the prefix ("phon"); a tag without a
                 shared prefix is a top-level category. Every tag category is
                 a research question (is_leaf).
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

from data.country_codes import normalize_country_code
from projects.csv_check import (  # noqa: F401 (DatasetError re-exported)
    DatasetError,
    Problems,
    check_rows,
    read_csv,
)

ROOT_CATEGORY_ID = 1
TARGET_COLLECTIONS = ("Categories", "MasterPhrases", "Samples", "SamplePhrases")


def parse(raw, separator="-", visible=True, existing=None):
    """Read, check and plan an upload in one go. Raises DatasetError with
    row-by-row problems when the file has errors."""
    existing = existing or Existing()
    problems = Problems()
    table = read_csv(raw, problems)
    check_rows(table, problems, existing.samples,
               {ref: m["english"] for ref, m in existing.by_ref.items()})
    problems.raise_if_errors()
    return build_plan(table, problems, separator=separator, visible=visible, existing=existing)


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
    `tag` stored on each category, and samples already present are refused."""

    samples: set = field(default_factory=set)
    masters: dict = field(default_factory=dict)  # english -> {"phrase_ref", "question_ids"} (first by text)
    by_ref: dict = field(default_factory=dict)  # phrase_ref -> {"phrase_ref", "english", "question_ids"}
    tags: dict = field(default_factory=dict)  # tag -> category id
    groups: dict = field(default_factory=dict)  # top-level category name -> {"id", "is_leaf"}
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
                            "tag: c.tag, leaf: c.is_leaf}"):
        ex.next_category_id = max(ex.next_category_id, (c["id"] or 0) + 1)
        if c["tag"]:
            ex.tags[c["tag"]] = c["id"]
        if c["p"] == ROOT_CATEGORY_ID:
            ex.groups.setdefault(c["name"], {"id": c["id"], "is_leaf": bool(c["leaf"])})
    return ex


def _category_tree(tags, separator, existing):
    """New category docs for the tags the project doesn't have yet, updates
    to existing ones, and {tag: category id} for all `tags`.

    Tags sharing a prefix are grouped under a category named after it; a
    prefix used by only one tag isn't a group (the tag is kept whole). A new
    tag whose prefix is an existing top-level category goes under it."""
    tag_ids = {t: existing.tags[t] for t in tags if t in existing.tags}
    by_prefix = defaultdict(list)
    categories, updates, next_id = [], [], existing.next_category_id
    under_existing = []
    for tag in tags:
        if tag in existing.tags:
            continue
        if separator and separator in tag:
            prefix, rest = tag.split(separator, 1)
            if prefix and rest:
                if prefix in existing.groups:
                    under_existing.append((tag, existing.groups[prefix]["id"], rest))
                else:
                    by_prefix[prefix].append(tag)
                continue
        by_prefix[None].append(tag)

    def add(name, parent_id, is_leaf, tag=None):
        nonlocal next_id
        doc = {"id": next_id, "name": name, "parent_id": parent_id, "is_leaf": is_leaf}
        if tag:
            doc["tag"] = tag
            tag_ids[tag] = next_id
        categories.append(doc)
        next_id += 1
        return doc["id"]

    for tag, parent_id, rest in sorted(under_existing):
        add(rest, parent_id, True, tag)

    groups = sorted(p for p, ts in by_prefix.items() if p is not None and len(ts) > 1)
    top_level = sorted(by_prefix[None] + [ts[0] for p, ts in by_prefix.items() if p is not None and len(ts) == 1])
    for prefix in groups:
        # The bare prefix is a tag too ("AC" next to "AC-M"): the group itself
        # is that research question.
        bare = prefix in top_level
        if bare:
            top_level.remove(prefix)
        parent_id = add(prefix, ROOT_CATEGORY_ID, bare, prefix if bare else None)
        for tag in sorted(by_prefix[prefix]):
            add(tag.split(separator, 1)[1], parent_id, True, tag)
    for tag in top_level:
        group = existing.groups.get(tag)
        if group:  # an existing group of that name becomes this question
            tag_ids[tag] = group["id"]
            updates.append({"id": group["id"], "is_leaf": True, "tag": tag})
        else:
            add(tag, ROOT_CATEGORY_ID, True, tag)
    return categories, updates, tag_ids


def build_plan(table, problems, separator="-", visible=True, existing=None):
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
    categories, category_updates, tag_ids = _category_tree(all_tags, separator, existing)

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
    parents = {g["id"]: name for name, g in (existing.groups if existing else {}).items()}
    nodes = {c["id"]: {"name": c["name"], "tag": c.get("tag"), "under": None, "children": []}
             for c in plan["categories"]}
    roots = []
    for c in plan["categories"]:
        parent = nodes.get(c["parent_id"])
        if parent:
            parent["children"].append(nodes[c["id"]])
        else:
            nodes[c["id"]]["under"] = parents.get(c["parent_id"])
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
            db.aql.execute("FOR c IN Categories FILTER c.id == @id UPDATE c WITH {is_leaf: true, tag: @tag} "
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

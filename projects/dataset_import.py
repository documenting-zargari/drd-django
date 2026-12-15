"""
Load a language project from one long-format CSV, one row per (sample,
prompt) answer, e.g. the Kurdish and Arabic dialect files. The first upload
creates everything; later uploads add new samples (see `Existing`).

    sample,lat,lon,location,tag,phrase_text,phrase
    K001,37.1,42.6,Zakho,"pos-pron,verb-past-tr",I saw them,min ew dîtin

From that it builds the whole project:

- Samples        one per `sample` (coordinates from lat/lon, `location`)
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

import csv
import io
import re
import uuid
from collections import Counter, OrderedDict, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone

REQUIRED_COLUMNS = ("sample", "phrase_text", "phrase")
OPTIONAL_COLUMNS = ("lat", "lon", "location", "tag")
ROOT_CATEGORY_ID = 1
# Arango document keys: letters, digits and a few punctuation characters.
_KEY_RE = re.compile(r"^[A-Za-z0-9_\-:.@()+,=;$!*'%]{1,200}$")
TARGET_COLLECTIONS = ("Categories", "MasterPhrases", "Samples", "SamplePhrases")


class DatasetError(ValueError):
    """The upload can't be imported; `errors` lists why."""

    def __init__(self, errors):
        super().__init__("; ".join(errors))
        self.errors = errors


def read_csv(raw):
    """Decode an uploaded CSV (UTF-8 with or without BOM, else cp1252 /
    latin-1), sniff the delimiter, return (fieldnames, rows)."""
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    rows = list(reader)
    fieldnames = [f.strip() for f in (reader.fieldnames or [])]
    rows = [{(k or "").strip(): (v or "").strip() if isinstance(v, str) else "" for k, v in r.items()} for r in rows]
    return fieldnames, rows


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
    masters: dict = field(default_factory=dict)  # english -> {"phrase_ref", "question_ids"}
    tags: dict = field(default_factory=dict)  # tag -> category id
    groups: dict = field(default_factory=dict)  # top-level category name -> {"id", "is_leaf"}
    next_category_id: int = ROOT_CATEGORY_ID + 1
    next_ref: int = 1


def load_existing(db):
    ex = Existing()
    ex.samples = set(db.aql.execute("FOR s IN Samples RETURN s.sample_ref"))
    for m in db.aql.execute("FOR m IN MasterPhrases RETURN {e: m.english, r: m.phrase_ref, q: m.question_ids}"):
        ex.masters.setdefault(m["e"] or "", {"phrase_ref": m["r"], "question_ids": m["q"] or []})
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


def build_plan(fieldnames, rows, separator="-", visible=True, existing=None):
    """Everything an upload of `rows` would write, plus warnings and stats.
    `existing` (see load_existing) makes it an addition to a project that
    has data. Raises DatasetError when the file can't be imported at all."""
    existing = existing or Existing()
    missing = [c for c in REQUIRED_COLUMNS if c not in fieldnames]
    if missing:
        raise DatasetError([
            f"Missing required column(s): {', '.join(missing)}. Found: {', '.join(fieldnames) or 'none'}. "
            f"Expected: {', '.join(REQUIRED_COLUMNS + OPTIONAL_COLUMNS)}"
        ])
    if not rows:
        raise DatasetError(["The file has no data rows."])

    errors, warnings = [], []
    bad_refs = sorted({r["sample"] for r in rows if not _KEY_RE.match(r.get("sample", ""))})
    if bad_refs:
        errors.append(
            f"{len(bad_refs)} sample id(s) are empty or contain characters a key can't hold: "
            + ", ".join(repr(s) for s in bad_refs[:10])
        )
    present = sorted({r["sample"] for r in rows} & existing.samples)
    if present:
        errors.append(
            f"{len(present)} sample(s) are already in the project; remove them from the file "
            f"(uploads only add new samples): " + ", ".join(present[:20])
        )
    if errors:
        raise DatasetError(errors)

    # Samples: first row wins; report conflicting metadata.
    samples = OrderedDict()
    conflicts = set()
    for r in rows:
        ref = r["sample"]
        meta = (r.get("lat", ""), r.get("lon", ""), r.get("location", ""))
        if ref not in samples:
            samples[ref] = meta
        elif samples[ref] != meta:
            conflicts.add(ref)
    if conflicts:
        warnings.append(
            f"{len(conflicts)} sample(s) have differing lat/lon/location across rows; the first row is used: "
            + ", ".join(sorted(conflicts)[:10])
        )
    sample_docs = []
    no_coords = []
    for ref, (lat, lon, location) in samples.items():
        lat_f, lon_f = _float(lat), _float(lon)
        doc = {
            "_key": ref, "sample_ref": ref, "location": location, "dialect_name": location,
            "visible": "Yes" if visible else "No", "migrant": "No", "source_type": "Dataset import",
        }
        if lat_f is not None and lon_f is not None:
            doc["coordinates"] = {"latitude": lat_f, "longitude": lon_f}
        else:
            no_coords.append(ref)
        sample_docs.append(doc)
    if no_coords:
        warnings.append(f"{len(no_coords)} sample(s) have no usable lat/lon and won't show on the map: "
                        + ", ".join(no_coords[:10]))

    # Master phrases: (prompt, n-th occurrence within a sample).
    occurrence = Counter()
    row_master = []
    masters = OrderedDict()  # (text, n) -> set of tag strings
    for r in rows:
        occurrence[(r["sample"], r["phrase_text"])] += 1
        key = (r["phrase_text"], occurrence[(r["sample"], r["phrase_text"])])
        masters.setdefault(key, set()).add(r.get("tag", ""))
        row_master.append(key)
    if any(not text for (text, _) in masters):
        warnings.append("Some rows have an empty phrase_text; they are imported under an empty prompt.")
    repeated = sorted({text for (text, n) in masters if n > 1})
    if repeated:
        warnings.append(
            f"{len(repeated)} prompt(s) occur more than once in the same sample and become separate master "
            f"phrases (numbered #2, #3...): " + ", ".join(repr(t) for t in repeated[:10])
        )
    mixed = sorted({text for (text, n), tags in masters.items() if len(tags) > 1})
    if mixed:
        warnings.append(
            f"{len(mixed)} prompt(s) carry different tags in different rows; the master phrase gets all of them: "
            + ", ".join(repr(t) for t in mixed[:10])
        )

    all_tags = sorted({t for tags in masters.values() for s in tags for t in _tags(s)})
    categories, category_updates, tag_ids = _category_tree(all_tags, separator, existing)

    master_docs, master_updates, ref_of = [], [], {}
    untagged, matched, next_ref = 0, 0, existing.next_ref
    for (text, n), tag_strings in masters.items():
        english = text if n == 1 else f"{text} #{n}"
        qids = sorted({tag_ids[t] for s in tag_strings for t in _tags(s)})
        old = existing.masters.get(english)
        if old:
            matched += 1
            ref_of[(text, n)] = old["phrase_ref"]
            merged = sorted(set(old["question_ids"]) | set(qids))
            if merged != sorted(old["question_ids"]):
                master_updates.append({"phrase_ref": old["phrase_ref"], "question_ids": merged,
                                       "previous": old["question_ids"]})
            continue
        ref = str(next_ref)
        next_ref += 1
        ref_of[(text, n)] = ref
        if not qids:
            untagged += 1
        master_docs.append({
            "_key": ref, "phrase_ref": ref, "english": english,
            "conjugated": False, "question_ids": qids, "category_ids": [],
        })
    if untagged:
        warnings.append(f"{untagged} new master phrase(s) have no tag and won't appear under any category.")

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
    if empty:
        warnings.append(f"{empty} row(s) have an empty phrase and are skipped.")

    return {
        "categories": categories,
        "category_updates": category_updates,
        "master_phrases": master_docs,
        "master_updates": master_updates,
        "samples": sample_docs,
        "sample_phrases": phrase_docs,
        "warnings": warnings,
        "stats": {
            "rows": len(rows),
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

import copy

from django.test import SimpleTestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from data import category_ops as ops
from data.category_edit_views import CategoryEditViewSet
from data.category_tree import CategoryTree
from data.management.commands.migrate_categories import plan_migration


def _tree():
    # Adverbs > Local > Adverbial (id 471, the real 2026-09 mislabel) > inside
    # > Stative (a research question); id 900 shares the old name elsewhere.
    return [
        {"id": 1, "name": "RLB", "parent_id": None},
        {"id": 469, "name": "Adverbs", "parent_id": 1, "order": 1000},
        {"id": 470, "name": "Local", "parent_id": 469, "order": 1000},
        {"id": 471, "name": "Adverbial", "parent_id": 470, "order": 1000, "aliases": ["ADV-LOC"]},
        {"id": 472, "name": "inside", "parent_id": 471, "order": 1000},
        {"id": 473, "name": "Stative", "parent_id": 472, "order": 1000, "is_leaf": True},
        {"id": 900, "name": "Adverbial", "parent_id": 1, "order": 2000},
    ]


def _snap(docs=None, revision="r1"):
    return ops.Snapshot(copy.deepcopy(docs or _tree()), revision)


def _sets(plan):
    return [(c.doc_id, c.field, c.before, c.after) for c in plan.changes if c.kind == "set"]


class FakeCollection:
    def __init__(self, db, name):
        self.db, self.name = db, name

    def revision(self):
        return self.db.revisions.get(self.name, "r1")

    def insert(self, doc):
        doc = copy.deepcopy(doc)
        doc.setdefault("_key", str(len(self.db.docs[self.name]) + 1))
        self.db.docs[self.name].append(doc)
        self.db.revisions[self.name] = self.revision() + "+"
        return {"_key": doc["_key"]}

    def get(self, key):
        return next((d for d in self.db.docs[self.name] if d.get("_key") == key), None)


class FakeAql:
    def __init__(self, db):
        self.db = db

    def execute(self, query, bind_vars=None):
        b = bind_vars or {}
        docs = self.db.docs
        if query == ops.SNAPSHOT_AQL:
            return iter(copy.deepcopy(docs["Categories"]))
        if query == ops.SET_AQL:
            for d in docs[b["@col"]]:
                if d["id"] == b["id"]:
                    for k, v in b["patch"].items():
                        d.pop(k, None) if v is None else d.__setitem__(k, v)
            self.db.revisions[b["@col"]] = "changed"
            return iter([])
        if query == ops.REMOVE_AQL:
            docs[b["@col"]] = [d for d in docs[b["@col"]] if d["id"] != b["id"]]
            return iter([])
        if query == ops.ALLOCATE_AQL:
            top = max((d["id"] for d in docs["Categories"]), default=0)
            counter = next((d for d in docs["Meta"] if d["_key"] == b["key"]), None)
            if counter is None:
                counter = {"_key": b["key"], "value": top + b["n"]}
                docs["Meta"].append(counter)
            else:
                counter["value"] = max(counter["value"], top) + b["n"]
            return iter([counter["value"]])
        if query == ops.MARK_UNDONE_AQL:
            for d in docs["CategoryEdits"]:
                if d["_key"] == b["key"]:
                    d["undone_by"] = b["by"]
            return iter([])
        if query == ops.HISTORY_AQL:
            return iter(sorted(docs["CategoryEdits"], key=lambda e: e["timestamp"], reverse=True)[:b["n"]])
        if "COLLECT id = row" in query:  # reference_counts
            return iter([[i, n] for i, n in self.db.references.items() if i in b["ids"]])
        raise AssertionError(f"Unexpected AQL: {query}")


class FakeDb:
    """In-memory stand-in with just enough of python-arango for
    category_ops: collections, the module's AQL statements and a stream
    transaction that applies directly (abort restores a copy)."""

    def __init__(self, categories=None):
        self.docs = {"Categories": copy.deepcopy(categories or _tree()), "CategoryEdits": [], "Meta": []}
        self.revisions = {}
        self.references = {}
        self.aql = FakeAql(self)
        self.committed = self.aborted = 0

    def has_collection(self, name):
        return name in self.docs

    def create_collection(self, name):
        self.docs[name] = []

    def collection(self, name):
        return FakeCollection(self, name)

    def begin_transaction(self, write=None):
        self._backup = copy.deepcopy(self.docs)
        return self

    def commit_transaction(self):
        self.committed += 1

    def abort_transaction(self):
        self.docs = self._backup
        self.aborted += 1

    def node(self, cid):
        return next((d for d in self.docs["Categories"] if d["id"] == cid), None)


class RenameTests(SimpleTestCase):
    def test_unknown_id(self):
        with self.assertRaises(ops.PlanError):
            ops.plan_rename(_snap(), 99999, "Local")

    def test_same_name_is_a_noop(self):
        self.assertTrue(ops.plan_rename(_snap(), 471, "Adverbial").is_noop())

    def test_renames_the_node_and_keeps_the_old_name_as_alias(self):
        plan = ops.plan_rename(_snap(), 471, "  Local ")
        self.assertEqual(_sets(plan), [
            (471, "name", "Adverbial", "Local"),
            (471, "aliases", ["ADV-LOC"], ["ADV-LOC", "Adverbial"]),
        ])
        self.assertEqual(plan.revision, "r1")

    def test_does_not_touch_an_unrelated_node_with_the_old_name(self):
        self.assertNotIn(900, {c.doc_id for c in ops.plan_rename(_snap(), 471, "Local").changes})

    def test_refuses_a_name_a_sibling_has(self):
        with self.assertRaisesRegex(ops.PlanError, "already exists"):
            ops.plan_rename(_snap(), 900, "adverbs")

    def test_refuses_empty_names_and_the_root(self):
        with self.assertRaises(ops.PlanError):
            ops.plan_rename(_snap(), 471, "   ")
        with self.assertRaises(ops.PlanError):
            ops.plan_rename(_snap(), 1, "Other")


class CreateTests(SimpleTestCase):
    def test_appends_after_the_last_sibling_by_default(self):
        plan = ops.plan_create(_snap(), 1, "Verbs")
        insert = plan.changes[0]
        self.assertEqual((insert.kind, insert.doc_id), ("insert", None))
        self.assertEqual(insert.after, {"id": None, "name": "Verbs", "parent_id": 1, "is_leaf": False,
                                        "order": 3000, "aliases": []})
        self.assertEqual(len(plan.changes), 1)

    def test_inserts_between_siblings_using_the_gap(self):
        plan = ops.plan_create(_snap(), 1, "Nouns", position=1)
        self.assertEqual(plan.changes[0].after["order"], 1500)
        self.assertEqual(len(plan.changes), 1)

    def test_renumbers_siblings_when_there_is_no_gap(self):
        docs = _tree()
        docs[6]["order"] = 1001  # 900 right after 469
        plan = ops.plan_create(_snap(docs), 1, "Nouns", position=1)
        self.assertEqual(plan.changes[0].after["order"], 2000)
        self.assertEqual(_sets(plan), [(900, "order", 1001, 3000)])  # 469 keeps 1000

    def test_question_under_an_empty_group(self):
        plan = ops.plan_create(_snap(), 473, "Sub", is_leaf=True)
        self.assertEqual(plan.changes[0].after["order"], 1000)
        self.assertTrue(plan.changes[0].after["is_leaf"])

    def test_unknown_parent_and_duplicate_name(self):
        with self.assertRaises(ops.PlanError):
            ops.plan_create(_snap(), 5, "X")
        with self.assertRaises(ops.PlanError):
            ops.plan_create(_snap(), 1, "Adverbial")


class ReorderTests(SimpleTestCase):
    def test_moves_to_the_front(self):
        plan = ops.plan_reorder(_snap(), 900, 0)
        self.assertEqual(_sets(plan), [(900, "order", 2000, 0)])

    def test_same_position_is_a_noop(self):
        self.assertTrue(ops.plan_reorder(_snap(), 900, 1).is_noop())
        self.assertTrue(ops.plan_reorder(_snap(), 900, 99).is_noop())

    def test_unordered_siblings_are_numbered_in_their_current_order(self):
        docs = [d for d in _tree()]
        for d in docs:
            d.pop("order", None)
        docs.append({"id": 950, "name": "Verbs", "parent_id": 1})
        plan = ops.plan_reorder(_snap(docs), 950, 0)
        self.assertEqual(sorted(_sets(plan)), [(469, "order", None, 2000), (900, "order", None, 3000),
                                               (950, "order", None, 1000)])


class ApplyAndUndoTests(SimpleTestCase):
    def test_apply_writes_logs_and_hierarchy_follows(self):
        db = FakeDb()
        plan = ops.plan_rename(ops.load_snapshot(db), 471, "Local")
        edit = ops.apply_plan(db, plan, actor="someone")
        self.assertEqual(db.node(471)["name"], "Local")
        self.assertEqual(CategoryTree(db.docs["Categories"]).hierarchy(473),
                         ["RLB", "Adverbs", "Local", "Local", "inside", "Stative"])
        log = db.docs["CategoryEdits"]
        self.assertEqual(len(log), 1)
        self.assertEqual((log[0]["op"], log[0]["target_id"], log[0]["actor"]), ("rename", 471, "someone"))
        self.assertEqual(edit["_key"], log[0]["_key"])
        self.assertEqual(db.committed, 1)

    def test_noop_writes_nothing(self):
        db = FakeDb()
        self.assertIsNone(ops.apply_plan(db, ops.plan_rename(ops.load_snapshot(db), 471, "Adverbial")))
        self.assertEqual(db.docs["CategoryEdits"], [])

    def test_stale_plan_is_refused_and_nothing_written(self):
        db = FakeDb()
        plan = ops.plan_rename(ops.load_snapshot(db), 471, "Local")
        db.revisions["Categories"] = "someone-else"
        with self.assertRaises(ops.StaleTree):
            ops.apply_plan(db, plan)
        self.assertEqual(db.node(471)["name"], "Adverbial")
        self.assertEqual(db.aborted, 1)

    def test_create_takes_ids_from_the_counter_and_never_reuses_them(self):
        db = FakeDb()
        db.docs["Meta"].append({"_key": ops.COUNTER_KEY, "value": 1200})  # 1200 was deleted
        edit = ops.apply_plan(db, ops.plan_create(ops.load_snapshot(db), 1, "Verbs"))
        self.assertEqual(edit["target_id"], 1201)
        self.assertEqual(db.node(1201)["name"], "Verbs")
        self.assertEqual(edit["changes"][0]["after"]["id"], 1201)

    def test_counter_starts_above_the_highest_id(self):
        db = FakeDb()
        self.assertEqual(ops.allocate_ids(db, 2), [901, 902])

    def test_undo_rename_restores_name_and_aliases(self):
        db = FakeDb()
        edit = ops.apply_plan(db, ops.plan_rename(ops.load_snapshot(db), 471, "Local"))
        undo = ops.apply_plan(db, ops.plan_undo(ops.load_snapshot(db), db.collection("CategoryEdits").get(edit["_key"])))
        self.assertEqual(db.node(471)["name"], "Adverbial")
        self.assertEqual(db.node(471)["aliases"], ["ADV-LOC"])
        self.assertEqual(undo["undoes"], edit["_key"])
        self.assertEqual(db.collection("CategoryEdits").get(edit["_key"])["undone_by"], undo["_key"])
        with self.assertRaisesRegex(ops.PlanError, "undone already"):
            ops.plan_undo(ops.load_snapshot(db), db.collection("CategoryEdits").get(edit["_key"]))

    def test_undo_restores_a_field_that_was_unset(self):
        db = FakeDb()
        db.node(900).pop("aliases", None)
        edit = ops.apply_plan(db, ops.plan_rename(ops.load_snapshot(db), 900, "Adverbs (other)"))
        ops.apply_plan(db, ops.plan_undo(ops.load_snapshot(db), edit))
        self.assertNotIn("aliases", db.node(900))

    def test_undo_is_refused_after_a_later_change(self):
        db = FakeDb()
        edit = ops.apply_plan(db, ops.plan_rename(ops.load_snapshot(db), 471, "Local"))
        ops.apply_plan(db, ops.plan_rename(ops.load_snapshot(db), 471, "Place"))
        with self.assertRaisesRegex(ops.PlanError, "changed again"):
            ops.plan_undo(ops.load_snapshot(db), edit)

    def test_undo_create_removes_the_unused_node_only(self):
        db = FakeDb()
        edit = ops.apply_plan(db, ops.plan_create(ops.load_snapshot(db), 1, "Verbs"))
        with self.assertRaisesRegex(ops.PlanError, "linked to data"):
            ops.plan_undo(ops.load_snapshot(db), edit, references={901: 3})
        ops.apply_plan(db, ops.plan_undo(ops.load_snapshot(db), edit))
        self.assertIsNone(db.node(901))
        # The id stays used up.
        self.assertEqual(ops.allocate_ids(db, 1), [902])


class MigrationTests(SimpleTestCase):
    def test_orders_by_id_and_turns_tags_into_aliases(self):
        docs = [
            {"id": 1, "name": "Kurdish", "parent_id": None},
            {"id": 5, "name": "phon", "parent_id": 1},
            {"id": 2, "name": "morphs", "parent_id": 1, "tag": "morphs"},
            {"id": 7, "name": "velar", "parent_id": 5, "tag": "phon-velar", "aliases": ["old"]},
            {"id": 9, "name": "new", "parent_id": 5, "order": 5000},
        ]
        self.assertEqual(plan_migration(ops.Snapshot(docs)), [
            (2, {"order": 1000, "aliases": ["morphs"], "tag": None}),
            (5, {"order": 2000}),
            (7, {"order": 6000, "aliases": ["old", "phon-velar"], "tag": None}),
        ])

    def test_is_idempotent(self):
        self.assertEqual(plan_migration(_snap()), [])


def _admin(role="admin"):
    from unittest.mock import MagicMock
    user = MagicMock()
    user.is_authenticated = True
    user.is_global_admin = False
    user.username = "admin@example.org"
    user.get_role_for_project.return_value = role
    return user


class EditApiTests(SimpleTestCase):
    def setUp(self):
        self.db = FakeDb()
        self.factory = APIRequestFactory()

    def call(self, data=None, user=None, project="kurdish", action="create", pk=None, method="post"):
        req = getattr(self.factory, method)("/category-edits/", data or {}, format="json",
                                            HTTP_X_PROJECT=project)
        req.arangodb = self.db
        force_authenticate(req, user=user or _admin())
        view = CategoryEditViewSet.as_view({method: action})
        return view(req, pk=pk) if pk else view(req)

    def test_dry_run_returns_the_plan_without_writing(self):
        resp = self.call({"op": "rename", "id": 471, "name": "Local", "dry_run": True})
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertFalse(resp.data["applied"])
        self.assertEqual(resp.data["plan"]["changes"][0]["after"], "Local")
        self.assertEqual(self.db.node(471)["name"], "Adverbial")

    def test_apply_and_undo(self):
        resp = self.call({"op": "create", "parent_id": 1, "name": "Verbs", "position": 0})
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertTrue(resp.data["applied"])
        new_id = resp.data["edit"]["target_id"]
        self.assertEqual(self.db.node(new_id)["order"], 0)
        resp = self.call(action="undo", pk=resp.data["edit"]["_key"])
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertIsNone(self.db.node(new_id))
        history = self.call(method="get", action="list")
        self.assertEqual(sorted(e["op"] for e in history.data), ["create", "undo"])

    def test_bad_requests(self):
        self.assertEqual(self.call({"op": "explode"}).status_code, 400)
        self.assertEqual(self.call({"op": "rename", "id": "x", "name": "a"}).status_code, 400)
        self.assertEqual(self.call({"op": "rename", "id": 471, "name": ""}).status_code, 400)
        self.assertEqual(self.call(action="undo", pk="nope").status_code, 404)

    def test_stale_revision_is_a_conflict(self):
        resp = self.call({"op": "rename", "id": 471, "name": "Local", "revision": "old"})
        self.assertEqual(resp.status_code, 409)

    def test_editors_and_the_romani_project_are_refused(self):
        self.assertEqual(self.call({"op": "rename", "id": 471, "name": "L"}, user=_admin("editor")).status_code, 403)
        self.assertEqual(self.call({"op": "rename", "id": 471, "name": "L"}, project="rlb").status_code, 403)
        self.assertEqual(self.db.node(471)["name"], "Adverbial")

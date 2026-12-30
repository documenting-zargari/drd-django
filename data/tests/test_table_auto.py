from django.test import SimpleTestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from data import category_ops as ops
from data import table_auto
from data.category_edit_views import CategoryEditViewSet
from data.category_integrity import Facts, check_facts
from data.tests.test_category_ops import FakeDb, _admin
from data.views import ViewViewSet


def _kurdish():
    # Kurdish › Morpho-syntax (dative › 2 questions, definite?, complement › 2),
    # Phonology (velar? with 2 sub-questions, lateral?), Empty group.
    pos = iter(range(1000, 100000, 1000))  # siblings in the order listed
    n = lambda i, name, parent, leaf=False: {
        "id": i, "name": name, "parent_id": parent, "is_leaf": leaf, "order": next(pos)}
    return [
        n(1, "Kurdish", None),
        n(4, "Morpho-syntax", 1),
        n(8, "dative", 4), n(9, "beneficiary", 8, True), n(10, "directional", 8, True),
        n(11, "definite", 4, True),
        n(5, "complement", 4), n(6, "factual", 5, True), n(7, "non-factual", 5, True),
        n(40, "Phonology", 1),
        n(46, "velar", 40, True), n(47, "fricative", 46, True), n(48, "stop", 46, True),
        n(44, "lateral", 40, True),
        n(60, "Empty", 1),
    ]


def _snap(docs=None):
    return ops.Snapshot(docs or _kurdish(), "r1")


def _rows(table):
    return [(r["labels"], r["questionId"]) for r in table["rows"]]


class AutoSpecTests(SimpleTestCase):
    def test_sections_are_subgroups_and_loose_questions(self):
        spec = table_auto.auto_spec(_snap(), 4)
        self.assertEqual(spec["title"], "Morpho-syntax")
        self.assertEqual([s["heading"] for s in spec["sections"]], [None, "dative", "complement"])
        loose, dative, complement = (s["tables"][0] for s in spec["sections"])
        self.assertEqual(_rows(dative), [(["beneficiary"], 9), (["directional"], 10)])
        self.assertEqual(_rows(loose), [(["definite"], 11)])
        self.assertEqual(complement["columns"], [{"cell": {"field": "form", "layout": "inline"}}])
        self.assertEqual(complement["columnHeader"], [[{"label": ""}, {"label": "Form"}]])

    def test_a_question_with_subquestions_heads_its_section(self):
        spec = table_auto.auto_spec(_snap(), 40)
        self.assertEqual([s["heading"] for s in spec["sections"]], [None, "velar"])
        self.assertEqual(_rows(spec["sections"][1]["tables"][0]),
                         [(["velar"], 46), (["fricative"], 47), (["stop"], 48)])

    def test_deeper_paths_become_row_labels(self):
        docs = _kurdish() + [{"id": 70, "name": "past", "parent_id": 9, "is_leaf": True, "order": 1}]
        table = table_auto.auto_spec(_snap(docs), 4)["sections"][1]["tables"][0]
        self.assertEqual(table["rowHeaderWidth"], 2)
        self.assertEqual(table["columnHeader"][0][0], {"label": "", "colspan": 2})
        self.assertIn((["beneficiary", "past"], 70), _rows(table))

    def test_spec_is_valid_even_when_empty(self):
        from data.table_spec import validate_spec
        for cid in (4, 40, 60, 11):
            validate_spec(table_auto.auto_spec(_snap(), cid))

    def test_slugs(self):
        self.assertEqual(table_auto.auto_id(table_auto.auto_slug(42)), 42)
        self.assertIsNone(table_auto.auto_id("lexicophonetic-13"))
        self.assertIsNone(table_auto.auto_id("auto-x"))


class SetTableTests(SimpleTestCase):
    def test_mark_and_unmark(self):
        plan = ops.plan_set_table(_snap(), 4, True)
        self.assertEqual([(c.doc_id, c.field, c.after) for c in plan.changes], [(4, "view_slug", "auto-4")])
        docs = _kurdish()
        docs[1]["view_slug"] = "auto-4"
        plan = ops.plan_set_table(_snap(docs), 4, False)
        self.assertEqual([(c.before, c.after) for c in plan.changes], [("auto-4", None)])
        self.assertTrue(ops.plan_set_table(_snap(docs), 4, True).is_noop())

    def test_no_nesting_no_root_no_stored_layouts(self):
        docs = _kurdish()
        docs[1]["view_slug"] = "auto-4"
        for cid in (8, 9, 1):
            with self.assertRaises(ops.PlanError):
                ops.plan_set_table(_snap(docs), cid, True)
        docs[1]["view_slug"] = "lexicophonetic-13"
        with self.assertRaisesMessage(ops.PlanError, "its own layout"):
            ops.plan_set_table(_snap(docs), 4, False)


class SuggestTablesTests(SimpleTestCase):
    def marked(self, docs=None, limit=None):
        return [c.doc_id for c in ops.plan_suggest_tables(_snap(docs), limit=limit).changes]

    def test_each_top_level_category_with_questions(self):
        self.assertEqual(self.marked(), [4, 40])  # "Empty" has no questions

    def test_big_categories_are_split_at_their_subcategories(self):
        # Morpho-syntax has 5 questions, Phonology 4: with a limit of 3 both split.
        # "definite" and "lateral" (loose questions of a split group) stay outside.
        self.assertEqual(self.marked(limit=3), [8, 5, 46])

    def test_existing_tables_are_kept(self):
        docs = _kurdish()
        docs[2]["view_slug"] = "auto-8"   # dative
        self.assertEqual(self.marked(docs), [5, 40])
        self.assertEqual(ops.plan_suggest_tables(_snap(docs)).summary, "Suggest tables: 2 new tables")


class AutoTableApiTests(SimpleTestCase):
    def setUp(self):
        self.db = FakeDb(_kurdish())
        self.factory = APIRequestFactory()

    def edit(self, body):
        req = self.factory.post("/category-edits/", body, format="json", HTTP_X_PROJECT="kurdish")
        req.arangodb = self.db
        force_authenticate(req, user=_admin())
        return CategoryEditViewSet.as_view({"post": "create"})(req)

    def get(self, view, actions, url, **kw):
        req = self.factory.get(url, HTTP_X_PROJECT="kurdish")
        req.arangodb = self.db
        force_authenticate(req, user=_admin())
        return view.as_view(actions)(req, **kw)

    def test_suggest_then_open_the_table_and_undo(self):
        resp = self.edit({"op": "suggest_tables"})
        self.assertTrue(resp.data["applied"], resp.data)
        self.assertEqual(self.db.node(4)["view_slug"], "auto-4")
        resp = self.get(ViewViewSet, {"get": "list"}, "/views/?slug=auto-4")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data[0]["mode"], "auto")
        self.assertEqual(resp.data[0]["spec"]["sections"][1]["heading"], "dative")
        self.assertEqual(self.get(ViewViewSet, {"get": "retrieve"}, "/views/auto-40/", pk="auto-40")
                         .data["title"], "Phonology")
        # Follows the tree: a rename shows at once.
        self.edit({"op": "rename", "id": 9, "name": "recipient"})
        spec = self.get(ViewViewSet, {"get": "list"}, "/views/?slug=auto-4").data[0]["spec"]
        self.assertEqual(spec["sections"][1]["tables"][0]["rows"][0]["labels"], ["recipient"])

    def test_unmarked_category_has_no_view_but_a_preview(self):
        self.assertEqual(self.get(ViewViewSet, {"get": "list"}, "/views/?slug=auto-4").status_code, 404)
        resp = self.get(CategoryEditViewSet, {"get": "table_preview"}, "/category-edits/table-preview/?id=4")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["spec"]["title"], "Morpho-syntax")

    def test_set_table_op_refuses_nesting(self):
        self.assertTrue(self.edit({"op": "set_table", "id": 4, "on": True}).data["applied"])
        resp = self.edit({"op": "set_table", "id": 8, "on": True})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("can't be nested", resp.data["error"])


class AutoTableIntegrityTests(SimpleTestCase):
    def test_auto_tables_need_no_stored_view(self):
        docs = _kurdish()
        docs[1]["view_slug"] = "auto-4"
        docs[9]["view_slug"] = "auto-99"   # Phonology, named after another id
        codes = {p["code"] for p in check_facts(Facts(_snap(docs)))}
        self.assertNotIn("tables.view_missing", codes)
        self.assertIn("tables.auto_mismatch", codes)

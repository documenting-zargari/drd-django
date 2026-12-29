from django.test import SimpleTestCase

from data.category_integrity import Facts, check_facts
from data.category_ops import Snapshot


def _docs():
    return [
        {"id": 1, "name": "Kurdish", "parent_id": None},
        {"id": 2, "name": "morphs", "parent_id": 1, "order": 1000, "view_slug": "morphs"},
        {"id": 3, "name": "def", "parent_id": 2, "order": 1000, "is_leaf": True, "aliases": ["morphs-def"]},
        {"id": 4, "name": "indef", "parent_id": 2, "order": 2000, "is_leaf": True},
        {"id": 5, "name": "phon", "parent_id": 1, "order": 2000},
        {"id": 6, "name": "velar", "parent_id": 5, "order": 1000, "is_leaf": True},
    ]


def _spec(*qids):
    return {"sections": [{"tables": [{"kind": "template", "rows": [{"labels": ["x"], "questionId": q}
                                                                    for q in qids]}]}]}


def _codes(docs=None, **facts):
    facts.setdefault("views", [{"slug": "morphs", "spec": _spec(3, 4)}])
    problems = check_facts(Facts(Snapshot(docs or _docs()), **facts))
    return {p["code"]: p for p in problems}


class IntegrityTests(SimpleTestCase):
    def test_a_consistent_project_has_only_info(self):
        codes = _codes(links={"MasterPhrases.question_ids": {3: 10}, "MasterPhrases.category_ids": {5: 2}},
                       counter=6)
        self.assertEqual(set(codes), {"tables.uncovered"})  # velar is in no table
        self.assertEqual(codes["tables.uncovered"]["items"][0]["id"], 6)

    def test_tree_problems(self):
        docs = _docs() + [
            {"id": 7, "name": "lost", "parent_id": 99, "order": 1},
            {"id": 8, "name": "a", "parent_id": 9, "order": 1},
            {"id": 9, "name": "b", "parent_id": 8, "order": 1},
            {"id": 10, "name": "", "parent_id": 1, "order": 9000},
            {"id": 11, "name": "Phon", "parent_id": 1, "order": 9000},
        ]
        codes = _codes(docs)
        self.assertEqual(codes["tree.missing_parent"]["items"][0]["id"], 7)
        self.assertEqual({i["id"] for i in codes["tree.cycle"]["items"]}, {8, 9})
        self.assertEqual(codes["names.empty"]["items"][0]["id"], 10)
        self.assertEqual(codes["names.duplicate_sibling"]["items"][0]["id"], 11)
        self.assertEqual(codes["order.duplicate"]["count"], 1)
        self.assertEqual(codes["tree.missing_parent"]["severity"], "error")

    def test_link_problems(self):
        codes = _codes(links={"MasterPhrases.question_ids": {5: 1, 77: 2},
                              "Transcriptions.category_ids": {3: 4},
                              "Answers.question_id": {6: 3}})
        self.assertIn("links.not_question:MasterPhrases.question_ids", codes)
        self.assertIn("links.missing:MasterPhrases.question_ids", codes)
        self.assertIn("links.not_group:Transcriptions.category_ids", codes)
        self.assertNotIn("links.not_question:Answers.question_id", codes)

    def test_table_problems(self):
        docs = _docs()
        docs[2]["view_slug"] = "inner"  # a table inside the "morphs" table
        docs[4]["view_slug"] = "gone"
        codes = _codes(docs, views=[{"slug": "morphs", "spec": _spec(3, 6, 42)}, {"slug": "inner", "spec": None},
                                    {"slug": "unused", "spec": None}])
        self.assertEqual(codes["tables.nested"]["items"][0]["id"], 3)
        self.assertEqual(codes["tables.view_missing"]["items"][0]["id"], 5)
        self.assertIn("id 6", codes["tables.cell_outside"]["items"][0]["note"])
        self.assertIn("id 42", codes["tables.cell_missing"]["items"][0]["note"])
        self.assertIn("unused", codes["tables.view_orphan"]["items"][0]["note"])

    def test_migration_leftovers_and_counter(self):
        docs = _docs()
        docs[3].pop("order")
        docs[3]["tag"] = "morphs-indef"
        docs[5]["aliases"] = ["morphs-def"]
        codes = _codes(docs, counter=3)
        self.assertEqual(codes["order.missing"]["items"][0]["id"], 4)
        self.assertEqual(codes["aliases.legacy_tag"]["items"][0]["id"], 4)
        self.assertEqual(codes["aliases.shared"]["count"], 1)
        self.assertEqual(codes["counter.behind"]["severity"], "error")

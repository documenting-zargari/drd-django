from django.test import SimpleTestCase

from data import category_ops as ops
from data.category_outline import OutlineError, export_outline, parse_outline, plan_outline
from data.tests.test_category_ops import FakeDb


def _docs():
    return [
        {"id": 1, "name": "Kurdish", "parent_id": None},
        {"id": 2, "name": "morphs", "parent_id": 1, "order": 1000},
        {"id": 3, "name": "def", "parent_id": 2, "order": 1000, "is_leaf": True},
        {"id": 4, "name": "indef", "parent_id": 2, "order": 2000, "is_leaf": True},
        {"id": 5, "name": "phon", "parent_id": 1, "order": 2000, "view_slug": "phon"},
        {"id": 6, "name": "velar", "parent_id": 5, "order": 1000, "is_leaf": True},
        {"id": 7, "name": "Sample Details", "parent_id": 1, "order": 3000, "path": "browse/meta/sample.php"},
    ]


def _snap(docs=None):
    return ops.Snapshot(docs or _docs(), "rev1")


EXPORTED_BODY = """morphs  #2
  def  #3 ?
  indef  #4 ?
phon  #5 [table]
  velar  #6 ?
"""


def _plan(text, refs=None, delete_missing=False, docs=None):
    return plan_outline(_snap(docs), text, refs or {}, delete_missing=delete_missing)


class ExportTests(SimpleTestCase):
    def test_export_lists_the_tree_without_root_and_meta_pages(self):
        text = export_outline(_snap())
        self.assertIn("# revision: rev1", text)
        self.assertTrue(text.endswith(EXPORTED_BODY))
        self.assertNotIn("Sample Details", text)

    def test_unchanged_export_is_a_noop(self):
        plan, report = _plan(export_outline(_snap()))
        self.assertTrue(plan.is_noop(), plan.describe())
        self.assertFalse(report["stale"])
        self.assertEqual(report["missing"], [])


class ParseTests(SimpleTestCase):
    def test_tokens_indentation_and_comments(self):
        lines, revision = parse_outline("# revision: r9\n# note\nA  #2\n\tB ?\n\t\tC  #9 ? [table]\nwhy?\n")
        self.assertEqual(revision, "r9")
        self.assertEqual([(ln.name, ln.id, ln.is_leaf, ln.level, ln.parent) for ln in lines], [
            ("A", 2, False, 0, None), ("B", None, True, 1, 0), ("C", 9, True, 2, 1), ("why?", None, False, 0, None),
        ])

    def test_bad_indentation_and_empty_names(self):
        with self.assertRaises(OutlineError) as ctx:
            parse_outline("A\n    B\n  C\n#4\n")
        self.assertEqual([p["row"] for p in ctx.exception.problems], [3, 4])


class PlanOutlineTests(SimpleTestCase):
    def test_create_rename_move_retype_reorder(self):
        text = """phon  #5
  velar plosive  #6 ?
  Case
    def  #3 ?
    oblique ?
morphs  #2
  indef  #4
"""
        plan, report = _plan(text)
        self.assertEqual([c["name"] for c in report["created"]], ["Case", "oblique"])
        self.assertEqual(report["renamed"], [{"id": 6, "from": "velar", "to": "velar plosive"}])
        self.assertEqual([m["id"] for m in report["moved"]], [3])
        self.assertEqual(report["retyped"], [{"id": 4, "name": "indef", "to": "group"}])
        inserts = [c for c in plan.changes if c.kind == "insert"]
        case, oblique = inserts
        self.assertEqual((case.doc_id, case.after["parent_id"], case.after["order"]), (-1, 5, 2000))
        self.assertEqual((oblique.after["parent_id"], oblique.after["is_leaf"]), (-1, True))
        sets = {(c.doc_id, c.field): c.after for c in plan.changes if c.kind == "set"}
        self.assertEqual(sets[(3, "parent_id")], -1)
        self.assertEqual(sets[(6, "aliases")], ["velar"])
        self.assertEqual((sets[(5, "order")], sets[(2, "order")]), (1000, 2000))

    def test_applied_and_undone_on_a_database(self):
        db = FakeDb(_docs())
        plan, _ = plan_outline(ops.load_snapshot(db), "morphs  #2\n  Case\n    def  #3 ?\n  indef  #4 ?\n"
                               "phon  #5\n  velar  #6 ?\n")
        edit = ops.apply_plan(db, plan)
        case = next(d for d in db.docs["Categories"] if d["name"] == "Case")
        self.assertGreater(case["id"], 7)
        self.assertEqual(db.node(3)["parent_id"], case["id"])
        ops.apply_plan(db, ops.plan_undo(ops.load_snapshot(db), edit))
        self.assertIsNone(db.node(case["id"]))
        self.assertEqual(db.node(3)["parent_id"], 2)

    def test_missing_categories_are_listed_and_deleted_only_without_data(self):
        text = "morphs  #2\n  def  #3 ?\n"
        plan, report = _plan(text, refs={4: 3})
        self.assertEqual({m["id"]: m["deletable"] for m in report["missing"]}, {4: False, 5: True, 6: True})
        self.assertEqual([c for c in plan.changes if c.kind == "remove"], [])
        plan, report = _plan(text, refs={4: 3}, delete_missing=True)
        self.assertEqual([c.doc_id for c in plan.changes if c.kind == "remove"], [6, 5])
        self.assertEqual([d["id"] for d in report["deleted"]], [6, 5])

    def test_a_group_with_kept_children_is_not_deletable(self):
        _, report = _plan("morphs  #2\n  def  #3 ?\n  indef  #4 ?\n", refs={6: 1}, delete_missing=True)
        self.assertEqual({m["id"]: m["deletable"] for m in report["missing"]}, {5: False, 6: False})

    def test_problems(self):
        text = "morphs  #2\n  def  #3 ?\n  def ?\nphon  #5\n  velar  #6\n#1 again  #1\nx  #99\ny  #2\n"
        with self.assertRaises(OutlineError) as ctx:
            _plan(text, refs={6: 4})
        messages = {p["row"]: p["message"] for p in ctx.exception.problems}
        self.assertIn("twice", messages[3])
        self.assertIn("linked data", messages[5])
        self.assertIn("project itself", messages[6])
        self.assertIn("no category #99", messages[7])
        self.assertIn("also on row 1", messages[8])

    def test_stale_export_is_flagged(self):
        _, report = _plan("# revision: old\n" + EXPORTED_BODY)
        self.assertTrue(report["stale"])

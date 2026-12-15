from unittest.mock import MagicMock, patch

from django.test import TestCase
from rest_framework.test import APIClient

from projects import registry
from projects.models import Project
from user.models import CustomUser, UserProjectRole


class ProjectRegistryTests(TestCase):
    def setUp(self):
        registry.clear()
        self.addCleanup(registry.clear)

    def test_romani_project_is_seeded_on_the_configured_database(self):
        rlb = registry.get_project("rlb")
        self.assertEqual(rlb.name, "Romani Language Database")
        self.assertEqual(rlb.arango_db, "")
        with self.settings(ARANGO_DB_NAME="rms_beta"):
            self.assertEqual(rlb.db_name, "rms_beta")

    def test_a_project_created_after_a_miss_is_found(self):
        self.assertIsNone(registry.get_project("kurdish"))
        Project.objects.create(slug="kurdish", name="Kurdish", arango_db="rld_kurdish")
        self.assertEqual(registry.get_project("kurdish").db_name, "rld_kurdish")


@patch("roma.middleware.arangodb_middleware.arango.get_db", return_value=MagicMock())
class ProjectApiTests(TestCase):
    def setUp(self):
        registry.clear()
        self.addCleanup(registry.clear)
        Project.objects.create(slug="kurdish", name="Kurdish", arango_db="rld_kurdish")  # not public
        Project.objects.create(slug="arabic", name="Arabic", arango_db="rld_arabic", is_public=True)
        self.client = APIClient()

    def slugs(self):
        response = self.client.get("/projects/")
        self.assertEqual(response.status_code, 200)
        return [p["slug"] for p in response.json()]

    def test_anonymous_users_see_public_projects(self, _):
        self.assertEqual(self.slugs(), ["rlb", "arabic"])

    def test_members_also_see_their_projects(self, _):
        user = CustomUser.objects.create_user("ed", password="x")
        UserProjectRole.objects.create(user=user, project="kurdish", role="editor")
        self.client.force_authenticate(user)
        self.assertEqual(self.slugs(), ["rlb", "kurdish", "arabic"])

    def test_global_admins_see_all(self, _):
        admin = CustomUser.objects.create_user("ad", password="x", is_global_admin=True)
        self.client.force_authenticate(admin)
        self.assertEqual(self.slugs(), ["rlb", "kurdish", "arabic"])

    def test_detail_does_not_expose_the_database_name(self, _):
        body = self.client.get("/projects/arabic/").json()
        self.assertEqual(body["name"], "Arabic")
        self.assertNotIn("arango_db", body)


from django.core.files.uploadedfile import SimpleUploadedFile  # noqa: E402

from projects import dataset_import  # noqa: E402

KURDISH_CSV = (
    "sample,lat,lon,location,tag,phrase_text,phrase\n"
    "K001,37.1,42.6,Zakho,lexicon,animal,heywan\n"
    'K001,37.1,42.6,Zakho,"pos-pron,verb-past-tr",I saw them,min ew dîtin\n'
    'K001,37.1,42.6,Zakho,"pos-pron,verb-past-tr",I saw them,min wan dît\n'
    "K002,,,Duhok,phon-velar,sheep,\n"
    "K002,,,Duhok,phon-lateral,animal,ajal\n"
)


def kurdish_plan(**kw):
    return dataset_import.build_plan(*dataset_import.read_csv(KURDISH_CSV.encode()), **kw)


class DatasetPlanTests(TestCase):
    def test_builds_samples_masters_phrases_and_categories(self):
        plan = kurdish_plan()
        self.assertEqual(plan["stats"]["samples"], 2)
        self.assertEqual(plan["samples"][0]["coordinates"], {"latitude": 37.1, "longitude": 42.6})
        self.assertNotIn("coordinates", plan["samples"][1])
        self.assertEqual([m["english"] for m in plan["master_phrases"]],
                         ["animal", "I saw them", "I saw them #2", "sheep"])
        # Empty phrase skipped; the same prompt in another sample reuses the master.
        self.assertEqual(plan["stats"]["skipped_empty"], 1)
        self.assertEqual([p["_key"] for p in plan["sample_phrases"]], ["K001_1", "K001_2", "K001_3", "K002_1"])

    def test_tags_group_by_shared_prefix(self):
        outline = {n["name"]: [c["name"] for c in n["children"]] for n in dataset_import.category_outline(kurdish_plan())}
        # phon has two tags -> a group; pos and verb have one each -> kept whole.
        self.assertEqual(outline, {"phon": ["lateral", "velar"], "lexicon": [], "pos-pron": [], "verb-past-tr": []})
        plan = kurdish_plan()
        leaf_by_tag = {c["tag"]: c["id"] for c in plan["categories"] if c.get("tag")}
        saw = plan["master_phrases"][1]
        self.assertEqual(saw["question_ids"], sorted([leaf_by_tag["pos-pron"], leaf_by_tag["verb-past-tr"]]))
        # A master phrase seen with two different tags gets both.
        animal = plan["master_phrases"][0]
        self.assertEqual(animal["question_ids"], sorted([leaf_by_tag["lexicon"], leaf_by_tag["phon-lateral"]]))

    def test_a_bare_prefix_tag_becomes_its_group(self):
        csv_text = "sample,tag,phrase_text,phrase\nA1,AC,x,1\nA1,AC-M,y,2\nA1,AC-T,z,3\n"
        plan = dataset_import.build_plan(*dataset_import.read_csv(csv_text.encode()))
        roots = dataset_import.category_outline(plan)
        self.assertEqual([(n["name"], n["tag"], len(n["children"])) for n in roots], [("AC", "AC", 2)])

    def test_missing_columns_and_bad_sample_ids_are_errors(self):
        with self.assertRaises(dataset_import.DatasetError):
            dataset_import.build_plan(["sample", "phrase"], [{"sample": "a", "phrase": "b"}])
        with self.assertRaises(dataset_import.DatasetError):
            dataset_import.build_plan(*dataset_import.read_csv(b"sample,phrase_text,phrase\nK 1,a,b\n"))


class DatasetAddTests(TestCase):
    """A later upload adds samples to a project that already has data."""

    def existing(self):
        first = kurdish_plan()
        ex = dataset_import.Existing(samples={"K001", "K002"})
        for m in first["master_phrases"]:
            ex.masters[m["english"]] = {"phrase_ref": m["phrase_ref"], "question_ids": m["question_ids"]}
        for c in first["categories"]:
            if c.get("tag"):
                ex.tags[c["tag"]] = c["id"]
            if c["parent_id"] == dataset_import.ROOT_CATEGORY_ID:
                ex.groups[c["name"]] = {"id": c["id"], "is_leaf": c["is_leaf"]}
        ex.next_category_id = max(c["id"] for c in first["categories"]) + 1
        ex.next_ref = len(first["master_phrases"]) + 1
        return ex, first

    def test_reuses_prompts_and_tags_and_adds_only_whats_new(self):
        ex, first = self.existing()
        csv_text = ("sample,lat,lon,location,tag,phrase_text,phrase\n"
                    "K003,1,2,Erbil,lexicon,animal,heywan\n"
                    "K003,1,2,Erbil,phon-pharyngeal,bread,nan\n"
                    "K003,1,2,Erbil,lexicon,sheep,pez\n")
        plan = dataset_import.build_plan(*dataset_import.read_csv(csv_text.encode()), existing=ex)
        self.assertEqual([s["sample_ref"] for s in plan["samples"]], ["K003"])
        # "animal" and "sheep" exist; only "bread" is new and numbered after them.
        self.assertEqual([(m["phrase_ref"], m["english"]) for m in plan["master_phrases"]], [("5", "bread")])
        self.assertEqual(plan["stats"]["matched_master_phrases"], 2)
        # The new tag goes under the existing "phon" group; "lexicon" is reused.
        self.assertEqual([(c["name"], c["parent_id"]) for c in plan["categories"]],
                         [("pharyngeal", ex.groups["phon"]["id"])])
        outline = dataset_import.category_outline(plan, ex)
        self.assertEqual(outline[0]["under"], "phon")
        # "sheep" gains the lexicon question it didn't have before.
        self.assertEqual([u["phrase_ref"] for u in plan["master_updates"]], ["4"])
        self.assertEqual({p["_key"] for p in plan["sample_phrases"]}, {"K003_1", "K003_5", "K003_4"})

    def test_samples_already_present_are_refused(self):
        ex, _ = self.existing()
        with self.assertRaises(dataset_import.DatasetError) as ctx:
            dataset_import.build_plan(*dataset_import.read_csv(KURDISH_CSV.encode()), existing=ex)
        self.assertIn("already in the project", ctx.exception.errors[0])


@patch("roma.middleware.arangodb_middleware.arango.get_db", return_value=MagicMock())
class ProjectAdminApiTests(TestCase):
    def setUp(self):
        registry.clear()
        self.addCleanup(registry.clear)
        self.kurdish = Project.objects.create(slug="kurdish", name="Kurdish", arango_db="rld_kurdish")
        self.admin = CustomUser.objects.create_user("ad", password="x", is_global_admin=True)
        self.editor = CustomUser.objects.create_user("ed", password="x")
        self.client = APIClient()

    def test_only_global_admins_create_and_delete(self, _):
        self.client.force_authenticate(self.editor)
        self.assertEqual(self.client.post("/projects/", {"slug": "arabic", "name": "Arabic"}).status_code, 403)
        self.assertEqual(self.client.delete("/projects/kurdish/?confirm=kurdish").status_code, 403)
        self.assertTrue(Project.objects.filter(slug="kurdish").exists())

    @patch("projects.views.provision")
    def test_create_provisions_a_database_named_after_the_slug(self, provision, _):
        self.client.force_authenticate(self.admin)
        response = self.client.post("/projects/", {"slug": "arabic", "name": "Arabic", "is_public": False})
        self.assertEqual(response.status_code, 201, response.content)
        project = Project.objects.get(slug="arabic")
        self.assertEqual(project.arango_db, "rld_arabic")
        provision.assert_called_once()
        self.assertEqual(self.client.post("/projects/", {"slug": "arabic", "name": "x"}).status_code, 400)

    @patch("projects.views.provision", side_effect=RuntimeError("forbidden"))
    def test_failed_provisioning_registers_nothing(self, provision, _):
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.post("/projects/", {"slug": "arabic", "name": "Arabic"}).status_code, 500)
        self.assertFalse(Project.objects.filter(slug="arabic").exists())

    @patch("projects.views.drop_database")
    def test_delete_needs_confirmation_and_never_touches_romani(self, drop, _):
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.delete("/projects/rlb/?confirm=rlb").status_code, 400)
        self.assertEqual(self.client.delete("/projects/kurdish/").status_code, 400)
        drop.assert_not_called()
        UserProjectRole.objects.create(user=self.editor, project="kurdish", role="editor")
        self.assertEqual(self.client.delete("/projects/kurdish/?confirm=kurdish").status_code, 204)
        drop.assert_called_once()
        self.assertFalse(Project.objects.filter(slug="kurdish").exists())
        self.assertFalse(UserProjectRole.objects.filter(project="kurdish").exists())

    def test_slug_cannot_be_changed(self, _):
        self.client.force_authenticate(self.admin)
        response = self.client.patch("/projects/kurdish/", {"slug": "kurmanji"}, format="json")
        self.assertEqual(response.status_code, 400)
        response = self.client.patch("/projects/kurdish/", {"is_public": True}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Project.objects.get(slug="kurdish").is_public)

    def _upload(self, **data):
        f = SimpleUploadedFile("k.csv", KURDISH_CSV.encode(), content_type="text/csv")
        return self.client.post("/projects/kurdish/import-dataset/", dict(data, file=f), format="multipart")

    @patch("projects.views.dataset_import.apply_plan", return_value="b1")
    @patch("projects.views.dataset_import.load_existing", return_value=dataset_import.Existing())
    @patch("projects.views.arango.get_db")
    def test_dry_run_previews_without_writing(self, get_db, existing, apply, _):
        self.client.force_authenticate(self.admin)
        response = self._upload(dry_run="true")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["mode"], "initial")
        self.assertEqual(response.json()["stats"]["master_phrases"], 4)
        apply.assert_not_called()
        self.assertEqual(self._upload().status_code, 201)
        apply.assert_called_once()

    @patch("projects.views.dataset_import.apply_plan")
    @patch("projects.views.dataset_import.load_existing",
           return_value=dataset_import.Existing(samples={"K001"}, masters={"animal": {"phrase_ref": "1", "question_ids": []}}))
    @patch("projects.views.arango.get_db")
    def test_upload_refuses_samples_the_project_already_has(self, get_db, existing, apply, _):
        self.client.force_authenticate(self.admin)
        response = self._upload(dry_run="true")
        self.assertEqual(response.status_code, 400)
        self.assertIn("K001", response.json()["errors"][0])
        apply.assert_not_called()

    @patch("projects.views.project_counts",
           return_value={"Categories": 1, "MasterPhrases": 0, "Samples": 0, "SamplePhrases": 0})
    def test_summary_lists_counts_and_members(self, counts, _):
        UserProjectRole.objects.create(user=self.editor, project="kurdish", role="editor")
        self.client.force_authenticate(self.admin)
        body = self.client.get("/projects/kurdish/summary/").json()
        self.assertEqual(body["users"], ["ed"])
        self.assertFalse(body["has_data"])
        self.client.force_authenticate(self.editor)
        self.assertEqual(self.client.get("/projects/kurdish/summary/").status_code, 403)

    def test_import_needs_project_admin_and_is_not_for_romani(self, _):
        self.client.force_authenticate(self.editor)
        UserProjectRole.objects.create(user=self.editor, project="kurdish", role="editor")
        self.assertEqual(self._upload(dry_run="true").status_code, 403)
        self.client.force_authenticate(self.admin)
        f = SimpleUploadedFile("k.csv", KURDISH_CSV.encode(), content_type="text/csv")
        self.assertEqual(self.client.post("/projects/rlb/import-dataset/", {"file": f}).status_code, 400)

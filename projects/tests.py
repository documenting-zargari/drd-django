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

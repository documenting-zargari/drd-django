import logging
from unittest.mock import MagicMock, patch

from django.http import JsonResponse
from django.test import RequestFactory, TestCase, override_settings

from projects import registry
from projects.models import Project
from roma import arango
from roma.middleware.arangodb_middleware import ArangoDBMiddleware

# Suppress logging during tests
logging.disable(logging.CRITICAL)


@override_settings(ARANGO_DB_NAME="rms")
class ArangoDBMiddlewareTests(TestCase):
    """The middleware picks the request's project and its database."""

    def setUp(self):
        registry.clear()
        self.addCleanup(registry.clear)
        Project.objects.create(slug="kurdish", name="Kurdish", arango_db="rld_kurdish")
        self.factory = RequestFactory()
        self.seen = {}

        def view(request):
            self.seen["db_during_request"] = arango.current_db.get()
            return JsonResponse({"status": "ok"})

        self.middleware = ArangoDBMiddleware(view)
        self.dbs = {"rms": MagicMock(name="rms"), "rld_kurdish": MagicMock(name="kurdish")}
        patcher = patch("roma.middleware.arangodb_middleware.arango.get_db", side_effect=lambda name: self.dbs[name])
        self.get_db = patcher.start()
        self.addCleanup(patcher.stop)

    def test_default_is_the_romani_project_on_the_configured_database(self):
        request = self.factory.get("/")
        response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(request.project.slug, "rlb")
        self.assertIs(request.arangodb, self.dbs["rms"])
        self.assertIsNone(request.arango_error)

    def test_x_project_header_selects_the_project_database(self):
        request = self.factory.get("/", HTTP_X_PROJECT="kurdish")
        self.middleware(request)
        self.assertEqual(request.project.slug, "kurdish")
        self.assertIs(request.arangodb, self.dbs["rld_kurdish"])

    def test_query_parameter_selects_the_project_when_no_header(self):
        request = self.factory.get("/?project=kurdish")
        self.middleware(request)
        self.assertIs(request.arangodb, self.dbs["rld_kurdish"])

    def test_header_wins_over_query_parameter(self):
        request = self.factory.get("/?project=kurdish", HTTP_X_PROJECT="rlb")
        self.middleware(request)
        self.assertIs(request.arangodb, self.dbs["rms"])

    def test_unknown_project_is_404_and_never_reaches_the_view(self):
        response = self.middleware(self.factory.get("/", HTTP_X_PROJECT="nope"))
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("db_during_request", self.seen)
        self.get_db.assert_not_called()

    def test_model_access_during_the_request_uses_the_request_database(self):
        self.middleware(self.factory.get("/", HTTP_X_PROJECT="kurdish"))
        self.assertIs(self.seen["db_during_request"], self.dbs["rld_kurdish"])
        self.assertIsNone(arango.current_db.get())  # reset afterwards

    def test_connection_error_is_attached_and_the_request_continues(self):
        self.get_db.side_effect = Exception("Connection failed")
        request = self.factory.get("/")
        response = self.middleware(request)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(request.arangodb)
        self.assertIn("Connection failed", request.arango_error)


class GetDbTests(TestCase):
    def setUp(self):
        arango.reset()
        self.addCleanup(arango.reset)

    @patch("roma.arango.ArangoClient")
    def test_one_cached_handle_per_database_with_indexes_ensured_once(self, client_cls):
        client_cls.return_value.db.side_effect = lambda name, **kw: MagicMock(name=name)
        a = arango.get_db("rms")
        self.assertIs(arango.get_db("rms"), a)
        self.assertIsNot(arango.get_db("rld_kurdish"), a)
        self.assertEqual(client_cls.return_value.db.call_count, 2)
        self.assertEqual(a.collection.return_value.add_persistent_index.call_count, len(arango.STARTUP_INDEXES))

    @patch("roma.arango.ArangoClient")
    def test_failed_connection_is_not_cached(self, client_cls):
        client_cls.return_value.db.side_effect = [Exception("down"), MagicMock()]
        with self.assertRaises(Exception):
            arango.get_db("rms")
        self.assertIsNotNone(arango.get_db("rms"))

import logging

from django.http import JsonResponse

from projects.models import DEFAULT_PROJECT
from projects.registry import get_project
from roma import arango

logger = logging.getLogger(__name__)


def requested_project_slug(request):
    """The project a request is for: the X-Project header, else a ?project=
    query parameter (plain links such as downloads can't set headers), else
    the original Romani project."""
    return (
        request.headers.get("X-Project")
        or request.GET.get("project")
        or DEFAULT_PROJECT
    ).strip().lower()


class ArangoDBMiddleware:
    """Attach the requested project and its ArangoDB database to the request.

    Sets ``request.project`` (projects.models.Project), ``request.arangodb``
    (None if the database can't be reached) and ``request.arango_error``.
    An unknown project is answered with 404 before any view runs.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        slug = requested_project_slug(request)
        project = get_project(slug)
        if project is None:
            return JsonResponse({"error": f"Unknown project '{slug}'"}, status=404)

        request.project = project
        request.arangodb = None
        request.arango_error = None
        try:
            request.arangodb = arango.get_db(project.db_name)
        except Exception as e:
            logger.error(f"ArangoDB connection error ({project.db_name}): {e}")
            request.arango_error = str(e)

        token = arango.current_db.set(request.arangodb)
        try:
            return self.get_response(request)
        finally:
            arango.current_db.reset(token)

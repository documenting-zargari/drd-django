import logging

from django.core.exceptions import ValidationError
from django.db.models import Q
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from projects import dataset_import, registry
from projects.models import DEFAULT_PROJECT, Project
from projects.provision import drop_database, provision
from projects.serializers import ProjectSerializer
from roma import arango
from user.models import UserProjectRole

logger = logging.getLogger(__name__)


def visible_projects(user):
    """Public projects, plus every project for global admins and the
    projects a user has a role in."""
    projects = Project.objects.all()
    if user and user.is_authenticated:
        if user.is_global_admin:
            return projects
        member_of = user.project_roles.values_list("project", flat=True)
        return projects.filter(Q(is_public=True) | Q(slug__in=member_of))
    return projects.filter(is_public=True)


def _is_global_admin(user):
    return bool(user and user.is_authenticated and user.is_global_admin)


def _is_admin_of(user, slug):
    return _is_global_admin(user) or bool(
        user and user.is_authenticated and user.get_role_for_project(slug) == "admin"
    )


def project_counts(project):
    db = arango.get_db(project.db_name)
    return {name: db.collection(name).count() for name in dataset_import.TARGET_COLLECTIONS}


def _flag(value):
    return str(value).lower() in ("1", "true", "yes", "on")


class ProjectViewSet(viewsets.ModelViewSet):
    """
    Language projects (one database each). The client sends the chosen
    project's slug as the X-Project header on every request.

    - GET    /projects/                       the projects visible to the current user
    - GET    /projects/<slug>/                one project
    - POST   /projects/                       create a project and its database (global admin)
    - PATCH  /projects/<slug>/                edit name, description, visibility... (global admin)
    - DELETE /projects/<slug>/?confirm=<slug> drop a project and its database (global admin; never rlb)
    - GET    /projects/<slug>/summary/        what the project holds (project admin)
    - POST   /projects/<slug>/import-dataset/ load samples from one long-format CSV (project admin):
                                              the first upload creates everything, later ones add
                                              new samples; dry_run=true returns the preview only
    """

    serializer_class = ProjectSerializer
    permission_classes = [AllowAny]
    lookup_field = "slug"
    pagination_class = None
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self):
        return visible_projects(self.request.user)

    def _forbidden(self):
        return Response({"error": "Global admin access required"}, status=status.HTTP_403_FORBIDDEN)

    def create(self, request, *args, **kwargs):
        if not _is_global_admin(request.user):
            return self._forbidden()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        project = Project(**serializer.validated_data)
        project.arango_db = f"rld_{project.slug.replace('-', '_')}"
        try:
            project.full_clean()
        except ValidationError as e:
            return Response(e.message_dict, status=status.HTTP_400_BAD_REQUEST)
        log = []
        try:
            provision(project, write=log.append)
        except Exception as e:
            logger.exception("Provisioning %s failed", project.slug)
            return Response({"error": f"Could not create the database: {e}", "log": log},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        project.save()
        registry.clear()
        return Response(dict(self.get_serializer(project).data, log=log), status=status.HTTP_201_CREATED)

    def partial_update(self, request, *args, **kwargs):
        if not _is_global_admin(request.user):
            return self._forbidden()
        response = super().partial_update(request, *args, **kwargs)
        registry.clear()
        return response

    def update(self, request, *args, **kwargs):
        if not kwargs.get("partial"):
            return Response({"error": "Use PATCH"}, status=status.HTTP_405_METHOD_NOT_ALLOWED)
        return super().update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        if not _is_global_admin(request.user):
            return self._forbidden()
        project = self.get_object()
        if project.slug == DEFAULT_PROJECT or not project.arango_db:
            return Response({"error": "The Romani project can't be deleted."}, status=status.HTTP_400_BAD_REQUEST)
        if request.query_params.get("confirm") != project.slug:
            return Response({"error": f"Pass ?confirm={project.slug} to delete this project and all its data."},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            drop_database(project)
        except Exception as e:
            logger.exception("Dropping %s failed", project.db_name)
            return Response({"error": f"Could not drop the database: {e}"},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        UserProjectRole.objects.filter(project=project.slug).delete()
        project.delete()
        registry.clear()
        arango.forget(project.db_name)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["get"])
    def summary(self, request, slug=None):
        project = Project.objects.filter(slug=slug).first()
        if project is None:
            return Response({"error": f"Unknown project '{slug}'"}, status=status.HTTP_404_NOT_FOUND)
        if not _is_admin_of(request.user, project.slug):
            return Response({"error": "Project admin access required"}, status=status.HTTP_403_FORBIDDEN)
        counts = project_counts(project)
        roles = UserProjectRole.objects.filter(project=project.slug)
        return Response({
            "counts": counts,
            "has_data": bool(counts["Samples"] or counts["MasterPhrases"]),
            "users": sorted(roles.values_list("user__username", flat=True)),
        })

    @action(detail=True, methods=["post"], url_path="import-dataset")
    def import_dataset(self, request, slug=None):
        project = Project.objects.filter(slug=slug).first()
        if project is None:
            return Response({"error": f"Unknown project '{slug}'"}, status=status.HTTP_404_NOT_FOUND)
        if not _is_admin_of(request.user, project.slug):
            return Response({"error": "Project admin access required"}, status=status.HTTP_403_FORBIDDEN)
        if project.slug == DEFAULT_PROJECT:
            return Response({"error": "The Romani project can't be loaded from a dataset file."},
                            status=status.HTTP_400_BAD_REQUEST)
        upload = request.FILES.get("file")
        if not upload:
            return Response({"error": "A CSV file is required"}, status=status.HTTP_400_BAD_REQUEST)

        separator = request.data.get("separator", "-")
        try:
            fieldnames, rows = dataset_import.read_csv(upload.read())
        except Exception as e:
            return Response({"errors": [f"Could not read the CSV: {e}"]}, status=status.HTTP_400_BAD_REQUEST)

        db = arango.get_db(project.db_name)
        existing = dataset_import.load_existing(db)
        try:
            plan = dataset_import.build_plan(
                fieldnames, rows, separator=separator, visible=_flag(request.data.get("visible", "true")),
                existing=existing,
            )
        except dataset_import.DatasetError as e:
            return Response({"errors": e.errors}, status=status.HTTP_400_BAD_REQUEST)
        preview = {
            "mode": "add" if existing.samples or existing.masters else "initial",
            "stats": plan["stats"],
            "warnings": plan["warnings"],
            "categories": dataset_import.category_outline(plan, existing),
            "samples": [s["sample_ref"] for s in plan["samples"]],
            "master_phrases": [m["english"] for m in plan["master_phrases"][:50]],
        }
        if _flag(request.data.get("dry_run")):
            return Response(dict(preview, dry_run=True))
        try:
            batch_id = dataset_import.apply_plan(db, plan, username=request.user.username)
        except Exception as e:
            logger.exception("Dataset import into %s failed", project.db_name)
            return Response({"errors": [f"Import failed and was rolled back: {e}"]},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return Response(dict(preview, batch_id=batch_id, dry_run=False), status=status.HTTP_201_CREATED)

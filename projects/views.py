from django.db.models import Q
from rest_framework import viewsets
from rest_framework.permissions import AllowAny

from projects.models import Project
from projects.serializers import ProjectSerializer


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


class ProjectViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Language projects (one database each). The client sends the chosen
    project's slug as the X-Project header on every request.

    - GET /projects/        — the projects visible to the current user
    - GET /projects/<slug>/ — one project
    """

    serializer_class = ProjectSerializer
    permission_classes = [AllowAny]
    lookup_field = "slug"
    pagination_class = None

    def get_queryset(self):
        return visible_projects(self.request.user)

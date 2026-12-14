"""
Language projects. Each project is one language database (Romani, Kurdish,
Arabic, ...) served by the same code: its data lives in its own ArangoDB
database, while users and roles stay shared in Postgres (UserProjectRole.project
holds the project slug).
"""

from django.conf import settings
from django.core.validators import RegexValidator
from django.db import models

DEFAULT_PROJECT = "rlb"

slug_validator = RegexValidator(
    r"^[a-z][a-z0-9-]{1,29}$",
    "Lowercase letters, digits and '-', starting with a letter (2-30 characters).",
)


class Project(models.Model):
    slug = models.CharField(max_length=30, unique=True, validators=[slug_validator])
    name = models.CharField(max_length=100)
    arango_db = models.CharField(
        max_length=64,
        blank=True,
        help_text="ArangoDB database name. Empty = settings.ARANGO_DB_NAME (the original Romani database).",
    )
    glottocode = models.CharField(max_length=8, blank=True)
    family = models.CharField(max_length=100, blank=True)
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    description = models.TextField(blank=True)
    is_public = models.BooleanField(
        default=False,
        help_text="Listed for everyone. Non-public projects are listed only for global admins and project members.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["pk"]

    def __str__(self):
        return f"{self.name} ({self.slug})"

    @property
    def db_name(self):
        return self.arango_db or settings.ARANGO_DB_NAME

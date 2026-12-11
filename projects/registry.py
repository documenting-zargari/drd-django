"""Slug -> Project lookup, cached briefly per process (it runs on every request)."""

import time

from projects.models import Project

TTL_SECONDS = 30
_cache = {}  # slug -> (expires_at, Project | None)


def get_project(slug):
    now = time.monotonic()
    hit = _cache.get(slug)
    if hit and hit[0] > now:
        return hit[1]
    project = Project.objects.filter(slug=slug).first()
    _cache[slug] = (now + TTL_SECONDS, project)
    return project


def clear():
    _cache.clear()

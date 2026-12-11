from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from projects import registry
from projects.models import Project


@receiver(post_save, sender=Project)
@receiver(post_delete, sender=Project)
def _clear_registry(**kwargs):
    registry.clear()

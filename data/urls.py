from django.urls import include, path
from rest_framework import routers

from data import category_edit_views, views

router = routers.DefaultRouter()
router.register(r"categories", views.CategoryViewSet, basename="categories")
router.register(r"category-edits", category_edit_views.CategoryEditViewSet, basename="category-edits")
router.register(r"research-questions", views.ResearchQuestionViewSet, basename="research-questions")
router.register(r"phrases", views.PhraseViewSet, basename="phrases")
router.register(r"master-phrases", views.MasterPhraseViewSet, basename="master-phrases")
router.register(r"samples", views.SampleViewSet, basename="samples")
router.register(r"answers", views.AnswerViewSet, basename="answers")
router.register(r"views", views.ViewViewSet, basename="views")
router.register(
    r"transcriptions", views.TranscriptionViewSet, basename="transcriptions"
)
router.register(r"related", views.RelatedContentViewSet, basename="related")
router.register(r"backups", views.BackupViewSet, basename="backups")

urlpatterns = [
    path("", include(router.urls)),
]

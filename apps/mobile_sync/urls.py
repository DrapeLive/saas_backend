from django.urls import path

from .views import BootstrapView, ChangesView, MediaView

urlpatterns = [
    path("bootstrap/", BootstrapView.as_view(), name="mobile-sync-bootstrap"),
    path("changes/", ChangesView.as_view(), name="mobile-sync-changes"),
    path("media/<str:token>/", MediaView.as_view(), name="mobile-sync-media"),
]

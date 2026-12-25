from django.urls import include, path

from core import views as core_views

urlpatterns = [
    path("", include("core.urls")),
    path("book/", include("booking.urls")),
    path("", include("accounts.urls")),
    path("clinician/", include("consultations.urls_clinician")),
    path("", include("consultations.urls_records")),
    path("manage/", include("portal.urls")),
    # The views themselves return 404 unless DEBUG and DEV_OUTBOX_VIEW are on.
    path("dev/outbox/", core_views.dev_outbox, name="dev_outbox"),
    path("dev/outbox/attachments/<str:name>", core_views.dev_outbox_attachment, name="dev_outbox_attachment"),
]

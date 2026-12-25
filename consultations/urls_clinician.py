from django.urls import path

from . import views

app_name = "clinician"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("appointments/<int:pk>/check-in/", views.check_in, name="check_in"),
    path("appointments/<int:pk>/consult/", views.consult, name="consult"),
    path("consultations/<int:pk>/", views.consultation_detail, name="consultation_detail"),
    path("end-shift/", views.end_shift, name="end_shift"),
]

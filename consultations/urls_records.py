from django.urls import path

from . import views

app_name = "records"

urlpatterns = [
    path("records/consultation/<int:pk>/", views.patient_consultation_pdf, name="patient_consultation_pdf"),
    path("records/session/<int:pk>/pdf/", views.session_report_pdf, name="session_report_pdf"),
    path("clinician/session-closed/<int:pk>/", views.session_closed, name="session_closed"),
]

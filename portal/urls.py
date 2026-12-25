from django.urls import path

from accounts import views_admin as accounts_admin
from booking import views_admin as booking_admin
from clinics import views_admin as clinics_admin

from . import views

app_name = "manage"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    # Clinics
    path("clinics/", clinics_admin.clinic_list, name="clinics"),
    path("clinics/new/", clinics_admin.clinic_create, name="clinic_new"),
    path("clinics/<int:pk>/edit/", clinics_admin.clinic_edit, name="clinic_edit"),
    # Clinicians
    path("clinicians/", accounts_admin.clinician_list, name="clinicians"),
    path("clinicians/new/", accounts_admin.clinician_create, name="clinician_new"),
    path("clinicians/<int:pk>/<str:action>/", accounts_admin.clinician_action, name="clinician_action"),
    # Appointments
    path("appointments/", booking_admin.appointment_list, name="appointments"),
    path("appointments/<int:pk>/cancel/", booking_admin.appointment_cancel, name="appointment_cancel"),
    # Audit
    path("audit/", views.audit_log, name="audit"),
    path("audit/send-now/", views.audit_send_now, name="audit_send_now"),
]

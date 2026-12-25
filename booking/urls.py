from django.urls import path

from . import views

app_name = "booking"

urlpatterns = [
    path("", views.clinic_list, name="clinic_list"),
    path("clinic/<slug:slug>/", views.clinic_detail, name="clinic_detail"),
    path("clinic/<slug:slug>/<int:clinician_id>/", views.book_slot, name="book_slot"),
    path("verify/<str:reference>/", views.verify_otp_view, name="verify_otp"),
    path("verify/<str:reference>/resend/<str:channel>/", views.resend_otp_view, name="resend_otp"),
    path("confirmed/<str:reference>/", views.booking_confirmed, name="booking_confirmed"),
    path("<str:reference>/calendar.ics", views.booking_calendar, name="booking_calendar"),
    path("cancel/<str:reference>/", views.cancel_booking, name="cancel_booking"),
]

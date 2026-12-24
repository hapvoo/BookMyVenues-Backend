from django.urls import path

from .auth import MyPhotoView, RegisterView, RequestOTPView, VerifyOTPView
from .operations import DashboardView, EmployeeCheckInView, EventView, WalkInQuoteView, WalkInSaleView, WalkInTicketView

urlpatterns = [
    path('auth/otp', RequestOTPView.as_view()),
    path('auth/verify', VerifyOTPView.as_view()),
    path('register', RegisterView.as_view()),
    path('me', DashboardView.as_view()),
    path('me/photo', MyPhotoView.as_view()),
    path('events/<uuid:event_id>', EventView.as_view()),
    path('events/<uuid:event_id>/check-ins', EmployeeCheckInView.as_view()),
    path('events/<uuid:event_id>/walk-ins/quote', WalkInQuoteView.as_view()),
    path('events/<uuid:event_id>/walk-ins', WalkInSaleView.as_view()),
    path('events/<uuid:event_id>/walk-ins/<str:order_id>/tickets.pdf', WalkInTicketView.as_view()),
]

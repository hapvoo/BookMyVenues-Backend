from django.urls import path

from . import admin_views as views

urlpatterns = [
    path('sales', views.SalesReportView.as_view()),
    path('check-ins', views.CheckInReportView.as_view()),
    path('events/<uuid:event_id>', views.EventAssignmentView.as_view()),
    path('<int:employee_id>', views.EmployeeDetailView.as_view()),
    path('<int:employee_id>/photo', views.AdminEmployeePhotoView.as_view()),
    path('<int:employee_id>/assignments/<uuid:event_id>', views.EmployeeAssignmentView.as_view()),
]

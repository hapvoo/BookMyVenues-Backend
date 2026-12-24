from django.conf import settings
from django.db import models


class Employee(models.Model):
    class Status(models.TextChoices):
        PROFILE_REQUIRED = 'profile_required', 'Profile required'
        PENDING = 'pending', 'Pending approval'
        APPROVED = 'approved', 'Approved'
        REJECTED = 'rejected', 'Rejected'

    phone = models.CharField(max_length=10, unique=True)
    name = models.CharField(max_length=150, blank=True)
    email = models.EmailField(blank=True)
    address = models.CharField(max_length=500, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PROFILE_REQUIRED)
    is_active = models.BooleanField(default=False)
    session_version = models.PositiveIntegerField(default=0)
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    registered_at = models.DateTimeField(null=True, blank=True)

    @property
    def employee_id(self):
        return f'HAP-{self.pk:06d}'

    @property
    def has_access(self):
        return self.status == self.Status.APPROVED and self.is_active

    @property
    def is_authenticated(self):
        return True


class EmployeePhoto(models.Model):
    employee = models.OneToOneField(Employee, on_delete=models.CASCADE, related_name='photo')
    content = models.BinaryField()


class EventAssignment(models.Model):
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='assignments')
    event = models.ForeignKey('events.Event', on_delete=models.CASCADE, related_name='employee_assignments')
    assigned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['employee', 'event'], name='unique_employee_event_assignment'),
        ]


class EmployeeCheckIn(models.Model):
    order = models.ForeignKey('events.EventOrder', on_delete=models.PROTECT, related_name='employee_check_ins')
    employee = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name='check_ins')
    ticket_number = models.PositiveSmallIntegerField()
    admissions = models.PositiveSmallIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['order', 'ticket_number'], name='unique_employee_ticket_checkin'),
        ]

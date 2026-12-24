from corsheaders.signals import check_request_enabled
from django.apps import AppConfig
from django.conf import settings


def allow_employee_origin(sender, request, **kwargs):
    return (
        request.path_info.startswith('/api/employees/')
        and request.headers.get('Origin') in settings.EMPLOYEE_CORS_ORIGINS
    )


class EmployeesConfig(AppConfig):
    name = 'employees'

    def ready(self):
        check_request_enabled.connect(allow_employee_origin, dispatch_uid='employees.cors')

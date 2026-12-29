from datetime import datetime, time

from django.db import transaction
from django.db.models import Count, Q
from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from accounts.serializers import OTPRequestSerializer
from adminpanel.views import _AdminWriteView, record_audit
from bookings.slots import IST
from events.models import Event, EventOrder

from .auth import PrivateResponse, ProfileFields, employee_record, photograph
from .models import Employee, EmployeeCheckIn, EventAssignment


class AdminEmployeeView(PrivateResponse, _AdminWriteView):
    pass


class EmployeePagination(PageNumberPagination):
    page_size = 50


def visible_employees():
    return Employee.objects.filter(Q(registered_at__isnull=False) | Q(invited_by__isnull=False))


def get_employee(employee_id, *, lock=False):
    queryset = visible_employees()
    if lock:
        queryset = queryset.select_for_update()
    employee = queryset.filter(pk=employee_id).first()
    if employee is None:
        raise NotFound('Employee not found.')
    return employee


class EmployeeListView(AdminEmployeeView):
    def get(self, request):
        queryset = visible_employees().order_by('-created_at', '-pk')
        status = request.query_params.get('status')
        if status:
            queryset = queryset.filter(status=status)
        if request.query_params.get('active') == 'true':
            queryset = queryset.filter(is_active=True, status=Employee.Status.APPROVED)
        query = request.query_params.get('q', '').strip()
        if query:
            lookup = Q(name__icontains=query) | Q(phone__contains=query)
            key = query.upper().removeprefix('HAP-')
            if key.isascii() and key.isdecimal() and len(key) <= 18:
                lookup |= Q(pk=int(key))
            queryset = queryset.filter(lookup)
        paginator = EmployeePagination()
        page = paginator.paginate_queryset(queryset, request)
        return paginator.get_paginated_response([employee_record(row, include_details=True) for row in page])

    @transaction.atomic
    def post(self, request):
        serializer = OTPRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        employee, _ = Employee.objects.select_for_update().get_or_create(phone=serializer.validated_data['phone'])
        if employee.status != Employee.Status.PROFILE_REQUIRED or employee.invited_by_id:
            return Response({'detail': 'An employee registration already exists for this number.'}, status=409)
        employee.invited_by = request.user
        employee.save(update_fields=['invited_by'])
        record_audit(request, 'Invited employee', employee.employee_id, target_id=employee.employee_id)
        return Response(employee_record(employee, include_details=True), status=201)


class EmployeeEditFields(ProfileFields):
    status = serializers.ChoiceField(choices=[Employee.Status.APPROVED, Employee.Status.REJECTED])
    active = serializers.BooleanField()


class EmployeeDetailView(AdminEmployeeView):
    def get(self, request, employee_id):
        employee = get_employee(employee_id)
        assignments = employee.assignments.select_related('event').order_by('event__name', 'pk')
        return Response({
            **employee_record(employee, include_details=True),
            'assignments': [{
                'eventId': str(row.event_id), 'eventName': row.event.name, 'status': row.event.status,
            } for row in assignments],
        })

    @transaction.atomic
    def patch(self, request, employee_id):
        employee = get_employee(employee_id, lock=True)
        if employee.registered_at is None:
            raise ValidationError('The employee must complete registration first.')
        serializer = EmployeeEditFields(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        before = (employee.status, employee.is_active)
        new_status = data.get('status', employee.status)
        status_changed = new_status != employee.status
        default_active = new_status == Employee.Status.APPROVED if status_changed else employee.is_active
        active = data.get('active', default_active)
        if active and new_status != Employee.Status.APPROVED:
            raise ValidationError('Approve the employee before activating the account.')
        employee.status, employee.is_active = new_status, active
        changed = [field for field in ('name', 'email', 'address') if field in data and data[field] != getattr(employee, field)]
        for field in changed:
            setattr(employee, field, data[field])
        if before != (new_status, active):
            employee.session_version += 1
            changed += ['status', 'is_active', 'session_version']
        if changed:
            employee.save(update_fields=changed)
            record_audit(
                request, 'Updated employee', employee.name,
                f'{before[0]} / active {before[1]} → {new_status} / active {active}',
                target_id=employee.employee_id,
            )
        return Response(employee_record(employee, include_details=True))


class AdminEmployeePhotoView(AdminEmployeeView):
    def get(self, request, employee_id):
        return photograph(employee_id)


class ReassignmentFields(serializers.Serializer):
    fromEmployeeId = serializers.IntegerField(min_value=1)
    toEmployeeId = serializers.IntegerField(min_value=1)


class EventAssignmentView(AdminEmployeeView):
    def get(self, request, event_id):
        event = Event.objects.filter(pk=event_id).first()
        if event is None:
            raise NotFound('Event not found.')
        return Response({
            'eventId': str(event.pk),
            'employees': [
                employee_record(row) for row in Employee.objects.filter(assignments__event=event).order_by('name', 'pk')
            ],
        })

    @transaction.atomic
    def patch(self, request, event_id):
        fields = ReassignmentFields(data=request.data)
        fields.is_valid(raise_exception=True)
        data = fields.validated_data
        source_id, target_id = data['fromEmployeeId'], data['toEmployeeId']
        if source_id == target_id:
            raise ValidationError('Choose a different employee.')
        employees = {
            row.pk: row for row in visible_employees().select_for_update()
            .filter(pk__in=[source_id, target_id]).order_by('pk')
        }
        target = employees.get(target_id)
        if target is None or not target.has_access:
            raise ValidationError('Choose an approved, active employee.')
        assignment = EventAssignment.objects.select_related('event').filter(
            employee_id=source_id, event_id=event_id,
        ).first()
        if assignment is None or assignment.event.status == Event.Status.DELETED:
            raise NotFound('Assignment not found.')
        EventAssignment.objects.get_or_create(
            employee=target, event_id=event_id, defaults={'assigned_by': request.user},
        )
        assignment.delete()
        record_audit(
            request, 'Reassigned employee event', assignment.event.name,
            f'{employees[source_id].employee_id} → {target.employee_id}', target_id=target.employee_id,
        )
        return Response({'assigned': True})


class EmployeeAssignmentView(AdminEmployeeView):
    @transaction.atomic
    def put(self, request, employee_id, event_id):
        employee = get_employee(employee_id, lock=True)
        if not employee.has_access:
            raise ValidationError('Assign events to approved, active employees.')
        event = Event.objects.exclude(status=Event.Status.DELETED).filter(pk=event_id).first()
        if event is None:
            raise NotFound('Event not found.')
        _, created = EventAssignment.objects.get_or_create(
            employee=employee, event=event, defaults={'assigned_by': request.user},
        )
        if created:
            record_audit(request, 'Assigned employee event', employee.name, event.name, target_id=employee.employee_id)
        return Response({'assigned': True}, status=201 if created else 200)

    @transaction.atomic
    def delete(self, request, employee_id, event_id):
        employee = get_employee(employee_id, lock=True)
        assignment = employee.assignments.select_related('event').filter(event_id=event_id).first()
        if assignment:
            record_audit(
                request, 'Removed employee event assignment', employee.name,
                assignment.event.name, target_id=employee.employee_id,
            )
            assignment.delete()
        return Response(status=204)


class ReportFilters(serializers.Serializer):
    employee = serializers.IntegerField(min_value=1, required=False)
    event = serializers.UUIDField(required=False)
    fromDate = serializers.DateField(required=False)
    toDate = serializers.DateField(required=False)

    def validate(self, attrs):
        start, end = attrs.get('fromDate'), attrs.get('toDate')
        if start and end and start > end:
            raise ValidationError('The start date must be on or before the end date.')
        return attrs


def report_query(request, queryset, *, employee, event):
    filters = ReportFilters(data=request.query_params)
    filters.is_valid(raise_exception=True)
    data = filters.validated_data
    predicates = {field: data[key] for key, field in [('employee', employee), ('event', event)] if key in data}
    if 'fromDate' in data:
        predicates['created_at__gte'] = datetime.combine(data['fromDate'], time.min, IST)
    if 'toDate' in data:
        predicates['created_at__lte'] = datetime.combine(data['toDate'], time.max, IST)
    return queryset.filter(**predicates)


def totals():
    return {'tickets': 0, 'cash': 0, 'bookings': 0}


def add_totals(row, tickets, cash):
    row['tickets'] += tickets
    row['cash'] += cash
    row['bookings'] += 1


def group_totals(groups, key, label, tickets, cash):
    row = groups.setdefault(key, {'id': str(key or ''), 'label': label, **totals()})
    add_totals(row, tickets, cash)


class SalesReportView(AdminEmployeeView):
    def get(self, request):
        cash_orders = EventOrder.objects.filter(cash_collected=True, sold_by_employee__isnull=False)
        queryset = report_query(request, cash_orders, employee='sold_by_employee_id', event='event_id')
        queryset = queryset.select_related('sold_by_employee').order_by('-created_at', 'pk')
        summary = totals()
        by_employee, by_event, by_day, by_type = {}, {}, {}, {}
        for sale in queryset.iterator():
            employee = sale.sold_by_employee
            day = sale.created_at.astimezone(IST).date().isoformat()
            count, amount = sale.ticket_count, sale.amount
            add_totals(summary, count, amount)
            group_totals(by_employee, employee.employee_id, employee.name, count, amount)
            group_totals(by_event, sale.event_id, sale.event_name, count, amount)
            group_totals(by_day, day, day, count, amount)
            for line in sale.items:
                key = (str(sale.event_id), line['key'], line['price'])
                grouped = by_type.setdefault(key, {
                    'eventName': sale.event_name, 'label': line['label'], 'price': line['price'],
                    'tickets': 0, 'subtotal': 0, 'freeTickets': 0,
                })
                grouped['tickets'] += line['qty']
                grouped['freeTickets'] += line.get('freeQty', 0)
                grouped['subtotal'] += line['subtotal']
        paginator = EmployeePagination()
        page = paginator.paginate_queryset(queryset.annotate(employee_entries=Count('employee_check_ins')), request)
        response = paginator.get_paginated_response([{
            'id': sale.pk,
            'employeeId': sale.sold_by_employee.employee_id,
            'employeeName': sale.sold_by_employee.name,
            'eventName': sale.event_name,
            'items': sale.items,
            'tickets': sale.ticket_count,
            'freeTickets': sum(line.get('freeQty', 0) for line in sale.items),
            'amount': sale.amount,
            'fee': sale.fee,
            'paymentMethod': 'cash',
            'createdAt': sale.created_at,
            'checkedInAt': sale.checked_in_at,
            'checkedInTickets': sale.ticket_count if sale.checked_in_at else sale.employee_entries,
        } for sale in page])
        response.data.update(
            totals=summary, byEmployee=list(by_employee.values()), byEvent=list(by_event.values()),
            byDay=list(by_day.values()), byTicketType=list(by_type.values()),
        )
        return response


class CheckInReportView(AdminEmployeeView):
    def get(self, request):
        queryset = report_query(
            request, EmployeeCheckIn.objects.all(), employee='employee_id', event='order__event_id',
        ).select_related('employee', 'order').order_by('-created_at', '-pk')
        paginator = EmployeePagination()
        page = paginator.paginate_queryset(queryset, request)
        from events.tickets import ticket_id
        return paginator.get_paginated_response([{
            'id': entry.pk,
            'employeeId': entry.employee.employee_id,
            'employeeName': entry.employee.name,
            'eventName': entry.order.event_name,
            'ticketId': ticket_id(entry.order_id, entry.ticket_number, entry.order.ticket_count),
            'admissions': entry.admissions,
            'createdAt': entry.created_at,
        } for entry in page])

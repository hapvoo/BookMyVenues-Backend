from collections import Counter

from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed, NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle

from accounts.models import User
from accounts.serializers import MobileNumberField
from bookings import checkin
from bookings.offer_allocations import record_allocations
from bookings.slots import today_ist
from events.inventory import InventoryError, availability, check_seats, reserve_seats
from events.models import Event, EventDate, EventOrder
from events.payments import build_order_fields, order_breakdown
from events.pricing import PricingError, parse_ticket_request, quote
from events.ticket_pdf import filename, render
from events.tickets import issuable, tickets_for

from .auth import EmployeeView, employee_record
from .models import Employee, EmployeeCheckIn


def employee_events(employee):
    return Event.objects.filter(employee_assignments__employee=employee).exclude(status=Event.Status.DELETED)


def get_employee_event(employee, event_id, *, lock=False):
    queryset = employee_events(employee).select_related('listing')
    if lock:
        queryset = queryset.select_for_update(of=('self',))
    event = queryset.filter(pk=event_id).first()
    if event is None:
        raise NotFound('Assigned event not found.')
    return event


def lock_employee(request):
    employee = Employee.objects.select_for_update().get(pk=request.user.pk)
    if not employee.has_access or employee.session_version != request.auth['version']:
        raise AuthenticationFailed('Employee access is unavailable.')
    return employee


def event_record(event):
    return {
        'id': str(event.pk),
        'name': event.name,
        'poster': event.poster_url,
        'location': event.full_address,
        'status': event.status,
        'startTime': event.start_time.strftime('%H:%M'),
        'endTime': event.end_time.strftime('%H:%M'),
        'dates': [day.date.isoformat() for day in event.dates.all()],
    }


class DashboardView(EmployeeView):
    def get(self, request):
        employee = request.user
        sales = employee.sales.filter(cash_collected=True).aggregate(
            ticketsSold=Sum('ticket_count', default=0),
            cashCollected=Sum('amount', default=0),
            walkInBookings=Count('pk'),
        )
        check_ins = employee.check_ins.aggregate(admissions=Sum('admissions', default=0))
        return Response({
            'employee': employee_record(employee),
            'events': [event_record(event) for event in employee_events(employee).select_related('listing').prefetch_related('dates')],
            'today': today_ist(),
            'totals': {**sales, 'checkIns': check_ins['admissions']},
        })


def sales_summary(event, day, ticket_types):
    orders = event.orders.filter(date=day.date, status='confirmed')
    totals = orders.aggregate(
        ticketsSold=Sum('ticket_count', default=0),
        sales=Sum('amount', default=0),
        checkIns=Sum('seats', filter=Q(checked_in_at__isnull=False), default=0),
    )
    totals['checkIns'] += EmployeeCheckIn.objects.filter(
        order__in=orders.filter(checked_in_at__isnull=True),
    ).aggregate(total=Sum('admissions', default=0))['total']
    sold = Counter()
    free = Counter()
    for items in orders.values_list('items', flat=True).iterator():
        for item in items:
            if isinstance(item, dict):
                sold[item.get('key')] += int(item.get('qty') or 0)
                free[item.get('key')] += int(item.get('freeQty') or 0)

    stock = availability(event, day, include_counts=True, walk_in=True)
    return {
        **stock, **totals,
        'walkInAvailable': stock['available'],
        'ticketTypes': [{
            **ticket.as_record(),
            'ticketsSold': sold[ticket.key],
            'freeTickets': free[ticket.key],
            'availableQuantity': (
                0 if not ticket.is_active
                else None if stock['remaining'] is None
                else stock['remaining'] // ticket.seats_per_ticket
            ),
        } for ticket in ticket_types],
    }


class EventView(EmployeeView):
    def get(self, request, event_id):
        event = get_employee_event(request.user, event_id)
        days = list(event.dates.all())
        selected = request.query_params.get('date')
        if selected:
            day = next((day for day in days if day.date.isoformat() == selected), None)
            if day is None:
                raise NotFound('Event date not found.')
        else:
            day = next((day for day in days if day.date >= today_ist()), days[-1] if days else None)
        return Response({
            **event_record(event),
            'today': today_ist(),
            'inventory': sales_summary(event, day, list(event.ticket_types.all())) if day else None,
            'recentSales': [{
                'id': sale.pk, 'amount': sale.amount, 'tickets': sale.ticket_count,
                'createdAt': sale.created_at,
            } for sale in request.user.sales.filter(
                event=event, date=day.date, cash_collected=True, status='confirmed',
            )[:10]] if day else [],
        })


class WalkInFields(serializers.Serializer):
    date = serializers.DateField()
    tickets = serializers.JSONField()
    customer = serializers.CharField(max_length=150, required=False, allow_blank=True, default='')
    phone = MobileNumberField(required=False, allow_blank=True, default='')


class WalkInSaleFields(WalkInFields):
    customer = serializers.CharField(max_length=150)
    phone = MobileNumberField()
    requestId = serializers.UUIDField()
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=0)
    cashConfirmed = serializers.BooleanField()


def priced_walk_in(event, data):
    if data['date'] != today_ist():
        raise ValidationError('Cash sales are available on the event date.')
    day = EventDate.objects.filter(event=event, date=data['date']).first()
    if day is None:
        raise NotFound('Event date not found.')
    return day, quote(event, data['tickets'], walk_in=True)


def sale_response(order, status=200):
    return Response({
        'order': order.as_record(),
        'tickets': tickets_for(order),
    }, status=status)


def sale_error(error):
    detail = {'code': error.code, 'message': str(error)}
    return Response(detail, status=409 if isinstance(error, InventoryError) else 400)


class WalkInQuoteView(EmployeeView):
    def post(self, request, event_id):
        event = get_employee_event(request.user, event_id)
        serializer = WalkInFields(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            day, pricing = priced_walk_in(event, serializer.validated_data)
            check_seats(event, day, pricing['seats'], walk_in=True)
        except (InventoryError, PricingError) as error:
            return sale_error(error)
        return Response(order_breakdown(pricing))


class WalkInSaleView(EmployeeView):
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'employee_checkin'

    @transaction.atomic
    def post(self, request, event_id):
        employee = lock_employee(request)
        event = get_employee_event(employee, event_id, lock=True)
        serializer = WalkInSaleFields(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        if not data['cashConfirmed']:
            raise ValidationError('Confirm that you received the cash payment.')
        request_id = data['requestId']
        previous = employee.sales.filter(walk_in_request_id=request_id).first()
        if previous is not None:
            try:
                wanted = parse_ticket_request(event, data['tickets'])
            except PricingError as error:
                return sale_error(error)
            original = {item['key']: item['qty'] for item in previous.items}
            if (
                previous.event_id != event.pk or previous.date != data['date']
                or previous.amount != data['amount'] or original != wanted
                or previous.phone != data['phone'] or previous.customer_name != data['customer']
            ):
                return Response({'message': 'This sale reference was already used.'}, status=409)
            return sale_response(previous)
        try:
            day, pricing = priced_walk_in(event, data)
            if pricing['amount'] != data['amount']:
                return Response({'message': 'The price changed. Review a new quote before taking cash.'}, status=409)
            day = reserve_seats(event, day.pk, pricing['seats'], walk_in=True)
        except (InventoryError, PricingError) as error:
            return sale_error(error)

        customer, _ = User.objects.get_or_create(
            phone=data['phone'], defaults={'name': data['customer'], 'is_customer': True},
        )
        fields = build_order_fields(
            customer, data, {**pricing, 'event': event, 'event_date': day},
            customer_phone=data['phone'],
        )
        order = EventOrder.objects.create(
            **fields, status='confirmed', cash_collected=True, sold_by_employee=employee,
            walk_in_request_id=request_id, paid_at=timezone.now(), paid_at_source='cash',
        )
        record_allocations(order)
        return sale_response(order, status=201)


class WalkInTicketView(EmployeeView):
    def get(self, request, event_id, order_id):
        event = get_employee_event(request.user, event_id)
        order = request.user.sales.filter(pk=order_id, event=event, cash_collected=True).first()
        if order is None or not issuable(order):
            raise NotFound('Tickets not found.')
        response = HttpResponse(render(order), content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{filename(order)}"'
        return response


def repeat_scan_message(count):
    suffix = 'th' if 11 <= count % 100 <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(count % 10, 'th')
    return f'Already checked in — You are scanning this ticket for the {count}{suffix} time.'


def record_ticket_scans(order, available, presented, employee):
    # The caller holds the order lock shared with the vendor check-in path.
    entries = {entry.ticket_number: entry for entry in order.employee_check_ins.select_related('employee')}
    selected = [ticket for ticket in available if presented is None or ticket['number'] == presented['number']]
    new = [ticket for ticket in selected if not order.checked_in_at and ticket['number'] not in entries]
    now = timezone.now()
    if new:
        created = EmployeeCheckIn.objects.bulk_create([
            EmployeeCheckIn(order=order, employee=employee, ticket_number=ticket['number'], admissions=ticket['seats'])
            for ticket in new
        ])
        entries.update((entry.ticket_number, entry) for entry in created)
        if len(entries) == len(available):
            order.checked_in_at = now
            order.save(update_fields=['checked_in_at'])

    scans = []
    # A booking ID admits only the outstanding tickets. Once all have entered,
    # it re-verifies each ticket, retaining its individual history.
    for ticket in new or selected:
        key = str(ticket['number'])
        entry = entries.get(ticket['number'])
        if entry:
            first_at = entry.created_at
            operator = f'{entry.employee.name} ({entry.employee.employee_id})'
        else:
            # Whole-order admissions made through the vendor portal.
            first_at = order.checked_in_at
            operator = (order.checked_in_by.name or 'Venue staff') if order.checked_in_by_id else None
        count = 1
        latest = first_at
        if not new:
            count = order.ticket_rescans.get(key, {}).get('count', 1) + 1
            latest = now
            order.ticket_rescans[key] = {'count': count, 'lastScannedAt': latest.isoformat()}
        scans.append({
            'ticketId': ticket['ticketId'], 'checkedInAt': first_at, 'checkedInBy': operator,
            'lastScannedAt': latest, 'scanCount': count,
        })
    message = 'Valid ticket — Check-in successful.'
    if not new:
        order.save(update_fields=['ticket_rescans'])
        message = repeat_scan_message(scans[0]['scanCount']) if len(scans) == 1 else 'Already checked in.'
    return Response({
        'code': checkin.CHECKED_IN if new else checkin.ALREADY_CHECKED_IN,
        'message': message,
        'orderId': order.pk,
        'tickets': [scan['ticketId'] for scan in scans],
        'admissions': sum(ticket['seats'] for ticket in new),
        'checkedInAt': scans[0]['checkedInAt'],
        'scans': scans,
    })


class EmployeeCheckInView(EmployeeView):
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'employee_checkin'

    @transaction.atomic
    def post(self, request, event_id):
        serializer = serializers.CharField(max_length=checkin.MAX_INPUT)
        raw = serializer.run_validation(request.data.get('bookingId') if isinstance(request.data, dict) else None)
        employee = lock_employee(request)
        event = get_employee_event(employee, event_id)
        kind, found = checkin.find_booking(raw)
        if kind is None:
            message = 'This ticket QR could not be verified.' if found == checkin.TICKET_NOT_GENUINE else 'No matching ticket was found.'
            return Response({'code': found, 'message': message}, status=409)
        if kind != 'event' or found.event_id != event.pk:
            return Response({'code': checkin.WRONG_VENUE, 'message': 'This ticket is for a different event.'}, status=409)

        order = EventOrder.objects.select_for_update().get(pk=found.pk)
        if order.event_id != event.pk:
            return Response({'code': checkin.WRONG_VENUE, 'message': 'This ticket is for a different event.'}, status=409)
        presented = getattr(found, '_ticket', None)
        order._ticket = presented
        code, message = checkin.evaluate('event', order)
        if code not in (checkin.VALID, checkin.ALREADY_CHECKED_IN):
            return Response({'code': code, 'message': message}, status=409)
        available = tickets_for(order)
        if not available:
            return Response({'code': checkin.PAYMENT_INCOMPLETE, 'message': 'This booking has no valid paid tickets.'}, status=409)

        return record_ticket_scans(order, available, presented, employee)

from datetime import datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from django.db import connections
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature
from PIL import Image
from rest_framework.test import APIClient, APITestCase

from accounts.models import PhoneOTP, User
from accounts.views import _access_token
from bookings.slots import IST, today_ist
from events.models import Event, EventDate, EventOrder, TicketType
from .models import Employee, EmployeeCheckIn, EventAssignment


def photo():
    data = BytesIO()
    Image.new('RGB', (20, 30), '#fd5001').save(data, 'PNG')
    return SimpleUploadedFile('profile.png', data.getvalue(), content_type='image/png')


class EmployeeTestBase(APITestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create(phone='9876543101', name='Admin', role=User.Role.ADMIN)
        self.admin_client = APIClient()
        self.admin_client.force_login(self.admin)
        self.phone = '9876543102'

    def verify(self, phone, request_otp=True):
        if request_otp:
            with patch('employees.auth.generate_code', return_value='012345'), patch('employees.auth.deliver_otp') as sms:
                response = self.client.post('/api/employees/auth/otp', {'phone': phone}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            sms.assert_called_once_with('012345', phone)
        return self.client.post('/api/employees/auth/verify', {'phone': phone, 'otp': '012345'}, format='json')

    def submit_profile(self, phone):
        verified = self.verify(phone)
        token = verified.data['registrationToken']
        employee_data = {
            'name': 'Gate Staff', 'email': 'staff@example.test', 'address': 'Venue Road', 'photo': photo(),
            'phone': '9876543199', 'status': 'approved',
        }
        profile = self.client.post('/api/employees/register', employee_data, format='multipart',
                                   HTTP_AUTHORIZATION=f'Bearer {token}')
        self.assertEqual(profile.status_code, 201, profile.data)
        self.assertEqual(profile.data['status'], 'pending')
        employee = Employee.objects.get(phone=phone)
        self.assertEqual(employee.employee_id, profile.data['employeeId'])
        self.assertFalse(employee.is_active)
        self.assertEqual(self.client.get('/api/employees/me', HTTP_AUTHORIZATION=f'Bearer {token}').status_code, 401)
        return employee

    def approve(self, employee):
        result = self.admin_client.patch(f'/api/admin/employees/{employee.pk}', {'status': 'approved'}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertTrue(result.data['active'])

    def login(self, phone):
        response = self.verify(phone)
        self.assertEqual(response.status_code, 200, response.data)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + response.data['token'])
        return client


class EmployeeIntegrationTests(EmployeeTestBase):
    def test_invited_and_self_registration_approval_and_session_revocation(self):
        invited = self.admin_client.post('/api/admin/employees', {'phone': self.phone}, format='json')
        self.assertEqual(invited.status_code, 201, invited.data)
        self.assertEqual(invited.data['status'], 'profile_required')
        employee = self.submit_profile(self.phone)
        second = self.submit_profile('9876543103')
        self.assertIsNone(second.invited_by_id)
        queue = self.admin_client.get('/api/admin/employees?status=pending')
        self.assertEqual(queue.data['count'], 2)
        self.assertFalse(User.objects.filter(phone=self.phone).exists())
        self.assertEqual(self.verify(self.phone, request_otp=False).status_code, 401)
        status = self.verify(self.phone)
        self.assertEqual(status.data['status'], 'pending')
        self.assertNotIn('token', status.data)
        self.assertEqual(self.client.get(f'/api/admin/employees/{employee.pk}/photo').status_code, 403)
        self.assertEqual(self.admin_client.get(f'/api/admin/employees/{employee.pk}/photo')['Content-Type'], 'image/jpeg')
        self.approve(employee)
        cache.clear()
        client = self.login(self.phone)
        self.assertEqual(client.get('/api/employees/me').data['employee']['employeeId'], employee.employee_id)
        self.assertEqual(client.get('/api/employees/me/photo')['Cache-Control'], 'private, no-store')
        self.assertEqual(client.get('/api/users/me/bookings').status_code, 401)
        self.assertEqual(client.get('/api/admin/employees').status_code, 403)
        self.admin_client.patch(f'/api/admin/employees/{employee.pk}', {'active': False}, format='json')
        self.assertEqual(client.get('/api/employees/me').status_code, 401)
        self.admin_client.patch(f'/api/admin/employees/{employee.pk}', {'active': True}, format='json')
        self.assertEqual(client.get('/api/employees/me').status_code, 401)
        self.admin_client.patch(f'/api/admin/employees/{second.pk}', {'status': 'rejected'}, format='json')
        self.assertEqual(self.verify(second.phone).data['status'], 'rejected')

    def test_employee_otp_is_scoped_and_has_phone_send_and_guess_limits(self):
        with patch('employees.auth.generate_code', return_value='012345'), patch('employees.auth.deliver_otp'):
            for _ in range(3):
                self.assertEqual(self.client.post('/api/employees/auth/otp', {'phone': self.phone}).status_code, 200)
            self.assertEqual(self.client.post('/api/employees/auth/otp', {'phone': self.phone}).status_code, 429)
        self.assertEqual(PhoneOTP.objects.filter(purpose=PhoneOTP.Purpose.EMPLOYEE, used=False).count(), 1)
        cache.clear()
        self.assertEqual(self.client.post('/api/users/auth/verify', {'phone': self.phone, 'otp': '012345'}).status_code, 401)
        for _ in range(5):
            self.assertEqual(self.client.post('/api/employees/auth/verify', {'phone': self.phone, 'otp': '654321'}).status_code, 401)
        self.assertEqual(self.verify(self.phone, request_otp=False).status_code, 429)

    def test_customer_token_is_refused_by_employee_api(self):
        user = User.objects.create(phone=self.phone, is_customer=True)
        response = self.client.get('/api/employees/me', HTTP_AUTHORIZATION='Bearer ' + _access_token(user))
        self.assertEqual(response.status_code, 401)

    @override_settings(CORS_ALLOW_ALL_ORIGINS=False, CORS_ALLOWED_ORIGINS=[], EMPLOYEE_CORS_ORIGINS={'https://employee.hapvoo.com'})
    def test_employee_origin_is_scoped_to_employee_api(self):
        headers = {'HTTP_ORIGIN': 'https://employee.hapvoo.com', 'HTTP_ACCESS_CONTROL_REQUEST_METHOD': 'POST'}
        self.assertIn('Access-Control-Allow-Origin', self.client.options('/api/employees/auth/otp', **headers))
        self.assertNotIn('Access-Control-Allow-Origin', self.client.options('/api/admin/employees', **headers))


class EventOperationsTests(EmployeeTestBase):
    def setUp(self):
        super().setUp()
        now = datetime(2026, 12, 24, 15, 30, tzinfo=IST)
        clock = patch('django.utils.timezone.now', return_value=now)
        clock.start()
        self.addCleanup(clock.stop)
        self.event = self.make_event('night-one', 5)
        self.other = self.make_event('other-night', 15)
        for index in range(12):
            TicketType.objects.create(event=self.event, label=f'Ticket {index}', key=f'type-{index}',
                                      price=100, seats_per_ticket=2, sort_order=index)
        self.employee = self.active_employee(self.phone)
        self.second = self.active_employee('9876543103')
        self.assertEqual(self.assign(self.employee, self.event).status_code, 201)
        self.staff = self.login(self.phone)
        self.path = f'/api/employees/events/{self.event.pk}'

    def active_employee(self, phone):
        return Employee.objects.create(phone=phone, name='Gate Staff', registered_at=datetime.now(IST),
                                       status=Employee.Status.APPROVED, is_active=True)

    def make_event(self, slug, capacity):
        event = Event.objects.create(slug=slug, name=slug, start_time=time(17), end_time=time(23),
                                     status=Event.Status.LIVE, convenience_fee=10)
        EventDate.objects.create(event=event, date='2026-12-24', capacity=capacity)
        return event

    def assign(self, employee, event):
        return self.admin_client.put(f'/api/admin/employees/{employee.pk}/assignments/{event.pk}', {}, format='json')

    def test_assignment_scope_and_replacement(self):
        self.assertEqual(self.staff.get(f'/api/employees/events/{self.other.pk}').status_code, 404)
        self.assertEqual(len(self.staff.get(self.path).data['inventory']['ticketTypes']), 12)
        self.assertEqual(self.staff.put(
            f'/api/admin/employees/{self.employee.pk}/assignments/{self.other.pk}', {}, format='json',
        ).status_code, 403)
        result = self.admin_client.patch(f'/api/admin/employees/events/{self.event.pk}', {
            'fromEmployeeId': self.employee.pk, 'toEmployeeId': self.second.pk,
        }, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(self.staff.get(self.path).status_code, 404)
        self.assertTrue(EventAssignment.objects.filter(event=self.event, employee=self.second).exists())

    def test_cash_order_retry_shared_capacity_pdf_checkin_and_reports(self):
        self.event.convenience_fee_percent = Decimal('5.50')
        self.event.save(update_fields=['convenience_fee_percent'])
        self.event.ticket_types.filter(key='type-11').update(price=105)
        selection = {'date': '2026-12-24', 'tickets': {'type-11': 2}, 'customer': 'Walk-in customer',
                     'phone': '+91 98765-43105'}
        quote = self.staff.post(self.path + '/walk-ins/quote', selection, format='json')
        self.assertEqual(quote.status_code, 200, quote.data)
        amount = 210
        self.assertEqual((quote.data['fee'], quote.data['amount']), (0, amount))
        sale_body = {**selection, 'amount': amount, 'requestId': str(uuid4()), 'cashConfirmed': True}
        bad_price = self.staff.post(self.path + '/walk-ins', {**sale_body, 'amount': '221.55'}, format='json')
        self.assertEqual(bad_price.status_code, 409)
        self.assertFalse(User.objects.filter(phone='9876543105').exists())
        sale = self.staff.post(self.path + '/walk-ins', sale_body, format='json')
        self.assertEqual(sale.status_code, 201, sale.data)
        order_id = sale.data['order']['id']
        self.assertEqual(EventOrder.objects.get(pk=order_id).fee, 0)
        self.assertEqual(sale.data['order']['method'], 'cash')
        self.assertEqual(sale.data['order']['paymentState'], 'completed')
        self.assertEqual(self.staff.post(self.path + '/walk-ins', sale_body, format='json').data['order']['id'], order_id)
        self.assertEqual(self.staff.post(
            self.path + '/walk-ins', {**sale_body, 'requestId': str(uuid4())}, format='json',
        ).data['code'], 'SOLD_OUT')
        self.assertEqual(EventOrder.objects.filter(event=self.event).count(), 1)
        customer = User.objects.get(phone='9876543105', is_customer=True)
        self.assertEqual(customer.name, selection['customer'])
        with patch('accounts.views.generate_code', return_value='012345'), patch('accounts.views.deliver_otp'):
            self.assertEqual(self.client.post('/api/users/auth/otp', {'phone': customer.phone}).status_code, 200)
        login = self.client.post('/api/users/auth/verify', {'phone': customer.phone, 'otp': '012345'})
        self.assertEqual(login.status_code, 200, login.data)
        buyer = APIClient()
        buyer.credentials(HTTP_AUTHORIZATION='Bearer ' + login.data['token'])
        ticket = buyer.get('/api/users/me/booking-history').data['items'][0]['record']
        self.assertEqual((ticket['id'], ticket['ticketPdf']), (order_id, True))
        self.assertTrue(buyer.get(f'/api/users/me/event-orders/{order_id}/tickets.pdf').content.startswith(b'%PDF'))
        pdf = self.staff.get(f'{self.path}/walk-ins/{order_id}/tickets.pdf')
        self.assertEqual(pdf.status_code, 200)
        self.assertTrue(pdf.content.startswith(b'%PDF'))
        self.assertEqual(self.staff.get(self.path).data['inventory']['remaining'], 1)

        first, second = sale.data['tickets']
        self.assign(self.employee, self.other)
        self.assertEqual(self.staff.post(f'/api/employees/events/{self.other.pk}/check-ins',
                                         {'bookingId': first['qr']}, format='json').data['code'], 'WRONG_VENUE')
        self.assertEqual(self.staff.post(self.path + '/check-ins',
                                         {'bookingId': 'BMVT1:invalid'}, format='json').status_code, 409)
        scanned = self.staff.post(self.path + '/check-ins', {'bookingId': first['qr']}, format='json')
        self.assertEqual(scanned.status_code, 200, scanned.data)
        self.assertEqual(scanned.data['admissions'], 2)
        self.assertEqual(scanned.data['message'], 'Valid ticket — Check-in successful.')
        duplicate = self.staff.post(self.path + '/check-ins', {'bookingId': first['ticketId']}, format='json')
        self.assertEqual(duplicate.status_code, 200, duplicate.data)
        self.assertEqual(duplicate.data['message'], 'Already checked in — You are scanning this ticket for the 2nd time.')
        self.assertEqual(duplicate.data['admissions'], 0)
        self.assertEqual(self.staff.get(self.path).data['inventory']['checkIns'], 2)
        report = self.admin_client.get('/api/admin/employees/sales?fromDate=2026-12-24&toDate=2026-12-24')
        self.assertEqual(report.data['results'][0]['checkedInTickets'], 1)
        self.assertEqual(report.data['totals'], {'cash': amount, 'tickets': 2, 'bookings': 1})
        self.assertEqual(report.data['byTicketType'][0]['subtotal'], 210)
        verified = self.admin_client.post('/api/admin/check-ins/verify', {'bookingId': first['qr']}, format='json')
        self.assertEqual(verified.data['code'], 'ALREADY_CHECKED_IN')
        self.assertEqual(verified.data['booking']['paidCash'], amount)
        self.assertEqual(self.staff.post(self.path + '/check-ins',
                                         {'bookingId': order_id}, format='json').data['tickets'], [second['ticketId']])
        self.assign(self.second, self.event)
        other_staff = self.login(self.second.phone)
        later = datetime(2026, 12, 24, 16, 30, tzinfo=IST)
        with patch('django.utils.timezone.now', return_value=later):
            for count, ordinal in enumerate(('3rd', '4th', '5th'), start=3):
                repeat = other_staff.post(self.path + '/check-ins', {'bookingId': first['qr']}, format='json')
                self.assertEqual(repeat.data['message'], f'Already checked in — You are scanning this ticket for the {ordinal} time.')
                scan = repeat.data['scans'][0]
                self.assertEqual((scan['scanCount'], scan['lastScannedAt']), (count, later))
                self.assertEqual(scan['checkedInAt'], scanned.data['checkedInAt'])
                self.assertIn(self.employee.employee_id, scan['checkedInBy'])
        self.assertEqual(EmployeeCheckIn.objects.filter(order_id=order_id).count(), 2)
        dashboard = self.staff.get('/api/employees/me').data
        self.assertEqual(dashboard['totals'], {'cashCollected': amount, 'ticketsSold': 2, 'walkInBookings': 1, 'checkIns': 4})
        self.assertEqual(other_staff.get('/api/employees/me').data['totals']['checkIns'], 0)

    def test_free_promotional_cash_ticket_scans_and_counts_group_admissions(self):
        from events.offers import configure
        configure(self.event, {'offers': [{'type': 'bogo', 'buy': 1, 'free': 1, 'ticketKey': 'type-11'}]}, None, admin=True, user=self.admin)
        self.event.save()
        body = {'date': '2026-12-24', 'tickets': {'type-11': 2}, 'customer': 'Offer guest', 'phone': '9876543105'}
        quote = self.staff.post(self.path + '/walk-ins/quote', body, format='json')
        self.assertEqual(quote.status_code, 200, quote.data)
        self.assertEqual((quote.data['fee'], quote.data['amount'], quote.data['freeTickets'], quote.data['seats']), (0, 100, 1, 4))
        sale = self.staff.post(self.path + '/walk-ins', {**body, 'amount': 100, 'requestId': str(uuid4()), 'cashConfirmed': True}, format='json')
        self.assertEqual(sale.status_code, 201, sale.data)
        paid, free = sale.data['tickets']
        self.assertEqual((paid['price'], free['price']), (100, 0))
        scan = self.staff.post(self.path + '/check-ins', {'bookingId': free['qr']}, format='json')
        self.assertEqual(scan.status_code, 200, scan.data)
        self.assertEqual(scan.data['admissions'], 2)
        duplicate = self.staff.post(self.path + '/check-ins', {'bookingId': free['ticketId']}, format='json')
        self.assertEqual(duplicate.status_code, 200, duplicate.data)
        self.assertEqual(duplicate.data['admissions'], 0)
        self.assertEqual(self.staff.get(self.path).data['inventory']['remaining'], 1)
        pdf = self.staff.get(f"{self.path}/walk-ins/{sale.data['order']['id']}/tickets.pdf")
        self.assertEqual(pdf.status_code, 200, pdf.data if hasattr(pdf, 'data') else '')
        self.assertTrue(pdf.content.startswith(b'%PDF'))

    def test_existing_customer_and_no_platform_fee(self):
        self.event.convenience_fee = None
        self.event.save(update_fields=['convenience_fee'])
        buyer = User.objects.create(phone='9876543105', name='Original name', email='guest@example.test')
        body = {'date': '2026-12-24', 'tickets': {'type-11': 1}, 'customer': 'Printed name', 'phone': buyer.phone,
                'amount': 100, 'requestId': str(uuid4()), 'cashConfirmed': True}
        for invalid in ({'customer': ' '}, {'phone': ''}, {'phone': '1234'}):
            self.assertEqual(self.staff.post(self.path + '/walk-ins', {**body, **invalid}, format='json').status_code, 400)
        with patch('events.pricing._booking_fee', return_value=80):
            self.assertEqual(self.staff.post(self.path + '/walk-ins/quote', body, format='json').data['fee'], 0)
            sale = self.staff.post(self.path + '/walk-ins', body, format='json')
        self.assertEqual(sale.status_code, 201, sale.data)
        self.assertEqual(buyer.event_orders.get().customer_name, 'Printed name')
        buyer.refresh_from_db()
        self.assertEqual((buyer.name, buyer.email), ('Original name', 'guest@example.test'))

    def test_reverify_existing_whole_order_admission(self):
        checked_at = datetime(2026, 12, 24, 15, 0, tzinfo=IST)
        order = EventOrder.objects.create(event=self.event, date=checked_at.date(), status='confirmed',
                                         razorpay_payment_id='paid', checked_in_at=checked_at, checked_in_by=self.admin,
                                         items=[{'qty': 1, 'seatsPerTicket': 3}], seats=3, ticket_count=1)
        ticket = {'bookingId': f'{order.pk}-01'}
        repeat = self.staff.post(self.path + '/check-ins', ticket, format='json')
        self.assertEqual(repeat.status_code, 200, repeat.data)
        scan = repeat.data['scans'][0]
        self.assertEqual((scan['checkedInAt'], scan['checkedInBy'], scan['scanCount']), (checked_at, 'Admin', 2))
        self.assertEqual(repeat.data['admissions'], 0)
        self.assertFalse(order.employee_check_ins.exists())
        order.status = 'refunded'
        order.save(update_fields=['status'])
        self.assertEqual(self.staff.post(self.path + '/check-ins', ticket, format='json').status_code, 409)
        order.refresh_from_db()
        self.assertEqual(order.ticket_rescans['1']['count'], 2)

    def test_online_holds_count_against_staff_sales(self):
        day = self.event.dates.get()
        EventOrder.objects.create(event=self.event, event_date=day, date=day.date, seats=4, ticket_count=2)
        result = self.staff.post(self.path + '/walk-ins/quote', {
            'date': day.date.isoformat(), 'tickets': {'type-11': 1},
        }, format='json')
        self.assertEqual(result.data['code'], 'SOLD_OUT')

    def test_gate_sales_continue_after_online_booking_closes(self):
        day = self.event.dates.get()
        self.event.booking_closes_on = day.date - timedelta(days=1)
        self.event.save(update_fields=['booking_closes_on'])
        result = self.staff.post(self.path + '/walk-ins/quote', {
            'date': day.date.isoformat(), 'tickets': {'type-11': 1},
        }, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertTrue(self.staff.get(self.path).data['inventory']['walkInAvailable'])


class ConcurrentEmployeeScanTests(TransactionTestCase):
    @skipUnlessDBFeature('has_select_for_update')
    def test_two_employees_scan_one_family_ticket(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from events.tickets import tickets_for

        event = Event.objects.create(name='Family event', slug='family', start_time=time(10), end_time=time(20))
        order = EventOrder.objects.create(event=event, date=today_ist(), status='confirmed', razorpay_payment_id='paid',
                                         items=[{'qty': 1, 'seatsPerTicket': 4}], seats=4, ticket_count=1)
        qr = tickets_for(order)[0]['qr']
        staff = []
        for phone in ('9876543110', '9876543111'):
            employee = Employee.objects.create(phone=phone, status=Employee.Status.APPROVED, is_active=True)
            EventAssignment.objects.create(employee=employee, event=event)
            staff.append(employee)
        barrier = Barrier(2)

        def scan(employee):
            try:
                client = APIClient()
                client.force_authenticate(employee, {'version': employee.session_version})
                barrier.wait(timeout=10)
                response = client.post(f'/api/employees/events/{event.pk}/check-ins', {'bookingId': qr}, format='json')
                self.assertEqual(response.status_code, 200, response.data)
                return response.data['admissions'], response.data['scans'][0]['scanCount']
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(scan, staff))
        self.assertEqual(sorted(results), [(0, 2), (4, 1)])
        self.assertEqual(order.employee_check_ins.count(), 1)

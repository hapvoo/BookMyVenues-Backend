from datetime import datetime, time, timedelta
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from PIL import Image
from rest_framework.test import APIClient, APITestCase

from accounts.models import PhoneOTP, User
from accounts.views import _access_token
from bookings.slots import IST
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
        selection = {'date': '2026-12-24', 'tickets': {'type-11': 2}, 'customer': 'Walk-in customer'}
        quote = self.staff.post(self.path + '/walk-ins/quote', selection, format='json')
        self.assertEqual(quote.status_code, 200, quote.data)
        self.assertEqual(quote.data['amount'], 240)
        sale_body = {**selection, 'amount': 240, 'requestId': str(uuid4()), 'cashConfirmed': True}
        bad_price = self.staff.post(self.path + '/walk-ins', {**sale_body, 'amount': 1}, format='json')
        self.assertEqual(bad_price.status_code, 409)
        sale = self.staff.post(self.path + '/walk-ins', sale_body, format='json')
        self.assertEqual(sale.status_code, 201, sale.data)
        order_id = sale.data['order']['id']
        self.assertEqual(sale.data['order']['method'], 'cash')
        self.assertEqual(sale.data['order']['paymentState'], 'completed')
        self.assertEqual(self.staff.post(self.path + '/walk-ins', sale_body, format='json').data['order']['id'], order_id)
        self.assertEqual(self.staff.post(
            self.path + '/walk-ins', {**sale_body, 'requestId': str(uuid4())}, format='json',
        ).data['code'], 'SOLD_OUT')
        self.assertEqual(EventOrder.objects.filter(event=self.event).count(), 1)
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
        duplicate = self.staff.post(self.path + '/check-ins', {'bookingId': first['ticketId']}, format='json')
        self.assertEqual(duplicate.status_code, 409, duplicate.data)
        self.assertEqual(self.staff.get(self.path).data['inventory']['checkIns'], 2)
        report = self.admin_client.get('/api/admin/employees/sales?fromDate=2026-12-24&toDate=2026-12-24')
        self.assertEqual(report.data['results'][0]['checkedInTickets'], 1)
        self.assertEqual(report.data['totals'], {'cash': 240, 'tickets': 2, 'bookings': 1})
        self.assertEqual(report.data['byTicketType'][0]['subtotal'], 200)
        verified = self.admin_client.post('/api/admin/check-ins/verify', {'bookingId': first['qr']}, format='json')
        self.assertEqual(verified.data['code'], 'ALREADY_CHECKED_IN')
        self.assertEqual(verified.data['booking']['paidCash'], 240)
        self.assertEqual(self.staff.post(self.path + '/check-ins',
                                         {'bookingId': second['ticketId']}, format='json').status_code, 200)
        self.assertEqual(EmployeeCheckIn.objects.filter(order_id=order_id).count(), 2)
        dashboard = self.staff.get('/api/employees/me').data
        self.assertEqual(dashboard['totals'], {'cashCollected': 240, 'ticketsSold': 2, 'walkInBookings': 1, 'checkIns': 4})

    def test_free_promotional_cash_ticket_scans_and_counts_group_admissions(self):
        from events.offers import configure
        configure(self.event, {'offers': [{'type': 'bogo', 'buy': 1, 'free': 1, 'ticketKey': 'type-11'}]}, None, admin=True, user=self.admin)
        self.event.save()
        body = {'date': '2026-12-24', 'tickets': {'type-11': 2}, 'customer': 'Offer guest'}
        quote = self.staff.post(self.path + '/walk-ins/quote', body, format='json')
        self.assertEqual(quote.status_code, 200, quote.data)
        self.assertEqual((quote.data['amount'], quote.data['freeTickets'], quote.data['seats']), (140, 1, 4))
        sale = self.staff.post(self.path + '/walk-ins', {**body, 'amount': 140, 'requestId': str(uuid4()), 'cashConfirmed': True}, format='json')
        self.assertEqual(sale.status_code, 201, sale.data)
        paid, free = sale.data['tickets']
        self.assertEqual((paid['price'], free['price']), (100, 0))
        scan = self.staff.post(self.path + '/check-ins', {'bookingId': free['qr']}, format='json')
        self.assertEqual(scan.status_code, 200, scan.data)
        self.assertEqual(scan.data['admissions'], 2)
        duplicate = self.staff.post(self.path + '/check-ins', {'bookingId': free['ticketId']}, format='json')
        self.assertEqual(duplicate.status_code, 409, duplicate.data)
        self.assertEqual(self.staff.get(self.path).data['inventory']['remaining'], 1)
        pdf = self.staff.get(f"{self.path}/walk-ins/{sale.data['order']['id']}/tickets.pdf")
        self.assertEqual(pdf.status_code, 200, pdf.data if hasattr(pdf, 'data') else '')
        self.assertTrue(pdf.content.startswith(b'%PDF'))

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

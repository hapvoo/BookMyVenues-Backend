"""Standard Checkout completion: gateway contract, failures and callback fields."""
from decimal import Decimal
from unittest.mock import Mock, patch

import requests
from django.test import SimpleTestCase, override_settings

from events.models import EventOrder
from events.tests import make_event
from .models import Booking
from .razorpay_client import RazorpayError, create_order, refund_payment, verify_payment_signature
from .tests import BookingTestBase, TOMORROW


KEYS = dict(RAZORPAY_KEY_ID='rzp_test_checkout', RAZORPAY_KEY_SECRET='fixture_secret')


@override_settings(**KEYS)
class RazorpayOrderClientTests(SimpleTestCase):
    def test_refund_preserves_fractional_rupees(self):
        existing = Mock(status_code=200, json=Mock(return_value={'items': []}))
        refunded = Mock(status_code=200, json=Mock(return_value={'id': 'refund_fixture'}))
        with patch('bookings.razorpay_client.requests.get', return_value=existing), \
                patch('bookings.razorpay_client.requests.post', return_value=refunded) as post:
            self.assertEqual(refund_payment('pay_fixture', Decimal('105.11')), 'refund_fixture')
            self.assertEqual(post.call_args.kwargs['json'], {'amount': 10511})

    def test_order_uses_backend_credentials_and_integer_paise(self):
        response = Mock(status_code=200)
        response.json.return_value = {'id': 'order_fixture'}
        for rupees, paise in [(1, 100), (123, 12300), (Decimal('1.25'), 125)]:
            with self.subTest(rupees=rupees), patch('bookings.razorpay_client.requests.post', return_value=response) as post:
                self.assertEqual(create_order(rupees, 'x' * 50), 'order_fixture')
                post.assert_called_once_with(
                    'https://api.razorpay.com/v1/orders',
                    json={'amount': paise, 'currency': 'INR', 'receipt': 'x' * 40},
                    auth=('rzp_test_checkout', 'fixture_secret'), timeout=15,
                )

    def test_invalid_or_sub_rupee_amounts_never_reach_razorpay(self):
        for value in [None, '', True, False, 'invalid', 0, -1, Decimal('0.99'), Decimal('1.001'), 'NaN', 'Infinity']:
            with self.subTest(value=value), patch('bookings.razorpay_client.requests.post') as post:
                with self.assertRaises(RazorpayError) as raised:
                    create_order(value, 'fixture')
                self.assertEqual(raised.exception.http_status, 400)
                self.assertEqual(raised.exception.code, 'INVALID_PAYMENT_AMOUNT')
                post.assert_not_called()

    def test_gateway_authentication_failure_is_identifiable(self):
        with patch('bookings.razorpay_client.requests.post', return_value=Mock(status_code=401)):
            with self.assertRaises(RazorpayError) as raised:
                create_order(1, 'fixture')
        self.assertEqual(raised.exception.http_status, 401)
        self.assertEqual(raised.exception.code, 'PAYMENT_GATEWAY_AUTH_FAILED')
        self.assertNotIn('fixture_secret', str(raised.exception))

    def test_network_gateway_and_malformed_responses_return_controlled_errors(self):
        invalid_json = Mock(status_code=200)
        invalid_json.json.side_effect = ValueError('not JSON')
        for response in [Mock(status_code=500), invalid_json,
                         *[Mock(status_code=200, json=Mock(return_value=value)) for value in [[], None, {}, {'id': None}, {'id': 123}]]]:
            with self.subTest(response=response), patch('bookings.razorpay_client.requests.post', return_value=response):
                with self.assertRaises(RazorpayError) as raised:
                    create_order(1, 'fixture')
                self.assertEqual(raised.exception.http_status, 500)
        with patch('bookings.razorpay_client.requests.post', side_effect=requests.Timeout):
            with self.assertRaises(RazorpayError) as raised:
                create_order(1, 'fixture')
        self.assertEqual(raised.exception.http_status, 500)

    @override_settings(RAZORPAY_KEY_SECRET='')
    def test_missing_configuration_never_calls_gateway(self):
        with patch('bookings.razorpay_client.requests.post') as post, self.assertRaises(RazorpayError):
            create_order(1, 'fixture')
        post.assert_not_called()

    def test_malformed_signature_values_return_false(self):
        for signature in [None, '', 'invalid', '\u2603', {}, []]:
            with self.subTest(signature=signature):
                self.assertFalse(verify_payment_signature('order_fixture', 'pay_fixture', signature))


@override_settings(**KEYS)
class StandardCheckoutApiTests(BookingTestBase):
    def setUp(self):
        super().setUp()
        self.event = make_event(self.vendor)
        self.event_date = self.event.dates.first()
        self.venue_body = dict(venueId=str(self.listing.pk), date=TOMORROW,
                               slots=['19:30 \u2013 21:00'], addons=[], perSlot=600, amount=920)
        self.event_body = dict(eventId=str(self.event.pk), eventDateId=self.event_date.pk, tickets={'adult': 1})

    def test_gateway_errors_keep_both_booking_types_unconfirmed(self):
        for endpoint, body in [('/api/payments/order', self.venue_body), ('/api/events/payments/order', self.event_body)]:
            for gateway_status, expected in [(401, 401), (500, 500)]:
                with self.subTest(endpoint=endpoint, gateway_status=gateway_status):
                    with patch('bookings.razorpay_client.requests.post', return_value=Mock(status_code=gateway_status)):
                        response = self.client.post(endpoint, body, format='json')
                    self.assertEqual(response.status_code, expected, response.data)
                    self.assertEqual(Booking.objects.count(), 0)
                    self.assertEqual(EventOrder.objects.count(), 0)

    def test_order_responses_include_paise_currency_and_only_the_public_key(self):
        for endpoint, body in [('/api/payments/order', self.venue_body), ('/api/events/payments/order', self.event_body)]:
            with self.subTest(endpoint=endpoint):
                fake = Mock(status_code=200, json=Mock(return_value={'id': f'order_{endpoint.split("/")[2]}'}))
                with patch('bookings.razorpay_client.requests.post', return_value=fake):
                    response = self.client.post(endpoint, body, format='json')
                self.assertEqual(response.status_code, 201, response.data)
                self.assertEqual(response.data['currency'], 'INR')
                self.assertGreaterEqual(response.data['amount'], 100)
                self.assertEqual(response.data['keyId'], KEYS['RAZORPAY_KEY_ID'])
                self.assertNotIn(KEYS['RAZORPAY_KEY_SECRET'], str(response.data))

    def test_missing_callback_fields_are_400_before_any_confirmation(self):
        for endpoint, reference in [('/api/payments/verify', 'bookingId'), ('/api/events/payments/verify', 'eventOrderId')]:
            body = {reference: 'fixture', 'razorpay_order_id': 'order_fixture',
                    'razorpay_payment_id': 'pay_fixture', 'razorpay_signature': 'invalid'}
            for field in body:
                for empty in [None, '', '   ']:
                    with self.subTest(endpoint=endpoint, field=field, empty=empty):
                        response = self.client.post(endpoint, {**body, field: empty}, format='json')
                        self.assertEqual(response.status_code, 400, response.data)
                # These are separate invalid requests, not a customer's payment attempt burst.
                from django.core.cache import cache
                cache.clear()
        self.assertFalse(Booking.objects.filter(status='confirmed').exists())
        self.assertFalse(EventOrder.objects.filter(status='confirmed').exists())

    def test_unauthenticated_order_creation_is_401(self):
        self.client.force_authenticate(None)
        for endpoint, body in [('/api/payments/order', self.venue_body), ('/api/events/payments/order', self.event_body)]:
            self.assertEqual(self.client.post(endpoint, body, format='json').status_code, 401)

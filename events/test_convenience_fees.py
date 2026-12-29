from decimal import Decimal
from unittest.mock import patch

from django.urls import reverse
from rest_framework.test import APIClient

from adminpanel.models import Settings
from .models import Event, EventOrder
from .pricing import quote
from .test_vendor_submission import payload
from .tests import (EventTestCase, RZP_KEYS, admin_client, auth, make_admin,
                    make_customer, make_event, make_vendor, signature)


@RZP_KEYS
class EventConvenienceFeeTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.vendor = make_vendor()
        self.customer = make_customer()
        self.admin = admin_client(make_admin())
        self.client = auth(self.customer)
        self.event = make_event(self.vendor, extra_types=[
            {'key': 'family', 'label': 'Family', 'price': 1500, 'seats_per_ticket': 4},
        ])
        self.url = reverse('admin-event', args=[self.event.pk])
        settings = Settings.load()
        settings.booking_fee = 20
        settings.save()

    def selection(self, **extra):
        return {'eventId': str(self.event.pk), 'eventDateId': self.event.dates.first().pk,
                'tickets': {'family': 1}, **extra}

    def test_different_event_rates_and_explicit_zero(self):
        for index, rate in enumerate([15, 25, 40, 0, None]):
            event = make_event(name=f'Rate {index}', convenience_fee=rate, extra_types=[
                {'key': 'family', 'label': 'Family', 'price': 1500, 'seats_per_ticket': 4},
            ])
            result = quote(event, {'family': 1, 'adult': 2})
            expected = 20 if rate is None else rate
            self.assertEqual((result['totalAdmissions'], result['feePerPerson'], result['fee']),
                             (6, expected, 6 * expected))

    def test_superadmin_can_set_zero_change_and_reset_fee(self):
        for value in [25, 0, 40, None]:
            result = self.admin.patch(self.url, {'convenienceFee': value}, format='json')
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(result.data['event']['convenienceFee'], value)
            self.event.refresh_from_db()
            self.assertEqual(self.event.convenience_fee, value)
            quoted = self.client.post(reverse('event-quote'), self.selection(), format='json')
            self.assertEqual(quoted.data['fee'], 4 * (20 if value is None else value))

    def test_admin_create_accepts_fee_and_rejects_invalid_values(self):
        response = self.admin.post(reverse('admin-events'), payload(convenienceFee=15), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['event']['convenienceFee'], 15)
        for value in [-1, 2.5, True, 'free', {}, 1000001]:
            with self.subTest(value=value):
                response = self.admin.patch(self.url, {'convenienceFee': value}, format='json')
                self.assertEqual(response.status_code, 400, response.data)
        self.event.refresh_from_db()
        self.assertIsNone(self.event.convenience_fee)

    def test_vendor_customer_and_anonymous_cannot_manage_fees(self):
        for client in [APIClient(), auth(self.vendor), self.client]:
            result = client.patch(self.url, {'convenienceFee': 0}, format='json')
            self.assertIn(result.status_code, [401, 403])
        self.admin.patch(self.url, {'convenienceFee': 25}, format='json')
        response = auth(self.vendor).patch(reverse('vendor-event-detail', args=[self.event.pk]),
            {'description': 'Updated by vendor', 'convenienceFee': 0, 'convenience_fee': 0}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.event.refresh_from_db()
        self.assertEqual(self.event.convenience_fee, 25)
        response = auth(self.vendor).post(reverse('vendor-events'), payload(convenienceFee=0), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertIsNone(Event.objects.get(pk=response.data['event']['id']).convenience_fee)

    def test_checkout_gateway_confirmation_invoice_reports_and_refund_freeze_fee(self):
        self.admin.patch(self.url, {'convenienceFee': 25}, format='json')
        quoted = self.client.post(reverse('event-quote'), self.selection(), format='json')
        self.assertEqual((quoted.data['fee'], quoted.data['amount']), (100, 1600))
        with patch('events.payments.create_order', return_value='order_fee') as gateway:
            response = self.client.post(reverse('event-payment-order'),
                self.selection(amount=1600, fee=100), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        gateway.assert_called_once_with(1600, receipt=self.customer.phone)
        self.assertEqual(response.data['amount'], 160000)
        order = EventOrder.objects.get(pk=response.data['eventOrderId'])
        self.admin.patch(self.url, {'convenienceFee': 99}, format='json')
        settings = Settings.load()
        settings.booking_fee = 55
        settings.save()
        response = self.client.post(reverse('event-payment-verify'), {
            'eventOrderId': order.pk, 'razorpay_order_id': 'order_fee',
            'razorpay_payment_id': 'pay_fee', 'razorpay_signature': signature('order_fee', 'pay_fee'),
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        order.refresh_from_db()
        self.assertEqual((order.seats, order.fee, order.amount), (4, 100, 1600))
        record = order.as_record()
        self.assertTrue(record['invoiceNumber'])
        self.assertEqual((record['fee'], record['amount']), (100, 1600))
        from reports.admin_reports import payments_report
        sheets, _ = payments_report({'from': None, 'to': None})
        self.assertEqual(sheets[2].rows[0][8:12], [1, 1500, 100, 1600])
        from .ticket_pdf import render
        self.assertTrue(render(order, poster=False).startswith(b'%PDF'))
        from .payments import handle_event_webhook
        order.status = 'cancelled'
        order.save(update_fields=['status'])
        with patch('events.payments.refund_payment', return_value='refund_fee') as refund:
            handle_event_webhook('payment.captured', {'order_id': 'order_fee', 'id': 'pay_fee', 'amount': 160000})
        refund.assert_called_once_with('pay_fee', 1600)
        order.refresh_from_db()
        self.assertEqual((order.fee, order.amount, order.refund_amount), (100, 1600, 1600))

    def test_fee_change_before_checkout_requires_updated_total(self):
        self.admin.patch(self.url, {'convenienceFee': 25}, format='json')
        response = self.client.post(reverse('event-payment-order'),
            self.selection(amount=1580, fee=80), format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data['code'], 'AMOUNT_MISMATCH')
        self.assertFalse(EventOrder.objects.exists())

    def test_decimal_percentages_replace_legacy_fee_only_when_explicitly_set(self):
        self.admin.patch(self.url, {'convenienceFee': 25}, format='json')
        event = self.event
        event.ticket_types.filter(key='adult').update(price=100)
        self.assertEqual(quote(Event.objects.get(pk=event.pk), {'adult': 1})['fee'], 25)
        for percent in ('2.50', '5.50', '7.25', '10.75', '0.00'):
            with self.subTest(percent=percent):
                result = self.admin.patch(self.url, {'convenienceFeePercent': percent}, format='json')
                self.assertEqual(result.status_code, 200, result.data)
                self.assertEqual(result.data['event']['convenienceFeePercent'], percent)
                priced = self.client.post(reverse('event-quote'), self.selection(tickets={'adult': 1}), format='json')
                self.assertEqual(priced.status_code, 200, priced.data)
                self.assertEqual(priced.data['fee'], Decimal(percent))
                self.assertEqual(priced.data['amount'], 100 + Decimal(percent))
                self.assertNotIn('convenienceFeePercent', priced.data)
                self.assertIsNone(priced.data['feePerPerson'])
        for invalid in (-1, 100.01, '5.555', 'NaN', True, {}):
            self.assertEqual(self.admin.patch(self.url, {'convenienceFeePercent': invalid}, format='json').status_code, 400)

    def test_percentage_is_private_and_only_admin_can_modify_it(self):
        self.admin.patch(self.url, {'convenienceFeePercent': '5.50'}, format='json')
        for client in (APIClient(), auth(self.vendor), self.client):
            self.assertIn(client.patch(self.url, {'convenienceFeePercent': '99.00'}, format='json').status_code, (401, 403))
        vendor_result = auth(self.vendor).patch(reverse('vendor-event-detail', args=[self.event.pk]),
            {'description': 'Updated', 'convenienceFeePercent': '99.00', 'convenience_fee_percent': '99.00'}, format='json')
        self.assertEqual(vendor_result.status_code, 200, vendor_result.data)
        self.assertNotIn('convenienceFeePercent', vendor_result.data['event'])
        public = self.client.get(reverse('public-event-detail', args=[self.event.slug]))
        self.assertNotIn('convenienceFeePercent', public.data)
        self.event.refresh_from_db()
        self.assertEqual(self.event.convenience_fee_percent, Decimal('5.50'))

    def test_discounted_percentage_order_and_refund_preserve_paise(self):
        self.event.ticket_types.filter(key='family').update(price=101)
        result = self.admin.patch(self.url, {'convenienceFeePercent': '7.25',
            'offers': [{'type': 'price', 'ticketKey': 'family', 'sellingPrice': 98}]}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        priced = self.client.post(reverse('event-quote'), self.selection(), format='json')
        self.assertEqual(priced.status_code, 200, priced.data)
        self.assertEqual((priced.data['subtotal'], priced.data['fee'], priced.data['amount']),
                         (98, Decimal('7.11'), Decimal('105.11')))
        with patch('events.payments.create_order', return_value='order_percent') as gateway:
            response = self.client.post(reverse('event-payment-order'), self.selection(amount=105.11, fee=7.11), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['amount'], 10511)
        gateway.assert_called_once_with(Decimal('105.11'), receipt=self.customer.phone)
        order = EventOrder.objects.get(pk=response.data['eventOrderId'])
        self.admin.patch(self.url, {'convenienceFeePercent': '10.75'}, format='json')
        from .payments import handle_event_webhook
        handle_event_webhook('payment.captured', {'order_id': 'order_percent', 'id': 'pay_percent', 'amount': 10511})
        order.refresh_from_db()
        self.assertEqual((order.status, order.fee, order.amount), ('confirmed', Decimal('7.11'), Decimal('105.11')))
        from reports.admin_reports import payments_report
        from reports.workbook import build, MONEY
        from openpyxl import load_workbook
        from io import BytesIO
        sheets, _ = payments_report({'from': None, 'to': None})
        self.assertEqual(sheets[2].rows[0][9:12], [98, Decimal('7.11'), Decimal('105.11')])
        workbook = load_workbook(BytesIO(build(sheets)))
        self.assertEqual(workbook.worksheets[2]['K2'].number_format, MONEY + '.00')
        self.assertEqual(workbook.worksheets[2]['L2'].value, 105.11)
        order.status = 'cancelled'
        order.save(update_fields=['status'])
        with patch('events.payments.refund_payment', return_value='refund_percent') as refund:
            handle_event_webhook('payment.captured', {'order_id': 'order_percent', 'id': 'pay_percent', 'amount': 10511})
        refund.assert_called_once_with('pay_percent', Decimal('105.11'))
        order.refresh_from_db()
        self.assertEqual(order.refund_amount, Decimal('105.11'))

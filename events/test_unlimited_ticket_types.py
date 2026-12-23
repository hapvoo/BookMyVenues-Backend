"""Expandable ticket catalogues through both APIs and the booking lifecycle."""
from unittest.mock import patch

from django.core.cache import cache
from django.urls import reverse
from rest_framework.test import APIClient

from bookings.slots import SlotError
from .inventory import seats_remaining
from .models import Event, EventOrder
from .test_vendor_submission import payload
from .tests import (
    EventTestCase, RZP_KEYS, admin_client, auth, make_admin, make_customer,
    make_vendor, signature,
)
from .tickets import tickets_for
from .writes import parse_ticket_types


COUNTS = (1, 8, 9, 12, 20, 35, 100)


def ticket_rows(count):
    return [dict(key=f'tier-{i}', label=f'Tier {i}', price=100 + i,
                 seatsPerTicket=i % 5 + 1, maxPerOrder=4, isActive=True)
            for i in range(count)]


class UnlimitedTicketTypesTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.vendor = make_vendor()
        self.vendor_client = auth(self.vendor)
        self.admin = admin_client(make_admin())
        self.public = APIClient()
        self.customer_user = make_customer()
        self.customer = auth(self.customer_user)

    def create(self, role, rows):
        client = self.vendor_client if role == 'vendor' else self.admin
        endpoint = 'vendor-events' if role == 'vendor' else 'admin-events'
        response = client.post(reverse(endpoint), payload(ticketTypes=rows), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return Event.objects.get(pk=response.data['event']['id']), response.data['event']

    def update(self, role, event, rows):
        client = self.vendor_client if role == 'vendor' else self.admin
        endpoint = 'vendor-event-detail' if role == 'vendor' else 'admin-event'
        response = client.patch(reverse(endpoint, args=[event.pk]),
                                {'ticketTypes': rows}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['event']

    def publish(self, event):
        response = self.admin.patch(reverse('admin-event', args=[event.pk]),
                                    {'status': 'publish'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)

    def assert_rows(self, actual, expected):
        self.assertEqual(len(actual), len(expected))
        for saved, wanted in zip(actual, expected):
            for field in ('key', 'label', 'price', 'seatsPerTicket', 'maxPerOrder', 'isActive'):
                self.assertEqual(saved[field], wanted[field], (field, saved, wanted))

    def test_vendor_and_admin_create_save_retrieve_and_publish_every_type(self):
        for role in ('vendor', 'admin'):
            for count in COUNTS:
                with self.subTest(role=role, count=count):
                    rows = ticket_rows(count)
                    event, record = self.create(role, rows)
                    self.assert_rows(record['ticketTypes'], rows)
                    self.assertEqual(event.ticket_types.count(), count)
                    self.publish(event)
                    detail = self.public.get(reverse('public-event-detail', args=[event.slug]))
                    self.assertEqual(detail.status_code, 200, detail.data)
                    self.assert_rows(detail.data['ticketTypes'], rows)
                    client = self.vendor_client if role == 'vendor' else self.admin
                    listing = client.get(reverse('vendor-events' if role == 'vendor' else 'admin-events'))
                    saved = next(row for row in listing.data['events'] if row['id'] == str(event.pk))
                    self.assert_rows(saved['ticketTypes'], rows)
                    from reports.sheets import event_sheets
                    sheets = event_sheets([event], owner=self.vendor if role == 'vendor' else None)
                    self.assertEqual(len(sheets[1].rows), count)
                    self.assertEqual([row[3] for row in sheets[1].rows], [r['key'] for r in rows])

    def test_both_editors_expand_existing_catalogues_preserve_ids_and_allow_removal(self):
        for role in ('vendor', 'admin'):
            for count in COUNTS:
                with self.subTest(role=role, count=count):
                    event, _ = self.create(role, ticket_rows(1))
                    first_id = event.ticket_types.get(key='tier-0').pk
                    rows = ticket_rows(count)
                    rows[0].update(label='Renamed VIP', price=777, seatsPerTicket=3)
                    self.assert_rows(self.update(role, event, rows)['ticketTypes'], rows)
                    self.assertEqual(event.ticket_types.get(key='tier-0').pk, first_id)
                    if count > 1:
                        rows[-1]['isActive'] = False
                        self.assert_rows(self.update(role, event, rows)['ticketTypes'], rows)
                    self.publish(event)
                    detail = self.public.get(reverse('public-event-detail', args=[event.slug]))
                    self.assert_rows(detail.data['ticketTypes'], [r for r in rows if r['isActive']])
                    # An unsold type can be removed without resetting other IDs.
                    remaining = rows[:-1] if count > 1 else rows
                    self.assert_rows(self.update(role, event, remaining)['ticketTypes'], remaining)
                    self.assertEqual(event.ticket_types.count(), len(remaining))
                    self.assertEqual(event.ticket_types.get(key='tier-0').pk, first_id)

    @RZP_KEYS
    def test_late_catalogue_entries_price_pay_and_keep_historical_snapshots(self):
        for role in ('vendor', 'admin'):
            for count in COUNTS:
                with self.subTest(role=role, count=count):
                    cache.clear()  # Each matrix case has its own payment throttle window.
                    rows = ticket_rows(count)
                    event, _ = self.create(role, rows)
                    self.publish(event)
                    date = event.dates.first()
                    chosen = rows[-1]
                    selection = {'eventId': str(event.pk), 'eventDateId': date.pk,
                                 'tickets': {chosen['key']: 2}}
                    quoted = self.customer.post(reverse('event-quote'), selection, format='json')
                    self.assertEqual(quoted.status_code, 200, quoted.data)
                    self.assertEqual(quoted.data['subtotal'], chosen['price'] * 2)
                    self.assertEqual(quoted.data['totalAdmissions'], chosen['seatsPerTicket'] * 2)
                    self.assertEqual(quoted.data['items'][0]['key'], chosen['key'])
                    gateway_id = f'order_{role}_{count}'
                    with patch('events.payments.create_order', return_value=gateway_id) as gateway:
                        ordered = self.customer.post(reverse('event-payment-order'), selection, format='json')
                    self.assertEqual(ordered.status_code, 201, ordered.data)
                    gateway.assert_called_once_with(quoted.data['amount'], receipt=self.customer_user.phone)
                    self.assertEqual(ordered.data['amount'], quoted.data['amount'] * 100)
                    order = EventOrder.objects.get(pk=ordered.data['eventOrderId'])
                    snapshot = (order.items, order.subtotal, order.fee, order.seats, order.amount)
                    self.assertEqual(seats_remaining(date), date.capacity - order.seats)
                    old_id = event.ticket_types.get(key=chosen['key']).pk
                    replacement = ticket_rows(count + 1)
                    replacement[count - 1].update(label='Updated price', price=999, seatsPerTicket=1)
                    self.update(role, event, replacement)
                    self.assertEqual(event.ticket_types.get(key=chosen['key']).pk, old_id)
                    # Removing an entry referenced by a pending/paid order deactivates it.
                    self.update(role, event, [r for r in replacement if r['key'] != chosen['key']])
                    self.assertFalse(event.ticket_types.get(pk=old_id).is_active)
                    payment_id = f'pay_{role}_{count}'
                    verified = self.customer.post(reverse('event-payment-verify'), {
                        'eventOrderId': order.pk, 'razorpay_order_id': gateway_id,
                        'razorpay_payment_id': payment_id,
                        'razorpay_signature': signature(gateway_id, payment_id),
                    }, format='json')
                    self.assertEqual(verified.status_code, 200, verified.data)
                    order.refresh_from_db()
                    self.assertEqual(order.status, 'confirmed')
                    self.assertEqual((order.items, order.subtotal, order.fee, order.seats, order.amount), snapshot)
                    self.assertTrue(order.as_record()['invoiceNumber'])
                    tickets = tickets_for(order)
                    self.assertEqual(len(tickets), 2)
                    self.assertEqual(tickets[0]['typeLabel'], chosen['label'])
                    self.assertEqual(tickets[0]['seats'], chosen['seatsPerTicket'])
                    pdf = self.customer.get(reverse('my-event-order-tickets-pdf', args=[order.pk]))
                    self.assertEqual(pdf.status_code, 200)
                    self.assertEqual(pdf['Content-Type'], 'application/pdf')
                    self.assertTrue(pdf.content.startswith(b'%PDF'))
                    from reports.admin_reports import payments_report
                    sheets, _ = payments_report({'from': None, 'to': None})
                    report_row = next(row for row in sheets[2].rows if row[0] == order.pk)
                    self.assertEqual(report_row[8:12], [2, order.subtotal, order.fee, order.amount])

    def test_mixed_late_types_keep_pricing_admissions_availability_and_order_limits(self):
        rows = ticket_rows(35)
        event, _ = self.create('admin', rows)
        self.publish(event)
        date = event.dates.first()
        selected = rows[15:35]
        selection = {'eventId': str(event.pk), 'eventDateId': date.pk,
                     'tickets': {row['key']: 1 for row in selected}}
        response = self.customer.post(reverse('event-quote'), selection, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data['items']), 20)
        self.assertEqual(response.data['subtotal'], sum(r['price'] for r in selected))
        self.assertEqual(response.data['seats'], sum(r['seatsPerTicket'] for r in selected))
        self.assertEqual(response.data['amount'], response.data['subtotal'] + response.data['fee'])
        self.assertEqual(response.data['fee'], response.data['seats'] * response.data['feePerPerson'])
        selection['tickets']['tier-0'] = 1
        self.assertEqual(self.customer.post(reverse('event-quote'), selection, format='json').data['code'], 'MAX_TICKETS')
        selection['tickets'] = {'tier-34': 5}
        self.assertEqual(self.customer.post(reverse('event-quote'), selection, format='json').data['code'], 'MAX_PER_ORDER')
        selection['tickets'] = {'tier-34': 1}
        rows[-1]['isActive'] = False
        self.update('admin', event, rows)
        self.assertEqual(self.customer.post(reverse('event-quote'), selection, format='json').status_code, 400)
        rows[-1]['isActive'] = True
        self.update('admin', event, rows)
        date.capacity = 1
        date.save(update_fields=['capacity'])
        self.assertEqual(self.customer.post(reverse('event-quote'), selection, format='json').status_code, 409)

    def test_validation_still_checks_entries_after_the_old_limit(self):
        for patch_row in ({'price': -1}, {'seatsPerTicket': 0}, {'label': ''}, {'key': 'tier-0'}):
            rows = ticket_rows(35)
            rows[-1].update(patch_row)
            with self.subTest(patch=patch_row), self.assertRaises(SlotError):
                parse_ticket_types(rows)

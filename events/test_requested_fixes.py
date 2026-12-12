import datetime
import uuid
from unittest.mock import patch

from django.core.cache import cache
from django.urls import reverse
from rest_framework.test import APIClient

from adminpanel.models import Settings
from bookings.checkin import VALID, evaluate, gate_details
from bookings.slots import IST, SlotError, today_ist
from venues.geo import distance_km
from .inventory import date_is_sellable, seats_remaining
from .models import Event, EventOrder, TicketType
from .pricing import quote
from .tests import EventTestCase, RZP_KEYS, auth, make_customer, make_event, make_vendor, signature
from .test_vendor_submission import payload
from .tickets import tickets_for
from .writes import parse_ticket_types, sync_ticket_types


@RZP_KEYS
class CustomAdmissionTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.vendor = make_vendor()
        self.customer = make_customer()
        self.client = auth(self.customer)
        self.event = make_event(self.vendor, capacity=12, extra_types=[
            {'key': 'couple', 'label': 'Couple', 'price': 900, 'seats_per_ticket': 2},
            {'key': 'family', 'label': 'Family', 'price': 1500, 'seats_per_ticket': 4},
            {'key': 'squad', 'label': 'Squad', 'price': 2000, 'seats_per_ticket': 5},
        ])
        self.date = self.event.dates.first()
        settings = Settings.load()
        settings.booking_fee = 20
        settings.save()

    def selection(self, tickets):
        return {'eventId': str(self.event.pk), 'eventDateId': self.date.pk, 'tickets': tickets}

    def test_all_requested_fee_examples(self):
        for tickets, people, fee in [
            ({'adult': 1}, 1, 20), ({'couple': 1}, 2, 40),
            ({'family': 1}, 4, 80), ({'squad': 2}, 10, 200),
            ({'adult': 1, 'child': 1, 'family': 1}, 6, 120),
        ]:
            with self.subTest(tickets=tickets):
                response = self.client.post(reverse('event-quote'), self.selection(tickets), format='json')
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual((response.data['totalAdmissions'], response.data['fee']), (people, fee))

    def test_regular_venue_keeps_one_convenience_fee_for_the_whole_booking(self):
        from bookings.tests import RECORD
        from bookings.views import compute_amount
        from venues.models import Listing
        venue = Listing.objects.create(id=uuid.uuid4(), vendor=self.vendor, name='Regular hall', category='Party hall',
            record=RECORD, status=Listing.Status.LIVE)
        priced = compute_amount(venue, [(600, 840)], [])
        self.assertEqual((priced[0], priced[4]), (2420, 20))

    def test_custom_only_submission_still_requires_approval(self):
        response = auth(self.vendor).post(reverse('vendor-events'), payload(ticketTypes=[
            {'key': 'vip', 'label': 'VIP Table', 'price': 2000, 'seatsPerTicket': 5},
        ]), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        event = Event.objects.get(pk=response.data['event']['id'])
        self.assertEqual(event.status, Event.Status.PENDING)
        self.assertEqual(list(event.ticket_types.values_list('key', 'seats_per_ticket')), [('vip', 5)])

    def test_invalid_or_empty_types_are_rejected(self):
        valid = {'key': 'couple', 'label': 'Couple', 'price': 100, 'seatsPerTicket': 2}
        for rows in [[], [{**valid, 'isActive': False}], [{**valid, 'label': ''}],
                     *[[{**valid, 'seatsPerTicket': v}] for v in [0, -1, 1.5, '', None, True]],
                     *[[{**valid, 'price': v}] for v in [-1, 1.5, '', None, True]]]:
            with self.subTest(rows=rows), self.assertRaises(SlotError):
                parse_ticket_types(rows)

    def test_group_holds_use_admissions_and_reject_overselling(self):
        with patch('events.payments.create_order', return_value='order_group'):
            response = self.client.post(reverse('event-payment-order'), self.selection({'squad': 2}), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(seats_remaining(self.date), 2)
        quote_response = self.client.post(reverse('event-quote'), self.selection({'family': 1}), format='json')
        self.assertEqual(quote_response.status_code, 409)

    def test_payment_history_report_and_refund_keep_the_original_group_price(self):
        from .payments import handle_event_webhook
        from reports.admin_reports import payments_report
        with patch('events.payments.create_order', return_value='order_group') as gateway:
            response = self.client.post(reverse('event-payment-order'), self.selection({'family': 1}), format='json')
        gateway.assert_called_once_with(1580, receipt=self.customer.phone)
        order = EventOrder.objects.get(pk=response.data['eventOrderId'])
        original_items = order.items
        sync_ticket_types(self.event, parse_ticket_types([
            {'key': 'couple', 'label': 'Premium Couple', 'price': 5000, 'seatsPerTicket': 2},
        ]))
        self.assertFalse(self.event.ticket_types.get(key='family').is_active)
        settings = Settings.load()
        settings.booking_fee = 99
        settings.save()
        verified = self.client.post(reverse('event-payment-verify'), {
            'eventOrderId': order.pk, 'razorpay_order_id': 'order_group',
            'razorpay_payment_id': 'pay_group', 'razorpay_signature': signature('order_group', 'pay_group'),
        }, format='json')
        self.assertEqual(verified.status_code, 200, verified.data)
        order.refresh_from_db()
        self.assertEqual((order.items, order.seats, order.fee, order.amount), (original_items, 4, 80, 1580))
        self.assertTrue(order.as_record()['invoiceNumber'])
        self.assertEqual((tickets_for(order)[0]['typeLabel'], tickets_for(order)[0]['seats']), ('Family', 4))
        self.assertEqual(gate_details('event', order)['admits'], 4)
        sheets, _ = payments_report({'from': None, 'to': None})
        self.assertEqual(sheets[2].rows[0][8:12], [1, 1500, 80, 1580])
        # A late capture on an abandoned second order refunds its own snapshot.
        order.status = 'cancelled'
        order.save(update_fields=['status'])
        with patch('events.payments.refund_payment', return_value='refund_group') as refund:
            handle_event_webhook('payment.captured', {'order_id': 'order_group', 'id': 'pay_group', 'amount': 158000})
        refund.assert_called_once_with('pay_group', 1580)
        order.refresh_from_db()
        self.assertEqual((order.fee, order.refund_amount), (80, 1580))


class EventDiscoveryRegressionTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()

    def test_the_reported_kurnool_boundary_is_exact_for_both_lists(self):
        event = make_event(name='Map boundary', maps_link='https://www.google.com/maps?q=15.579814,77.933320')
        Event.objects.filter(pk=event.pk).update(city='Kurnool', locality='', featured=True)
        self.assertEqual(distance_km((15.831, 78.043), 15.579814, 77.933320), 30.30)
        for featured in ['', '1']:
            for radius, expected in [(30, 0), (40, 1)]:
                response = self.client.get(reverse('public-event-list'), {
                    'lat': 15.831, 'lng': 78.043, 'radius': radius, 'place': 'Kurnool', 'featured': featured,
                })
                self.assertEqual(response.data['total'], expected, response.data)
            self.assertEqual(self.client.get(reverse('public-event-list'), {'featured': featured}).data['total'], 1)

    def test_invalid_coordinates_remain_unknown_and_do_not_leak_to_other_cities(self):
        event = make_event(name='Unpinned event')
        Event.objects.filter(pk=event.pk).update(latitude=0, longitude=0)
        params = {'lat': 17.969, 'lng': 79.594, 'radius': 30, 'place': 'Warangal'}
        data = self.client.get(reverse('public-event-list'), params).data
        self.assertEqual(data['events'], [])
        self.assertEqual(data['distanceUnknown'][0]['id'], str(event.pk))
        self.assertIsNone(data['distanceUnknown'][0]['coordinates'])
        params.update(place='Hyderabad', lat=17.385, lng=78.487)
        self.assertEqual(self.client.get(reverse('public-event-list'), params).data['distanceUnknown'], [])

    def test_overnight_event_is_discoverable_and_bookable_until_its_ist_end(self):
        day = today_ist()
        event = make_event(name='Overnight', days_ahead=(0,), featured=True)
        event.start_time, event.end_time = datetime.time(18), datetime.time(1)
        event.save()
        event_date = event.dates.first()
        order = EventOrder.objects.create(event=event, event_date=event_date,
            date=day, start_time=event.start_time, end_time=event.end_time, status='confirmed')
        for clock, expected in [(datetime.time(0, 30), 1), (datetime.time(1), 0)]:
            moment = datetime.datetime.combine(day + datetime.timedelta(days=1), clock, tzinfo=IST)
            cache.clear()
            with patch('django.utils.timezone.now', return_value=moment):
                for featured in ['', '1']:
                    response = self.client.get(reverse('public-event-list'), {'featured': featured})
                    self.assertEqual(response.data['total'], expected)
                self.assertEqual(date_is_sellable(event, event_date, moment.date())[0], bool(expected))
                self.assertEqual(order.display_status, 'confirmed' if expected else 'completed')
                if expected:
                    self.assertEqual(evaluate('event', order, today=moment.date())[0], VALID)

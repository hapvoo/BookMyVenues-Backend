from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.urls import reverse
from django.test import TransactionTestCase
from django.utils import timezone

from bookings.slots import today_ist
from .models import EventOrder
from .pricing import quote
from .tickets import tickets_for
from .tests import EventTestCase, RZP_KEYS, admin_client, auth, make_admin, make_customer, make_event, make_vendor, signature


@RZP_KEYS
class EventOfferTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.vendor = make_vendor()
        self.customer = make_customer()
        self.vendor_api = auth(self.vendor)
        self.admin_api = admin_client(make_admin())
        self.customer_api = auth(self.customer)
        self.event = make_event(self.vendor, capacity=10, days_ahead=(1, 2), convenience_fee=20)
        self.vendor_url = reverse('vendor-event-detail', args=[self.event.pk])
        self.admin_url = reverse('admin-event', args=[self.event.pk])

    def configure(self, offers, *, admin=False, **extra):
        response = (self.admin_api if admin else self.vendor_api).patch(
            self.admin_url if admin else self.vendor_url, {'offers': offers, **extra}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.event.refresh_from_db()
        return response.data['event']['offers']

    def selection(self, tickets=None, date=None, **extra):
        return {'eventId': str(self.event.pk), 'eventDateId': date or self.event.dates.first().pk,
                'tickets': tickets or {'adult': 1}, **extra}

    def test_bogo_reserves_free_tickets_and_issues_zero_price_qr(self):
        self.configure([{'type': 'bogo', 'buy': 2, 'free': 2, 'ticketKey': 'adult'}])
        selection = self.selection({'adult': 4, 'child': 1})
        priced = self.customer_api.post(reverse('event-quote'), selection, format='json')
        self.assertEqual(priced.status_code, 200, priced.data)
        self.assertEqual((priced.data['subtotal'], priced.data['discountAmount'], priced.data['seats'], priced.data['fee']), (1250, 1000, 5, 100))
        with patch('events.payments.create_order', return_value='order_bogo') as gateway:
            response = self.customer_api.post(reverse('event-payment-order'), {**selection, 'amount': 1350}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        gateway.assert_called_once_with(1350, receipt=self.customer.phone)
        other = self.customer_api.post(reverse('event-quote'), self.selection({'adult': 6}), format='json')
        self.assertEqual(other.status_code, 409)
        order = EventOrder.objects.get(pk=response.data['eventOrderId'])
        self.configure([])
        result = self.customer_api.post(reverse('event-payment-verify'), {
            'eventOrderId': order.pk, 'razorpay_order_id': 'order_bogo', 'razorpay_payment_id': 'pay_bogo',
            'razorpay_signature': signature('order_bogo', 'pay_bogo'),
        }, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        order.refresh_from_db()
        tickets = tickets_for(order)
        self.assertEqual([t['price'] for t in tickets], [500, 500, 0, 0, 250])
        self.assertEqual(len({t['qr'] for t in tickets}), 5)
        self.assertEqual(order.vendor_revenue, 1250)

    def test_admin_funding_coupon_and_no_stacking(self):
        vendor_offer = self.configure([{'type': 'percent', 'percent': 10, 'source': 'platform'}])[0]
        self.assertEqual(vendor_offer['source'], 'vendor')
        admin_offers = self.configure([vendor_offer, {'type': 'percent', 'percent': 20, 'code': 'SAVE', 'automatic': False}], admin=True)
        self.assertEqual(quote(self.event, {'adult': 2})['discountAmount'], 100)
        self.assertEqual(quote(self.event, {'adult': 2}, 'save')['discountAmount'], 200)
        self.assertEqual(quote(self.event, {'adult': 2}, 'save')['offer']['source'], 'platform')
        denied = self.vendor_api.patch(self.vendor_url, {'offers': [admin_offers[1]]}, format='json')
        self.assertEqual(denied.status_code, 400)
        invalid = self.customer_api.post(reverse('event-quote'), self.selection(couponCode='wrong'), format='json')
        self.assertEqual(invalid.status_code, 400)
        with patch('events.payments.create_order', return_value='order_subsidy'):
            response = self.customer_api.post(reverse('event-payment-order'), self.selection({'adult': 2}, couponCode='save'), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        order = EventOrder.objects.get(pk=response.data['eventOrderId'])
        self.assertEqual(order.vendor_revenue, 1000)
        self.assertEqual(order.subtotal, 800)

    def test_quantity_tiers_and_invalid_overlap(self):
        self.configure([{'type': 'quantity', 'ranges': [{'min': 1, 'max': 5, 'percent': 5}, {'min': 6, 'max': 10, 'percent': 10}]}])
        self.assertEqual(quote(self.event, {'adult': 5})['discountAmount'], 125)
        self.assertEqual(quote(self.event, {'adult': 6})['discountAmount'], 300)
        invalid = self.vendor_api.patch(self.vendor_url, {'offers': [{'type': 'quantity', 'ranges': [{'min': 1, 'max': 5, 'percent': 5}, {'min': 5, 'max': 6, 'percent': 10}]}]}, format='json')
        self.assertEqual(invalid.status_code, 400)
        for offers in [[{'type': 'percent', 'percent': 101}], [{'type': 'percent', 'percent': 10}, {'type': 'percent', 'percent': 15}]]:
            self.assertEqual(self.vendor_api.patch(self.vendor_url, {'offers': offers}, format='json').status_code, 400)

    def test_amount_slabs_cover_boundaries_gaps_and_open_ended_ranges(self):
        ranges = [{'min': 500, 'max': 1000, 'discount': 100},
                  {'min': 1100, 'max': 1500, 'discount': 200},
                  {'min': 1501, 'max': None, 'discount': 300}]
        self.configure([{'type': 'amount', 'ranges': ranges}])
        for price, discount in [(499, 0), (500, 100), (1000, 100), (1001, 0), (1099, 0),
                                (1100, 200), (1500, 200), (1501, 300), (5000, 300)]:
            with self.subTest(price=price):
                self.event.ticket_types.filter(key='adult').update(price=price)
                priced = quote(self.event, {'adult': 1})
                self.assertEqual((priced['discountAmount'], priced['subtotal'], priced['fee'], priced['amount']),
                                 (discount, price - discount, 20, price - discount + 20))
        public = self.customer_api.get(reverse('public-event-detail', args=[self.event.slug])).data
        self.assertEqual(public['offers'][0]['ranges'], ranges)

    def test_amount_ranges_validate_and_have_no_slab_count_limit(self):
        valid = [{'min': i * 100, 'max': i * 100 + 99, 'discount': 50} for i in range(1, 41)]
        valid[-1]['max'] = None
        result = self.configure([{'type': 'amount', 'ranges': list(reversed(valid))}])[0]
        self.assertEqual(result['ranges'], valid)
        invalid = [[], [{'min': 100, 'max': 99, 'discount': 50}],
                   [{'min': 100, 'max': None, 'discount': 101}],
                   [{'min': 100, 'max': 200, 'discount': 1.5}],
                   [{'min': 100, 'max': 200, 'discount': 20}, {'min': 200, 'max': None, 'discount': 30}],
                   [{'min': 100, 'max': None, 'discount': 20}, {'min': 200, 'max': None, 'discount': 30}]]
        for ranges in invalid:
            with self.subTest(ranges=ranges):
                response = self.vendor_api.patch(self.vendor_url, {'offers': [{'id': result['id'], 'type': 'amount', 'ranges': ranges}]}, format='json')
                self.assertEqual(response.status_code, 400, response.data)
        self.event.refresh_from_db()
        self.assertEqual(self.event.offers[0]['ranges'], valid)

    def test_amount_offer_management_scoped_subtotal_fee_and_payment(self):
        from bookings.models import OfferAllocation
        self.event.ticket_types.filter(key='adult').update(price=1100)
        vendor_url = reverse('vendor-offer-target', args=['event', self.event.pk])
        admin_url = reverse('admin-offer-target', args=['event', self.event.pk])
        version = self.vendor_api.get(vendor_url).data['target']['version']
        response = self.vendor_api.patch(vendor_url, {'version': version, 'offers': [
            {'type': 'amount', 'ticketKey': 'adult', 'ranges': [{'min': 1100, 'max': 1200, 'discount': 150}]}
        ]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        target = self.admin_api.get(admin_url).data['target']
        offer = target['offers'][0]
        offer['ranges'][0]['discount'] = 200
        response = self.admin_api.patch(admin_url, {'version': target['version'], 'offers': [offer, {'type': 'percent', 'percent': 10}]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.admin_api.patch(self.admin_url, {'convenienceFeePercent': '5.50'}, format='json')
        selection = self.selection({'adult': 1, 'child': 1})
        priced = self.customer_api.post(reverse('event-quote'), selection, format='json').data
        self.assertEqual((priced['discountAmount'], priced['subtotal'], priced['fee'], priced['amount']),
                         (200, 1150, Decimal('63.25'), Decimal('1213.25')))
        self.assertEqual(priced['offer']['applicationIds'], [offer['id']])
        self.assertEqual(sum(i['subtotal'] for i in priced['items']), 1150)
        with patch('events.payments.create_order', return_value='order_amount_offer') as gateway:
            response = self.customer_api.post(reverse('event-payment-order'), {**selection, 'amount': '1213.25', 'fee': '63.25', 'expectedOfferIds': [offer['id']]}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        gateway.assert_called_once_with(Decimal('1213.25'), receipt=self.customer.phone)
        self.assertEqual(response.data['amount'], 121325)
        order = EventOrder.objects.get(pk=response.data['eventOrderId'])
        allocation = OfferAllocation.objects.get(event_order=order)
        self.assertEqual((allocation.discount, allocation.funding), (200, 'vendor'))
        verified = self.customer_api.post(reverse('event-payment-verify'), {'eventOrderId': order.pk,
            'razorpay_order_id': 'order_amount_offer', 'razorpay_payment_id': 'pay_amount_offer',
            'razorpay_signature': signature('order_amount_offer', 'pay_amount_offer')}, format='json')
        self.assertEqual(verified.status_code, 200, verified.data)

    def test_amount_discount_cannot_stack_without_admin_price_permission(self):
        vendor = self.configure([{'type': 'amount', 'ranges': [{'min': 800, 'max': None, 'discount': 100}]}])[0]
        offers = self.configure([vendor, {'type': 'price', 'ticketKey': 'adult', 'sellingPrice': 400}], admin=True)
        self.assertEqual(quote(self.event, {'adult': 2})['discountAmount'], 200)
        offers[1]['allowStacking'] = True
        self.configure(offers, admin=True)
        priced = quote(self.event, {'adult': 2})
        self.assertEqual((priced['discountAmount'], priced['subtotal'], len(priced['offer']['applicationIds'])), (300, 700, 2))

    def test_amount_discount_cannot_reduce_payable_below_zero(self):
        self.configure([{'type': 'amount', 'ranges': [{'min': 500, 'max': None, 'discount': 500}]}])
        self.admin_api.patch(self.admin_url, {'convenienceFeePercent': '5.50'}, format='json')
        self.event.refresh_from_db()
        priced = quote(self.event, {'adult': 1})
        self.assertEqual((priced['subtotal'], priced['fee'], priced['amount']), (0, 0, 0))
        with patch('events.payments.create_order') as gateway:
            response = self.customer_api.post(reverse('event-payment-order'), self.selection(), format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data['code'], 'FREE_CHECKOUT_UNAVAILABLE')
        gateway.assert_not_called()

    def test_early_bird_limit_cross_date_and_expired_hold(self):
        offer = self.configure([{'type': 'price', 'ticketKey': 'adult', 'sellingPrice': 400, 'ticketLimit': 2, 'redemptionLimit': 1}])[0]
        public = self.customer_api.get(reverse('public-event-detail', args=[self.event.slug])).data
        self.assertEqual(public['ticketTypes'][0]['sellingPrice'], 400)
        self.assertEqual(public['ticketTypes'][0]['savingsPercent'], 20)
        with patch('events.payments.create_order', return_value='order_early'):
            response = self.customer_api.post(reverse('event-payment-order'), self.selection({'adult': 2}), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(quote(self.event, {'adult': 1})['discountAmount'], 0)
        EventOrder.objects.filter(pk=response.data['eventOrderId']).update(created_at=timezone.now() - timedelta(days=1))
        self.assertEqual(quote(self.event, {'adult': 1})['discountAmount'], 100)
        self.configure([{**offer, 'expiresOn': (today_ist() - timedelta(days=1)).isoformat()}])
        self.assertEqual(quote(self.event, {'adult': 1})['discountAmount'], 0)

    def test_order_modes_and_category_identity(self):
        old_ids = dict(self.event.ticket_types.values_list('key', 'pk'))
        self.configure([], admin=True, ticketOrder='price_asc')
        public = self.customer_api.get(reverse('public-event-detail', args=[self.event.slug])).data
        self.assertEqual([t['key'] for t in public['ticketTypes']], ['child', 'adult'])
        self.configure([], admin=True, ticketOrder='price_desc')
        self.assertEqual([i['key'] for i in quote(self.event, {'child': 1, 'adult': 1})['items']], ['adult', 'child'])
        self.configure([], admin=True, ticketOrder='custom', ticketTypes=[{'key': 'child', 'label': 'Child', 'price': 250}, {'key': 'adult', 'label': 'Adult', 'price': 500}])
        self.assertEqual(dict(self.event.ticket_types.values_list('key', 'pk')), old_ids)
        self.assertEqual(list(self.event.ticket_types.values_list('key', flat=True)), ['child', 'adult'])
        response = auth(make_vendor('9000000002')).patch(self.vendor_url, {'offers': []}, format='json')
        self.assertIn(response.status_code, [403, 404])

    def test_repeatable_nonrepeatable_cross_category_and_open_ended(self):
        for buy, free, quantity, expected in [(1, 1, 4, 2), (2, 1, 6, 2), (2, 2, 8, 4), (5, 2, 7, 2)]:
            offer = self.configure([{'type': 'bogo', 'buy': buy, 'free': free, 'repeatable': True}])[0]
            priced = quote(self.event, {'adult': quantity})
            self.assertEqual(priced['freeTickets'], expected)
            self.assertEqual(priced['discountAmount'], expected * 500)
            self.configure([{**offer, 'repeatable': False}])
            self.assertEqual(quote(self.event, {'adult': quantity})['freeTickets'], free)
        self.configure([{'type': 'bogo', 'buy': 2, 'free': 1, 'ticketKey': 'adult', 'freeTicketKey': 'child'}])
        priced = quote(self.event, {'adult': 4, 'child': 2})
        self.assertEqual((priced['freeTickets'], priced['ticketCount'], priced['discountAmount']), (2, 6, 500))
        self.configure([{'type': 'quantity', 'ranges': [{'min': 1, 'max': 5, 'percent': 5}, {'min': 6, 'max': None, 'percent': 10}]}])
        self.assertEqual(quote(self.event, {'adult': 12})['discountAmount'], 600)

    def test_priority_and_timed_expiry_and_frozen_ticket_price(self):
        self.configure([{'type': 'percent', 'percent': 20}])
        vendor = self.event.offers[0]
        now = timezone.now()
        admin = self.configure([vendor, {'type': 'price', 'ticketKey': 'adult', 'sellingPrice': 300,
                                         'startsAt': (now - timedelta(hours=1)).isoformat(),
                                         'expiresAt': (now + timedelta(hours=1)).isoformat(), 'ticketLimit': 1}], admin=True)
        priced = quote(self.event, {'adult': 2})
        self.assertEqual(priced['items'][0]['unitPrices'], [300, 500])
        # Public price sort uses the actual active discounted selling price.
        self.configure([vendor, {**admin[1], 'sellingPrice': 100}], admin=True, ticketOrder='price_asc')
        self.assertEqual([i['key'] for i in quote(self.event, {'adult': 1, 'child': 1})['items']], ['adult', 'child'])
        self.configure([{**vendor, 'priority': 10}, admin[1]], admin=True)
        self.assertEqual(quote(self.event, {'adult': 1})['offer']['id'], vendor['id'])
        self.configure([{**vendor, 'enabled': False}, {**admin[1], 'expiresAt': (now - timedelta(minutes=1)).isoformat()}], admin=True)
        self.assertEqual(quote(self.event, {'adult': 1})['discountAmount'], 0)

    def test_gateway_rejects_zero_and_changed_offer_without_call(self):
        self.event.convenience_fee = 0
        self.event.save(update_fields=['convenience_fee'])
        self.configure([{'type': 'percent', 'percent': 100}])
        with patch('events.payments.create_order') as gateway:
            zero = self.customer_api.post(reverse('event-payment-order'), self.selection(amount=0), format='json')
            self.assertEqual(zero.status_code, 400, zero.data)
            self.assertEqual(zero.data['code'], 'FREE_CHECKOUT_UNAVAILABLE')
            gateway.assert_not_called()
        self.configure([{'type': 'percent', 'percent': 10}])
        before = quote(self.event, {'adult': 1})
        self.configure([{'type': 'percent', 'percent': 10}])
        with patch('events.payments.create_order') as gateway:
            changed = self.customer_api.post(reverse('event-payment-order'), self.selection(amount=before['amount'], expectedOfferId=before['offer']['id']), format='json')
            self.assertEqual(changed.status_code, 400, changed.data)
            gateway.assert_not_called()

    def test_late_capture_cannot_reclaim_exhausted_offer(self):
        self.configure([{'type': 'bogo', 'buy': 1, 'free': 1, 'redemptionLimit': 1}])
        with patch('events.payments.create_order', return_value='order_first_offer'):
            first = self.customer_api.post(reverse('event-payment-order'), self.selection({'adult': 2}), format='json')
        self.assertEqual(first.status_code, 201, first.data)
        EventOrder.objects.filter(pk=first.data['eventOrderId']).update(created_at=timezone.now() - timedelta(hours=2))
        with patch('events.payments.create_order', return_value='order_second_offer'):
            second = self.customer_api.post(reverse('event-payment-order'), self.selection({'adult': 2}, date=self.event.dates.last().pk), format='json')
        self.assertEqual(second.status_code, 201, second.data)
        late = self.customer_api.post(reverse('event-payment-verify'), {'eventOrderId': first.data['eventOrderId'], 'razorpay_order_id': 'order_first_offer', 'razorpay_payment_id': 'pay_late', 'razorpay_signature': signature('order_first_offer', 'pay_late')}, format='json')
        self.assertEqual(late.status_code, 409, late.data)
        self.assertEqual(EventOrder.objects.get(pk=first.data['eventOrderId']).status, 'refund_pending')

    def test_authorized_stacking_records_each_funding_and_redemption(self):
        from bookings.models import OfferAllocation
        vendor = self.configure([{'type': 'bogo', 'buy': 1, 'free': 1, 'redemptionLimit': 1}])[0]
        both = self.configure([vendor, {'type': 'price', 'ticketKey': 'adult', 'sellingPrice': 400, 'allowStacking': True, 'redemptionLimit': 1}], admin=True)
        price_id = both[1]['id']
        priced = quote(self.event, {'adult': 2})
        self.assertEqual((priced['originalSubtotal'], priced['subtotal'], priced['discountAmount'], priced['freeTickets']), (1000, 400, 600, 1))
        self.assertEqual(priced['offer']['platformDiscount'], 200)
        self.assertEqual(priced['offer']['vendorDiscount'], 400)
        self.assertEqual(priced['items'][0]['unitPrices'], [400, 0])
        with patch('events.payments.create_order', return_value='order_stack'):
            response = self.customer_api.post(reverse('event-payment-order'), self.selection({'adult': 2}, amount=440, expectedOfferIds=priced['offer']['applicationIds']), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        order = EventOrder.objects.get(pk=response.data['eventOrderId'])
        allocations = dict(OfferAllocation.objects.filter(event_order=order).values_list('funding', 'discount'))
        self.assertEqual(allocations, {'platform': 200, 'vendor': 400})
        self.assertEqual(order.vendor_revenue, 600)
        self.assertEqual(quote(self.event, {'adult': 2})['discountAmount'], 0)
        verified = self.customer_api.post(reverse('event-payment-verify'), {'eventOrderId': order.pk, 'razorpay_order_id': 'order_stack', 'razorpay_payment_id': 'pay_stack', 'razorpay_signature': signature('order_stack', 'pay_stack')}, format='json')
        self.assertEqual(verified.status_code, 200, verified.data)
        self.assertEqual(OfferAllocation.objects.filter(event_order=order).count(), 2)
        data = self.admin_api.get(reverse('admin-offer-target', args=['event', self.event.pk])).data['target']['offers']
        metrics = {o['id']: (o['redemptions'], o['totalDiscount']) for o in data}
        self.assertEqual(metrics, {vendor['id']: (1, 400), price_id: (1, 200)})

    def test_two_distinct_slashed_categories_and_vendor_cannot_authorize_stack(self):
        vendor = self.configure([{'type': 'price', 'ticketKey': 'adult', 'sellingPrice': 400, 'allowStacking': True}])[0]
        self.assertFalse(vendor['allowStacking'])
        self.configure([vendor, {'type': 'price', 'ticketKey': 'child', 'sellingPrice': 200}], admin=True)
        result = quote(self.event, {'adult': 1, 'child': 1})
        self.assertEqual(result['subtotal'], 600)
        self.assertEqual(result['offer']['platformDiscount'], 50)
        self.assertEqual(result['offer']['vendorDiscount'], 100)
        self.assertEqual(len(result['offer']['applications']), 2)
        self.configure([{**vendor, 'allowStacking': True}], admin=True)
        self.assertTrue(self.configure([{**vendor, 'allowStacking': False}])[0]['allowStacking'])
        self.assertFalse(self.configure([{**vendor, 'sellingPrice': 350}])[0]['allowStacking'])


class ConcurrentOfferRedemptionTests(TransactionTestCase):
    @RZP_KEYS
    def test_last_redemption_is_serialized_across_event_dates(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from uuid import uuid4
        from django.core.cache import cache
        from django.db import connection, connections
        from bookings.models import OfferAllocation
        from .offers import configure
        if connection.vendor != 'postgresql':
            self.skipTest('PostgreSQL row locking is required for this test.')
        cache.clear()
        vendor = make_vendor()
        event = make_event(vendor, capacity=10, days_ahead=(1, 2), convenience_fee=20)
        configure(event, {'offers': [{'type': 'bogo', 'buy': 1, 'free': 1, 'redemptionLimit': 1}]}, None, admin=False, user=vendor)
        event.save()
        customers = [make_customer('9100000011'), make_customer('9100000012')]
        dates = list(event.dates.values_list('pk', flat=True))
        barrier = Barrier(2)

        def reserve(pair):
            customer, day = pair
            try:
                client = auth(customer)
                barrier.wait(timeout=10)
                return client.post(reverse('event-payment-order'), {'eventId': str(event.pk), 'eventDateId': day, 'tickets': {'adult': 2}, 'amount': 540}, format='json').status_code
            finally:
                connections.close_all()

        with patch('events.payments.create_order', side_effect=lambda *args, **kwargs: f'order_{uuid4().hex}'):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(reserve, zip(customers, dates)))
        self.assertEqual(sorted(results), [201, 400])
        self.assertEqual(OfferAllocation.objects.filter(offer_id=event.offers[0]['id']).count(), 1)
        cache.clear()

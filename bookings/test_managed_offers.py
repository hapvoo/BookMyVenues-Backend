from datetime import timedelta

from django.urls import reverse
from django.test import TransactionTestCase
from django.utils import timezone

from events.tests import RZP_KEYS, admin_client, make_admin, make_vendor
from venues.models import Listing, VenueDraft
from venues.managed_offers import active_public
from offerings.schema import clean_record
from offerings.sync import sync_listing
from offerings.tests import package, plan, record

from .models import Booking
from .test_slot_holds import _HoldBase, KEYS, TOMORROW


@KEYS
class ManagedListingOfferTests(_HoldBase):
    def setUp(self):
        super().setUp()
        self.vendor.is_vendor = True
        self.vendor.save(update_fields=['is_vendor'])
        self.vendor_client = self.client_for(self.vendor)
        self.admin = admin_client(make_admin())
        self.url = reverse('vendor-offer-target', args=['listing', self.venue.pk])
        self.admin_url = reverse('admin-offer-target', args=['listing', self.venue.pk])

    def update(self, offers, *, admin=False, listing=None):
        target = listing or self.venue
        client = self.admin if admin else self.vendor_client
        url = reverse('admin-offer-target' if admin else 'vendor-offer-target', args=['listing', target.pk])
        target.refresh_from_db()
        response = client.patch(url, {'version': target.updated_at.isoformat(), 'offers': offers}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        target.refresh_from_db()
        return response.data['target']['offers']

    def quote(self, user, venue=None, **extra):
        return self.client_for(user).post('/api/bookings/quote', self.body(venue, **extra), format='json')

    def test_permissions_audit_and_concurrent_editor_version(self):
        other = make_vendor('9300000004')
        self.assertEqual(self.client_for(other).get(self.url).status_code, 404)
        self.assertEqual(self.client_for(self.a).get(self.url).status_code, 403)
        old_version = self.venue.updated_at.isoformat()
        vendor = self.update([{'type': 'percent', 'percent': 10, 'source': 'platform', 'createdBy': 'forged'}])[0]
        self.assertEqual(vendor['source'], 'vendor')
        self.assertEqual(vendor['createdBy'], str(self.vendor.pk))
        self.assertNotEqual(vendor['createdBy'], 'forged')
        self.assertEqual(self.vendor_client.patch(self.url, {'version': old_version, 'offers': []}, format='json').status_code, 409)
        admin = self.update([vendor, {'type': 'percent', 'percent': 20, 'automatic': False, 'code': 'SAVE20'}], admin=True)
        platform = admin[1]
        self.assertEqual(platform['source'], 'platform')
        self.assertEqual(self.vendor_client.patch(self.url, {'version': self.venue.updated_at.isoformat(), 'offers': [platform]}, format='json').status_code, 400)
        self.update([{**vendor, 'enabled': False}])
        public = self.client.get(f'/api/venues/{self.venue.pk}').data['detail']['offers']
        self.assertEqual(len(public), 1)
        for private in ('code', 'createdBy', 'modifiedBy', 'source'):
            self.assertNotIn(private, public[0])
        result = self.quote(self.a, offer={'source': 'managed', 'code': 'save20'})
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual((result.data['quote']['discount'], result.data['quote']['amount']), (120, 500))
        with self.captureOnCommitCallbacks(execute=False):
            order = self.order(self.a, offer={'source': 'managed', 'code': 'save20'}, amount=500, discountAmount=120)
            self.assertEqual(order.status_code, 201, order.data)
            payment = self.verify(self.a, order)
        self.assertEqual(payment.status_code, 200, payment.data)
        booking = Booking.objects.get(pk=order.data['bookingId'])
        self.assertEqual(booking.offer['source'], 'platform')
        from bookings.vendor_views import booking_net
        self.assertEqual(booking_net({'amount': booking.amount, 'fee': booking.fee, 'offer': booking.offer, 'discount_amount': booking.discount_amount, 'walk_in': False, 'method': booking.method}), 600)
        self.assertEqual(self.vendor_client.get(self.url).data['target']['offers'][0]['enabled'], False)
        self.assertEqual(self.admin.get(self.admin_url).data['target']['offers'][1]['redemptions'], 1)

    def test_hourly_slashed_pricing_limits_and_tampered_amount(self):
        offer = self.update([{'type': 'price', 'serviceKey': 'hourly', 'sellingPrice': 400, 'title': 'Early Bird', 'redemptionLimit': 1}])[0]
        public = active_public(self.venue)
        self.assertEqual((public[0]['originalPrice'], public[0]['sellingPrice']), (600, 400))
        quoted = self.quote(self.a, slots=['15:00 - 16:30'])
        self.assertEqual(quoted.status_code, 200, quoted.data)
        self.assertEqual(quoted.data['quote']['amount'], 620)
        self.assertEqual(quoted.data['quote']['discount'], 300)
        self.assertEqual(self.order(self.a, amount=1).status_code, 400)
        order = self.order(self.a, amount=420, discountAmount=200)
        self.assertEqual(order.status_code, 201, order.data)
        other = self.quote(self.b, slots=['17:00 - 18:00'])
        self.assertEqual(other.data['quote']['discount'], 0)
        self.assertEqual(active_public(self.venue), [])
        self.expire(order.data['bookingId'])
        self.assertEqual(self.quote(self.b, slots=['17:00 - 18:00']).data['quote']['discount'], 200)
        self.update([{**offer, 'enabled': False}])
        self.assertEqual(self.quote(self.b, slots=['17:00 - 18:00']).data['quote']['amount'], 620)
        booking = Booking.objects.get(pk=order.data['bookingId'])
        self.assertEqual((booking.amount, booking.discount_amount), (420, 200))

    def test_sports_reject_quantity_deals_and_use_percent(self):
        from .tests import PLAYZONE_RECORD
        venue = self.make_venue('Play zone', PLAYZONE_RECORD)
        url = reverse('vendor-offer-target', args=['listing', venue.pk])
        result = self.vendor_client.patch(url, {'version': venue.updated_at.isoformat(), 'offers': [{'type': 'bogo', 'buy': 1, 'free': 1}]}, format='json')
        self.assertEqual(result.status_code, 400, result.data)
        self.update([{'type': 'percent', 'percent': 10}], listing=venue)
        result = self.quote(self.a, venue, sport='Box Cricket', unit=2)
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual((result.data['quote']['rate'], result.data['quote']['discount']), (1999, 200))

    def test_resort_free_admission_consumes_guest_capacity(self):
        venue = self.make_venue('Resort', clean_record(record('resort', {'packages': [package(capacity='4')]})))
        sync_listing(venue)
        self.update([{'type': 'bogo', 'buy': 1, 'free': 1, 'serviceKey': 'pkg-family', 'ticketKey': 'adult'}], listing=venue)
        body = {'kind': 'resort', 'venueId': str(venue.pk), 'packageId': 'pkg-family', 'date': TOMORROW, 'slot': '09:00-13:00', 'adults': 4, 'children': 0}
        result = self.client_for(self.a).post('/api/offerings/quote', body, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual((result.data['discountAmount'], result.data['lines'][0]['freeQty'], result.data['amount']), (1600, 2, 1620))
        from unittest.mock import patch
        with patch('offerings.views.create_order', return_value='resort_offer'):
            order = self.client_for(self.a).post('/api/offerings/order', {**body, 'amount': 1620}, format='json')
        self.assertEqual(order.status_code, 201, order.data)
        unavailable = self.client_for(self.b).post('/api/offerings/quote', {**body, 'adults': 2}, format='json')
        self.assertEqual(unavailable.status_code, 409, unavailable.data)

    def test_registration_and_membership_offer(self):
        draft = VenueDraft.objects.create(vendor=self.vendor)
        body = {'id': str(draft.pk), **record('fitness', {'plans': [plan()]}, offers=[{'type': 'percent', 'percent': 10, 'serviceKey': 'p-month'}])}
        created = self.vendor_client.post('/api/vendors/me/listings', body, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        Listing.objects.filter(pk=draft.pk).update(status='live')
        result = self.client_for(self.a).post('/api/offerings/quote', {'kind': 'fitness', 'venueId': str(draft.pk), 'planId': 'p-month'}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual((result.data['discountAmount'], result.data['amount']), (150, 1870))

    def test_hourly_stack_and_partial_platform_subsidy(self):
        from .models import OfferAllocation
        vendor = self.update([{'type': 'percent', 'percent': 10, 'redemptionLimit': 1}])[0]
        offers = self.update([vendor, {'type': 'price', 'sellingPrice': 400, 'serviceKey': 'hourly', 'allowStacking': True, 'redemptionLimit': 1}], admin=True)
        quoted = self.quote(self.a).data['quote']
        self.assertEqual((quoted['amount'], quoted['discount']), (380, 240))
        self.assertEqual(quoted['offer']['platformDiscount'], 200)
        created = self.order(self.a, amount=380, discountAmount=240, expectedOfferIds=quoted['offer']['applicationIds'])
        self.assertEqual(created.status_code, 201, created.data)
        booking = Booking.objects.get(pk=created.data['bookingId'])
        self.assertEqual(dict(OfferAllocation.objects.filter(booking=booking).values_list('funding', 'discount')), {'platform': 200, 'vendor': 40})
        self.assertEqual(self.quote(self.b, slots=['17:00 - 18:00']).data['quote']['discount'], 0)
        paid = self.verify(self.a, created)
        self.assertEqual(paid.status_code, 200, paid.data)
        from .vendor_views import booking_net
        self.assertEqual(booking_net({'amount': booking.amount, 'fee': booking.fee, 'offer': booking.offer, 'discount_amount': booking.discount_amount}), 560)
        metrics = self.admin.get(self.admin_url).data['target']['offers']
        self.assertEqual({o['id']: o['totalDiscount'] for o in metrics}, {vendor['id']: 40, offers[1]['id']: 200})


    def test_managed_registration_republish_keeps_issued_id(self):
        draft = VenueDraft.objects.create(vendor=self.vendor)
        from .tests import RECORD
        offer = {'type': 'percent', 'percent': 10, 'title': 'Save', 'redemptionLimit': 1, 'automatic': True}
        payload = {**RECORD, 'id': str(draft.pk), 'detail': {**RECORD['detail'], 'offers': [offer]}}
        created = self.vendor_client.post('/api/vendors/me/listings', payload, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        listing = Listing.objects.get(pk=draft.pk)
        identifier = listing.managed_offers[0]['id']
        draft.refresh_from_db()
        self.assertEqual(draft.data['details']['offers'][0]['id'], identifier)
        # A pre-managed copy of the same draft can still be republished
        # without silently resetting its stable offer identity.
        edited = self.vendor_client.post('/api/vendors/me/listings', {**payload, 'name': 'Renamed venue'}, format='json')
        self.assertEqual(edited.status_code, 201, edited.data)
        listing.refresh_from_db()
        self.assertEqual(listing.managed_offers[0]['id'], identifier)
        invalid = self.client_for(self.a).post('/api/bookings/quote', self.body(venueId='invalid-id'), format='json')
        self.assertEqual(invalid.status_code, 404)


class ConcurrentVenueOfferTests(TransactionTestCase):
    @KEYS
    def test_last_redemption_is_serialized_across_courts(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from uuid import uuid4
        from django.core.cache import cache
        from django.db import connection, connections
        from unittest.mock import patch
        from rest_framework.test import APIClient
        from accounts.models import User
        from venues.managed_offers import configure
        from .models import OfferAllocation
        from .tests import RECORD
        if connection.vendor != 'postgresql':
            self.skipTest('PostgreSQL row locking is required for this test.')
        cache.clear()
        vendor = User.objects.create_user(phone='9330000001', name='Vendor', role=User.Role.VENDOR)
        parent = Listing.objects.create(pk=uuid4(), vendor=vendor, slug='offer-courts', name='Courts', category='Play zone', record=RECORD)
        children = [Listing.objects.create(pk=uuid4(), vendor=vendor, slug=f'offer-court-{i}', name=f'Court {i}', category='Play zone', record={**RECORD, 'detail': {**RECORD['detail'], 'unitOf': str(parent.pk)}}) for i in (1, 2)]
        configure(parent, [{'type': 'percent', 'percent': 10, 'redemptionLimit': 1}], admin=False, user=vendor)
        parent.save()
        customers = [User.objects.create_user(phone=f'933000000{i}', name=f'Customer {i}') for i in (2, 3)]
        barrier = Barrier(2)
        def reserve(pair):
            customer, listing = pair
            try:
                client = APIClient()
                client.force_authenticate(customer)
                barrier.wait(timeout=10)
                return client.post('/api/payments/order', {'venueId': str(listing.pk), 'date': TOMORROW, 'slots': ['15:00 - 16:00'], 'amount': 560}, format='json').status_code
            finally:
                connections.close_all()
        with patch('bookings.payments.create_order', side_effect=lambda *args, **kwargs: f'order_{uuid4().hex}'):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(reserve, zip(customers, children)))
        self.assertEqual(sorted(results), [201, 400])
        self.assertEqual(OfferAllocation.objects.filter(offer_id=parent.managed_offers[0]['id']).count(), 1)
        cache.clear()

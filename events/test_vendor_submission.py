"""
Vendors submit events; a super admin approves them; only approved events are
public and bookable — enforced by the API, not by hidden buttons.
"""
import datetime
import uuid
from unittest.mock import patch

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from rest_framework.test import APIClient

from bookings.slots import today_ist
from venues.models import CustomSubCategory, Listing

from .models import Event, EventOrder
from .tests import (
    EventTestCase,
    RZP_KEYS,
    admin_client,
    auth,
    make_admin,
    make_customer,
    make_event,
    make_vendor,
    signature,
)

PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 64


def payload(**over):
    body = {
        'name': 'Vendor Garba Night',
        'category': 'Dandiya',
        'description': 'Live dhol, garba till late.',
        'startTime': '18:00',
        'endTime': '22:00',
        'venueName': 'Railway Grounds',
        'locality': 'Kazipet',
        'city': 'Warangal',
        'posterUrl': 'https://cdn.example.com/garba.jpg',
        'dates': [{'date': (today_ist() + datetime.timedelta(days=3)).isoformat(), 'capacity': 150}],
        'ticketTypes': [
            {'key': 'adult', 'label': 'Adult', 'price': 400},
            {'key': 'child', 'label': 'Child', 'price': 200},
        ],
    }
    body.update(over)
    return body


class VendorSubmissionTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.vendor = make_vendor('9000000401', 'Garba Vendor')
        self.other = make_vendor('9000000402', 'Other Vendor')
        self.customer = make_customer('9100000401')
        self.client_v = auth(self.vendor)

    def submit(self, **over):
        return self.client_v.post(reverse('vendor-events'), payload(**over), format='json')

    def test_a_vendor_submits_an_event_and_it_awaits_approval(self):
        r = self.submit()
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['event']['status'], 'pending')
        self.assertTrue(r.data['event']['canEdit'])
        event = Event.objects.get(pk=r.data['event']['id'])
        self.assertEqual((event.vendor, event.created_by, event.status),
                         (self.vendor, self.vendor, Event.Status.PENDING))
        self.assertEqual(event.ticket_types.count(), 2)
        listing = self.client_v.get(reverse('vendor-events')).data
        self.assertTrue(listing['canCreate'])
        self.assertIn(str(event.pk), [e['id'] for e in listing['events']])

    def test_ticket_descriptions_round_trip_through_vendor_admin_and_public(self):
        description = 'Ages 18+\n• Entry for one person\n- Includes refreshments'
        rows = payload()['ticketTypes']
        rows[0]['description'] = description
        response = self.submit(ticketTypes=rows)
        self.assertEqual(response.status_code, 201, response.data)
        event = Event.objects.get(pk=response.data['event']['id'])
        self.assertEqual(response.data['event']['ticketTypes'][0]['description'], description)
        self.assertEqual(response.data['event']['ticketTypes'][1]['description'], '')
        vendor_url = reverse('vendor-event-detail', args=[event.pk])
        # Old clients can still replace ticket prices without erasing descriptions.
        result = self.client_v.patch(vendor_url, {'ticketTypes': payload()['ticketTypes']}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['event']['ticketTypes'][0]['description'], description)
        rows[0]['description'] = 'Vendor edit\r\n• Includes entry'
        result = self.client_v.patch(vendor_url, {'ticketTypes': rows}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['event']['ticketTypes'][0]['description'], 'Vendor edit\n• Includes entry')
        admin = admin_client(make_admin())
        rows[0]['description'] = 'Admin edit\n• Conditions apply'
        admin_url = reverse('admin-event', args=[event.pk])
        result = admin.patch(admin_url, {'ticketTypes': rows, 'status': 'publish'}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        public = self.client.get(reverse('public-event-detail', args=[event.slug]))
        self.assertEqual(public.status_code, 200, public.data)
        self.assertEqual(public.data['ticketTypes'][0]['description'], rows[0]['description'])
        rows[0]['description'] = 'x' * 3001
        self.assertEqual(admin.patch(admin_url, {'ticketTypes': rows}, format='json').status_code, 400)
        rows[0]['description'] = ''
        result = admin.patch(admin_url, {'ticketTypes': rows}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['event']['ticketTypes'][0]['description'], '')

    def test_custom_category_has_its_own_approval_and_public_filter(self):
        result = self.submit(category='Others', customCategory='  Open   Mic ')
        self.assertEqual(result.status_code, 201, result.data)
        event = Event.objects.get(pk=result.data['event']['id'])
        row = event.custom_category
        self.assertEqual((row.category, row.name, row.status), ('Events', 'Open Mic', 'pending'))
        self.assertEqual(result.data['event']['categoryStatus'], 'pending')
        admin = admin_client(make_admin())
        url = reverse('admin-event', args=[event.pk])
        self.assertEqual(admin.patch(url, {'status': 'publish'}, format='json').status_code, 200)

        public = APIClient()
        detail_url = reverse('public-event-detail', args=[event.slug])
        list_url = reverse('public-event-list')
        self.assertEqual(public.get(detail_url).data['category'], 'Other')
        self.assertEqual(public.get(list_url, {'q': 'Open Mic'}).data['total'], 0)
        self.assertNotIn('Open Mic', public.get('/api/config').data['eventCategories'])
        self.assertEqual(public.get('/api/subcategories').data['categories'], {})
        requests = admin.get('/api/admin/subcategories', {'category': 'Events', 'status': 'pending'})
        self.assertEqual(requests.data['subCategories'][0]['id'], row.id)

        self.assertEqual(admin.patch(f'/api/admin/subcategories/{row.id}', {'status': 'approved'},
                                     format='json').status_code, 200)
        cache.clear()
        self.assertEqual(public.get(detail_url).data['category'], 'Open Mic')
        self.assertIn('Open Mic', public.get('/api/config').data['eventCategories'])
        self.assertEqual(public.get(list_url, {'category': 'Open Mic'}).data['total'], 1)
        selected = self.submit(name='Another showcase', category='Open Mic')
        self.assertEqual(selected.status_code, 201, selected.data)
        self.assertEqual(Event.objects.get(pk=selected.data['event']['id']).custom_category_id, row.id)

    def test_others_rejects_blank_invalid_builtin_and_existing_names(self):
        self.assertEqual(self.submit(category='Others', customCategory='Open Mic').status_code, 201)
        for name in ('', '1234', '<Mic>', 'DJ-Night', 'navratri', 'OPEN-MIC'):
            with self.subTest(name=name):
                invalid = self.submit(category='Others', customCategory=name)
                self.assertEqual(invalid.status_code, 400, invalid.data)
                self.assertEqual(invalid.data['code'], 'EVENT_CATEGORY_INVALID')
        self.assertEqual(CustomSubCategory.objects.count(), 1)
        self.assertEqual(Event.objects.count(), 1)

    def test_an_admin_creates_and_edits_an_approved_custom_category(self):
        admin = admin_client(make_admin())
        result = admin.post(reverse('admin-events'), payload(
            category='Others', customCategory='Poetry Showcase', status='publish',
        ), format='json')
        self.assertEqual(result.status_code, 201, result.data)
        row = result.data['event']
        self.assertEqual((row['category'], row['categoryStatus']), ('Poetry Showcase', 'approved'))
        url = reverse('admin-event', args=[row['id']])
        result = admin.patch(url, {'category': 'Others', 'customCategory': 'Film Showcase'}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['event']['category'], 'Film Showcase')
        self.assertTrue(CustomSubCategory.objects.get(name='Film Showcase').created_by_admin)
        result = admin.patch(url, {'category': 'Concert'}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertIsNone(Event.objects.get(pk=row['id']).custom_category_id)

    def test_the_body_cannot_choose_owner_status_promotion_or_organiser(self):
        r = self.submit(status='live', publish=True, featured=True, vendor=self.other.id,
                        vendorId=self.other.id, organizerName='Someone Else',
                        organizerPhone='9999999999', reviewNotes='approved!')
        event = Event.objects.get(pk=r.data['event']['id'])
        self.assertEqual(event.vendor, self.vendor)
        self.assertEqual(event.status, Event.Status.PENDING)
        self.assertFalse(event.featured)
        self.assertEqual((event.organizer_name, event.organizer_phone, event.review_notes), ('', '', ''))
        self.assertEqual(event.organizer, 'Garba Vendor')        # the account's own name

    def test_unauthenticated_and_customer_cannot_submit(self):
        self.assertEqual(APIClient().post(reverse('vendor-events'), payload(), format='json').status_code, 401)
        self.assertEqual(auth(self.customer).post(reverse('vendor-events'), payload(), format='json').status_code, 403)
        self.assertEqual(Event.objects.count(), 0)

    def test_a_vendor_can_only_link_their_own_venue(self):
        foreign = Listing.objects.create(id=uuid.uuid4(), vendor=self.other, slug='other-hall',
                                         record={'name': 'Other Hall'}, name='Other Hall')
        r = self.submit(venueId=str(foreign.id))
        self.assertEqual(r.status_code, 400)
        self.assertIn('your own venues', r.data['message'])

    def test_unsafe_image_urls_are_refused(self):
        self.assertEqual(self.submit(posterUrl='javascript:alert(1)').status_code, 400)
        self.assertEqual(self.submit(gallery=['data:image/png;base64,AAAA']).status_code, 400)

    def test_validation_matches_the_admin_rules(self):
        self.assertEqual(self.submit(name='').status_code, 400)
        past = (today_ist() - datetime.timedelta(days=1)).isoformat()
        self.assertEqual(self.submit(dates=[{'date': past, 'capacity': 10}]).status_code, 400)
        self.assertEqual(self.submit(ticketTypes=[{'key': 'adult', 'price': 100}]).status_code, 400)


class PendingAndRejectedAreNeverPublicTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.vendor = make_vendor('9000000403', 'V')
        self.customer = make_customer('9100000403')
        r = auth(self.vendor).post(reverse('vendor-events'), payload(), format='json')
        self.event = Event.objects.get(pk=r.data['event']['id'])

    def assert_hidden_and_unbookable(self):
        public = APIClient()
        listed = [e['id'] for e in public.get('/api/events', {'limit': 50}).data['events']]
        self.assertNotIn(str(self.event.pk), listed)
        searched = [e['id'] for e in public.get('/api/events', {'q': 'Garba'}).data['events']]
        self.assertNotIn(str(self.event.pk), searched)
        self.assertEqual(public.get(f'/api/events/{self.event.slug}').status_code, 404)
        self.assertEqual(public.get(f'/api/events/{self.event.pk}').status_code, 404)
        date = self.event.dates.first()
        self.assertEqual(public.get(f'/api/events/{self.event.pk}/availability',
                                    {'date': date.date.isoformat()}).status_code, 404)
        with patch('events.payments.create_order', return_value='order_never') as gateway:
            r = auth(self.customer).post(reverse('event-payment-order'), {
                'eventId': str(self.event.pk), 'eventDateId': date.id, 'tickets': {'adult': 1},
            }, format='json')
            gateway.assert_not_called()
        self.assertGreaterEqual(r.status_code, 400)
        self.assertEqual(EventOrder.objects.filter(event=self.event).count(), 0)

    def test_pending_event_is_hidden_and_cannot_be_booked(self):
        self.assert_hidden_and_unbookable()

    def test_rejected_event_is_hidden_and_cannot_be_booked(self):
        Event.objects.filter(pk=self.event.pk).update(status=Event.Status.REJECTED)
        self.assert_hidden_and_unbookable()


class ApprovalTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.vendor = make_vendor('9000000404', 'Approval Vendor')
        self.customer = make_customer('9100000404')
        self.admin = make_admin()
        self.admin_c = admin_client(self.admin)
        r = auth(self.vendor).post(reverse('vendor-events'), payload(), format='json')
        self.event_id = r.data['event']['id']

    def patch_admin(self, body, client=None):
        return (client or self.admin_c).patch(f'/api/admin/events/{self.event_id}', body, format='json')

    def test_admin_sees_the_submission_with_its_vendor(self):
        rows = self.admin_c.get('/api/admin/events').data['events']
        row = next(e for e in rows if e['id'] == self.event_id)
        self.assertEqual((row['status'], row['managedBy'], row['vendor'], row['vendorPhone']),
                         ('pending', 'vendor', 'Approval Vendor', '9000000404'))

    @RZP_KEYS
    def test_admin_approves_then_customers_can_buy_tickets(self):
        # Super Admin's Approve button sends the same action as Publish.
        r = self.patch_admin({'status': 'publish'})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['event']['status'], 'live')
        listed = [e['id'] for e in APIClient().get('/api/events').data['events']]
        self.assertIn(self.event_id, listed)
        event = Event.objects.get(pk=self.event_id)
        self.assertEqual(APIClient().get(f'/api/events/{event.slug}').status_code, 200)
        self.assertTrue(APIClient().get(f'/api/seo/event/{event.slug}').json()['indexable'])
        customer = auth(self.customer)
        with patch('events.payments.create_order', return_value='order_ok1'):
            r = customer.post(reverse('event-payment-order'), {
                'eventId': self.event_id, 'eventDateId': event.dates.first().id, 'tickets': {'adult': 2},
            }, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        order = EventOrder.objects.get(pk=r.data['eventOrderId'])
        self.assertEqual(order.status, 'payment_pending')
        r = customer.post(reverse('event-payment-verify'), {
            'eventOrderId': str(order.pk),
            'razorpay_order_id': 'order_ok1',
            'razorpay_payment_id': 'pay_vendor_event',
            'razorpay_signature': signature('order_ok1', 'pay_vendor_event'),
        }, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        order.refresh_from_db()
        self.assertEqual(order.status, 'confirmed')
        orders = auth(self.vendor).get(reverse('vendor-event-orders', args=[self.event_id]))
        self.assertEqual(orders.status_code, 200, orders.data)
        self.assertEqual(orders.data['total'], 1)

    def test_confirmed_vendor_location_survives_review_and_admin_edits(self):
        first = 'https://www.google.com/maps/search/?api=1&query=17.975,79.545'
        update = auth(self.vendor).patch(reverse('vendor-event-detail', args=[self.event_id]), {
            'mapsLink': first, 'address': 'Station Road, Kazipet', 'city': 'Warangal',
        }, format='json')
        self.assertEqual(update.status_code, 200, update.data)
        self.assertEqual(update.data['event']['coordinates'], {'lat': 17.975, 'lng': 79.545})

        review = self.admin_c.get(reverse('admin-event', args=[self.event_id]))
        self.assertEqual(review.data['event']['coordinates'], {'lat': 17.975, 'lng': 79.545})
        self.assertEqual(review.data['event']['address'], 'Station Road, Kazipet')
        second = 'https://www.google.com/maps/search/?api=1&query=17.966,79.599'
        publish = self.patch_admin({'mapsLink': second, 'address': 'Fort Road, Warangal', 'status': 'publish'})
        self.assertEqual(publish.status_code, 200, publish.data)

        slug = publish.data['event']['slug']
        response = APIClient().get(f'/api/events/{slug}')
        self.assertEqual(response.status_code, 200, response.data)
        public = response.data
        self.assertEqual(public['mapsLink'], second)
        self.assertEqual(public['coordinates'], {'lat': 17.966, 'lng': 79.599})
        self.assertIn('Fort Road', public['address'])
        self.assertTrue(APIClient().get(f'/api/seo/event/{slug}').json()['indexable'])

    def test_rejection_needs_a_reason_the_vendor_then_sees(self):
        self.assertEqual(self.patch_admin({'status': 'rejected'}).status_code, 400)
        r = self.patch_admin({'status': 'rejected', 'reviewNotes': 'Poster is blurry — please re-upload.'})
        self.assertEqual(r.status_code, 200)
        mine = auth(self.vendor).get(reverse('vendor-event-detail', args=[self.event_id])).data['event']
        self.assertEqual((mine['status'], mine['reviewNotes']), ('rejected', 'Poster is blurry — please re-upload.'))
        # Fixing and resubmitting puts it back in the queue and clears the note.
        r = auth(self.vendor).patch(reverse('vendor-event-detail', args=[self.event_id]),
                                    {'posterUrl': 'https://cdn.example.com/sharp.jpg'}, format='json')
        self.assertEqual((r.data['event']['status'], r.data['event']['reviewNotes']), ('pending', ''))

    def test_only_an_admin_can_approve(self):
        vendor_jwt = auth(self.vendor)
        self.assertEqual(self.patch_admin({'status': 'approved'}, client=vendor_jwt).status_code, 403)
        self.assertEqual(self.patch_admin({'status': 'approved'}, client=APIClient()).status_code, 403)
        session = APIClient()
        session.force_login(self.vendor)
        self.assertEqual(self.patch_admin({'status': 'approved'}, client=session).status_code, 403)
        # …and the vendor endpoint ignores any status the vendor sends.
        r = vendor_jwt.patch(reverse('vendor-event-detail', args=[self.event_id]), {'status': 'live'}, format='json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Event.objects.get(pk=self.event_id).status, Event.Status.PENDING)

    def test_editing_an_approved_event_refreshes_public_data_and_keeps_tickets(self):
        from adminpanel.models import AuditEntry
        from .notifications import _venue_text

        self.patch_admin({'status': 'approved', 'featured': True})
        event = Event.objects.get(pk=self.event_id)
        event_date = event.dates.first()
        order = EventOrder.objects.create(
            event=event, event_date=event_date, date=event_date.date, status='confirmed',
            event_name=event.name, start_time=event.start_time, location=event.full_address,
            items=[{'key': 'adult', 'label': 'Adult', 'price': 400, 'qty': 1}],
            seats=1, ticket_count=1, subtotal=400, fee=20, amount=420,
        )
        original_ticket = order.as_record()
        public = APIClient()
        self.assertEqual(public.get('/api/events').data['events'][0]['name'], event.name)
        self.assertEqual(public.get('/api/events?featured=1').data['events'][0]['name'], event.name)

        r = auth(self.vendor).patch(reverse('vendor-event-detail', args=[self.event_id]),
                                    {'name': 'Renamed Garba', 'startTime': '19:30', 'venueName': 'Town Hall',
                                     'posterUrl': 'https://cdn.example.com/new-poster.jpg', 'ticketTypes': [
                                        {'key': 'adult', 'label': 'Adult', 'price': 1},
                                        {'key': 'child', 'label': 'Child', 'price': 1}]}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertFalse(r.data['resubmitted'])
        slug = event.slug
        event.refresh_from_db()
        self.assertEqual((event.status, event.featured, event.slug), (Event.Status.LIVE, True, slug))
        self.assertEqual(event.ticket_types.get(key='adult').price, 1)
        self.assertEqual(public.get('/api/events').data['events'][0]['name'], 'Renamed Garba')
        self.assertEqual(public.get('/api/events?featured=1').data['events'][0]['name'], 'Renamed Garba')
        seo = public.get(f'/api/seo/event/{slug}').json()
        self.assertTrue(seo['indexable'])
        self.assertEqual(seo['event']['name'], 'Renamed Garba')
        self.assertEqual(seo['event']['startTime'], '19:30')
        quote = auth(self.customer).post('/api/events/quote', {
            'eventId': self.event_id, 'eventDateId': event_date.pk, 'tickets': {'adult': 1},
        }, format='json')
        self.assertEqual(quote.status_code, 200, quote.data)
        self.assertEqual(quote.data['subtotal'], 1)
        order.refresh_from_db()
        self.assertEqual(order.as_record(), original_ticket)
        self.assertEqual(_venue_text(order), original_ticket['address'])
        self.assertTrue(AuditEntry.objects.filter(action='Vendor edited event', target_id=self.event_id).exists())

    def test_editing_an_unpublished_event_keeps_it_hidden(self):
        self.patch_admin({'status': 'approved'})
        self.assertEqual(APIClient().get('/api/events').data['events'][0]['id'], self.event_id)
        self.patch_admin({'status': 'unpublish', 'reviewNotes': 'Temporarily hidden'})
        response = auth(self.vendor).patch(reverse('vendor-event-detail', args=[self.event_id]),
                                          {'name': 'Changed', 'status': 'live'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['event']['status'], 'paused')
        self.assertEqual(response.data['event']['reviewNotes'], 'Temporarily hidden')
        self.assertEqual(APIClient().get('/api/events').data['events'], [])

    def test_admin_still_creates_events_directly(self):
        r = self.admin_c.post('/api/admin/events', {**payload(name='Admin Night'), 'status': 'publish'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual((r.data['event']['status'], r.data['event']['managedBy']), ('live', 'admin'))


class OwnershipAndTicketHolderTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.vendor = make_vendor('9000000405', 'Owner V')
        self.other = make_vendor('9000000406', 'Other V')
        self.event = make_event(self.vendor, name='Owned Night', capacity=50)

    def detail(self, client, event=None):
        return reverse('vendor-event-detail', args=[(event or self.event).pk])

    def test_another_vendor_cannot_edit_or_delete(self):
        other = auth(self.other)
        self.assertEqual(other.patch(self.detail(other), {'name': 'Hijack'}, format='json').status_code, 404)
        self.assertEqual(other.delete(self.detail(other)).status_code, 404)

    def test_admin_event_at_my_venue_is_read_only_for_me(self):
        venue = Listing.objects.create(id=uuid.uuid4(), vendor=self.vendor, slug='my-hall',
                                       record={'name': 'My Hall'}, name='My Hall')
        hosted = make_event(None, name='Admin Hosted', listing=venue)
        client = auth(self.vendor)
        self.assertFalse(next(e for e in client.get(reverse('vendor-events')).data['events']
                              if e['id'] == str(hosted.pk))['canEdit'])
        r = client.patch(self.detail(client, hosted), {'name': 'Mine now'}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (403, 'NOT_OWNER'))

    def sell(self, qty=5):
        date = self.event.dates.first()
        return EventOrder.objects.create(event=self.event, event_date=date, date=date.date,
                                         status='confirmed', seats=qty, ticket_count=qty,
                                         amount=100, razorpay_payment_id='pay_x')

    def test_sold_dates_cannot_be_shrunk_below_sales(self):
        self.sell(5)
        date = self.event.dates.first()
        r = auth(self.vendor).patch(self.detail(None), {'dates': [
            {'date': date.date.isoformat(), 'capacity': 3}]}, format='json')
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.event.dates.first().capacity, 50)

    def test_withdraw_only_without_sales(self):
        client = auth(self.vendor)
        self.sell(1)
        r = client.delete(self.detail(client))
        self.assertEqual((r.status_code, r.data['code']), (409, 'HAS_SALES'))
        unsold = make_event(self.vendor, name='Unsold Night')
        self.assertEqual(client.delete(self.detail(client, unsold)).status_code, 200)
        self.assertEqual(Event.objects.get(pk=unsold.pk).status, Event.Status.DELETED)

    def test_image_upload_checks_the_file_and_returns_a_url(self):
        client = auth(self.vendor)
        with patch('events.vendor_views.upload_photo', return_value='https://cdn.example.com/x.png') as store:
            r = client.post(reverse('vendor-event-images'),
                            {'file': SimpleUploadedFile('p.png', PNG, content_type='image/png')},
                            format='multipart')
            self.assertEqual((r.status_code, r.data['url']), (201, 'https://cdn.example.com/x.png'))
            fake = SimpleUploadedFile('p.png', b'not an image at all', content_type='image/png')
            self.assertEqual(client.post(reverse('vendor-event-images'), {'file': fake},
                                         format='multipart').status_code, 400)
            self.assertEqual(store.call_count, 1)
        other = auth(self.other)
        r = other.post(reverse('vendor-event-poster', args=[self.event.pk]),
                       {'file': SimpleUploadedFile('p.png', PNG, content_type='image/png')}, format='multipart')
        self.assertEqual(r.status_code, 404)

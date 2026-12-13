import datetime

from django.urls import reverse
from rest_framework.test import APIClient

from venues.geo import EARTH_RADIUS_KM, rank_by_distance
from venues.models import Listing
from venues.test_geo import make_listing, place_link
from .models import Event
from .tests import EventTestCase, admin_client, make_admin, make_event, make_vendor

# Synthetic test points only; application code has no location defaults.
ORIGIN = (18.0, 79.5)


def north(km):
    import math
    return (ORIGIN[0] + math.degrees(km / EARTH_RADIUS_KM), ORIGIN[1])


class AutomaticDiscoveryRulesTests(EventTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.vendor = make_vendor()
        self.admin = admin_client(make_admin())

    def venues(self, **params):
        response = self.client.get('/api/venues', params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def events(self, **params):
        response = self.client.get('/api/events', params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def test_no_location_returns_all_districts_and_categories_including_unpinned(self):
        expected = []
        for index, category in enumerate(['Party hall', 'Private theatre', 'Play zone', 'Playstation', 'Resort', 'Gym']):
            venue = make_listing(self.vendor, f'District {index} venue', place_link(*north(index * 150)), category=category)
            expected.append(str(venue.pk))
        unpinned = make_listing(self.vendor, 'Unpinned venue')
        expected.append(str(unpinned.pk))
        make_listing(self.vendor, 'Unapproved venue', status=Listing.Status.PENDING)
        data = self.venues(limit=50)
        self.assertCountEqual([row['id'] for row in data['venues']], expected)
        self.assertTrue(all('distanceKm' not in row for row in data['venues']))
        for index, km in enumerate([5, 80, 700]):
            make_event(name=f'District {index} event', maps_link=place_link(*north(km)), featured=True)
        make_event(name='Unpinned featured event', featured=True)
        make_event(name='Draft featured event', status=Event.Status.DRAFT, featured=True)
        self.assertEqual(self.events(featured=1)['total'], 4)
        response = self.client.get('/api/homepage')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data['topEvents']), 4)

    def test_venue_50km_and_event_100km_boundaries_ignore_district_names(self):
        for km in [49.999, 5, 50.001, 99.999, 100.001]:
            make_listing(self.vendor, f'Venue at {km}', place_link(*north(km)))
            event = make_event(name=f'Event at {km}', maps_link=place_link(*north(km)), featured=True)
            Event.objects.filter(pk=event.pk).update(city='Different district')
        query = {'lat': ORIGIN[0], 'lng': ORIGIN[1], 'sort': 'distance'}
        venues = self.venues(**query, radius=50)['venues']
        self.assertEqual([row['name'] for row in venues], ['Venue at 5', 'Venue at 49.999'])
        for featured in ['', '1']:
            rows = self.events(**query, radius=100, featured=featured)['events']
            self.assertEqual([row['name'] for row in rows],
                ['Event at 5', 'Event at 49.999', 'Event at 50.001', 'Event at 99.999'])
        changed = self.venues(lat=north(100)[0], lng=ORIGIN[1], radius=50, sort='distance')['venues']
        self.assertEqual(changed[0]['name'], 'Venue at 99.999')

    def test_nearest_order_uses_precision_even_when_display_labels_tie(self):
        keys, distances = rank_by_distance([('far', *north(5.004)), ('near', *north(5.001))], ORIGIN, 50, nearest_first=True)
        self.assertEqual(keys, ['near', 'far'])
        self.assertEqual(distances['far'], distances['near'])

    def test_new_approvals_and_promotions_invalidate_cached_global_lists(self):
        venue = make_listing(self.vendor, 'New district hall', place_link(*north(500)), status=Listing.Status.PENDING)
        event = make_event(name='New district concert', maps_link=place_link(*north(700)), status=Event.Status.PENDING)
        self.assertEqual(self.venues()['total'], 0)
        self.assertEqual(self.events(featured=1)['total'], 0)
        self.client.get('/api/homepage')
        response = self.admin.patch(reverse('admin-approval', args=[venue.pk]), {'status': 'approved'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        response = self.admin.patch(reverse('admin-event', args=[event.pk]), {'status': 'approved', 'featured': True}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.venues()['total'], 1)
        self.assertEqual(self.events(featured=1)['total'], 1)
        self.assertEqual(self.client.get('/api/homepage').data['topEvents'][0]['id'], str(event.pk))

    def test_finished_unpublished_and_out_of_schedule_featured_events_stay_hidden(self):
        from bookings.slots import today_ist
        make_event(name='Upcoming global', maps_link=place_link(*north(700)), featured=True)
        make_event(name='Finished', days_ahead=(-2,), featured=True)
        make_event(name='Paused', status=Event.Status.PAUSED, featured=True)
        make_event(name='Future promotion', featured=True, featured_from=today_ist() + datetime.timedelta(days=5))
        rows = self.events(featured=1)['events']
        self.assertEqual([row['name'] for row in rows], ['Upcoming global'])

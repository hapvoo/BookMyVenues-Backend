import datetime
import uuid
from unittest.mock import patch
from xml.etree import ElementTree

from django.db import OperationalError
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils.text import slugify

from accounts.models import User
from bookings.slots import today_ist
from events.models import Event, EventDate

from .models import Listing, ListingSlugAlias
from .seo_views import SITEMAP_NS
from .views import _unique_slug


@override_settings(PUBLIC_SITE_URL='https://hapvoo.com')
class PublicSearchTests(TestCase):
    def setUp(self):
        cache.clear()
        self.vendor = User.objects.create_user(phone='9000012345', name='', role=User.Role.VENDOR)

    def venue(self, name, city='Hanumakonda', *, status=Listing.Status.LIVE, **detail):
        return Listing.objects.create(
            id=uuid.uuid4(), vendor=self.vendor, name=name, slug=slugify(name), status=status, category='Play zone',
            record={'name': name, 'city': city, 'category': 'Play zone', 'subCategories': ['Box Cricket'],
                    'detail': {'address': '10 Market Road', **detail}},
        )

    def event(self, name, day, status=Event.Status.LIVE):
        event = Event.objects.create(
            name=name, slug=slugify(name), vendor=self.vendor, status=status,
            start_time=datetime.time(18), end_time=datetime.time(1),
        )
        if day is not None:
            EventDate.objects.create(event=event, date=day)
        return event

    @staticmethod
    def locations(response):
        return [loc.text for loc in ElementTree.fromstring(response.content).iter(f'{{{SITEMAP_NS}}}loc')]

    def sitemap(self):
        response = self.client.get('/api/sitemap.xml', HTTP_USER_AGENT='OAI-SearchBot/1.0')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response['Content-Type'].startswith('application/xml'))
        locations = self.locations(response)
        self.assertEqual(len(locations), len(set(locations)))
        self.assertTrue(all(url.startswith('https://hapvoo.com/') for url in locations))
        return locations

    def test_publication_changes_immediately_change_origin_output(self):
        venue = self.venue('Invite Only', status=Listing.Status.PENDING)
        url = f'https://hapvoo.com/venue/{venue.slug}'
        resource = f'/api/seo/venue/{venue.slug}'
        self.assertNotIn(url, self.sitemap())
        self.assertEqual(self.client.get(resource).status_code, 404)
        venue.status = Listing.Status.LIVE
        venue.save()
        self.assertIn(url, self.sitemap())
        self.assertTrue(self.client.get(resource).json()['indexable'])
        venue.record['detail']['description'] = 'Revised public venue description'
        venue.save()
        self.assertEqual(self.client.get(resource).json()['venue']['detail']['description'], 'Revised public venue description')
        venue.status = Listing.Status.PAUSED
        venue.save()
        self.assertNotIn(url, self.sitemap())
        self.assertEqual(self.client.get(resource).status_code, 404)

    def test_local_pages_use_actual_city_and_active_parent_inventory(self):
        ground = self.venue('One Turf')
        self.venue('Two Turf', city='Hanamkonda')
        self.venue('Third Turf', city='Warangal')
        self.venue('Child Court', unitOf=str(ground.pk))
        self.venue('Closed Turf', paused=True)
        self.venue('Test Venue')
        guide = self.client.get('/api/seo/discover/box-cricket-hanamkonda').json()
        self.assertEqual(guide['guide']['place'], 'Hanamkonda')
        self.assertEqual({row['name'] for row in guide['venues']}, {'One Turf', 'Two Turf'})
        self.assertEqual(self.client.get('/api/seo/discover/box-cricket-warangal').status_code, 404)
        self.assertEqual(self.client.get('/api/seo/discover/box-cricket-hyderabad').status_code, 404)
        self.assertEqual(self.client.get('/api/seo/discover/sports-venues-hanamkonda').status_code, 404)
        self.assertEqual(self.client.get('/api/seo/directory?page=2').status_code, 404)
        child = self.client.get('/api/seo/venue/child-court').json()
        self.assertFalse(child['indexable'])
        self.assertEqual(child['parent']['slug'], 'one-turf')
        self.assertEqual(self.client.get('/api/seo/venue/test-venue').status_code, 404)
        sitemap = self.sitemap()
        self.assertIn('https://hapvoo.com/discover/box-cricket-warangal-hanamkonda', sitemap)
        self.assertNotIn('https://hapvoo.com/venue/child-court', sitemap)
        self.assertNotIn('https://hapvoo.com/venue/test-venue', sitemap)
        guide_file = self.client.get('/api/llms.txt')
        self.assertTrue(guide_file['Content-Type'].startswith('text/plain'))
        self.assertContains(guide_file, '/discover/box-cricket-hanamkonda')
        self.assertNotContains(guide_file, '/venue/test-venue')

    def test_slug_changes_redirect_to_latest_public_slug_and_reserve_history(self):
        venue = self.venue('The Old Name')
        venue.slug = 'a-new-name'
        venue.save(update_fields=['slug', 'updated_at'])
        venue.slug = 'the-final-name'
        venue.save(update_fields=['slug', 'updated_at'])
        self.assertEqual(ListingSlugAlias.objects.filter(listing=venue).count(), 2)
        for alias in ('the-old-name', 'a-new-name', str(venue.pk)):
            self.assertEqual(self.client.get(f'/api/seo/venue/{alias}').json(), {'slug': 'the-final-name'})
        self.assertNotEqual(_unique_slug('The Old Name', uuid.uuid4()), 'the-old-name')
        self.assertNotIn('https://hapvoo.com/venue/a-new-name', self.sitemap())
        venue.status = Listing.Status.DELETED
        venue.save()
        self.assertEqual(self.client.get('/api/seo/venue/the-old-name').status_code, 404)

    def test_search_projection_omits_private_and_signed_media_fields(self):
        venue = self.venue('Public Turf', contactPhone='private-test-number',
                           packages=[{'label': 'Family session', 'price': 500, 'accountNumber': 'private-bank'}])
        venue.record.update(image='https://example.com/object/sign/space/image?token=private-media',
                            payout={'pan': 'private-pan'})
        venue.save()
        response = self.client.get('/api/seo/venue/public-turf', HTTP_COOKIE='sessionid=private-test-session')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertNotContains(response, 'private-')
        self.assertContains(response, 'Family session')

    def test_event_index_matches_visibility_and_catches_unarchived_past_dates(self):
        tomorrow = today_ist() + datetime.timedelta(days=1)
        upcoming = self.event('Music Night', tomorrow)
        previous = self.event('Past Night', today_ist() - datetime.timedelta(days=3))
        archived = self.event('Archived Night', today_ist() - datetime.timedelta(days=8), Event.Status.ENDED)
        waiting = self.event('Waiting Night', tomorrow, Event.Status.PENDING)
        undated = self.event('Undated Night', None)
        locations = self.sitemap()
        self.assertIn(f'https://hapvoo.com/events/{upcoming.slug}', locations)
        for event in (previous, archived, waiting, undated):
            self.assertNotIn(f'https://hapvoo.com/events/{event.slug}', locations)
        response = self.client.get(f'/api/seo/event/{upcoming.slug}')
        self.assertTrue(response.json()['indexable'])
        self.assertNotContains(response, self.vendor.phone)
        self.assertFalse(self.client.get(f'/api/seo/event/{previous.slug}').json()['indexable'])
        self.assertEqual(self.client.get(f'/api/seo/event/{waiting.slug}').status_code, 404)

    def test_public_edit_dates_ignore_private_review_notes(self):
        venue = self.venue('Public Turf')
        event = self.event('Live Concert', today_ist() + datetime.timedelta(days=1))
        for record in (venue, event):
            first = record.public_updated_at
            next_time = first + datetime.timedelta(minutes=5)
            with patch('django.utils.timezone.now', return_value=next_time):
                record.review_notes = 'Private administrative note'
                record.save()
                record.refresh_from_db()
                self.assertEqual(record.public_updated_at, first)
                record.name += ' revised'
                if isinstance(record, Listing):
                    record.record['name'] = record.name
                record.save()
                record.refresh_from_db()
                self.assertEqual(record.public_updated_at, next_time)

    @patch('venues.seo_views.SITEMAP_PAGE_SIZE', 5)
    def test_sitemap_segments_and_invalid_page(self):
        self.venue('One Turf')
        index = self.client.get('/api/sitemap.xml')
        self.assertEqual(self.locations(index), ['https://hapvoo.com/sitemap-1.xml', 'https://hapvoo.com/sitemap-2.xml'])
        self.assertEqual(len(self.locations(self.client.get('/api/sitemap-1.xml'))), 5)
        self.assertEqual(self.client.get('/api/sitemap-3.xml').status_code, 404)

    @patch('venues.seo_views.venue_index', side_effect=OperationalError('temporary db error'))
    def test_backend_failure_cannot_generate_an_empty_cacheable_sitemap(self, _catalogue):
        with self.assertLogs('venues.seo_views', level='ERROR'):
            response = self.client.get('/api/sitemap.xml')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertNotContains(response, '<urlset', status_code=503)

    def test_category_pages_and_sitemap_follow_available_inventory_and_approval(self):
        sports = self.venue('Public cricket')
        fitness = self.client.get('/api/seo/category/fitness')
        self.assertEqual(fitness.status_code, 200)
        self.assertFalse(fitness.json()['indexable'])
        self.assertEqual(fitness.json()['venues'], [])
        sport_page = self.client.get('/api/seo/category/sports').json()
        self.assertTrue(sport_page['indexable'])
        self.assertEqual(sport_page['venues'][0]['slug'], sports.slug)
        sitemap = self.sitemap()
        self.assertIn('https://hapvoo.com/categories/sports', sitemap)
        self.assertNotIn('https://hapvoo.com/categories/fitness', sitemap)
        self.assertNotIn('https://hapvoo.com/events', sitemap)
        self.assertEqual(self.client.get('/api/seo/category/arbitrary').status_code, 404)
        sports.status = Listing.Status.PENDING
        sports.save()
        self.assertNotIn('https://hapvoo.com/categories/sports', self.sitemap())

    def test_location_cookies_and_coordinates_do_not_personalize_public_home(self):
        venue = self.venue('Default inventory')
        plain = self.client.get('/api/seo/home').json()
        personalized = self.client.get('/api/seo/home?lat=0&lng=0&radius=1',
                                       HTTP_COOKIE='bmv.location.v1=far-away; sessionid=private').json()
        for key in ('venues', 'cities', 'indexable', 'indexableCategories'):
            self.assertEqual(plain[key], personalized[key])
        self.assertEqual(plain['venues'][0]['slug'], venue.slug)

    def test_sitemap_uses_only_bounded_last_success_during_database_outage(self):
        self.venue('Public cricket')
        previous = self.client.get('/api/sitemap.xml').content
        with patch('venues.seo_views.venue_index', side_effect=OperationalError('offline')), \
                self.assertLogs('venues.seo_views', level='ERROR'):
            stale = self.client.get('/api/sitemap.xml')
        self.assertEqual(stale.status_code, 200)
        self.assertEqual(stale.content, previous)
        self.assertEqual(stale['X-Hapvoo-Sitemap'], 'stale')
        cache.clear()
        with patch('venues.seo_views.venue_index', side_effect=OperationalError('offline')), \
                self.assertLogs('venues.seo_views', level='ERROR'):
            expired = self.client.get('/api/sitemap.xml')
        self.assertEqual(expired.status_code, 503)

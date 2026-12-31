from datetime import date
from unittest.mock import patch

from .festivals import DEFAULT_FESTIVAL
from .models import Settings
from .test_homepage import HomepageTestBase, jwt_client


class FestivalTests(HomepageTestBase):
    def test_default_schedule_and_admin_save(self):
        url = '/api/admin/homepage/festival'
        with patch('adminpanel.homepage.today_ist', return_value=date(2026, 12, 31)):
            default = self.public.get('/api/homepage').data['festival']
            self.assertEqual(default, DEFAULT_FESTIVAL)
            settings = Settings.load()
            settings.homepage = {'featuredVenueOrder': []}
            settings.save(update_fields=['homepage'])
            festival = {**default, 'countdownTarget': '2027-01-01T00:00', 'theme': 'confetti'}
            body = {'revision': settings.homepage_revision, 'festival': festival}
            self.assertIn(jwt_client(self.customer).put(url, body, format='json').status_code, (401, 403))
            response = self.admin_client.put(url, body, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['festival']['countdownTarget'], '2027-01-01T00:00:00+05:30')
            self.assertEqual(self.public.get('/api/homepage').data['festival']['theme'], 'confetti')
            self.assertEqual(self.admin_client.put(url, body, format='json').status_code, 409)
            settings.refresh_from_db()
            self.assertEqual(settings.homepage['featuredVenueOrder'], [])
            body = {'revision': settings.homepage_revision, 'festival': {**festival, 'enabled': False}}
            self.assertEqual(self.admin_client.put(url, body, format='json').status_code, 200)
            self.assertIsNone(self.public.get('/api/homepage').data['festival'])

    def test_expired_and_invalid_config(self):
        with patch('adminpanel.homepage.today_ist', return_value=date(2027, 1, 2)):
            self.assertIsNone(self.public.get('/api/homepage').data['festival'])
        for changes in ({'theme': 'unsupported'}, {'endDate': '2026-12-30'},
                        {'countdownTarget': '2027-01-02T00:00'}, {'enabled': 'false'}):
            response = self.admin_client.put('/api/admin/homepage/festival', {
                'revision': Settings.load().homepage_revision, 'festival': {**DEFAULT_FESTIVAL, **changes},
            }, format='json')
            self.assertEqual(response.status_code, 400, response.data)

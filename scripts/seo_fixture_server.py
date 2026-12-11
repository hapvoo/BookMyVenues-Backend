"""Local SEO integration server, using an isolated in-memory test database.

python scripts/seo_fixture_server.py <public venue snapshots.json> [port]
Input is anonymous /api/seo/venue/<slug> snapshots. No real writes or sends.
"""
import datetime
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch
from wsgiref.simple_server import make_server, WSGIRequestHandler

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
os.environ['DJANGO_SETTINGS_MODULE'] = 'BookMyVenue.settings_test'
import django
django.setup()

from django.conf import settings
from django.core.management import call_command
from django.core.wsgi import get_wsgi_application
from django.db import OperationalError
from accounts.models import User
from bookings.slots import today_ist
from events.models import Event, EventDate, TicketType
from venues.models import Listing, VenueBusinessSettings

call_command('migrate', verbosity=0, interactive=False)
vendor = User.objects.create_user(phone='9000012345', name='Local SEO fixture', role=User.Role.VENDOR)
snapshots = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
for item in snapshots:
    record = item['venue']
    coordinates = record.get('coordinates') or {}
    listing = Listing.objects.create(
        id=record['id'], vendor=vendor, slug=record['slug'], name=record['name'],
        category=record['category'], locality=record.get('locality') or '', pincode=record.get('pincode') or '',
        latitude=coordinates.get('lat'), longitude=coordinates.get('lng'), record=record, status=Listing.Status.LIVE,
    )
    if (record.get('business') or {}).get('hours'):
        VenueBusinessSettings.objects.create(listing=listing, hours=record['business']['hours'])

event = Event.objects.create(name='Local SEO test concert', slug='local-seo-test-concert',
                             status=Event.Status.LIVE, vendor=vendor, category='Concert',
                             venue_name='Local test venue', address='10 Test Road', city='Test City',
                             start_time=datetime.time(18), end_time=datetime.time(21),
                             poster_url='https://hapvoo.com/assets/logo-full.png')
EventDate.objects.create(event=event, date=today_ist() + datetime.timedelta(days=7))
TicketType.objects.create(event=event, key='standard', label='Standard', price=500)
settings.DEBUG = False
settings.CORS_ALLOW_ALL_ORIGINS = True
settings.SESSION_COOKIE_SECURE = False
application = get_wsgi_application()
outage = False


def serve(environ, start_response):
    global outage
    path = environ.get('PATH_INFO', '')
    if path.startswith('/__fixture/'):
        if path.endswith('/outage-on'):
            outage = True
        if path.endswith('/outage-off'):
            outage = False
        if path.endswith('/event-empty'):
            Event.objects.filter(pk=event.pk).update(status=Event.Status.PENDING)
        if path.endswith('/event-live'):
            Event.objects.filter(pk=event.pk).update(status=Event.Status.LIVE)
        start_response('200 OK', [('Content-Type', 'application/json')])
        return [json.dumps({'outage': outage}).encode()]
    if outage and (path.startswith('/api/seo/') or path.startswith('/api/sitemap')):
        with patch('venues.seo_views.venue_index', side_effect=OperationalError('simulated database outage')):
            return application(environ, start_response)
    return application(environ, start_response)


class Quiet(WSGIRequestHandler):
    def log_message(self, *_args):
        pass


port = int(sys.argv[2]) if len(sys.argv) > 2 else 8808
print(f'SEO_FIXTURE_READY http://127.0.0.1:{port} ({len(snapshots)} copied public venues + one synthetic event)', flush=True)
with make_server('127.0.0.1', port, serve, handler_class=Quiet) as server:
    server.serve_forever()

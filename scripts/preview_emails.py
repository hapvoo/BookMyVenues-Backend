"""Render local sample emails; never sends mail or touches the database.

Run: .venv/Scripts/python.exe scripts/preview_emails.py <output directory>
"""
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'BookMyVenue.settings')
import django
django.setup()

from BookMyVenue.emails import render_booking_email, render_notification_html, render_otp_email, render_tickets_email
from campaigns.content import personalize, render_template
from campaigns.models import Campaign

output = Path(sys.argv[1]).resolve()
output.mkdir(parents=True, exist_ok=True)
samples = {'otp': render_otp_email('042817', 5)[1]}
for vendor in (False, True):
    samples['booking-vendor' if vendor else 'booking-customer'] = render_booking_email(
        venue='The Courtyard Celebration Hall', when='12 Dec 2026 at 19:00 - 21:00',
        amount=1520, booking_id='BK-20261212-001', customer='Asha Rao', phone='9100000000', is_vendor=vendor,
    )[1]
for attached in (True, False):
    samples['tickets-attached' if attached else 'tickets-download'] = render_tickets_email(
        event_name='Live & Local: An Evening of Music', amount=1770,
        rows=[('Date & time', '12 Dec 2026, 19:00 - 22:00'), ('Venue', 'The Courtyard, River City'),
              ('Tickets', '2 x Adult @ Rs 500 = Rs 1,000\n1 x Child @ Rs 500 = Rs 500'),
              ('Subtotal', 'Rs 1,500'), ('Booking fee', 'Rs 270'), ('Booking ID', 'EV-20261212-001')],
        maps_link='https://maps.google.com/?q=venue',
        ticket_note='Your tickets are attached as a PDF.' if attached else 'Download your tickets from My bookings.',
    )[1]
for topic in ('', *Campaign.ServiceTopic.values):
    service = bool(topic)
    campaign = Campaign(name='Branding preview', subject='Hello {{first_name}}', heading='Hello **{{first_name}}**',
                        body='Your booking details are ready.\nReview the information in your account.\n\n- Booking ID: BK-001\n- Amount: Rs 1,520',
                        cta_label='View details', cta_url='https://hapvoo.com/bookings', preview_text='An update from HAPVOO',
                        kind='service' if service else 'promotional', service_topic=topic,
                        images=[])
    samples['service-' + topic if service else 'promotion'] = personalize(
        render_template(campaign), name='Asha Rao', unsubscribe_url='https://example.com/email-preferences',
    )[1]
    if not service:
        samples['promotion-test'] = personalize(render_template(campaign, is_test=True), name='Asha',
                                               unsubscribe_url='https://example.com/test-unsubscribe')[1]
        # Image-heavy campaign variant exercises existing banner/gallery
        # support. Uses available brand artwork purely as a layout fixture.
        campaign.images = [{'url': 'https://hapvoo.com/assets/logo-full.png', 'alt': 'Banner layout fixture',
                            'caption': 'Banner caption', 'link': 'https://hapvoo.com/home'},
                           {'url': 'https://hapvoo.com/assets/logo-full.png', 'alt': 'Gallery layout fixture',
                            'caption': 'Gallery caption', 'link': 'https://hapvoo.com/events'}]
        samples['promotion-images'] = personalize(render_template(campaign), name='Asha',
                                                 unsubscribe_url='https://example.com/test-unsubscribe')[1]
# Representative existing generic transport, including vendor ticket sales.
# These previews do not create new registration/refund/cancellation send triggers.
for kind, subject in (
    ('vendor-tickets', 'New ticket sale'), ('registration', 'Registration received'),
    ('approval', 'Account approved'), ('payment', 'Payment received'),
    ('refund', 'Refund processed'), ('cancellation', 'Booking cancelled'), ('admin', 'Account notification'),
):
    samples[kind] = render_notification_html(subject, 'Booking ID: BK-001\nAmount: Rs 1,520\nReference: ' + 'REF1234567890' * 8)
for name, html in samples.items():
    (output / (name + '.html')).write_text(html, encoding='utf-8')
(output / 'manifest.json').write_text(json.dumps(list(samples)), encoding='utf-8')
print(f'Rendered {len(samples)} local email previews to {output}')

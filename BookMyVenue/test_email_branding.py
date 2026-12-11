"""Render real email paths with no provider delivery or database writes."""
from html import unescape
from html.parser import HTMLParser
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings

from .emails import (
    OFFICIAL_LOGO_URL, render_booking_email, render_notification_html,
    render_otp_email, render_tickets_email,
)
from campaigns.content import personalize, render_template
from campaigns.models import Campaign


class Images(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.images = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == 'img':
            self.images.append(dict(attrs))


@override_settings(BRAND_LOGO_URL='', BRAND_SITE_URL='https://hapvoo.com')
class EmailBrandingTests(SimpleTestCase):
    def assert_brand(self, html, logo=OFFICIAL_LOGO_URL):
        self.assertTrue(html.lstrip().startswith('<!DOCTYPE html>'))
        images = Images(html).images
        self.assertEqual(sum(i.get('alt') == 'HAPVOO' for i in images), 1)
        wordmark = next(i for i in images if i.get('alt') == 'HAPVOO')
        self.assertEqual((wordmark['src'], wordmark['width'], wordmark['height']), (logo, '184', '48'))
        self.assertIn('bmv-email-header" bgcolor="#FFFFFF"', html)
        self.assertIn('max-width:600px', html)
        self.assertIn('<!--[if mso]>', html)
        self.assertIn('background-color:#F4F4F4', html)
        self.assertIn('hapvoo.com</a>', html)
        for old in ('#EEF1F6', '#45577A', '#7789A6', '#D6DEEA', '#06152C', 'thebookmyvenues.in'):
            self.assertNotIn(old, html)

    def test_otp_keeps_code_expiry_and_security_copy_with_image_independent_content(self):
        subject, html, text = render_otp_email('042817', 5)
        self.assert_brand(html)
        self.assertEqual(subject, '042817 is your HAPVOO code')
        for value in ('042817', '5 minutes', 'never share this code'):
            self.assertIn(value, html)
        self.assertIn('042817', text)
        self.assertIn('5 minutes', text)
        self.assertNotIn('Unsubscribe', html)

    def test_customer_and_vendor_booking_details_are_preserved_and_escaped(self):
        for vendor in (False, True):
            subject, html, text = render_booking_email(
                venue='<Hall & Co>', when='12 Dec 2026 at 19:00', amount=1520,
                booking_id='BK-001', customer='Asha', phone='9100000000', is_vendor=vendor,
            )
            self.assert_brand(html)
            self.assertIn('&lt;Hall &amp; Co&gt;', html)
            for value in ('12 Dec 2026 at 19:00', 'BK-001', '1,520'):
                self.assertIn(value, html)
                self.assertIn(value, text)
            self.assertEqual('Asha' in html, vendor)
            self.assertEqual('9100000000' in html, vendor)
            self.assertEqual(subject, ('New booking' if vendor else 'Booking confirmed') + ' — <Hall & Co>')

    def test_ticket_rows_newlines_maps_and_pdf_note_remain_readable(self):
        subject, html, text = render_tickets_email(
            event_name='Live & Local', amount=1770,
            rows=[('Tickets', '2 x Adult\n1 x Child'), ('Booking ID', 'EV-001')],
            maps_link='https://maps.google.com/?q=test', ticket_note='Your PDF tickets are attached.',
        )
        self.assert_brand(html)
        for value in ('2 x Adult<br>1 x Child', 'EV-001', '1,770', 'Your PDF tickets are attached.',
                      'https://hapvoo.com/bookings', 'https://maps.google.com/?q=test', '#FD5001'):
            self.assertIn(value, html)
        self.assertIn('EV-001', text)
        self.assertEqual(subject, 'Tickets confirmed — Live & Local')

    def test_campaigns_and_all_service_topics_share_branding_and_keep_footer_rules(self):
        for topic in ('', *Campaign.ServiceTopic.values):
            service = bool(topic)
            campaign = Campaign(name='Preview', subject='Hello {{first_name}}', heading='Hello **{{first_name}}**',
                                body='Line one\nline two\n\n- First\n- Second', cta_label='View details',
                                cta_url='https://hapvoo.com/bookings', preview_text='Inbox preview',
                                kind='service' if service else 'promotional', service_topic=topic,
                                images=[{'url': 'https://example.com/banner.png', 'alt': 'Event artwork',
                                         'caption': 'Event information', 'link': 'https://hapvoo.com/events'},
                                        {'url': 'https://example.com/gallery.png', 'alt': 'Gallery artwork',
                                         'caption': 'Gallery caption', 'link': 'https://hapvoo.com/home'}])
            template = render_template(campaign, is_test=True)
            subject, html, text = personalize(template, name='Asha', unsubscribe_url='https://example.com/preferences')
            self.assert_brand(html)
            self.assertEqual(subject, '[TEST] Hello Asha')
            for value in ('TEST EMAIL', 'Inbox preview', '<strong>Asha</strong>', 'Line one<br>line two',
                          '<li', 'Event artwork', 'Event information', 'Gallery artwork', 'Gallery caption',
                          'utm_source=email', '#FD5001'):
                self.assertIn(value, html)
            self.assertEqual('Email preferences' in html, service)
            self.assertEqual('Unsubscribe' in html, not service)
            self.assertIn('https://example.com/preferences', html)
            self.assertIn('https://example.com/preferences', text)

    def test_blank_or_unsafe_logo_configuration_uses_official_https_asset(self):
        for value in ('', 'http://example.com/logo.png', '//example.com/logo.png', 'javascript:alert(1)',
                      'https://user:password@example.com/logo.png', 'https://['):
            with self.settings(BRAND_LOGO_URL=value):
                self.assert_brand(render_otp_email('123456', 5)[1])
        with self.settings(BRAND_LOGO_URL='https://cdn.example.com/official.png'):
            self.assert_brand(render_otp_email('123456', 5)[1], logo='https://cdn.example.com/official.png')

    def test_text_notification_fallback_escapes_content_and_preserves_transport_payload(self):
        message = 'Payment: Rs 500\nBooking ID: BK-002\n<script>unsafe</script>'
        html = render_notification_html('Payment & refund', message)
        self.assert_brand(html)
        self.assertIn('Payment &amp; refund', html)
        self.assertIn('Rs 500<br>Booking ID: BK-002', html)
        self.assertNotIn('<script>', html)
        response = Mock(status_code=200)
        with self.settings(RESEND_API_KEY='fake', RESEND_FROM='test@example.com'), \
                patch('requests.post', return_value=response) as provider:
            from bookings.notifications import _send_email
            _send_email('vendor@example.com', 'Payment & refund', message,
                        attachments=[('ticket.pdf', b'pdf-fixture', 'application/pdf')])
        payload = provider.call_args.kwargs['json']
        self.assertEqual(payload['to'], ['vendor@example.com'])
        self.assertEqual(payload['subject'], 'Payment & refund')
        self.assertEqual(payload['text'], message)
        self.assert_brand(payload['html'])
        self.assertEqual(payload['attachments'][0]['filename'], 'ticket.pdf')
        self.assertIn('<script>unsafe</script>', unescape(payload['html']))

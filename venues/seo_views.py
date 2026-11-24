"""
GET /api/sitemap.xml — the customer site's sitemap (QA audit 2026-10-30:
https://thebookmyvenues.in/sitemap.xml answered the app's HTML).

The customer site (Vercel) rewrites /sitemap.xml to this endpoint, so the
URLs inside point at the PUBLIC site (settings.PUBLIC_SITE_URL), never at
this API host. Only what a customer can open is listed: the public pages,
LIVE venues by their stable slug (unit siblings — a single court or screen
— are reached through their venue, so they are left out) and LIVE events.
Cached for an hour.
"""
from collections import Counter
from xml.sax.saxutils import escape

from django.conf import settings
from django.http import HttpResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import cache_page

from events.models import Event

from .models import Listing
from .places import display_place
from .taxonomy import category_group, sub_categories_for

STATIC_PAGES = (
    ('/home', 'daily', '1.0'),
    ('/events', 'daily', '0.8'),
    ('/about-us', 'monthly', '0.3'),
    ('/contact-us', 'monthly', '0.3'),
    ('/privacy-policy', 'yearly', '0.1'),
    ('/terms-and-conditions', 'yearly', '0.1'),
    ('/cancellation-refund-policy', 'yearly', '0.1'),
)

# Only categories with enough live parent venues to offer a comparison.
VENUE_CATEGORY_PAGES = ('celebrate', 'sports')
# Matches the curated guide in the customer site's boxCricketDiscovery.js.
BOX_CRICKET_GUIDE = '/discover/box-cricket-warangal-hanamkonda'
BOX_CRICKET_SLUGS = {
    'lazy-bear-sports-and-dine-in',
    'strike-nets',
    'tvvs-game-zone',
}


def _is_box_cricket_guide_venue(listing, record, category):
    if listing.slug not in BOX_CRICKET_SLUGS:
        return False
    city = record.get('city') or str(record.get('location') or '').rsplit(',', 1)[-1]
    if display_place(str(city).strip()).casefold() not in {'warangal', 'hanamkonda'}:
        return False
    return category.casefold() == 'box cricket' or 'Box Cricket' in sub_categories_for(listing)


def site_url():
    return str(getattr(settings, 'PUBLIC_SITE_URL', '') or 'https://hapvoo.com').rstrip('/')


def _url(loc, lastmod=None, changefreq='weekly', priority='0.6'):
    parts = [f'<loc>{escape(loc)}</loc>']
    if lastmod is not None:
        parts.append(f'<lastmod>{lastmod.date().isoformat()}</lastmod>')
    parts.append(f'<changefreq>{changefreq}</changefreq>')
    parts.append(f'<priority>{priority}</priority>')
    return '<url>' + ''.join(parts) + '</url>'


def sitemap_xml():
    base = site_url()
    urls = [_url(base + path, None, freq, prio) for path, freq, prio in STATIC_PAGES]
    category_counts = Counter()
    box_cricket_count = 0
    for listing in (
        Listing.objects.filter(status=Listing.Status.LIVE).exclude(slug='')
        .order_by('slug').only('slug', 'record', 'category', 'updated_at').iterator()
    ):
        record = listing.record if isinstance(listing.record, dict) else {}
        detail = record.get('detail')
        detail = detail if isinstance(detail, dict) else {}
        if str(detail.get('unitOf') or '').strip():
            continue
        urls.append(_url(f'{base}/venue/{listing.slug}', listing.updated_at, 'weekly', '0.8'))
        if detail.get('paused', record.get('paused')):
            continue
        category = str(record.get('category') or listing.category)
        category_counts[category_group(category)] += 1
        box_cricket_count += _is_box_cricket_guide_venue(listing, record, category)
    for category in VENUE_CATEGORY_PAGES:
        if category_counts[category] >= 2:
            urls.append(_url(f'{base}/home?category={category}'))
    if box_cricket_count >= 2:
        urls.append(_url(base + BOX_CRICKET_GUIDE))
    for slug, updated in (
        Event.objects.filter(status=Event.Status.LIVE).exclude(slug='')
        .order_by('slug').values_list('slug', 'updated_at')
    ):
        urls.append(_url(f'{base}/events/{slug}', updated, 'daily', '0.7'))
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + '\n'.join(urls) + '\n</urlset>\n')


@method_decorator(cache_page(60 * 60), name='get')
class SitemapView(View):
    def get(self, request):
        return HttpResponse(sitemap_xml(), content_type='application/xml; charset=utf-8')

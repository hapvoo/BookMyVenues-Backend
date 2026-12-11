"""Anonymous rendering data and crawler files for the Vercel customer site."""

import logging
import uuid
from math import ceil
from urllib.parse import quote, urlsplit
from xml.sax.saxutils import escape

from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views import View

from bookings.ratings import event_ratings_map
from events.lifecycle import event_end
from events.models import Event
from events.public_views import event_record, event_summary

from .public_views import venue_record
from .seo_catalog import (
    CATEGORY_KEYS, DIRECTORY_PAGE_SIZE, EVENT_PAGE_SIZE, STATIC_PAGES, discovery_index, event_index, public_categories,
    guide_link, mapping, md_label, photo, resolve_venue, seo_venues, string, unit_parent,
    venue_card, venue_detail, venue_index,
)

logger = logging.getLogger(__name__)
SITEMAP_PAGE_SIZE = 25_000
SITEMAP_NS = 'http://www.sitemaps.org/schemas/sitemap/0.9'
CACHE_SECONDS = 30
MAX_GUIDE_LINKS = 100


def site_url():
    url = urlsplit(settings.PUBLIC_SITE_URL.strip())
    if url.scheme != 'https' or not url.hostname or url.username or url.password or url.path not in ('', '/') or url.query or url.fragment:
        raise ValueError('PUBLIC_SITE_URL must be a canonical HTTPS origin.')
    return f'https://{url.netloc}'


def xml_body(tag, entries):
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n<{tag} xmlns="{SITEMAP_NS}">\n'
            + '\n'.join(entries) + f'\n</{tag}>\n')


def sitemap_entries(catalogue, events):
    yield from ((path, None) for path in STATIC_PAGES if path != '/events' or events)
    if catalogue:
        yield '/venue-directory', None
    yield from ((f'/categories/{key}', None) for key in public_categories(catalogue))
    yield from ((f'/discover/{slug}', None) for slug in discovery_index(catalogue))
    yield from ((f'/venue/{quote(entry["card"]["slug"], safe="")}', entry['updatedAt'])
                for entry in sorted(catalogue, key=lambda entry: entry['card']['slug']))
    yield from ((f'/events/{quote(event.slug, safe="")}', event.public_updated_at) for event in events)


def limited_page(request, rows, size):
    raw = request.GET.get('page', '1')
    if len(raw) > 7 or not raw.isascii() or not raw.isdecimal() or raw.startswith('0'):
        return None
    page = int(raw)
    total = len(rows)
    start = (page - 1) * size
    if page > 1 and start >= total:
        return None
    return rows[start:start + size], {'page': page, 'pages': max(1, ceil(total / size))}


class SearchView(View):
    """An unsuccessful upstream read must stay retryable and out of caches."""

    def dispatch(self, request, *args, **kwargs):
        try:
            return super().dispatch(request, *args, **kwargs)
        except DatabaseError:
            logger.exception('Unable to read the public search catalogue')
            return HttpResponse(
                'Public catalogue temporarily unavailable.',
                status=503, content_type='text/plain; charset=utf-8',
                headers={'Cache-Control': 'no-store', 'Retry-After': '60'},
            )


class SitemapView(SearchView):
    def dispatch(self, request, *args, **kwargs):
        # Recompute on healthy requests. Only a database outage can use the
        # last successful XML, and only for five minutes; never cache an error
        # or manufacture a success-shaped empty sitemap.
        key = f'public-sitemap:v2:{site_url()}:{kwargs.get("page")}'
        result = super().dispatch(request, *args, **kwargs)
        if result.status_code == 200:
            cache.set(key, result.content, 300)
        elif result.status_code == 503:
            previous = cache.get(key)
            if previous:
                return HttpResponse(previous, content_type='application/xml; charset=utf-8', headers={
                    'Cache-Control': 'public, max-age=0, must-revalidate',
                    'Warning': '110 - "Serving last successful sitemap during temporary origin failure"',
                    'X-Hapvoo-Sitemap': 'stale',
                })
        return result

    def get(self, request, page=None):
        base = site_url()
        entries = list(sitemap_entries(venue_index(), event_index()))
        pages = ceil(len(entries) / SITEMAP_PAGE_SIZE)
        if page is None and pages > 1:
            body = xml_body('sitemapindex', (
                f'<sitemap><loc>{escape(base)}/sitemap-{index}.xml</loc></sitemap>'
                for index in range(1, pages + 1)
            ))
        elif page is not None and (pages <= 1 or not 1 <= page <= pages):
            return HttpResponse(status=404, headers={'Cache-Control': 'no-store'})
        else:
            start = ((page or 1) - 1) * SITEMAP_PAGE_SIZE
            body = xml_body('urlset', (
                f'<url><loc>{escape(base + path)}</loc>'
                + (f'<lastmod>{updated.isoformat(timespec="seconds")}</lastmod>' if updated else '')
                + '</url>'
                for path, updated in entries[start:start + SITEMAP_PAGE_SIZE]
            ))
        return HttpResponse(body, content_type='application/xml; charset=utf-8',
                            headers={'Cache-Control': f'public, max-age=0, s-maxage={CACHE_SECONDS}'})


class LlmsView(SearchView):
    def get(self, request):
        base = site_url()
        catalogue, events = venue_index(), event_index()
        guides = discovery_index(catalogue)
        lines = [
            '# HAPVOO',
            '',
            '> HAPVOO is an online platform for discovering independent venues and booking published time slots, packages and event tickets.',
            '',
            'Explore the public catalogue for box cricket and other sports, private theatres, party venues, gaming, resorts and fitness. Each venue page shows the details supplied for that location.',
            '',
            '## Website and booking information',
            '',
            *(f'- [{label}]({base}{path})' for path, label in STATIC_PAGES.items()),
            f'- [Venue directory]({base}/venue-directory)',
            *(f'- [{key.title()} venues]({base}/categories/{key})' for key in public_categories(catalogue)),
            f'- [XML sitemap]({base}/sitemap.xml)',
        ]
        if guides:
            lines.extend(['', '## Local venue guides', ''])
            lines.extend(f'- [{md_label(guide["category"])} in {md_label(guide["place"])}]({base}/discover/{slug})'
                         for slug, guide in list(guides.items())[:MAX_GUIDE_LINKS])
        if events:
            lines.extend(['', '## Upcoming events', ''])
            lines.extend(f'- [{md_label(event.name)}]({base}/events/{quote(event.slug, safe="")})'
                         for event in events[:EVENT_PAGE_SIZE])
        return HttpResponse('\n'.join(lines) + '\n', content_type='text/plain; charset=utf-8',
                            headers={'Cache-Control': f'public, max-age=0, s-maxage={CACHE_SECONDS}'})


def clean_event_images(record):
    for field in ('image', 'poster', 'mapsLink'):
        if field in record:
            record[field] = photo(record[field])
    record['gallery'] = [url for url in map(photo, record['gallery']) if url]
    return record


def page_json(data=None, status=200):
    return JsonResponse(data or {}, status=status,
                        headers={'Cache-Control': 'no-store', 'X-Robots-Tag': 'noindex'})


class VenuePageView(SearchView):
    def get(self, request, ref):
        listing = resolve_venue(ref, seo_venues(), allow_name=True)
        if listing is None or not string(mapping(listing.record).get('name') or listing.name):
            return page_json(status=404)
        if ref != listing.slug:
            return page_json({'slug': listing.slug})
        source = venue_record(listing)
        venue = venue_detail(source)
        parent = unit_parent(listing)
        catalogue = venue_index()
        current = next((entry for entry in catalogue if entry['card']['slug'] == listing.slug), None)
        if current:
            venue['publicUpdatedAt'] = current['updatedAt']
        city = venue['city'].casefold()
        guides = [guide_link(guide) for guide in discovery_index(catalogue).values()
                  if any(entry['card']['slug'] in (listing.slug, parent) or entry['card']['id'] == parent
                         for entry in guide['rows'])]
        related = [entry['card'] for entry in catalogue if (
            entry['card']['slug'] != listing.slug and entry['card']['id'] != parent
            and city and entry['card']['city'].casefold() == city and not entry['card']['paused']
        )]
        related.sort(key=lambda row: row['category'] != venue.get('category'))
        parent_card = next((entry['card'] for entry in catalogue if entry['card']['id'] == parent), None)
        return page_json({
            'slug': listing.slug, 'venue': venue, 'indexable': source['searchIndexable'],
            'parent': parent_card, 'related': related[:4], 'guides': guides[:6],
        })


class EventPageView(SearchView):
    def get(self, request, ref):
        queryset = (Event.objects.filter(status__in=[Event.Status.LIVE, Event.Status.ENDED])
                    .exclude(slug__in=settings.SEO_EXCLUDED_EVENT_SLUGS)
                    .select_related('custom_category').prefetch_related('dates', 'ticket_types'))
        try:
            event = queryset.filter(pk=uuid.UUID(ref)).first()
        except ValueError:
            event = None
        event = event or queryset.filter(slug=ref).first()
        if event is None:
            return page_json(status=404)
        if ref != event.slug:
            return page_json({'slug': event.slug})
        record = clean_event_images(event_record(event))
        last = max((row.date for row in event.dates.all()), default=None)
        ended = event.status == Event.Status.ENDED or bool(last and event_end(last, event.start_time, event.end_time) <= timezone.now())
        record['ended'] = ended
        return page_json({'slug': event.slug, 'event': record,
                          'indexable': bool(last and not ended and event.status == Event.Status.LIVE)})


class PublicDataView(SearchView):
    def get(self, request, section, slug=None):
        if section == 'events':
            result = limited_page(request, event_index(), EVENT_PAGE_SIZE)
            if result is None:
                return page_json(status=404)
            page, pagination = result
            ids = [event.pk for event in page]
            detailed = {event.pk: event for event in Event.objects.filter(pk__in=ids, status=Event.Status.LIVE)
                        .select_related('custom_category').prefetch_related('dates', 'ticket_types')}
            ratings = event_ratings_map(ids)
            events = [clean_event_images(event_summary(detailed[pk], ratings)) for pk in ids if pk in detailed]
            return page_json({'events': events, 'indexable': bool(events), **pagination})

        catalogue = venue_index()
        guides = discovery_index(catalogue)
        links = [guide_link(guide) for guide in guides.values()]
        if section == 'discover':
            guide = guides.get(slug)
            if guide is None:
                return page_json(status=404)
            result = limited_page(request, guide['rows'], DIRECTORY_PAGE_SIZE)
            if result is None:
                return page_json(status=404)
            page, pagination = result
            return page_json({'guide': guide_link(guide), 'venues': [row['card'] for row in page],
                              'guides': [link for link in links if link['slug'] != slug][:MAX_GUIDE_LINKS], **pagination})
        if section == 'directory':
            result = limited_page(request, catalogue, DIRECTORY_PAGE_SIZE)
            if result is None:
                return page_json(status=404)
            page, pagination = result
            return page_json({'venues': [row['card'] for row in page], 'indexable': bool(page), 'guides': links[:MAX_GUIDE_LINKS], **pagination})
        if section in ('home', 'category'):
            if section == 'category' and slug not in CATEGORY_KEYS:
                return page_json(status=404)
            from adminpanel.homepage import build_public_homepage
            from adminpanel.models import Settings

            home = build_public_homepage(Settings.objects.filter(pk=1).first() or Settings(pk=1))
            allowed_venues = {row['card']['slug'] for row in catalogue}
            home['featuredVenues'] = [venue_card(row) for row in home['featuredVenues'] if row['slug'] in allowed_venues]
            for group in ('hero', 'promotions'):
                home[group] = [
                    {**banner, 'image': photo(banner.get('image')), 'mobileImage': photo(banner.get('mobileImage'))}
                    for banner in home[group]
                ]
            upcoming = {event.slug for event in event_index()}
            home['topEvents'] = [clean_event_images(row) for row in home['topEvents'] if row['slug'] in upcoming]
            category = slug if section == 'category' else request.GET.get('category', '')
            chosen = [row['card'] for row in catalogue if not category or row['card']['categoryGroup'] == category]
            result = limited_page(request, chosen, DIRECTORY_PAGE_SIZE)
            if result is None:
                return page_json(status=404)
            selected, pagination = result
            cities = sorted({row['city'] for row in chosen if row['city'] and not row['paused']})
            return page_json({'venues': selected, 'guides': links[:MAX_GUIDE_LINKS],
                              'cities': cities[:20], 'homepage': home, **pagination,
                              'indexable': bool(chosen) if not category else category in public_categories(catalogue),
                              'indexableCategories': public_categories(catalogue)})
        return page_json(status=404)

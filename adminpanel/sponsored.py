"""Editorial homepage placements. These records reference live listings."""
import datetime
import uuid

from django.conf import settings
from django.db.models import Max, Q
from django.utils import timezone

from events.lifecycle import event_end
from events.models import Event
from venues.models import Listing
from venues.places import display_place
from venues.seo_catalog import photo, venue_excluded_slugs
from venues.taxonomy import canonical_category

MAX_PLACEMENTS = 24
KINDS = ('venue', 'event')


def stored_placements(settings_obj):
    config = settings_obj.homepage if isinstance(settings_obj.homepage, dict) else {}
    return config.get('sponsoredPlacements') or []


def placement_key(row):
    return row['kind'], row['listingId']


def clean_placements(placements):
    if not isinstance(placements, list) or len(placements) > MAX_PLACEMENTS:
        raise ValueError(f'Send up to {MAX_PLACEMENTS} sponsored placements.')
    seen = set()
    cleaned = []
    for row in placements:
        if not isinstance(row, dict) or row.get('kind') not in KINDS:
            raise ValueError('Choose a venue or event for each placement.')
        try:
            listing_id = str(uuid.UUID(str(row.get('listingId', ''))))
        except ValueError as error:
            raise ValueError('Choose a valid listing for each placement.') from error
        key = row['kind'], listing_id
        if key in seen:
            raise ValueError('Each listing can have one sponsored placement.')
        seen.add(key)
        start, end = row.get('startDate'), row.get('endDate')
        try:
            if any(datetime.date.fromisoformat(value).isoformat() != value for value in (start, end)):
                raise ValueError()
        except (TypeError, ValueError) as error:
            raise ValueError('Enter a valid start date and end date.') from error
        if start > end:
            raise ValueError('The end date must be on or after the start date.')
        priority = row.get('priority')
        if type(priority) is not int or not 1 <= priority <= 999:
            raise ValueError('Priority must be a whole number from 1 to 999.')
        if not isinstance(row.get('active'), bool):
            raise ValueError('Choose whether the placement is active.')
        cleaned.append({
            'kind': key[0], 'listingId': listing_id, 'startDate': start, 'endDate': end,
            'priority': priority, 'active': row['active'],
        })
    return cleaned


def listings(kind):
    if kind == 'venue':
        return Listing.objects.select_related('vendor')
    return Event.objects.select_related('vendor', 'custom_category').annotate(last_date=Max('dates__date'))


def eligible(row, now):
    if row is None or not row.slug or (row.vendor_id and not row.vendor.is_active):
        return False
    if isinstance(row, Listing):
        detail = (row.record or {}).get('detail') or {}
        return (
            row.status == Listing.Status.LIVE and row.deleted_at is None
            and not detail.get('unitOf') and not detail.get('paused')
            and not (row.record or {}).get('paused') and row.slug not in venue_excluded_slugs()
        )
    return (
        row.status == Event.Status.LIVE and row.slug not in settings.SEO_EXCLUDED_EVENT_SLUGS
        and row.last_date is not None and event_end(row.last_date, row.start_time, row.end_time) > now
    )


def listing_lookup(placements, *, public=False):
    rows = {}
    for kind in KINDS:
        ids = [row['listingId'] for row in placements if row['kind'] == kind]
        if not ids:
            continue
        queryset = listings(kind).filter(pk__in=ids)
        if public and kind == 'event':
            queryset = queryset.prefetch_related('dates', 'ticket_types')
        rows.update({(kind, str(row.pk)): row for row in queryset})
    return rows


def picker_listings(kind, query):
    now = timezone.now()
    queryset = listings(kind).filter(status='live').order_by('name', 'pk')
    query = query.strip()
    if query:
        search = Q(name__icontains=query) | Q(locality__icontains=query) | Q(category__icontains=query)
        if kind == 'event':
            search |= Q(city__icontains=query)
        queryset = queryset.filter(search)
    choices = []
    for row in queryset.iterator(chunk_size=60):
        if eligible(row, now):
            choices.append({'id': str(row.pk), 'name': row.name, 'locality': row.locality})
            if len(choices) == 40:
                break
    return choices


def admin_placements(settings_obj, today):
    now = timezone.now()
    today = today.isoformat()
    placements = stored_placements(settings_obj)
    rows = listing_lookup(placements)
    out = []
    for placement in sorted(placements, key=lambda entry: entry['priority']):
        row = rows.get(placement_key(placement))
        state = 'active'
        if not placement['active']:
            state = 'inactive'
        elif placement['endDate'] < today:
            state = 'expired'
        elif not eligible(row, now):
            state = 'unavailable'
        elif today < placement['startDate']:
            state = 'scheduled'
        out.append({**placement, 'name': row.name if row else '', 'state': state})
    return out


def _public_card(kind, row):
    if kind == 'event':
        from events.public_views import event_summary
        event = event_summary(row, {})
        return {
            'price': event['fromPrice'], 'unit': '', 'category': event['category'],
            'image': _cover(event), 'location': event['location'] or row.city or row.venue_name,
            'bookable': event['bookable'],
        }
    record = row.record or {}
    return {
        'price': record.get('price'), 'unit': record.get('unit', ''),
        'category': canonical_category(record.get('category') or row.category),
        'image': _cover(record),
        'location': display_place(record.get('location')) or row.locality,
        'bookable': True,
    }


def _cover(record):
    gallery = record.get('gallery')
    candidates = [record.get('image'), *(gallery if isinstance(gallery, list) else [])]
    return next((url for value in candidates if (url := photo(value))), '')


def public_placements(settings_obj, today):
    today = today.isoformat()
    now = timezone.now()
    active = [
        row for row in stored_placements(settings_obj)
        if row['active'] and row['startDate'] <= today <= row['endDate']
    ]
    listings_by_key = listing_lookup(active, public=True)
    cards = []
    for placement in sorted(active, key=lambda row: row['priority']):
        kind, pk = placement_key(placement)
        row = listings_by_key.get((kind, pk))
        if eligible(row, now):
            cards.append({
                'kind': kind, 'id': pk, 'name': row.name, 'slug': row.slug,
                **_public_card(kind, row),
            })
    return cards

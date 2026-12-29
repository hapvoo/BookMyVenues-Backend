"""Anonymous public-page data shared by rendering, discovery and sitemaps."""

import uuid
from collections import defaultdict
from datetime import timedelta

from django.conf import settings
from django.db.models import Max
from django.utils import timezone
from django.utils.text import slugify

from bookings.slots import today_ist
from events.lifecycle import event_end
from events.models import Event

from .models import Listing, ListingSlugAlias
from .places import display_place
from .taxonomy import canonical_category, category_group, sub_categories_for

BOX_CRICKET_GUIDE = 'box-cricket-warangal-hanamkonda'
CITIES_IN_GUIDE = {'warangal', 'hanamkonda'}
DIRECTORY_PAGE_SIZE = 36
EVENT_PAGE_SIZE = 24

STATIC_PAGES = {
    '/home': 'HAPVOO venue booking',
    '/events': 'Upcoming events and tickets',
    '/about-us': 'About HAPVOO',
    '/contact-us': 'Contact HAPVOO',
    '/list-your-venue': 'List your venue',
    '/privacy-policy': 'Privacy policy',
    '/terms-and-conditions': 'Terms and conditions',
    '/cancellation-refund-policy': 'Cancellation and refund policy',
}

CATEGORY_KEYS = ('celebrate', 'sports', 'gaming', 'resorts', 'fitness')


def public_categories(catalogue):
    """Only real, available parent inventory makes a category indexable."""
    return [key for key in CATEGORY_KEYS if any(
        row['card']['categoryGroup'] == key and not row['card']['paused'] for row in catalogue
    )]

# Each entry has a customer-facing search intent and a verified taxonomy
# match. The two sport-specific guides use activities saved on the venue.
DISCOVERY_CATEGORIES = (
    ('box-cricket', 'Box cricket', None, 'Box Cricket'),
    ('private-theatres', 'Private theatres', 'Private theatre', None),
    ('gaming-zones', 'Gaming zones', 'Playstation', 'Gaming Zone'),
    ('party-venues', 'Party venues', 'Party hall', None),
    ('sports-venues', 'Sports venues', 'Play zone', None),
    ('resorts', 'Resorts', 'Resort', None),
    ('gyms', 'Gyms', 'Gym', None),
)


def mapping(value):
    return value if isinstance(value, dict) else {}


def string(value):
    return ' '.join(value.split()) if isinstance(value, str) else ''


def venue_excluded_slugs():
    return {'test-venue', *settings.SEO_EXCLUDED_VENUE_SLUGS}


def unit_parent(listing):
    return string(mapping(mapping(listing.record).get('detail')).get('unitOf'))


def seo_venues():
    return (Listing.objects.filter(status=Listing.Status.LIVE, deleted_at__isnull=True)
            .exclude(slug__in={'', *venue_excluded_slugs()}))


def resolve_venue(ref, queryset, *, allow_name=False):
    """Accept current and former slugs plus the already supported UUID."""
    listing = queryset.filter(slug=ref).first()
    if listing is not None:
        return listing
    try:
        venue_id = uuid.UUID(ref)
    except ValueError:
        venue_id = None
    if venue_id:
        listing = queryset.filter(pk=venue_id).first()
        if listing is not None:
            return listing
    alias = ListingSlugAlias.objects.filter(slug=ref).values('listing_id')
    listing = queryset.filter(pk__in=alias).first()
    if listing is None and allow_name:
        matches = list(queryset.filter(name__iexact=ref)[:2])
        return matches[0] if len(matches) == 1 else None
    return listing


def scalars(source, names):
    source = mapping(source)
    return {name: source[name] for name in names.split()
            if name in source and isinstance(source[name], (str, bool, int, float, type(None)))}


def scalar_list(source, name):
    values = mapping(source).get(name)
    return [value for value in values if type(value) in (str, int, float)] if isinstance(values, list) else []


def rows(source, name, fields, *, list_fields=()):
    values = mapping(source).get(name)
    if not isinstance(values, list):
        return []
    return [
        {**scalars(row, fields), **{key: scalar_list(row, key) for key in list_fields if key in row}}
        for row in values if isinstance(row, dict)
    ]


def photo(value):
    if not isinstance(value, str):
        return ''
    # Public media is either same-origin or HTTPS. Omit temporary signed
    # object URLs so access tokens cannot enter an indexable document.
    if value.startswith(('https://', '/')) and not value.startswith('//') and '\\' not in value:
        if '/object/sign/' not in value.lower() and not any(key in value.lower() for key in ('token=', 'signature=', 'x-amz-')):
            return value
    return ''


def offer_rows(source):
    return rows(source, 'offers', 'id title code type value minAmount maxDiscount expiry enabled managed requiresCode automatic originalPrice sellingPrice percent buy free serviceKey ticketKey')


def venue_card(public):
    """Only fields consumed by the anonymous venue card and filters."""
    return {
        **scalars(public, 'id slug name category categoryGroup city locality location state price weekendPrice '
                          'unit meta rating ratingCount status paused'),
        'city': display_place(string(public.get('city'))),
        'location': display_place(string(public.get('location'))),
        'subCategories': scalar_list(public, 'subCategories'),
        'image': photo(public.get('image')),
        'gallery': [photo(url) for url in scalar_list(public, 'gallery') if photo(url)],
        'coordinates': scalars(public.get('coordinates'), 'lat lng') or None,
        'offers': offer_rows(public),
    }


def venue_detail(public):
    """Project the existing detail response onto fields shown on the page."""
    detail = mapping(public.get('detail'))
    public_detail = {
        **scalars(detail, 'address description primaryCategory paused pauseReason unitOf unitLabel unitNoun unitCount '
                           'capacity parking dining extraPersonPrice maxExtraPersons extraHourPrice maxExtraHours '
                           'weekendPrice packageRequired pincode'),
        'mapsLink': photo(detail.get('mapsLink')),
        'timings': scalars(detail.get('timings'), 'open close open24Hours') or None,
        'offers': offer_rows(detail),
        'packages': rows(detail, 'packages', 'label duration details price'),
        'addons': rows(detail, 'addons', 'name price'),
        'sports': rows(detail, 'sports', 'name units price weekendPrice',
                       list_fields=('unitPrices', 'unitWeekendPrices', 'weekendUnitPrices')),
    }
    for key in ('amenities', 'occasions', 'unitPrices', 'unitWeekendPrices', 'weekendUnitPrices'):
        public_detail[key] = scalar_list(detail, key)
    # The existing offering validators drop unknown fields. Reuse them
    # here because older imports and direct admin edits can predate them.
    from offerings.schema import CLEANERS, OfferingError, offering_kind
    kind = offering_kind(public)
    if kind and isinstance(detail.get(kind), dict):
        try:
            block = CLEANERS[kind](detail[kind], detail)
        except OfferingError:
            block = {}
        if kind == 'surprise':
            block['logo'] = photo(block.get('logo'))
            for key in ('auditoriumImages', 'exteriorImages', 'screenImages'):
                block[key] = [url for url in map(photo, block.get(key, [])) if url]
        public_detail[kind] = block
    business = mapping(public.get('business'))
    schedule = None
    if business:
        hours = business.get('hours')
        schedule = {
            **scalars(business, 'timingsLabel bookingInstructions'),
            'hours': {key: rows(hours, key, 'start end') for key in map(str, range(7))} if isinstance(hours, dict) else None,
            'closures': rows(business, 'closures', 'from to reason'),
            'specialHours': [
                {**scalars(day, 'date note'), 'periods': rows(day, 'periods', 'start end')}
                for day in business.get('specialHours', []) if isinstance(day, dict)
            ],
        }
    return {
        **venue_card(public),
        **scalars(public, 'pincode hoursPublished packageRequired priceRulesActive'),
        'publicUpdatedAt': public.get('publicUpdatedAt'),
        'detail': public_detail,
        'business': schedule,
    }


def venue_index():
    """Collect lightweight canonical rows once per request, newest first."""
    catalogue = []
    listings = (seo_venues().select_related('business_settings')
                .defer('review_checks', 'review_notes', 'review_timeline').order_by('-created_at', 'slug'))
    for listing in listings.iterator(chunk_size=500):
        record = mapping(listing.record)
        if unit_parent(listing) or not string(record.get('name') or listing.name):
            continue
        detail = mapping(record.get('detail'))
        category = canonical_category(record.get('category') or listing.category)
        from .managed_offers import active_public
        active = active_public(listing)
        card = venue_card({
            **record, 'id': str(listing.id), 'slug': listing.slug, 'name': record.get('name') or listing.name,
            'category': category, 'categoryGroup': category_group(category), 'subCategories': sub_categories_for(listing),
            'locality': record.get('locality') or listing.locality,
            'status': listing.status, 'paused': bool(detail.get('paused', record.get('paused'))),
            'offers': active if active is not None else detail.get('offers'), 'coordinates': {'lat': listing.latitude, 'lng': listing.longitude},
        })
        card['amenities'] = scalar_list(detail, 'amenities')
        business = getattr(listing, 'business_settings', None)
        touched = max(filter(None, (listing.public_updated_at, business.updated_at if business else None)), default=None)
        catalogue.append({'card': card, 'updatedAt': touched})
    return catalogue


def discovery_index(catalogue):
    """Publish comparisons with at least two distinct venues per place."""
    matches = defaultdict(list)
    cricket = []
    for entry in catalogue:
        venue = entry['card']
        city = venue['city']
        if not city or venue['paused'] or not slugify(city):
            continue
        for key, label, category, activity in DISCOVERY_CATEGORIES:
            if venue['category'] != category and activity not in venue['subCategories']:
                continue
            matches[(key, label, slugify(city))].append(entry)
            if key == 'box-cricket' and city.casefold() in CITIES_IN_GUIDE:
                cricket.append(entry)
    result = {}
    if len(cricket) >= 2 and len({row['card']['city'].casefold() for row in cricket}) >= 2:
        result[BOX_CRICKET_GUIDE] = {
            'slug': BOX_CRICKET_GUIDE, 'category': 'Box cricket', 'place': 'Warangal & Hanamkonda',
            'rows': cricket,
        }
    seen = set()
    priority = {category[0]: index for index, category in enumerate(DISCOVERY_CATEGORIES)}
    for (category_slug, category, city_slug), entries in sorted(matches.items(), key=lambda item: priority[item[0][0]]):
        states = {string(entry['card'].get('state')).casefold() for entry in entries} - {''}
        inventory = (city_slug, frozenset(entry['card']['slug'] for entry in entries))
        if len(entries) < 2 or len(states) > 1 or inventory in seen:
            continue
        seen.add(inventory)
        slug = f'{category_slug}-{city_slug}'
        result[slug] = {'slug': slug, 'category': category, 'place': entries[0]['card']['city'], 'rows': entries}
    return dict(sorted(result.items()))


def guide_link(guide):
    return {key: guide[key] for key in ('slug', 'category', 'place')}


def event_index():
    now = timezone.now()
    yesterday = today_ist() - timedelta(days=1)
    candidates = (Event.objects.filter(status=Event.Status.LIVE, dates__date__gte=yesterday)
                  .exclude(slug__in={'', *settings.SEO_EXCLUDED_EVENT_SLUGS})
                  .annotate(last_date=Max('dates__date'))
                  .only('slug', 'name', 'start_time', 'end_time', 'public_updated_at')
                  .order_by('last_date', 'slug'))
    return [event for event in candidates.iterator(chunk_size=500)
            if event_end(event.last_date, event.start_time, event.end_time) > now]


def md_label(value):
    return string(value).replace('\\', '\\\\').replace('[', '\\[').replace(']', '\\]').replace('<', '&lt;').replace('>', '&gt;')

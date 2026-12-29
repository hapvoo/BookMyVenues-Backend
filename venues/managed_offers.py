"""The managed offer catalogue for exclusive slots and other offerings.

A physical venue's unit siblings share its catalogue and redemption limits.
The original detail.offers JSON remains readable for legacy listings until
management is explicitly enabled. Funding/IDs are never accepted from a
vendor-provided record.
"""
from uuid import UUID, uuid5

from django.db.models import Q

from bookings.holds import expires_at, is_live, live_hold_q
from bookings.models import Booking
from bookings.offer_rules import applications, choose, lifecycle, parse_rule, public_rule, reconcile, usage_totals
from bookings.ratings import venue_set_ids
from bookings.slots import SlotError

from .models import Listing


def catalogue_listing(listing, *, lock=False):
    parent = str((listing.record.get('detail') or {}).get('unitOf') or '')
    query = Listing.objects.select_for_update() if lock else Listing.objects
    if parent:
        try:
            base = query.filter(pk=UUID(parent), vendor_id=listing.vendor_id).first()
        except ValueError:
            base = None
        if base is not None:
            return base
    return query.get(pk=listing.pk) if lock else listing


def lock_listing(listing):
    """Lock the catalogue before a child resource; all offer reservations for
    a venue set are serialised even when different pitches are selected."""
    base = catalogue_listing(listing, lock=True)
    return base if base.pk == listing.pk else Listing.objects.select_for_update().get(pk=listing.pk)


def _price(raw):
    try:
        return int(str(raw).replace(',', ''))
    except (ValueError, TypeError):
        return None


def targets(record):
    from offerings.schema import offering_kind
    detail = record.get('detail') or {}
    kind = offering_kind(record)
    services = []
    if kind == 'resort' and detail.get(kind):
        for row in detail[kind].get('packages', []):
            if row.get('enabled') and row.get('price') is not None:
                services.append(dict(key=row['id'], label=row['name'], price=_price(row['price']), childPrice=_price(row.get('childPrice')),
                                     admission=row['pricing'] in ('per_person', 'per_hour'), hourly=row['pricing'] == 'per_hour'))
    elif kind == 'fitness' and detail.get(kind):
        for row in detail[kind].get('plans', []):
            if row.get('enabled') and row.get('price') is not None:
                services.append(dict(key=row['id'], label=row['name'], price=_price(row['price']), admission=False))
    elif kind == 'surprise' and detail.get(kind):
        block = detail[kind]
        for occasion in block.get('occasions', []):
            price = (block.get('occasionPrices') or {}).get(occasion, block.get('price'))
            if price:
                services.append(dict(key=occasion, label=occasion, price=_price(price), admission=False))
    else:
        try:
            rate = int(str(record.get('price') or '0').replace(',', ''))
        except ValueError:
            rate = 0
        if rate > 0:
            services.append(dict(key='hourly', label='Hourly venue rate', price=rate, admission=False, hourly=True))
    return services


def legacy_catalog(listing):
    raw = (listing.record.get('detail') or {}).get('offers') or []
    result = []
    for index, entry in enumerate(raw if isinstance(raw, list) else []):
        if not isinstance(entry, dict) or entry.get('type') not in ('percent', 'flat'):
            continue
        try:
            offer = parse_rule(entry, allowed=('percent', 'flat'))
        except SlotError:
            continue
        identifier = str(uuid5(listing.pk, f'legacy-offer:{index}'))
        offer.update(id=identifier, source='vendor', createdBy=str(listing.vendor_id),
                     modifiedBy=str(listing.vendor_id), createdAt=listing.created_at.isoformat(),
                     modifiedAt=listing.updated_at.isoformat(), archived=False, legacy=True)
        result.append(offer)
    return result


def editable_catalog(listing):
    return listing.managed_offers if listing.managed_offers is not None else legacy_catalog(listing)


def configure(listing, raw, *, admin, user, record=None, keep_other_admin=False):
    record = listing.record if record is None else record
    options = targets(record)
    by_key = {option['key']: option for option in options}
    admission = any(o['admission'] for o in options)
    allowed = ('percent', 'flat', 'price', 'quantity', 'bogo') if admission else ('percent', 'flat', 'price')

    def price_for(key, service):
        if not service and len(options) == 1:
            service = options[0]['key']
        option = by_key.get(service)
        if option is None:
            return None
        if option['admission'] and not key:
            return None
        return (option.get('childPrice') if option.get('childPrice') is not None else option['price']) if key == 'child' else option['price']

    def validate_target(offer):
        service = offer['serviceKey']
        option = by_key.get(service)
        if service and option is None:
            raise SlotError('The selected bookable service does not exist.')
        if (offer['type'] in ('bogo', 'quantity') or offer['ticketKey']) and option is not None and not option['admission']:
            raise SlotError('Ticket quantity offers require an admission-based service.')
        if offer['type'] == 'price':
            if not service and len(options) == 1:
                offer['serviceKey'] = options[0]['key']
            elif not service:
                raise SlotError('Choose a service for discounted pricing.')

    existing = editable_catalog(listing) if listing.pk and not listing._state.adding else []
    # Form publication is a compatibility route. An older form carries only
    # its vendor rows, so it cannot accidentally remove admin promotions.
    if keep_other_admin and admin:
        identifiers = {entry.get('id') for entry in raw if isinstance(entry, dict)}
        raw = [*raw, *(o for o in existing if o['source'] == 'platform' and not o.get('archived') and o['id'] not in identifiers)]
    if keep_other_admin and not admin and listing.managed_offers is not None and isinstance(raw, list):
        # A stale pre-managed draft may omit the server-issued ID. Match its
        # unchanged identity rather than accidentally allocating a new cap.
        def identity(offer):
            return (str(offer.get('code') or '').strip().upper(), str(offer.get('title') or '').strip().casefold(),
                    offer.get('type'), offer.get('ticketKey') or '', offer.get('serviceKey') or '')
        identities = {identity(o): o['id'] for o in existing if o['source'] == 'vendor' and not o.get('archived')}
        raw = [{**entry, 'id': entry.get('id') or identities.get(identity(entry))} if isinstance(entry, dict) else entry for entry in raw]
    if listing.managed_offers is None and existing and isinstance(raw, list):
        by_identity = {(o['code'], o['title'].casefold()): o['id'] for o in existing}
        raw = [{**entry, 'id': entry.get('id') or by_identity.get((str(entry.get('code') or '').strip().upper(), str(entry.get('title') or '').strip().casefold()))} if isinstance(entry, dict) else entry for entry in raw]
    listing.managed_offers = reconcile(raw, existing, admin=admin, user=user, allowed=allowed,
                                       ticket_keys=('adult', 'child') if admission else (), price_for=price_for,
                                       validate_target=validate_target)


def editable_record_offers(listing):
    return [o for o in editable_catalog(listing) if o['source'] == 'vendor' and not o.get('archived')]


def standing(listing, offer, *, exclude=None, user=None):
    query = Booking.objects.filter(listing_id__in=venue_set_ids(listing)).filter(Q(status__in=('confirmed', 'refund_pending')) | live_hold_q())
    identity = Q(offer__id=offer['id'], offer__scope='listing') | Q(offer_allocations__offer_id=offer['id'])
    if offer.get('legacy'):
        old = Q(offer__code__iexact=offer['code']) if offer['code'] else Q(offer__title__iexact=offer['title'])
        identity |= old & ~Q(offer__source='platform') & Q(offer__scope__isnull=True)
    query = query.filter(identity).exclude(pk=exclude)
    if user is not None:
        query = query.filter(user=user)
    return query.distinct()


def usage(listing, offer, *, exclude=None):
    totals = usage_totals(standing(listing, offer, exclude=exclude), offer['id'], discount_field='discount_amount')
    return totals['count'], totals['units']


def remaining(listing, offer, user=None, *, public=False, exclude=None):
    if lifecycle(offer) != 'active':
        return 0
    if offer.get('perUserLimit') and not public:
        if user is None or standing(listing, offer, exclude=exclude, user=user).count() >= offer['perUserLimit']:
            return 0
    if not (offer.get('redemptionLimit') or offer.get('ticketLimit')):
        return 1_000_000
    count, units = usage(listing, offer, exclude=exclude)
    if offer.get('redemptionLimit') and count >= offer['redemptionLimit']:
        return 0
    return max(0, offer['ticketLimit'] - units) if offer.get('ticketLimit') else 1_000_000


def active_public(listing):
    base = catalogue_listing(listing)
    if base.managed_offers is None:
        return None
    rows = []
    options = {target['key']: target for target in targets(base.record)}
    for offer in base.managed_offers:
        if offer.get('serviceKey') and offer['serviceKey'] not in options:
            continue
        if offer['type'] in ('bogo', 'quantity') and not any(option['admission'] for option in options.values()):
            continue
        if remaining(base, offer, public=True):
            row = public_rule(offer)
            if offer['type'] == 'price':
                target = options.get(offer['serviceKey'])
                if target is None:
                    continue
                normal = target.get('childPrice') if offer['ticketKey'] == 'child' else target['price']
                if normal is None:
                    normal = target['price']
                if normal is None or normal <= offer['sellingPrice']:
                    continue
                row['originalPrice'] = normal
            # The legacy frontend offer utility still consumes value/expiry.
            row.update(managed=True, value=offer.get('percent', offer.get('value', offer.get('sellingPrice', 0))), expiry=offer.get('expiresOn') or '')
            rows.append(row)
    return rows


def management_offers(listing, *, vendor_only=False):
    rows = []
    for offer in editable_catalog(listing):
        if offer.get('archived') or (vendor_only and offer['source'] != 'vendor'):
            continue
        totals = usage_totals(standing(listing, offer), offer['id'], discount_field='discount_amount')
        state = lifecycle(offer)
        if state == 'active' and ((offer.get('redemptionLimit') and totals['count'] >= offer['redemptionLimit']) or (offer.get('ticketLimit') and totals['units'] >= offer['ticketLimit'])):
            state = 'exhausted'
        rows.append({**offer, 'status': state, 'redemptions': totals['confirmed'], 'reservedRedemptions': totals['count'] - totals['confirmed'], 'totalDiscount': totals['savings']})
    return rows


def apply(listing, items, request=None, user=None, *, exclude=None, automatic=True):
    """None means the legacy catalogue still owns this listing. Otherwise a
    snapshot (possibly empty) and allocation mapping is returned."""
    base = catalogue_listing(listing)
    if base.managed_offers is None:
        return None
    request = request if isinstance(request, dict) else {}
    offers = [o for o in base.managed_offers if (automatic or request.get('id') or request.get('code'))
              and (o['type'] not in ('bogo', 'quantity') or any(i.get('admission') for i in items))]
    snapshot, lines = choose(offers, items, lambda offer: remaining(base, offer, user, exclude=exclude),
                             coupon=request.get('code') or '', explicit_id=request.get('id'))
    if snapshot:
        snapshot['scope'] = 'listing'
        snapshot['catalogueId'] = str(base.pk)
    return snapshot, lines


def held_offer_available(booking, *, captured_at=None):
    snapshot = booking.offer or {}
    if snapshot.get('scope') != 'listing' or not snapshot.get('id') or is_live(booking):
        return True
    if booking.listing_id is None:
        return False
    base = catalogue_listing(booking.listing)
    deadline = expires_at(booking)
    within_window = bool(captured_at and deadline and booking.created_at <= captured_at <= deadline)
    for entry in applications(snapshot):
        current = next((o for o in base.managed_offers or [] if o['id'] == entry['id']), entry)
        if not within_window and (lifecycle(entry) != 'active' or lifecycle(current) != 'active'):
            return False
        count, units = usage(base, entry, exclude=booking.pk)
        for offer in (entry, current):
            if offer.get('redemptionLimit') and count >= offer['redemptionLimit']:
                return False
            if offer.get('ticketLimit') and units + entry['discountedTickets'] > offer['ticketLimit']:
                return False
            if offer.get('perUserLimit') and booking.user_id and standing(base, entry, exclude=booking.pk, user=booking.user).count() >= offer['perUserLimit']:
                return False
    return True

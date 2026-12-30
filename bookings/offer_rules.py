"""Offer rules shared by event, hourly and admission-based checkouts.

Money is represented in the application's existing whole-rupee units. Decimal
rounding is deliberate: it matches the existing half-even pricing convention.
The caller supplies authoritative pricing lines, usage and target permissions.
"""
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_EVEN
from uuid import UUID, uuid4

from django.db.models import Count, IntegerField, Q, Sum
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django.utils import timezone

from .slots import IST, SlotError

KINDS = ('percent', 'quantity', 'bogo', 'price', 'flat')


def integer(raw, label, minimum=0, maximum=1_000_000):
    try:
        value = int(str(raw))
    except (ValueError, TypeError):
        raise SlotError(f'{label} must be a whole number.') from None
    if not minimum <= value <= maximum:
        raise SlotError(f'{label} must be between {minimum} and {maximum}.')
    return value


def money(value):
    return int(Decimal(value).quantize(Decimal('1'), rounding=ROUND_HALF_EVEN))


def percentage(amount, percent):
    return money(Decimal(amount) * Decimal(percent) / 100)


def date_value(raw):
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw)).isoformat()
    except ValueError:
        raise SlotError('Offer dates must use YYYY-MM-DD.') from None


def datetime_value(raw):
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(str(raw))
        if value.tzinfo is None:
            value = value.replace(tzinfo=IST)
        return value.astimezone(IST).isoformat(timespec='minutes')
    except (ValueError, TypeError):
        raise SlotError('Offer date and time must be valid.') from None


def flag(entry, key, default):
    value = entry.get(key, default)
    if not isinstance(value, bool):
        raise SlotError(f'{key} must be true or false.')
    return value


def parse_rule(entry, *, allowed=KINDS, ticket_keys=(), price_for=None, admin=False, previous=None):
    previous = previous or {}
    kind = entry.get('type')
    if kind not in allowed:
        raise SlotError('This offer type is not supported for the selected service.')
    key = str(entry.get('ticketKey') or '')
    if key and key not in ticket_keys:
        raise SlotError('Offer ticket category does not exist.')
    code = str(entry.get('code') or '').strip().upper()
    if len(code) > 40 or any(not (c.isalnum() or c in '-_') for c in code):
        raise SlotError('Use up to 40 letters, numbers, hyphens or underscores for the coupon code.')
    automatic = flag(entry, 'automatic', not code)
    if not automatic and not code:
        raise SlotError('A manually applied offer requires a coupon code.')
    start, end = date_value(entry.get('startsOn')), date_value(entry.get('expiresOn') or entry.get('expiry'))
    starts_at, expires_at = datetime_value(entry.get('startsAt')), datetime_value(entry.get('expiresAt'))
    if (start and end and start > end) or (starts_at and expires_at and starts_at >= expires_at):
        raise SlotError('Offer expiry cannot precede its start date.')
    if start and expires_at and start > expires_at[:10] or starts_at and end and starts_at[:10] > end:
        raise SlotError('Offer expiry cannot precede its start date.')
    defaults = {'percent': 'Discount', 'quantity': 'Quantity discount', 'bogo': 'Free tickets', 'price': 'Early Bird', 'flat': 'Discount', 'amount': 'Amount-Based Discounts'}
    offer = dict(
        title=str(entry.get('title') or '').strip()[:100] or defaults[kind],
        description=str(entry.get('description') or '').strip()[:500],
        terms=str(entry.get('terms') or '').strip()[:1000],
        type=kind, ticketKey=key, serviceKey=str(entry.get('serviceKey') or '').strip()[:100], code=code,
        enabled=flag(entry, 'enabled', True), automatic=automatic,
        startsOn=start, expiresOn=end, startsAt=starts_at, expiresAt=expires_at,
        redemptionLimit=integer(entry.get('redemptionLimit') or 0, 'Redemption limit'),
        ticketLimit=integer(entry.get('ticketLimit') or 0, 'Discounted unit limit'),
        perUserLimit=integer(entry.get('perUserLimit') or 0, 'Per-user limit'),
        minAmount=integer(entry.get('minAmount') or 0, 'Minimum spend'),
        maxDiscount=integer(entry.get('maxDiscount') or 0, 'Maximum discount'),
        priority=integer(entry.get('priority') or 0, 'Priority', 0, 1000) if admin else previous.get('priority', 0),
        allowStacking=flag(entry, 'allowStacking', False) if admin and kind == 'price' else False,
    )
    if kind == 'percent':
        offer['percent'] = integer(entry.get('percent', entry.get('value')), 'Discount percentage', 1, 100)
    elif kind == 'flat':
        offer['value'] = integer(entry.get('value'), 'Discount amount', 1)
    elif kind == 'bogo':
        offer['buy'] = integer(entry.get('buy'), 'Paid quantity', 1, 1000)
        offer['free'] = integer(entry.get('free'), 'Free quantity', 1, 1000)
        free_key = str(entry.get('freeTicketKey') or '')
        if free_key and (not key or free_key not in ticket_keys):
            raise SlotError('Choose valid paid and free categories.')
        offer.update(freeTicketKey=free_key, repeatable=flag(entry, 'repeatable', True),
                     maxFree=integer(entry.get('maxFree') or 0, 'Maximum free units', 0, 1000))
    elif kind == 'price':
        offer['sellingPrice'] = integer(entry.get('sellingPrice', entry.get('value')), 'Selling price')
        reference = price_for(key, offer['serviceKey']) if price_for else None
        if reference is None or reference <= offer['sellingPrice']:
            raise SlotError('Discounted price must be below the normal price for the selected service.')
        offer['originalPrice'] = reference
    else:
        amount_based = kind == 'amount'
        range_label = 'Amount' if amount_based else 'Quantity'
        maximum = 20_000_000 if amount_based else 1000  # maximum event ticket subtotal / quantity
        ranges = entry.get('ranges')
        if not isinstance(ranges, list) or not ranges or (not amount_based and len(ranges) > 30):
            raise SlotError(f'Provide at least one {range_label.lower()} range.')
        parsed = []
        for band in ranges:
            if not isinstance(band, dict):
                raise SlotError(f'Invalid {range_label.lower()} range.')
            low = integer(band.get('min'), 'Range minimum', 1, maximum)
            high = None if band.get('max') in (None, '') else integer(band['max'], 'Range maximum', low, maximum)
            if amount_based:
                parsed.append(dict(min=low, max=high, discount=integer(band.get('discount'), 'Range discount', 1, low)))
            else:
                parsed.append(dict(min=low, max=high, percent=integer(band.get('percent'), 'Range discount', 1, 100)))
        parsed.sort(key=lambda band: band['min'])
        if any(a['max'] is None or a['max'] >= b['min'] for a, b in zip(parsed, parsed[1:])):
            raise SlotError(f'{range_label} ranges cannot overlap.')
        offer['ranges'] = parsed
    return offer


def kind_unchanged_for_stacking(offer, previous):
    # An admin approves a particular slashed price. A vendor cannot transfer
    # that permission to different pricing, scope, validity or limits.
    keys = ('type', 'ticketKey', 'serviceKey', 'sellingPrice', 'startsOn', 'expiresOn', 'startsAt', 'expiresAt',
            'redemptionLimit', 'ticketLimit', 'perUserLimit', 'automatic', 'code')
    return offer['type'] == 'price' and previous.get('allowStacking') and all(offer.get(k) == previous.get(k) for k in keys)


def reconcile(raw, existing, *, admin, user, allowed=KINDS, ticket_keys=(), price_for=None, validate_target=None):
    """Replace the caller's editable catalogue, archive removed offers, and
    preserve server-owned identity, funding and actor metadata on edits."""
    if not isinstance(raw, list) or len(raw) > 30:
        raise SlotError('Provide at most 30 offers.')
    old = {o['id']: o for o in existing}
    offers, seen = [], set()
    now = timezone.now().isoformat()
    actor = str(user.pk) if user is not None else ''
    for entry in raw:
        if not isinstance(entry, dict):
            raise SlotError('Each offer must be an object.')
        raw_id = entry.get('id')
        if raw_id:
            try:
                identifier = str(UUID(str(raw_id)))
            except (ValueError, TypeError):
                raise SlotError('Invalid offer ID.') from None
            if identifier not in old or old[identifier].get('archived') or (not admin and old[identifier]['source'] != 'vendor'):
                raise SlotError('Unknown or unauthorized offer ID.')
        else:
            identifier = str(uuid4())
        if identifier in seen:
            raise SlotError('Duplicate offer ID.')
        seen.add(identifier)
        previous = old.get(identifier, {})
        offer = parse_rule(entry, allowed=allowed, ticket_keys=ticket_keys, price_for=price_for, admin=admin, previous=previous)
        if validate_target:
            validate_target(offer)
        offer.update(id=identifier, source=previous.get('source', 'platform' if admin else 'vendor'),
                     createdBy=previous.get('createdBy', actor), createdAt=previous.get('createdAt', now), archived=False)
        if previous.get('legacy'):
            offer['legacy'] = True
        if not admin and kind_unchanged_for_stacking(offer, previous):
            offer['allowStacking'] = bool(previous.get('allowStacking'))
        if all(previous.get(key) == value for key, value in offer.items()):
            offer.update(modifiedBy=previous.get('modifiedBy', actor), modifiedAt=previous.get('modifiedAt', now))
        else:
            offer.update(modifiedBy=actor, modifiedAt=now)
        offers.append(offer)
    for identifier, previous in old.items():
        if identifier in seen:
            continue
        if previous.get('archived') or (not admin and previous['source'] == 'platform'):
            offers.append(previous)
        else:
            offers.append({**previous, 'enabled': False, 'archived': True, 'modifiedBy': actor, 'modifiedAt': now})
    previous_active = sum(o['source'] == 'vendor' and o['enabled'] and not o.get('archived') for o in old.values())
    vendor_limit = max(1, previous_active) if admin else 1
    if sum(o['source'] == 'vendor' and o['enabled'] and not o.get('archived') for o in offers) > vendor_limit:
        raise SlotError('Only one active vendor offer is allowed per listing.')
    codes = [o['code'] for o in offers if o['code'] and o['enabled'] and not o.get('archived')]
    if len(codes) != len(set(codes)):
        raise SlotError('Active coupon codes must be unique for this listing.')
    return offers


def lifecycle(offer, now=None):
    if not offer.get('enabled', True) or offer.get('archived'):
        return 'disabled'
    local = (now or timezone.now()).astimezone(IST)
    today = local.date().isoformat()
    if (offer.get('startsOn') and today < offer['startsOn']) or (offer.get('startsAt') and local < datetime.fromisoformat(offer['startsAt'])):
        return 'upcoming'
    if (offer.get('expiresOn') and today > offer['expiresOn']) or (offer.get('expiresAt') and local >= datetime.fromisoformat(offer['expiresAt'])):
        return 'expired'
    return 'active'


def _unit_prices(item):
    return list(item.get('unitPrices') or [item['price']] * item['qty'])


def _eligible(offer, items):
    return [i for i in items if (not offer.get('ticketKey') or i['key'] == offer['ticketKey'])
            and (not offer.get('serviceKey') or i.get('serviceKey') == offer['serviceKey'])]


def _allocation(prices, reductions, free=()):
    result = list(prices)
    indices = []
    for index, amount in reductions.items():
        if amount:
            result[index] -= amount
            indices.append(index)
    return {'discount': sum(reductions.values()), 'indices': indices, 'freeIndices': list(free), 'unitPrices': result}


def candidate(offer, items, remaining):
    """Compute an offer on current net unit prices without mutating inputs.

    Integer allocation preserves every rupee and accounts for free tickets
    inside the customer's requested units, including limited-price groups.
    """
    if sum(sum(_unit_prices(item)) for item in items) < offer.get('minAmount', 0):
        return 0, 0, {}
    eligible = sorted(_eligible(offer, items), key=lambda item: (-max(_unit_prices(item), default=0), item['key']))
    quantity = sum(i['qty'] for i in eligible)
    percent = offer.get('percent', 0)
    if offer['type'] == 'quantity':
        percent = next((r['percent'] for r in offer['ranges'] if r['min'] <= quantity and (r['max'] is None or quantity <= r['max'])), 0)
    lines = {}
    units = 0
    cap = offer.get('maxDiscount') or 10**15
    if offer['type'] == 'bogo':
        remaining = min(remaining, offer.get('maxFree') or remaining)
        cross_key = offer.get('freeTicketKey')
        cross = cross_key and cross_key != offer.get('ticketKey')
        free_items = [i for i in items if i['key'] == cross_key and (not offer.get('serviceKey') or i.get('serviceKey') == offer['serviceKey'])] if cross else eligible
        group_budget = quantity // offer['buy'] if cross else remaining // offer['free']
        if not offer.get('repeatable', True):
            group_budget = min(group_budget, 1)
        for item in free_items:
            prices = _unit_prices(item)
            divisor = offer['free'] if cross else offer['buy'] + offer['free']
            groups = min(item['qty'] // divisor, remaining // offer['free'], group_budget)
            possible = sorted(range(len(prices)), key=lambda index: (-prices[index], -index))
            while groups and sum(prices[i] for i in possible[:groups * offer['free']]) > cap:
                groups -= 1
            free = possible[:groups * offer['free']]
            savings = sum(prices[i] for i in free)
            if free and savings:
                lines[item['key']] = _allocation(prices, {i: prices[i] for i in free}, free)
                remaining -= len(free)
                group_budget -= groups
                units += len(free)
                cap -= savings
    else:
        if offer['type'] == 'flat':
            cap = min(cap, offer['value'])
        elif offer['type'] == 'amount':
            subtotal = sum(sum(_unit_prices(item)) for item in eligible)
            discount = next((r['discount'] for r in offer['ranges']
                             if r['min'] <= subtotal and (r['max'] is None or subtotal <= r['max'])), 0)
            cap = min(cap, discount, subtotal)
        if offer['type'] == 'price':
            # A fixed selling price is a price, not a capped coupon.
            cap = 10**15
        for item in eligible:
            prices = _unit_prices(item)
            indices = sorted(range(len(prices)), key=lambda index: (-prices[index], index))[:remaining]
            if offer['type'] == 'price':
                selling = offer['sellingPrice']
                if item.get('hourlyMinutes'):
                    selling = money(Decimal(selling) * item['hourlyMinutes'] / 60)
                reductions = {i: max(0, prices[i] - selling) for i in indices}
            elif offer['type'] in ('flat', 'amount'):
                reductions = {i: prices[i] for i in indices}
            else:
                # Half-even line discount, distributed by largest fractional
                # remainder so the unit prices always sum to the line total.
                reductions = {i: prices[i] * percent // 100 for i in indices}
                missing = percentage(sum(prices[i] for i in indices), percent) - sum(reductions.values())
                for index in sorted(indices, key=lambda i: (-(prices[i] * percent % 100), i))[:missing]:
                    reductions[index] += 1
            capped = {}
            for index in indices:
                amount = min(reductions[index], cap)
                if amount:
                    capped[index] = amount
                    cap -= amount
            if capped:
                lines[item['key']] = _allocation(prices, capped)
                units += len(capped)
                remaining -= len(capped)
    return sum(line['discount'] for line in lines.values()), units, lines


def _application(offer, discount, units, lines):
    snapshot = {key: value for key, value in offer.items() if key not in ('createdBy', 'createdAt', 'modifiedBy', 'modifiedAt', 'archived')}
    snapshot.update(discount=discount, discountedTickets=units, freeTickets=sum(len(line['freeIndices']) for line in lines.values()))
    return snapshot


def _ranking(choice):
    offer, discount, _, _ = choice
    return offer.get('priority', 0), offer['type'] == 'price', discount, offer['id']


def choose(offers, items, remaining_for, *, coupon='', explicit_id=None):
    """Resolve prices first, one winning discount per distinct pricing unit.

    By default one promotional discount is exclusive of slashed prices. An
    administrator may authorize a slashed price to stack one additional
    promotion on the already-reduced prices. All applied price rules must
    permit stacking; no promotion can stack with another promotion.
    """
    if not isinstance(coupon, str):
        raise SlotError('Coupon code must be text.')
    coupon = coupon.strip().upper()
    choices, eligible = [], []
    matched = not (coupon or explicit_id)
    for offer in offers:
        if lifecycle(offer) != 'active':
            continue
        entered = bool(coupon and coupon == offer['code'])
        explicit = explicit_id == offer['id'] and (offer['automatic'] or entered or not offer['code'])
        if not (entered or explicit or offer['automatic']):
            continue
        remaining = remaining_for(offer)
        if not remaining:
            continue
        discount, units, lines = candidate(offer, items, remaining)
        eligible.append((offer, remaining))
        if discount:
            if entered or explicit:
                matched = True
            choices.append((offer, discount, units, lines))
    if not matched:
        raise SlotError('This offer is invalid, expired or unavailable for this selection.', code='INVALID_OFFER')
    if not choices:
        return {}, {}

    working = [{**item, 'unitPrices': _unit_prices(item)} for item in items]
    combined, applications = {}, []

    def apply_choice(choice):
        offer, discount, units, lines = choice
        applications.append(_application(offer, discount, units, lines))
        for item in working:
            allocation = lines.get(item['key'])
            if allocation is None:
                continue
            item['unitPrices'] = allocation['unitPrices']
            previous = combined.get(item['key'], {'discount': 0, 'indices': [], 'freeIndices': [], 'platformDiscount': 0})
            combined[item['key']] = {**allocation, 'discount': previous['discount'] + allocation['discount'],
                                    'indices': sorted(set(previous['indices'] + allocation['indices'])),
                                    'freeIndices': sorted(set(previous['freeIndices'] + allocation['freeIndices'])),
                                    'platformDiscount': previous['platformDiscount'] + (allocation['discount'] if offer['source'] == 'platform' else 0)}

    winner = max(choices, key=_ranking)
    if winner[0]['type'] != 'price':
        apply_choice(winner)
    else:
        # Separate categories can independently have a selling price, without
        # applying two slashed prices to the same ticket or service unit.
        for choice in sorted((c for c in choices if c[0]['type'] == 'price'), key=_ranking, reverse=True):
            if not set(choice[3]) & set(combined):
                apply_choice(choice)
        if all(application.get('allowStacking') for application in applications):
            promotions = []
            for offer, remaining in eligible:
                if offer['type'] != 'price':
                    discount, units, lines = candidate(offer, working, remaining)
                    if discount:
                        promotions.append((offer, discount, units, lines))
            if promotions:
                apply_choice(max(promotions, key=_ranking))

    total = sum(application['discount'] for application in applications)
    platform = sum(application['discount'] for application in applications if application['source'] == 'platform')
    sources = {application['source'] for application in applications}
    snapshot = {**applications[0], 'discount': total, 'platformDiscount': platform, 'vendorDiscount': total - platform,
                'discountedTickets': sum(len(line['indices']) for line in combined.values()),
                'freeTickets': sum(len(line['freeIndices']) for line in combined.values()),
                'source': applications[0]['source'] if len(sources) == 1 else 'mixed',
                'title': ' + '.join(application['title'] for application in applications),
                'code': next((application['code'] for application in applications if coupon and application['code'] == coupon), applications[0]['code']),
                'applicationIds': [application['id'] for application in applications], 'applications': applications}
    return snapshot, combined


def applications(snapshot):
    if not snapshot or not snapshot.get('id'):
        return []
    return snapshot.get('applications') or [snapshot]


def platform_subsidy(snapshot, total_discount):
    snapshot = snapshot or {}
    total_discount = int(total_discount or 0)
    if 'platformDiscount' in snapshot:
        return max(0, min(total_discount, int(snapshot['platformDiscount'])))
    return total_discount if snapshot.get('source') == 'platform' else 0


def public_rule(offer):
    return ({key: value for key, value in offer.items() if key not in ('code', 'source', 'redemptionLimit', 'ticketLimit', 'perUserLimit', 'createdBy', 'createdAt', 'modifiedBy', 'modifiedAt', 'archived', 'legacy')}
            | {'requiresCode': not offer['automatic']})


def usage_totals(queryset, offer_id, *, discount_field=None):
    """Aggregate the allocation ledger and any pre-ledger legacy snapshots.

    The indexed ledger has one row per order/offer. Existing JSON-only rows
    remain readable, and are excluded from the fallback when allocated.
    """
    from .models import Booking, OfferAllocation
    relation = 'booking' if queryset.model is Booking else 'event_order'
    allocations = OfferAllocation.objects.filter(offer_id=offer_id, **{f'{relation}_id__in': queryset.values('pk')})
    confirmed = Q(**{f'{relation}__status': 'confirmed'})
    current = allocations.aggregate(count=Count('pk'), units=Sum('discounted_units', default=0),
                                    confirmed=Count('pk', filter=confirmed), savings=Sum('discount', filter=confirmed, default=0))
    legacy = queryset.model.objects.filter(pk__in=queryset.values('pk')).exclude(pk__in=allocations.values(f'{relation}_id'))
    units = Cast(KeyTextTransform('discountedTickets', 'offer'), IntegerField())
    discount = discount_field or Cast(KeyTextTransform('discount', 'offer'), IntegerField())
    older = legacy.aggregate(count=Count('pk'), units=Sum(units, default=0), confirmed=Count('pk', filter=Q(status='confirmed')),
                             savings=Sum(discount, filter=Q(status='confirmed'), default=0))
    return {key: current[key] + older[key] for key in current}

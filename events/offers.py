from datetime import timedelta
from decimal import Decimal

from django.db.models import Q
from django.utils import timezone

from bookings.offer_rules import applications, choose, lifecycle, money, public_rule, reconcile, usage_totals
from bookings.slots import SlotError
from bookings.views import PENDING_HOLD_MINUTES

from .models import EventOrder


KINDS = ('percent', 'quantity', 'bogo', 'price', 'amount')


def configure(event, body, ticket_rows, *, admin, user=None):
    if admin and 'ticketOrder' in body:
        order = body['ticketOrder']
        if order not in ('custom', 'price_asc', 'price_desc'):
            raise SlotError('Invalid ticket display order.')
        event.ticket_order = order
    if 'offers' not in body:
        return
    prices = ({row['key']: row['price'] for row in ticket_rows} if ticket_rows is not None
              else dict(event.ticket_types.values_list('key', 'price')))

    def validate_target(offer):
        if offer['serviceKey']:
            raise SlotError('Event offers target a ticket category or the entire event.')

    event.offers = reconcile(body['offers'], event.offers or [], admin=admin, user=user,
                             allowed=KINDS, ticket_keys=prices,
                             price_for=lambda key, service: prices.get(key), validate_target=validate_target)


def usage_rows(event, offer_id, exclude=None):
    cutoff = timezone.now() - timedelta(minutes=PENDING_HOLD_MINUTES)
    return (EventOrder.objects.filter(event=event).filter(Q(offer__id=offer_id) | Q(offer_allocations__offer_id=offer_id))
            .exclude(status__in=EventOrder.DEAD_STATUSES)
            .exclude(status='payment_pending', created_at__lt=cutoff)
            .exclude(pk=exclude).distinct())


def usage(event, offer_id, exclude=None):
    totals = usage_totals(usage_rows(event, offer_id, exclude), offer_id)
    return totals['count'], totals['units']


def available(event, offer, user=None, *, public=False):
    if lifecycle(offer) != 'active':
        return None
    if offer.get('perUserLimit') and not public:
        if user is None or usage_rows(event, offer['id']).filter(user=user).count() >= offer['perUserLimit']:
            return None
    if not (offer.get('redemptionLimit') or offer.get('ticketLimit')):
        return 1_000_000
    count, tickets = usage(event, offer['id'])
    if offer.get('redemptionLimit') and count >= offer['redemptionLimit']:
        return None
    remaining = offer['ticketLimit'] - tickets if offer.get('ticketLimit') else 1_000_000
    return remaining if remaining > 0 else None


def apply(event, items, coupon='', user=None):
    snapshot, lines = choose(event.offers or [], items, lambda offer: available(event, offer, user), coupon=coupon or '')
    for item in items:
        if item['key'] not in lines:
            continue
        allocation = lines[item['key']]
        free = len(allocation['freeIndices'])
        item.update(originalSubtotal=item['subtotal'], originalPrice=item['price'], discount=allocation['discount'],
                    freeQty=free, paidQty=item['qty'] - free, discountedQty=len(allocation['indices']),
                    unitPrices=allocation['unitPrices'], freeIndices=allocation['freeIndices'],
                    platformDiscount=allocation['platformDiscount'])
        item['subtotal'] = sum(allocation['unitPrices'])
    return snapshot


def held_offer_available(order, event, *, captured_at=None):
    snapshot = order.offer or {}
    if not snapshot.get('id') or (order.status == 'payment_pending' and not order.hold_expired):
        return True
    within_window = bool(captured_at and order.created_at and order.created_at <= captured_at <= order.created_at + timedelta(minutes=PENDING_HOLD_MINUTES))
    for entry in applications(snapshot):
        current = next((o for o in event.offers if o['id'] == entry['id']), entry)
        if not within_window and (lifecycle(entry) != 'active' or lifecycle(current) != 'active'):
            return False
        count, tickets = usage(event, entry['id'], exclude=order.pk)
        for offer in (entry, current):
            if offer.get('redemptionLimit') and count >= offer['redemptionLimit']:
                return False
            if offer.get('ticketLimit') and tickets + entry['discountedTickets'] > offer['ticketLimit']:
                return False
            if offer.get('perUserLimit') and order.user_id and usage_rows(event, entry['id'], order.pk).filter(user_id=order.user_id).count() >= offer['perUserLimit']:
                return False
    return True


def editable_offers(event, *, vendor_only=False):
    return [offer for offer in event.offers or [] if not offer.get('archived') and (not vendor_only or offer['source'] == 'vendor')]


def management_offers(event, *, vendor_only=False):
    rows = []
    for offer in event.offers or []:
        if offer.get('archived') or (vendor_only and offer['source'] != 'vendor'):
            continue
        totals = usage_totals(usage_rows(event, offer['id']), offer['id'])
        state = lifecycle(offer)
        if state == 'active' and ((offer.get('redemptionLimit') and totals['count'] >= offer['redemptionLimit']) or (offer.get('ticketLimit') and totals['units'] >= offer['ticketLimit'])):
            state = 'exhausted'
        rows.append({**offer, 'status': state, 'redemptions': totals['confirmed'], 'reservedRedemptions': totals['count'] - totals['confirmed'], 'totalDiscount': totals['savings']})
    return rows


def public_offers(event):
    prices = {ticket.key: ticket.price for ticket in event.ticket_types.all() if ticket.is_active}
    rows = []
    for offer in event.offers or []:
        if offer.get('ticketKey') and offer['ticketKey'] not in prices:
            continue
        if offer.get('freeTicketKey') and offer['freeTicketKey'] not in prices:
            continue
        if offer['type'] == 'price' and prices.get(offer['ticketKey'], 0) <= offer['sellingPrice']:
            continue
        if available(event, offer, public=True) is not None:
            row = public_rule(offer)
            if offer['type'] == 'price':
                row['originalPrice'] = prices[offer['ticketKey']]
            rows.append(row)
    return rows


def public_ticket(event, ticket, offers):
    row = ticket.as_record()
    prices = [o for o in offers if o['type'] == 'price' and o['automatic'] and o['ticketKey'] == ticket.key and o['sellingPrice'] < ticket.price]
    if prices:
        offer = max(prices, key=lambda o: (o.get('priority', 0), -o['sellingPrice'], o['id']))
        row.update(originalPrice=ticket.price, sellingPrice=offer['sellingPrice'],
                   savingsPercent=money(Decimal(ticket.price - offer['sellingPrice']) * 100 / ticket.price),
                   offerLabel=offer['title'])
    return row


def ordered_types(event, types, offers=None):
    if event.ticket_order in ('price_asc', 'price_desc'):
        offers = public_offers(event) if offers is None else offers
        def sorting(ticket):
            row = public_ticket(event, ticket, offers)
            price = row.get('sellingPrice', ticket.price)
            return (-price if event.ticket_order == 'price_desc' else price, ticket.sort_order, ticket.id)
        return sorted(types, key=sorting)
    return sorted(types, key=lambda ticket: (ticket.sort_order, ticket.id))

from django.db import transaction

from .models import Booking, OfferAllocation
from .offer_rules import applications


@transaction.atomic
def record_allocations(order):
    """Record the server-priced offers in the same transaction as the hold.
    A callback never creates allocations and a retry cannot duplicate one.
    """
    entries = applications(order.offer)
    if not entries:
        return
    target = {'booking': order} if isinstance(order, Booking) else {'event_order': order}
    OfferAllocation.objects.bulk_create([
        OfferAllocation(**target, offer_id=entry['id'], discount=entry['discount'],
                        discounted_units=entry['discountedTickets'], free_units=entry.get('freeTickets', 0),
                        funding=entry['source']) for entry in entries
    ])

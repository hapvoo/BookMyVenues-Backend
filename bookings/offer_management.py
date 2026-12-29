"""Shared offer management API, with separate vendor-token and admin-session
entry points. Each update is scoped and atomic and carries a version to avoid
silently replacing concurrent edits from another manager.
"""
from django.db import transaction
from django.db.models import Q
from rest_framework import status
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import User
from adminpanel.auth import CsrfExemptSessionAuthentication, IsAdmin
from adminpanel.models import Settings
from adminpanel.views import record_audit
from events.models import Event
from events.offers import configure as configure_event, management_offers as event_offers
from venues.managed_offers import configure as configure_listing, editable_record_offers, management_offers as listing_offers, targets
from venues.models import Listing, VenueDraft
from venues.public_views import invalidate_listing_cache
from venues.views import IsVendor

from .slots import SlotError


def target_row(target, kind, admin):
    owner = target.vendor
    row = {
        'id': str(target.pk), 'kind': kind, 'name': target.name, 'category': target.category,
        'listingStatus': target.status, 'vendor': (owner.name or owner.phone) if owner and admin else '',
        'vendorId': str(target.vendor_id or '') if admin else '',
        'version': target.updated_at.isoformat(),
    }
    if kind == 'event':
        row.update(tickets=[ticket.as_record() for ticket in target.ticket_types.all()], services=[],
                   offers=event_offers(target, vendor_only=not admin))
    else:
        row.update(tickets=[], services=targets(target.record), offers=listing_offers(target, vendor_only=not admin))
    return row


def attach_actor_names(rows):
    offers = [offer for row in rows for offer in row['offers']]
    actor_ids = {int(value) for offer in offers for value in (offer.get('createdBy'), offer.get('modifiedBy'))
                 if value and str(value).isdigit()}
    names = dict(User.objects.filter(pk__in=actor_ids).values_list('pk', 'name')) if actor_ids else {}
    for offer in offers:
        for key in ('createdBy', 'modifiedBy'):
            value = offer.get(key)
            if value and str(value).isdigit():
                offer[f'{key}Name'] = names.get(int(value), '')
    return rows


class _OfferView(APIView):
    parser_classes = [JSONParser]
    admin = False

    def scoped(self, request, kind, *, lock=False):
        if kind == 'event':
            query = Event.objects.exclude(status=Event.Status.DELETED)
        elif kind == 'listing':
            query = Listing.objects.exclude(status=Listing.Status.DELETED).filter(Q(record__detail__unitOf__isnull=True) | Q(record__detail__unitOf='') | Q(record__detail__unitOf=None))
        else:
            return None
        if not self.admin:
            query = query.filter(vendor=request.user)
        if lock:
            return query.select_for_update()
        query = query.select_related('vendor')
        return query.prefetch_related('ticket_types') if kind == 'event' else query

    def error(self, message, code=status.HTTP_400_BAD_REQUEST):
        return Response({'detail' if self.admin else 'message': message}, status=code)

    def get(self, request, kind=None, target_id=None):
        if target_id is not None:
            query = self.scoped(request, kind)
            target = query.filter(pk=target_id).first() if query is not None else None
            if target is None:
                return self.error('Listing not found.', status.HTTP_404_NOT_FOUND)
            return Response({'target': attach_actor_names([target_row(target, kind, self.admin)])[0]})
        rows = []
        for category in ('event', 'listing'):
            queryset = self.scoped(request, category)
            rows.extend(target_row(target, category, self.admin) for target in queryset.order_by('name', 'pk'))
        return Response({'targets': attach_actor_names(rows)})

    @transaction.atomic
    def patch(self, request, kind, target_id):
        query = self.scoped(request, kind, lock=True)
        target = query.filter(pk=target_id).first() if query is not None else None
        if target is None:
            return self.error('Listing not found.', status.HTTP_404_NOT_FOUND)
        body = request.data if isinstance(request.data, dict) else {}
        if body.get('version') != target.updated_at.isoformat():
            return self.error('Offers changed since this page loaded. Refresh and try again.', status.HTTP_409_CONFLICT)
        if 'offers' not in body:
            return self.error('Provide the offer catalogue.')
        try:
            if kind == 'event':
                configure_event(target, {'offers': body['offers']}, None, admin=self.admin, user=request.user)
                target.save(update_fields=['offers', 'updated_at'])
            else:
                configure_listing(target, body['offers'], admin=self.admin, user=request.user)
                vendor_rows = editable_record_offers(target)
                target.record = {**target.record, 'detail': {**(target.record.get('detail') or {}), 'offers': vendor_rows}}
                target.save(update_fields=['managed_offers', 'record', 'updated_at'])
                draft = VenueDraft.objects.select_for_update().filter(pk=target.pk, vendor_id=target.vendor_id).first()
                if draft is not None:
                    draft.data = {**draft.data, 'details': {**(draft.data.get('details') or {}), 'offers': vendor_rows, 'offersManagedExternally': False}}
                    draft.save(update_fields=['data', 'updated_at'])
                invalidate_listing_cache(target)
        except SlotError as error:
            return self.error(str(error))
        Settings.bump_public_version()
        record_audit(request, 'Updated offers', target.name, f'{kind} offer catalogue updated', target_id=target.pk)
        return Response({'target': attach_actor_names([target_row(target, kind, self.admin)])[0]})


class VendorOfferView(_OfferView):
    permission_classes = [IsVendor]


class AdminOfferView(_OfferView):
    admin = True
    permission_classes = [IsAdmin]
    authentication_classes = [CsrfExemptSessionAuthentication]

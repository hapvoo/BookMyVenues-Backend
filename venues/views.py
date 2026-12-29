"""
Venue-registration draft endpoints (frontend contract, Group 4).

All routes require a VENDOR JWT and are scoped to the token owner:
asking for someone else's draft id returns 404 (never reveals it exists).
Error shape everywhere: {"message": "..."}.
"""
import logging
import uuid

from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.generics import get_object_or_404
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import User

from django.utils.text import slugify

from .completion import compute_completion
from .draft_validation import SECTIONS, validate_section
from .models import Listing, VenueDraft, empty_draft_data
from .taxonomy import legacy_registration_category, registration_category_error
from .storage import (
    ALLOWED_TYPES,
    MAX_FILE_SIZE,
    StorageError,
    delete_photo,
    upload_photo,
)

logger = logging.getLogger(__name__)

# Gallery name -> maximum number of photos (contract 4.4). The last four
# belong to the Big Screen Surprise form (Media & Branding).
GALLERY_CAPS = {
    'venuePhotos': 5, 'serviceImages': 10,
    'auditoriumImages': 5, 'screenImages': 5, 'exteriorImages': 5, 'theatreLogo': 1,
}


class IsVendor(BasePermission):
    """Allow only logged-in users whose role is VENDOR."""

    message = 'Only vendor accounts can access this endpoint.'

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and request.user.has_vendor_access
        )


def _message(text, http_status):
    return Response({'message': text}, status=http_status)


def get_vendor_draft(request, draft_id, *, for_update=False):
    """SECURITY: filtering by vendor=request.user makes foreign ids 404."""
    drafts = request.user.drafts.select_for_update() if for_update else request.user.drafts
    return get_object_or_404(drafts, pk=draft_id)


def _merge_sections(draft, body):
    """
    Shallow-merge any provided text sections into the draft's buckets.
    Returns an error message on bad input, else None.
    (Photos are managed by their own upload endpoints, never merged here.)
    """
    for section in SECTIONS:
        if section not in body:
            continue
        payload = body[section]
        error = validate_section(section, payload)
        if error:
            return error
        draft.data[section] = {**draft.data.get(section, {}), **payload}
    return None


def _draft_response(draft, include_status=False):
    payload = {
        'draftId': str(draft.id),
        'draft': draft.data,
        'completion': compute_completion(draft)[0],
        'savedAt': draft.updated_at,
    }
    if include_status:
        payload['status'] = draft.status
    return payload


class DraftCreateView(APIView):
    """POST /api/venues/drafts — start a draft (autosave bootstraps it)."""

    permission_classes = [IsVendor]

    def post(self, request):
        body = request.data if isinstance(request.data, dict) else {}
        draft = VenueDraft(vendor=request.user, data=empty_draft_data())

        error = _merge_sections(draft, body)
        if error:
            return _message(error, status.HTTP_400_BAD_REQUEST)

        draft.save()
        return Response(_draft_response(draft), status=status.HTTP_201_CREATED)


class DraftDetailView(APIView):
    """
    GET    /api/venues/drafts/<id> — resume a draft (page reload)
    DELETE /api/venues/drafts/<id> — "clear draft": wipe it completely
    """

    permission_classes = [IsVendor]

    def get(self, request, draft_id):
        draft = get_vendor_draft(request, draft_id)
        listing = request.user.listings.filter(pk=draft_id).first()
        return Response({
            **_draft_response(draft, include_status=True),
            'listingStatus': listing.status if listing is not None else None,
            'legacyCategory': legacy_registration_category(listing),
        })

    def delete(self, request, draft_id):
        draft = get_vendor_draft(request, draft_id)
        draft.delete()
        return Response({'draftId': str(draft_id), 'deleted': True})


class DraftSectionView(APIView):
    """PATCH /api/venues/drafts/<id>/sections/<section> — debounced autosave."""

    permission_classes = [IsVendor]

    @transaction.atomic
    def patch(self, request, draft_id, section):
        draft = get_vendor_draft(request, draft_id, for_update=True)

        error = validate_section(section, request.data)
        if error:
            return _message(error, status.HTTP_400_BAD_REQUEST)

        # Shallow merge: only the keys sent are overwritten.
        draft.data[section] = {**draft.data.get(section, {}), **request.data}
        draft.save(update_fields=['data', 'updated_at'])

        return Response({
            'draftId': str(draft.id),
            'section': section,
            'completion': compute_completion(draft)[0],
            'savedAt': draft.updated_at,
        })


class DraftSubmitView(APIView):
    """
    POST /api/venues/drafts/<id>/submit — final submission.
    Runs the completeness gates; success -> status "pending".
    """

    permission_classes = [IsVendor]

    @transaction.atomic
    def post(self, request, draft_id):
        draft = get_vendor_draft(request, draft_id, for_update=True)
        listing = request.user.listings.filter(pk=draft_id).first()
        category_error = registration_category_error(
            (draft.data or {}).get('details') or {},
            legacy_category=legacy_registration_category(listing),
        )
        # Idempotent: submitting an already-pending draft is not an error.
        if draft.status == VenueDraft.Status.PENDING:
            if category_error:
                return _message(category_error, status.HTTP_400_BAD_REQUEST)
            return Response({
                'draftId': str(draft.id),
                'status': draft.status,
                'submittedAt': draft.submitted_at,
            })

        _, missing = compute_completion(draft)
        if missing:
            return _message(
                'Missing: ' + ', '.join(missing),
                status.HTTP_400_BAD_REQUEST,
            )
        if category_error:
            return _message(category_error, status.HTTP_400_BAD_REQUEST)

        # QA audit 2026-10-30: 15 of 18 live venues had no coordinates and so
        # vanished from "near me" searches. A submission must now carry a
        # usable pin — never guessed from the address.
        from .geo import draft_location_pin
        if draft_location_pin((draft.data or {}).get('location') or {}) is None:
            return Response(
                {
                    'message': 'Please select and confirm your venue location on the map.',
                    'code': 'MAP_LOCATION_REQUIRED',
                    'field': 'mapsLink',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Sub-categories typed with the "Others" option join the shared list
        # (venues/subcategories.py): pending for a vendor, approved when the
        # super admin is registering the venue on the owner's behalf.
        from .subcategories import SubCategoryError, acting_admin, register_from_details
        admin = acting_admin(request)
        try:
            register_from_details(
                (draft.data or {}).get('details') or {},
                user=admin or request.user,
                by_admin=admin is not None,
                reviewer=(getattr(admin, 'name', '') or getattr(admin, 'phone', '')) if admin else '',
            )
        except SubCategoryError as error:
            return _message(str(error), status.HTTP_400_BAD_REQUEST)

        draft.status = VenueDraft.Status.PENDING
        draft.submitted_at = timezone.now()
        draft.save(update_fields=['status', 'submitted_at', 'updated_at'])

        return Response({
            'draftId': str(draft.id),
            'status': draft.status,
            'submittedAt': draft.submitted_at,
        })


class DraftReopenView(APIView):
    """POST /api/venues/drafts/<id>/reopen — Edit clicked: back to draft."""

    permission_classes = [IsVendor]

    def post(self, request, draft_id):
        draft = get_vendor_draft(request, draft_id)
        if draft.status != VenueDraft.Status.DRAFT:
            draft.status = VenueDraft.Status.DRAFT
            draft.save(update_fields=['status', 'updated_at'])
        return Response({'draftId': str(draft.id), 'status': draft.status})


class DraftSeedView(APIView):
    """
    POST /api/venues/drafts/<id>/seed — rebuild an editable draft UNDER THE
    LISTING'S ID from listing data, so a resubmit updates in place.
    Creates the draft if it doesn't exist; updates it if it does.
    """

    permission_classes = [IsVendor]

    def post(self, request, draft_id):
        draft = VenueDraft.objects.filter(pk=draft_id).first()

        if draft is not None and draft.vendor_id != request.user.id:
            # Someone else's draft — pretend it doesn't exist.
            return _message('Not found.', status.HTTP_404_NOT_FOUND)

        if draft is None:
            draft = VenueDraft(
                vendor=request.user, id=draft_id, data=empty_draft_data()
            )

        body = request.data if isinstance(request.data, dict) else {}
        error = _merge_sections(draft, body)
        if error:
            return _message(error, status.HTTP_400_BAD_REQUEST)

        draft.status = VenueDraft.Status.DRAFT
        draft.save()
        return Response({'draftId': str(draft.id), 'status': draft.status})


def _extract_listing_columns(record):
    """Pull the searchable fields out of the JSON record."""
    from .taxonomy import resolve_category

    detail = record.get('detail') or {}
    return {
        'name': str(record.get('name') or '')[:200],
        # "Others" resolves to the vendor's own typed name — that is what
        # customers browse and filter by.
        'category': str(resolve_category(record) or '')[:50],
        'locality': str(record.get('locality') or '')[:120],
        'pincode': str(record.get('pincode') or detail.get('pincode') or '')[:10],
    }


def _unique_slug(name, listing_id):
    """URL-friendly name, e.g. 'grand-palace-hall'; falls back to the id."""
    from .models import ListingSlugAlias

    base = slugify(str(name or ''))[:200] or str(listing_id)[:8]
    slug = base
    counter = 2
    while (Listing.objects.filter(slug=slug).exclude(pk=listing_id).exists()
           or ListingSlugAlias.objects.filter(slug=slug).exclude(listing_id=listing_id).exists()):
        slug = f'{base}-{counter}'
        counter += 1
    return slug


# Keys that must never reach the public venue record. The listing JSON is
# stored and served verbatim, so a wizard bug (or a malicious vendor) that
# spreads the whole draft into the publish payload would otherwise put bank
# details on the public venue page.
PRIVATE_RECORD_KEYS = {
    'payout', 'payoutdetails', 'bank', 'bankname', 'bankdetails',
    'accountnumber', 'accountno', 'account', 'accountholder', 'ifsc',
    'upi', 'upiid', 'pan', 'gst', 'gstin', 'aadhaar', 'aadhar',
}


def _strip_private_keys(value):
    """Recursively drop payout/bank/KYC keys from a listing record."""
    if isinstance(value, dict):
        return {
            key: _strip_private_keys(inner)
            for key, inner in value.items()
            if str(key).replace('_', '').replace('-', '').lower()
            not in PRIVATE_RECORD_KEYS
        }
    if isinstance(value, list):
        return [_strip_private_keys(item) for item in value]
    return value


def _unit_listing_id(base_id, label):
    """Match the vendor portal's deterministic id for a pitch or screen."""
    digest = 2166136261
    for character in f'unit:{label}':
        # JavaScript charCodeAt(0) uses the first UTF-16 code unit.
        code = int.from_bytes(character.encode('utf-16-le')[:2], 'little')
        digest = ((digest ^ code) * 16777619) & 0xffffffff
    return f'{str(base_id)[:-8]}{digest:08x}'


def _register_record_subcategories(record, request):
    """(record, error) — records detail.customSubCategories on the shared
    list (venues/subcategories.py) and stores them in their kept spelling.
    Unit siblings (detail.unitOf) copy their base venue's detail, so they are
    left as they are."""
    from .subcategories import (
        SubCategoryError, acting_admin, category_for_type, declared_custom, register_from_details,
    )
    detail = record.get('detail')
    if not isinstance(detail, dict) or not declared_custom(detail) or detail.get('unitOf'):
        return record, ''
    category = category_for_type(detail.get('primaryCategory') or record.get('category'))
    record_category = category_for_type(record.get('category'))
    if record_category and category != record_category:
        return record, 'Custom sub-categories must belong to the same venue type as the listing.'
    admin = acting_admin(request)
    try:
        rows = register_from_details(
            {**detail, 'primaryCategory': category},
            user=admin or request.user, by_admin=admin is not None,
            reviewer=(getattr(admin, 'name', '') or getattr(admin, 'phone', '')) if admin else '',
        )
    except SubCategoryError as error:
        return record, str(error)
    return {**record, 'detail': {**detail, 'customSubCategories': [row.name for row in rows]}}, ''


class VendorListingPublishView(APIView):
    """
    POST /api/vendors/me/listings — publish/update a listing from a
    submitted draft (contract 3.5).

    - Idempotent by id: publishing the same id again UPDATES the listing.
    - Owner is stamped from the token, never from the body.
    - If an update arrives without photos, the existing gallery is kept.
    - Status is server-owned: new listings start "pending" (admin approval);
      republishes keep the current status.
    """

    permission_classes = [IsVendor]

    @transaction.atomic
    def post(self, request):
        record = request.data
        if not isinstance(record, dict):
            return _message('Request body must be a listing object.', status.HTTP_400_BAD_REQUEST)

        try:
            listing_id = uuid.UUID(str(record.get('id')))
        except (ValueError, TypeError):
            return _message('A valid listing id (the draftId) is required.', status.HTTP_400_BAD_REQUEST)

        detail = record.get('detail') if record.get('detail') is not None else {}
        if not isinstance(detail, dict):
            return _message('detail must be an object.', status.HTTP_400_BAD_REQUEST)
        base_ref = str(detail.get('unitOf') or '').strip()
        base = None
        if base_ref:
            try:
                base = Listing.objects.select_for_update().filter(pk=uuid.UUID(base_ref)).first()
            except ValueError:
                pass
            if (base is None or base.vendor_id != request.user.id or base.pk == listing_id
                    or ((base.record or {}).get('detail') or {}).get('unitOf')):
                return _message('unitOf must reference one of your own venues.', status.HTTP_400_BAD_REQUEST)

        existing = Listing.objects.select_for_update().filter(pk=listing_id).first()

        if existing is not None and existing.vendor_id != request.user.id:
            return _message('You do not own this listing.', status.HTTP_403_FORBIDDEN)

        if existing is None:
            # First publish: the id must come from the vendor's OWN draft —
            # nobody can squat an arbitrary id.
            if not request.user.drafts.filter(pk=listing_id).exists():
                return _message(
                    'You can only publish your own submitted draft.',
                    status.HTTP_403_FORBIDDEN,
                )

        previous = (existing.record or {}) if existing is not None else {}
        previous_detail = previous.get('detail') or {}
        if existing is not None and str(previous_detail.get('unitOf') or '') != base_ref:
            return _message('A listing cannot change its parent venue.', status.HTTP_400_BAD_REQUEST)

        if base is not None:
            label = str(detail.get('unitLabel') or '').strip()
            if not label or (existing is None and str(listing_id) != _unit_listing_id(base.pk, label)):
                return _message('A booking unit needs a valid label and id.', status.HTTP_400_BAD_REQUEST)
            # A unit inherits approval only as a resource within the same venue.
            # Its place, category, and listing details all come from the base.
            record = {
                **base.record,
                'name': f'{base.name} — {label}',
                'category': base.category,
                'price': record.get('price') or base.record.get('price'),
                'gallery': [],
                'detail': {**(base.record.get('detail') or {}), 'unitOf': str(base.pk), 'unitLabel': label},
            }
        else:
            error = registration_category_error(
                detail, published_category=record.get('category') or '',
                legacy_category=legacy_registration_category(existing),
            )
            if error:
                return _message(error, status.HTTP_400_BAD_REQUEST)

        # The record is echoed VERBATIM to unauthenticated visitors, so bank
        # and payout fields must never survive into it — whatever the wizard
        # happens to spread into the payload.
        record = _strip_private_keys(record)

        # Part-payment settings are controlled from the admin venue panel.
        record.pop('partPayment', None)
        if 'partPayment' in previous:
            record['partPayment'] = previous['partPayment']

        if existing is not None and isinstance(record.get('detail'), dict):
            detail = record['detail']
            previous = (existing.record or {}).get('detail') or {}
            if 'mapsLink' not in detail and 'mapPin' not in detail:
                for key in ('mapsLink', 'mapPin', 'mapsLinkResolved'):
                    if key in previous:
                        detail[key] = previous[key]

        # Venue Timings are validated here as well as in the form: the
        # booking engine reads them (venues/timings.py), so a malformed value
        # must never be stored. Absent = the venue keeps its previous ones.
        detail = record.get('detail')
        if isinstance(detail, dict) and 'timings' in detail:
            from .timings import TimingsError, validate_timings
            try:
                detail = dict(detail)
                detail['timings'] = validate_timings(detail.get('timings'))
            except TimingsError as error:
                return _message(str(error), status.HTTP_400_BAD_REQUEST)
            record['detail'] = detail
        elif isinstance(detail, dict) and existing is not None:
            kept = ((existing.record or {}).get('detail') or {}).get('timings')
            if kept is not None:
                record['detail'] = {**detail, 'timings': kept}

        # Fitness / Resort / Big Screen Surprise configuration (membership
        # plans, packages, shows): validated here because checkout prices
        # and books from it (offerings/schema.py), then synced to its tables
        # once the listing is saved.
        from offerings.schema import OfferingError, clean_record
        try:
            record = clean_record(record)
        except OfferingError as error:
            return _message(str(error), status.HTTP_400_BAD_REQUEST)

        # Custom sub-categories the record declares are on the shared list
        # too (normally already, from the draft submit) — so a name can never
        # reach a venue without the super admin seeing it. Tidied to their
        # stored spelling.
        record, error = _register_record_subcategories(record, request)
        if error:
            return _message(error, status.HTTP_400_BAD_REQUEST)

        # Keep the record's own category in step with the indexed column, so
        # the venue page and the search results never disagree.
        from .taxonomy import resolve_category
        resolved_category = resolve_category(record)
        if resolved_category:
            record['category'] = resolved_category

        # Contract: "keep existing photos if update has none".
        if existing is not None and not record.get('gallery'):
            record['gallery'] = existing.record.get('gallery', [])

        if existing is not None:
            listing_status = existing.status
        elif base is not None and base.status == Listing.Status.LIVE:
            listing_status = Listing.Status.LIVE
        else:
            listing_status = Listing.Status.PENDING
        record['id'] = str(listing_id)
        record['status'] = listing_status

        # submittedAt is SERVER-OWNED and immutable per listing id: set once at
        # first insert, never overwritten by a republish (the frontend sends a
        # fresh timestamp on every publish incl. self-heals — copying it would
        # reset the 15-day "New" clock forever).
        if existing is not None:
            record['submittedAt'] = (
                existing.record.get('submittedAt')
                or existing.created_at.isoformat()
            )
        elif not str(record.get('submittedAt') or '').strip():
            record['submittedAt'] = timezone.now().isoformat()

        from .public_views import invalidate_listing_cache

        columns = _extract_listing_columns(record)

        # A published catalogue is server-owned; its copy in the draft is
        # only the editing surface. Old records still use legacy offers until
        # explicitly edited. Unit siblings inherit the parent's catalogue.
        managed = existing.managed_offers if existing is not None else None
        previous_managed = managed
        if base is None:
            from .managed_offers import configure, editable_record_offers
            from .subcategories import acting_admin
            from bookings.slots import SlotError
            incoming_detail = record.get('detail') or {}
            incoming_offers = incoming_detail.get('offers')
            prior_offers = previous_detail.get('offers') or []
            admin_actor = acting_admin(request)
            # Older clients post the legacy percent/flat coupon shape. Keep
            # its existing replacement contract until managed configuration
            # is explicitly introduced. It still resolves one coupon only.
            managed_input = managed is not None or admin_actor is not None or (isinstance(incoming_offers, list) and any(isinstance(o, dict) and (o.get('type') in ('price', 'bogo', 'quantity') or any(key in o for key in ('id', 'automatic', 'percent', 'startsAt', 'redemptionLimit', 'sellingPrice'))) for o in incoming_offers))
            if managed_input and incoming_offers is not None and incoming_offers != prior_offers:
                candidate = existing or Listing(pk=listing_id, vendor=request.user, record=record)
                try:
                    configure(candidate, incoming_offers, admin=admin_actor is not None,
                              user=admin_actor or request.user, record=record, keep_other_admin=True)
                except SlotError as error:
                    return _message(str(error), status.HTTP_400_BAD_REQUEST)
                managed = candidate.managed_offers
                record['detail'] = {**incoming_detail, 'offers': editable_record_offers(candidate)}
            elif managed is not None:
                record['detail'] = {**incoming_detail, 'offers': prior_offers}

        if existing is not None:
            for field, value in columns.items():
                setattr(existing, field, value)
            existing.record = record
            existing.managed_offers = managed
            existing.status = listing_status
            existing.save()
            listing = existing
        else:
            listing = Listing.objects.create(
                id=listing_id,
                vendor=request.user,
                slug=_unique_slug(columns['name'], listing_id),
                record=record,
                managed_offers=managed,
                status=listing_status,
                **columns,
            )

        from offerings.sync import sync_listing
        sync_listing(listing)
        if base is None and managed is not None:
            # Return the server-issued offer IDs to the saved registration
            # draft. Otherwise a later price/photo edit could republish the
            # same offer as a new ID and reset its redemption cap.
            draft = VenueDraft.objects.select_for_update().filter(pk=listing.pk, vendor=request.user).first()
            if draft is not None:
                vendor_offers = (listing.record.get('detail') or {}).get('offers') or []
                saved_details = dict(draft.data.get('details') or {})
                if saved_details.get('offers') != vendor_offers or saved_details.get('offersManagedExternally'):
                    draft.data = {**draft.data, 'details': {**saved_details, 'offers': vendor_offers, 'offersManagedExternally': False}}
                    draft.save(update_fields=['data', 'updated_at'])

        # The public detail is cached, so without this a vendor who deletes an
        # offer keeps seeing it for up to a minute and concludes the save
        # silently failed. The record IS replaced wholesale — the staleness was
        # the cache, not a merge.
        if not previous or previous != record or previous_managed != managed:
            from adminpanel.models import Settings
            Settings.bump_public_version()
            invalidate_listing_cache(listing)
        if existing is not None and base is None and previous != record:
            from adminpanel.views import record_audit
            record_audit(request, 'Vendor edited venue', listing.name, 'Listing details updated', target_id=listing.pk)

        return Response({'listing': listing.record}, status=status.HTTP_201_CREATED)


class VendorListingDeletionRequestView(APIView):
    """
    POST   /api/vendors/me/listings/<id>/deletion-request — ask an admin to
           delete this venue. The venue stays LIVE and bookable meanwhile.
    DELETE /api/vendors/me/listings/<id>/deletion-request — change your mind.

    Owner-only. Upcoming bookings do NOT block the request — that guard sits
    at approval time, where the destructive action actually happens (and the
    bookings may well have completed by then).
    """

    permission_classes = [IsVendor]

    def post(self, request, listing_id):
        listing = request.user.listings.filter(pk=listing_id).first()
        if listing is None:
            return _message('Listing not found.', status.HTTP_404_NOT_FOUND)
        if listing.status == Listing.Status.DELETED:
            return _message('This venue is already deleted.', status.HTTP_409_CONFLICT)

        if listing.deletion_requested_at is None:
            listing.deletion_requested_at = timezone.now()
            listing.save(update_fields=['deletion_requested_at'])
            logger.info(
                'Vendor %s (%s) requested deletion of %s (%s)',
                request.user.name, request.user.phone, listing.name, listing_id,
            )
        return Response({'requested': True, 'id': str(listing_id)})

    def delete(self, request, listing_id):
        listing = request.user.listings.filter(pk=listing_id).first()
        if listing is None:
            return _message('Listing not found.', status.HTTP_404_NOT_FOUND)
        if listing.deletion_requested_at is not None:
            listing.deletion_requested_at = None
            listing.save(update_fields=['deletion_requested_at'])
        return Response({'requested': False, 'id': str(listing_id)})


class VendorListingDeleteView(APIView):
    """
    DELETE /api/vendors/me/listings/<id> — CLOSED. Deleting a venue now
    requires admin approval, so a vendor cannot remove one directly; the
    gate would be bypassable if this stayed open.
    """

    permission_classes = [IsVendor]

    def delete(self, request, listing_id):
        return _message(
            'Deleting a venue now needs admin approval. '
            'Request it at /vendors/me/listings/<id>/deletion-request.',
            status.HTTP_403_FORBIDDEN,
        )


def has_upcoming_bookings(listing):
    """True while a customer still holds a reservation here — deleting then
    would strand them."""
    from bookings.models import Booking          # circular import at load time
    from bookings.slots import today_ist
    from bookings.views import exclude_dead

    return exclude_dead(
        Booking.objects.filter(listing=listing, date__gte=today_ist())
    ).exists()


def soft_delete_listing(listing):
    """
    SOFT delete: the row stays so the admin registry keeps the venue's history
    (bookings and revenue remain attached instead of being orphaned), while it
    disappears from the public catalogue and the vendor's dashboard. Deleting
    a base venue removes its pitch/screen family too.

    Shared by the admin approval path so a deletion always behaves identically
    however it was triggered.
    """
    now = timezone.now()
    listing.status = Listing.Status.DELETED
    listing.deleted_at = now
    listing.deletion_requested_at = None      # the request is now resolved
    listing.save(update_fields=['status', 'deleted_at', 'deletion_requested_at'])
    Listing.objects.filter(record__detail__unitOf=str(listing.pk)).update(
        status=Listing.Status.DELETED, deleted_at=now,
    )
    from .public_views import invalidate_listing_cache
    invalidate_listing_cache(listing)


# Leading bytes of the formats we accept. The client's declared content_type
# is not evidence of anything — these are.
_IMAGE_SIGNATURES = (
    b'\xff\xd8\xff',      # JPEG
    b'\x89PNG\r\n\x1a\n',  # PNG
)


def _looks_like_image(file):
    """True when the uploaded bytes actually start like a JPEG/PNG/WebP."""
    try:
        head = file.read(12)
    finally:
        file.seek(0)   # rewind — the upload still has to read the whole file
    if any(head.startswith(sig) for sig in _IMAGE_SIGNATURES):
        return True
    # WebP: 'RIFF' <4-byte size> 'WEBP'
    return head[:4] == b'RIFF' and head[8:12] == b'WEBP'


class DraftPhotoUploadView(APIView):
    """
    POST /api/venues/drafts/<id>/photos  (multipart/form-data)
    Fields: file (image), gallery (venuePhotos|serviceImages).
    Uploads to Supabase Storage -> permanent public URL.
    """

    permission_classes = [IsVendor]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, draft_id):
        draft = get_vendor_draft(request, draft_id)

        gallery = request.data.get('gallery')
        if gallery not in GALLERY_CAPS:
            return _message(
                'gallery must be one of: ' + ', '.join(GALLERY_CAPS) + '.',
                status.HTTP_400_BAD_REQUEST,
            )

        file = request.FILES.get('file')
        if file is None:
            return _message('No file uploaded.', status.HTTP_400_BAD_REQUEST)

        if file.content_type not in ALLOWED_TYPES:
            return _message(
                'Only JPEG, PNG or WebP images are allowed.',
                status.HTTP_400_BAD_REQUEST,
            )

        if file.size > MAX_FILE_SIZE:
            return _message(
                'Image is too large (max 5 MB).',
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )

        # content_type is just a client-supplied label. Check the actual
        # leading bytes so a non-image cannot be stored (and later served)
        # under an image/* content type. Runs AFTER the size check so an
        # oversized upload still gets its 413 (and we don't touch the bytes
        # of a file we are about to reject anyway).
        if not _looks_like_image(file):
            return _message(
                'That file is not a valid JPEG, PNG or WebP image.',
                status.HTTP_400_BAD_REQUEST,
            )

        # Pixel checks (venues/image_specs.py): refuse a photo too small to
        # stay sharp on a card; the shape only ever produces warnings.
        from .image_specs import listing_image_check
        data = file.read()
        problem, image_info = listing_image_check(data, 'photo')
        if problem:
            return _message(problem, status.HTTP_400_BAD_REQUEST)

        photos = draft.data.setdefault(
            'photos', {'venuePhotos': [], 'serviceImages': []}
        )
        existing = photos.setdefault(gallery, [])
        cap = GALLERY_CAPS[gallery]
        if len(existing) >= cap:
            return _message(
                f'Maximum {cap} photos allowed in {gallery}.',
                status.HTTP_400_BAD_REQUEST,
            )

        photo_id = uuid.uuid4().hex[:12]
        extension = ALLOWED_TYPES[file.content_type]
        path = f'{draft.id}/{gallery}/{photo_id}.{extension}'

        try:
            url = upload_photo(path, data, file.content_type)
        except StorageError:
            logger.exception('Photo upload failed for draft %s', draft.id)
            return _message(
                'Could not store the photo right now. Please try again.',
                status.HTTP_502_BAD_GATEWAY,
            )

        # "path" is kept so delete can find the file in storage;
        # the frontend only cares about id/name/url and ignores extras.
        photo = {'id': photo_id, 'name': file.name, 'url': url, 'path': path}
        existing.append(photo)
        draft.save(update_fields=['data', 'updated_at'])

        return Response({
            'draftId': str(draft.id),
            'gallery': gallery,
            'photo': {'id': photo_id, 'name': file.name, 'url': url},
            # Additive: the stored photo's size and any shape advice.
            'image': image_info,
            'completion': compute_completion(draft)[0],
            'savedAt': draft.updated_at,
        }, status=status.HTTP_201_CREATED)


class DraftPhotoDeleteView(APIView):
    """DELETE /api/venues/drafts/<id>/photos/<photoId>?gallery=..."""

    permission_classes = [IsVendor]

    def delete(self, request, draft_id, photo_id):
        draft = get_vendor_draft(request, draft_id)

        gallery = request.query_params.get('gallery')
        if gallery not in GALLERY_CAPS:
            return _message(
                'gallery query parameter must be one of: ' + ', '.join(GALLERY_CAPS) + '.',
                status.HTTP_400_BAD_REQUEST,
            )

        photos = draft.data.get('photos', {}).get(gallery, [])
        photo = next((p for p in photos if p.get('id') == photo_id), None)
        if photo is None:
            return _message('Photo not found.', status.HTTP_404_NOT_FOUND)

        # Remove the stored file. Best-effort: if storage is briefly
        # unreachable we still remove it from the draft (an orphan file
        # is harmless; a ghost photo in the wizard is not).
        if photo.get('path'):
            try:
                delete_photo(photo['path'])
            except StorageError:
                logger.warning('Storage delete failed for %s', photo['path'])

        draft.data['photos'][gallery] = [p for p in photos if p.get('id') != photo_id]
        draft.save(update_fields=['data', 'updated_at'])

        return Response({
            'draftId': str(draft.id),
            'gallery': gallery,
            'photoId': photo_id,
            'completion': compute_completion(draft)[0],
            'savedAt': draft.updated_at,
        })

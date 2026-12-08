"""
Super-admin management of custom sub-categories (Sub-categories page, and
the Register Venues form's option lists).

    GET   /api/admin/subcategories?status=&category=   every name, any status
    POST  /api/admin/subcategories   {category, name}  add one — approved at once
    PATCH /api/admin/subcategories/<id>  {status?: approved|rejected|pending, name?, reason?}
          (name: a spelling fix only — same duplicate key, see the view)

Vendors add names through the registration wizard's "Others" option; those
wait here as PENDING. Every rule (tidying, duplicates, which categories take
custom names) is venues/subcategories.py — this file is only the admin's
door to it. Every write is audited.
"""
from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from venues.models import CustomSubCategory
from venues.subcategories import (
    EVENT_CATEGORY_GROUP,
    REVIEW_CATEGORIES,
    SubCategoryError,
    builtin_match,
    category_for_type,
    clean_name,
    ensure,
    invalidate,
    name_key,
    row_payload,
)

from .auth import detail
from .models import Settings
from .views import _AdminWriteView, record_audit

_STATUSES = {choice for choice, _ in CustomSubCategory.Status.choices}


def _admin_name(request):
    return getattr(request.user, 'name', '') or getattr(request.user, 'phone', '') or 'admin'


def _review_category(value):
    if str(value or '').strip().lower() == EVENT_CATEGORY_GROUP.lower():
        return EVENT_CATEGORY_GROUP
    return category_for_type(value)


class AdminSubCategoriesView(_AdminWriteView):
    def get(self, request):
        rows = CustomSubCategory.objects.select_related('created_by')
        wanted = request.query_params.get('status')
        if wanted:
            if wanted not in _STATUSES:
                return detail('status must be pending, approved or rejected.', status.HTTP_400_BAD_REQUEST)
            rows = rows.filter(status=wanted)
        category = request.query_params.get('category')
        if category:
            rows = rows.filter(category=_review_category(category) or category)
        return Response({
            'subCategories': [row_payload(r, for_admin=True) for r in rows.order_by('category', 'name')[:1000]],
            'categories': list(REVIEW_CATEGORIES),
            'counts': {
                s: CustomSubCategory.objects.filter(status=s).count() for s in sorted(_STATUSES)
            },
        })

    def post(self, request):
        body = self._body(request)
        category = _review_category(body.get('category'))
        if not category:
            return detail(
                'Choose a venue type or Events.',
                status.HTTP_400_BAD_REQUEST,
            )
        try:
            name = clean_name(body.get('name'), label='event category' if category == EVENT_CATEGORY_GROUP else 'sub-category')
        except SubCategoryError as error:
            return detail(str(error), status.HTTP_400_BAD_REQUEST)
        builtin = builtin_match(category, name)
        if builtin:
            return Response(
                {'detail': f'"{builtin}" is already a built-in {category} sub-category.', 'code': 'BUILT_IN'},
                status=status.HTTP_409_CONFLICT,
            )
        existing = CustomSubCategory.objects.filter(category=category, name_key=name_key(name)).first()
        if existing is not None and existing.status == CustomSubCategory.Status.APPROVED:
            return Response(
                {'detail': f'"{existing.name}" already exists under {category}.', 'code': 'DUPLICATE',
                 'subCategory': row_payload(existing, for_admin=True)},
                status=status.HTTP_409_CONFLICT,
            )
        row, created = ensure(
            category, name, user=request.user, by_admin=True, reviewer=_admin_name(request),
        )
        record_audit(
            request, 'Added sub-category' if created else 'Approved sub-category',
            f'{category} → {row.name}', 'created approved' if created else 'approved existing name',
            target_id=str(row.pk),
        )
        if category == EVENT_CATEGORY_GROUP:
            Settings.bump_public_version()
        return Response(
            {'subCategory': row_payload(row, for_admin=True)},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class AdminSubCategoryDetailView(_AdminWriteView):
    def patch(self, request, subcategory_id):
        row = CustomSubCategory.objects.select_related('created_by').filter(pk=subcategory_id).first()
        if row is None:
            return detail('Sub-category not found.', status.HTTP_404_NOT_FOUND)
        body = self._body(request)
        renaming = 'name' in body
        new_status = str(body.get('status') or '').strip()
        if (new_status and new_status not in _STATUSES) or (not new_status and not renaming):
            return detail('status must be pending, approved or rejected.', status.HTTP_400_BAD_REQUEST)

        # A name is only RE-SPELT ("cricket nets" → "Cricket Nets"): venues
        # hold the names they declared and are matched to this row by
        # name_key, so a different key would silently drop the name from
        # every venue using it. A genuinely new name is added (POST) instead.
        new_name = row.name
        if renaming:
            try:
                label = 'event category' if row.category == EVENT_CATEGORY_GROUP else 'sub-category'
                new_name = clean_name(body.get('name'), label=label)
            except SubCategoryError as error:
                return detail(str(error), status.HTTP_400_BAD_REQUEST)
            if name_key(new_name) != row.name_key:
                return Response(
                    {'detail': 'Only the spelling, capitals or punctuation of a name can be edited — '
                               'venues already using it are matched by the name. Add a new '
                               'sub-category instead.',
                     'code': 'NAME_CHANGED'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        before_status, before_name = row.status, row.name
        changes, fields = [], []
        if new_name != before_name:
            row.name = new_name
            fields.append('name')
            changes.append(f'name: {before_name} → {new_name}')
        if new_status and new_status != before_status:
            row.status = new_status
            row.reviewed_by = _admin_name(request)
            row.reviewed_at = timezone.now()
            fields += ['status', 'reviewed_by', 'reviewed_at']
            changes.append(f'status: {before_status} → {new_status}')
        if fields:
            with transaction.atomic():
                row.save(update_fields=[*fields, 'updated_at'])
                record_audit(
                    request, 'Updated sub-category', f'{row.category} → {row.name}',
                    ' · '.join(changes), target_id=str(row.pk),
                    reason=body.get('reason'),
                )
                if row.category == EVENT_CATEGORY_GROUP:
                    Settings.bump_public_version()
            invalidate()
        return Response({'subCategory': row_payload(row, for_admin=True)})

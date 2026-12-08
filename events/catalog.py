"""
THE canonical EVENT taxonomy — the counterpart to venues/taxonomy.py.

Deliberately separate from the venue taxonomy: an event is not a venue, and
putting "Navaratri" into venues.taxonomy.CATEGORIES would offer it as a
registration category in the venue wizard and leak it into /api/venues search.

Served by GET /api/config under `eventCategories` so the customer app, the
vendor portal and the admin panel all read one list instead of hard-coding
their own copies.
"""
from django.db.models import Case, F, Value, When

from venues.subcategories import EVENT_CATEGORY_GROUP, SubCategoryError, approved_names, ensure, name_key

# Display order is the order customers see in the Events filter row.
EVENT_CATEGORIES = [
    'Navaratri',
    'Dandiya',
    'Garba Night',
    'Concert',
    'DJ Night',
    'Comedy Show',
    'New Year Party',
    'Festival',
    'Workshop',
    'Sports Event',
    'Other',
]

_ALIASES = {
    'navratri': 'Navaratri',
    'navarathri': 'Navaratri',
    'navaratri': 'Navaratri',
    'dandia': 'Dandiya',
    'dandiya': 'Dandiya',
    'dandiya night': 'Dandiya',
    'garba': 'Garba Night',
    'garba night': 'Garba Night',
    'dj': 'DJ Night',
    'dj night': 'DJ Night',
    'concert': 'Concert',
    'comedy': 'Comedy Show',
    'comedy show': 'Comedy Show',
    'new year': 'New Year Party',
    'new year party': 'New Year Party',
    'nye': 'New Year Party',
}

MAX_CATEGORY_LENGTH = 50  # matches the indexed Event.category column


_BUILTIN_NAMES = {name_key(name): name for name in EVENT_CATEGORIES}
_BUILTIN_NAMES.update({name_key(alias): name for alias, name in _ALIASES.items()})


def builtin_event_category(raw):
    return _BUILTIN_NAMES.get(name_key(raw), '')


def canonical_event_category(raw):
    """Keep the existing storage and filtering conventions for legacy events."""
    text = str(raw or '').strip()
    return builtin_event_category(text) or text[:MAX_CATEGORY_LENGTH]


def event_categories_payload():
    """The list GET /api/config serves under `eventCategories`."""
    return [*EVENT_CATEGORIES, *approved_names(EVENT_CATEGORY_GROUP)]


def save_category_selection(event, body, *, user, by_admin=False):
    """Apply the category choice inside the event write transaction."""
    if 'category' not in body and 'customCategory' not in body and not event._state.adding:
        return
    raw = body.get('category')
    category = ' '.join(raw.split()) if isinstance(raw, str) else ''
    if not category:
        raise SubCategoryError('Choose an event category.')

    # Retain the existing selection on edits, including a vendor's category
    # under review and older events that stored free-form categories.
    if not event._state.adding and 'customCategory' not in body:
        if category == event.category or (
            event.custom_category_id and name_key(category) == event.custom_category.name_key
        ):
            return

    adding = category.lower() == 'others' or (
        category.lower() == 'other' and 'customCategory' in body
    )
    if not adding and (builtin := builtin_event_category(category)):
        event.category = builtin
        event.custom_category = None
        return

    row, _ = ensure(
        EVENT_CATEGORY_GROUP, body.get('customCategory') if adding else category,
        user=user, by_admin=by_admin, reviewer=(user.name or user.phone) if by_admin else '',
        new_only=adding,
    )
    event.category = row.name
    event.custom_category = row


def category_for_editor(event):
    row = event.custom_category
    return {'category': row.name if row else event.category, 'categoryStatus': row.status if row else None}


def visible_category(event):
    row = event.custom_category
    if row is None:
        return event.category
    return row.name if row.status == 'approved' else 'Other'


def visible_category_expression():
    return Case(
        When(custom_category__isnull=True, then=F('category')),
        When(custom_category__status='approved', then=F('custom_category__name')),
        default=Value('Other'),
    )

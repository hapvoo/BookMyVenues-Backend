"""Festival configuration stored alongside the existing homepage settings."""
import datetime

from bookings.slots import IST

THEMES = ('fireworks', 'diyas', 'snow', 'dussehra', 'holi', 'kites', 'confetti', 'sparkles', 'none')
DEFAULT_FESTIVAL = {
    'name': 'New Year 2027',
    'greeting': 'Happy New Year 2027',
    'startDate': '2026-12-31',
    'endDate': '2027-01-01',
    'countdownTarget': '2027-01-01T00:00:00+05:30',
    'theme': 'fireworks',
    'enabled': True,
}


def festival_config(settings_obj):
    return (settings_obj.homepage or {}).get('festival', DEFAULT_FESTIVAL).copy()


def clean_festival(raw):
    if not isinstance(raw, dict):
        raise ValueError('Enter a festival configuration.')
    result = {}
    for field, maximum in (('name', 80), ('greeting', 160)):
        value = raw.get(field)
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
            raise ValueError(f'Enter {field} (up to {maximum} characters).')
        result[field] = value.strip()
    if raw.get('theme') not in THEMES or not isinstance(raw.get('enabled'), bool):
        raise ValueError('Choose a valid animation theme and enable status.')
    try:
        first = datetime.date.fromisoformat(raw['startDate'])
        last = datetime.date.fromisoformat(raw['endDate'])
    except (KeyError, TypeError, ValueError):
        raise ValueError('Enter valid start and end dates.') from None
    if first > last:
        raise ValueError('The end date must be on or after the start date.')
    target = raw.get('countdownTarget', '')
    if not isinstance(target, str):
        raise ValueError('Enter a valid countdown target in IST.')
    if target:
        try:
            if 'T' not in target:
                raise ValueError
            moment = datetime.datetime.fromisoformat(target)
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=IST)
            moment = moment.astimezone(IST)
        except (TypeError, ValueError, OverflowError):
            raise ValueError('Enter a valid countdown target in IST.') from None
        if not first <= moment.date() <= last:
            raise ValueError('The countdown target must fall within the celebration dates.')
        target = moment.isoformat()
    return {
        **result, 'startDate': first.isoformat(), 'endDate': last.isoformat(),
        'countdownTarget': target or '', 'theme': raw['theme'], 'enabled': raw['enabled'],
    }

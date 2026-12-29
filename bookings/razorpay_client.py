"""
Thin Razorpay REST client — orders, signature checks, refunds.

Keys come from env (Render): RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET,
RAZORPAY_WEBHOOK_SECRET. Test-mode keys and live keys use the exact same
code path — switching is an env-var swap.
"""
import hashlib
import hmac
from decimal import Decimal, InvalidOperation

import requests
from django.conf import settings

TIMEOUT = 15
BASE = 'https://api.razorpay.com/v1'


class RazorpayError(Exception):
    """Raised when Razorpay can't be reached or rejects a request."""

    def __init__(self, message, *, http_status=500, code='PAYMENT_GATEWAY_ERROR'):
        super().__init__(message)
        self.http_status = http_status
        self.code = code

    def as_record(self):
        return {'message': str(self), 'code': self.code}


def configured():
    return bool(settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET)


def _auth():
    return (settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET)


def create_order(amount_rupees, receipt):
    """Create a Razorpay Order; returns its id. Amount is converted to paise."""
    try:
        amount = Decimal(str(amount_rupees)) * 100
        if not amount.is_finite() or amount < 100 or amount != amount.to_integral_value():
            raise ValueError
    except (InvalidOperation, ValueError):
        raise RazorpayError(
            'Payment amount must be at least 100 paise, in whole paise.',
            http_status=400, code='INVALID_PAYMENT_AMOUNT',
        ) from None
    if not configured():
        raise RazorpayError('Payments are not configured (RAZORPAY keys missing).')
    try:
        response = requests.post(
            f'{BASE}/orders',
            json={'amount': int(amount), 'currency': 'INR',
                  'receipt': str(receipt)[:40]},
            auth=_auth(), timeout=TIMEOUT,
        )
    except requests.RequestException as exc:
        raise RazorpayError('Could not reach the payment gateway.') from exc
    if response.status_code == 401:
        raise RazorpayError(
            'Online payments are unavailable because the payment gateway credentials were rejected. Please contact support.',
            http_status=401, code='PAYMENT_GATEWAY_AUTH_FAILED',
        )
    if response.status_code not in (200, 201):
        raise RazorpayError(f'Payment gateway error (HTTP {response.status_code}).')
    try:
        payload = response.json()
    except ValueError:
        raise RazorpayError('Payment gateway returned an invalid response.') from None
    order_id = payload.get('id') if isinstance(payload, dict) else None
    if not isinstance(order_id, str) or not order_id.strip():
        raise RazorpayError('Payment gateway returned no order id.')
    return order_id


def verify_payment_signature(order_id, payment_id, signature):
    """Checkout callback signature: HMAC-SHA256('order_id|payment_id', key_secret)."""
    if not settings.RAZORPAY_KEY_SECRET or not isinstance(signature, str) or not signature.isascii():
        return False  # Reject missing configuration and malformed callback values.
    expected = hmac.new(
        settings.RAZORPAY_KEY_SECRET.encode(),
        f'{order_id}|{payment_id}'.encode(),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, str(signature or ''))


def verify_webhook_signature(body_bytes, signature):
    """Webhook signature: HMAC-SHA256(raw body, webhook_secret)."""
    secret = settings.RAZORPAY_WEBHOOK_SECRET
    if not secret:
        return False
    expected = hmac.new(secret.encode(), body_bytes, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, str(signature or ''))


def refund_payment(payment_id, amount_rupees=None):
    """Refund a captured payment (full when amount is None); returns refund id."""
    if not configured():
        raise RazorpayError('Payments are not configured (RAZORPAY keys missing).')
    # Idempotency: if this payment already has a refund at the gateway
    # (e.g. our previous attempt succeeded but the response was lost),
    # reuse it instead of refunding twice.
    try:
        existing = requests.get(
            f'{BASE}/payments/{payment_id}/refund', auth=_auth(), timeout=TIMEOUT
        )
        if existing.status_code == 200:
            items = (existing.json() or {}).get('items') or []
            if items and items[0].get('id'):
                return items[0]['id']
    except requests.RequestException:
        pass  # can't check — proceed to attempt the refund normally

    payload = {}
    if amount_rupees:
        amount = Decimal(str(amount_rupees)) * 100
        if not amount.is_finite() or amount <= 0 or amount != amount.to_integral_value():
            raise RazorpayError('Refund amount must be positive, in whole paise.')
        payload['amount'] = int(amount)
    try:
        response = requests.post(
            f'{BASE}/payments/{payment_id}/refund',
            json=payload, auth=_auth(), timeout=TIMEOUT,
        )
    except requests.RequestException as exc:
        raise RazorpayError('Could not reach the payment gateway.') from exc
    if response.status_code != 200:
        raise RazorpayError(f'Refund failed (HTTP {response.status_code}).')
    refund_id = (response.json() or {}).get('id')
    if not refund_id:
        raise RazorpayError('Payment gateway returned no refund id.')
    return refund_id

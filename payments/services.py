"""Local stand-in for the payment provider until YooKassa keys exist.

Pressing «Оплатить» marks the order paid and asks delivery to send the letter.
The same door serves the signed notification, so a repeated call does nothing.
"""

import hashlib
import hmac
import json
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from delivery.tasks import send_order_files
from orders.models import Order
from orders.services import transition
from payments.models import Payment

PROVIDER = "local"
PAYMENT_MINUTES = 60


class PaymentError(Exception):
    """The notification cannot be applied."""


def sign_body(body: bytes) -> str:
    secret = getattr(settings, "LOCAL_PAYMENT_SECRET", "local-dev-secret").encode()
    return hmac.new(secret, body, hashlib.sha256).hexdigest()


def start_payment(order: Order) -> Payment:
    """One pending payment per order. A second call returns the same row."""
    if order.status == Order.Status.CREATED:
        transition(order, "pay")
    payment = order.payments.filter(provider=PROVIDER).order_by("created_at").first()
    if payment is not None:
        return payment
    return Payment.objects.create(
        order=order,
        provider=PROVIDER,
        provider_payment_id=uuid.uuid4().hex,
        idempotence_key=str(order.pk),
        amount=order.total,
        status=Payment.Status.PENDING,
    )


def apply_result(payment_id, *, amount: int, outcome: str) -> Payment:
    """succeeded / canceled / a mismatched amount. Already-finished payments stay as they are."""
    send = False
    with transaction.atomic():
        payment = Payment.objects.select_for_update().select_related("order").get(pk=payment_id)
        order = Order.objects.select_for_update().get(pk=payment.order_id)
        if payment.status != Payment.Status.PENDING:
            # A paid order whose letter never left (the broker was down) can be asked again.
            send = payment.status == Payment.Status.SUCCEEDED and order.status == Order.Status.PAID
        elif amount != order.total or amount != payment.amount:
            payment.status = Payment.Status.FAILED
            payment.raw_payload = {"outcome": outcome, "amount": amount}
            payment.save(update_fields=["status", "raw_payload", "updated_at"])
            if order.status == Order.Status.PENDING:
                transition(order, "mismatch")
            return payment
        elif outcome == "canceled":
            payment.status = Payment.Status.CANCELED
            payment.save(update_fields=["status", "updated_at"])
            if order.status == Order.Status.PENDING:
                transition(order, "canceled")
            return payment
        elif outcome != "succeeded":
            raise PaymentError(outcome)
        else:
            payment.status = Payment.Status.SUCCEEDED
            payment.raw_payload = {"outcome": outcome, "amount": amount}
            payment.save(update_fields=["status", "raw_payload", "updated_at"])
            if order.status == Order.Status.PENDING:
                transition(order, "succeeded")
                send = True
    if send:
        send_order_files.delay(str(payment.order_id))
    payment.refresh_from_db()
    return payment


def parse_notification(body: bytes, signature: str) -> Payment:
    """Check the signature, then apply. A bad signature never touches the order."""
    expected = sign_body(body)
    if not hmac.compare_digest(expected, signature or ""):
        raise PaymentError("bad signature")
    try:
        payload = json.loads(body.decode())
        payment_id = payload["payment_id"]
        amount = int(payload["amount"])
        outcome = payload["outcome"]
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise PaymentError("bad payload") from exc
    return apply_result(payment_id, amount=amount, outcome=outcome)


def expire_pending() -> int:
    """Unpaid orders older than an hour become expired."""
    cutoff = timezone.now() - timedelta(minutes=PAYMENT_MINUTES)
    count = 0
    pending = Order.objects.filter(status=Order.Status.PENDING, created_at__lt=cutoff)
    for order in pending.iterator():
        with transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=order.pk)
            if locked.status != Order.Status.PENDING:
                continue
            transition(locked, "timeout")
            locked.payments.filter(status=Payment.Status.PENDING).update(
                status=Payment.Status.CANCELED
            )
        count += 1
    return count

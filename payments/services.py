"""Creating payments, applying their result, and the hourly expiry sweep.

The one rule that matters: nothing coming from the outside (a webhook body, a browser
click) is trusted on its own to mark an order paid. ``mark_result`` is the single place
that moves money state forward, and for the real provider it is only ever called with a
status that was just re-fetched from YooKassa's API (see ``handle_webhook``).
"""

import logging
import uuid
from datetime import timedelta

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from delivery.tasks import send_order_files
from orders.models import Order
from orders.services import transition
from payments.models import Payment
from payments.providers.base import PaymentProviderError
from payments.providers.yookassa import get_payment_provider

logger = logging.getLogger(__name__)

PAYMENT_MINUTES = 60

# A paid order whose letter has not gone out after this long is queued again, and we stop
# trying after the give-up window (the admin "resend" action is the manual fallback).
UNSENT_GRACE_MINUTES = 5
UNSENT_GIVE_UP_HOURS = 24
REQUEUE_COOLDOWN_SECONDS = 600

# YooKassa payment.status -> our Payment.Status. "waiting_for_capture" cannot happen
# here because every payment is created with capture=True.
_STATUS_MAP = {
    "succeeded": Payment.Status.SUCCEEDED,
    "canceled": Payment.Status.CANCELED,
}


class PaymentError(Exception):
    """A payment could not be created or its result could not be applied."""


def _provider_name() -> str:
    from django.conf import settings

    return getattr(settings, "PAYMENT_PROVIDER", "mock")


def _return_url() -> str:
    from django.conf import settings
    from django.urls import reverse

    root = getattr(settings, "SITE_URL", "http://localhost:8000").rstrip("/")
    return root + reverse("orders:done")


def start_payment(order: Order) -> tuple[Payment, str | None]:
    """Create a payment via the configured provider.

    Returns ``(payment, redirect_url)``. ``redirect_url`` is ``None`` for the mock
    provider (the caller then renders the local stand-in form) and a real YooKassa
    confirmation URL otherwise. A second call for the same order returns its existing
    pending payment instead of creating another one.
    """
    if order.status == Order.Status.CREATED:
        transition(order, "pay")

    existing = order.payments.filter(status=Payment.Status.PENDING).first()
    if existing is not None:
        redirect_url = (existing.raw_payload or {}).get("confirmation", {}).get("confirmation_url")
        return existing, redirect_url

    provider = get_payment_provider()
    payment = Payment.objects.create(
        order=order,
        provider=_provider_name(),
        provider_payment_id="",
        idempotence_key=str(uuid.uuid4()),
        amount=order.total,
        status=Payment.Status.PENDING,
    )

    try:
        result = provider.create_payment(
            order_id=str(order.pk),
            amount_kopecks=order.total,
            email=order.email,
            return_url=_return_url(),
            idempotence_key=payment.idempotence_key,
        )
    except PaymentProviderError as exc:
        logger.error(
            "Payment creation failed", extra={"order_id": str(order.pk), "error": str(exc)}
        )
        payment.status = Payment.Status.FAILED
        payment.save(update_fields=["status", "updated_at"])
        raise PaymentError(str(exc)) from exc

    payment.provider_payment_id = result.provider_payment_id
    if result.raw_data:
        payment.raw_payload = result.raw_data
    payment.save(update_fields=["provider_payment_id", "raw_payload", "updated_at"])
    return payment, result.redirect_url


def mark_result(
    payment_id, *, status: str, amount_kopecks: int, raw_data: dict | None = None
) -> Payment:
    """Apply a (now authoritative) payment outcome. Idempotent: a repeat is a no-op.

    ``status`` must be one of the keys of ``_STATUS_MAP``. A mismatched amount never
    marks the order paid; it flags the order for manual review instead.
    """
    send = False
    with transaction.atomic():
        payment = Payment.objects.select_for_update().select_related("order").get(pk=payment_id)
        order = Order.objects.select_for_update().get(pk=payment.order_id)

        if payment.status != Payment.Status.PENDING:
            # Already finished. If the order is paid but the letter never went out
            # (broker was down), let the caller ask for it again.
            send = payment.status == Payment.Status.SUCCEEDED and order.status == Order.Status.PAID
        elif amount_kopecks != order.total:
            payment.status = Payment.Status.FAILED
            payment.raw_payload = raw_data or {"status": status, "amount_kopecks": amount_kopecks}
            payment.save(update_fields=["status", "raw_payload", "updated_at"])
            if order.status == Order.Status.PENDING:
                transition(order, "mismatch")
        else:
            new_status = _STATUS_MAP.get(status)
            if new_status is None:
                raise PaymentError(f"unexpected payment status: {status}")
            payment.status = new_status
            payment.raw_payload = raw_data or {"status": status, "amount_kopecks": amount_kopecks}
            payment.save(update_fields=["status", "raw_payload", "updated_at"])
            if order.status == Order.Status.PENDING:
                if new_status == Payment.Status.SUCCEEDED:
                    transition(order, "succeeded")
                    send = True
                else:
                    transition(order, "canceled")

    if send:
        send_order_files.delay(str(payment.order_id))
    payment.refresh_from_db()
    return payment


def handle_webhook(body: bytes) -> Payment:
    """YooKassa webhook entry point.

    The body only tells us *which* payment id to look at. We then ask YooKassa's API
    for the current status and apply that — never the webhook body's own claims — per
    https://yookassa.ru/developers/using-api/webhooks.
    """
    provider = get_payment_provider()
    provider_payment_id = provider.extract_payment_id(body)

    try:
        payment = Payment.objects.get(provider_payment_id=provider_payment_id)
    except Payment.DoesNotExist as exc:
        raise PaymentError(f"unknown payment: {provider_payment_id}") from exc

    status = provider.get_payment(provider_payment_id)
    return mark_result(
        payment.pk,
        status=status.status,
        amount_kopecks=status.amount_kopecks,
        raw_data=status.raw_data,
    )


def sync_payment(payment: Payment) -> Payment:
    """Ask the provider for the payment's real status and apply it (same path as a webhook).

    This is the safety net for a webhook that never arrives (URL not set in the YooKassa
    cabinet, our server briefly down, ...). It never raises: a provider outage just leaves
    the payment pending for the next sweep. Safe to call any number of times.
    """
    if payment.status != Payment.Status.PENDING or not payment.provider_payment_id:
        return payment
    try:
        status = get_payment_provider().get_payment(payment.provider_payment_id)
    except PaymentProviderError as exc:
        logger.warning(
            "Payment status sync failed",
            extra={"payment_id": payment.provider_payment_id, "error": str(exc)},
        )
        return payment
    if status.status not in _STATUS_MAP:
        return payment  # still pending at the provider
    try:
        return mark_result(
            payment.pk,
            status=status.status,
            amount_kopecks=status.amount_kopecks,
            raw_data=status.raw_data,
        )
    except PaymentError:
        logger.exception("Payment status sync could not be applied")
        return payment


def sync_order_payments(order: Order) -> Order:
    """Sync every still-pending payment of ``order``, then return the fresh order."""
    for payment in order.payments.filter(status=Payment.Status.PENDING):
        sync_payment(payment)
    order.refresh_from_db()
    return order


def reconcile_payments() -> dict[str, int]:
    """Periodic sweep: confirm pending payments and re-queue letters that did not go out.

    Returns counts for the task log: ``{"synced": n, "requeued": m}``.
    """
    synced = 0
    for payment in Payment.objects.filter(status=Payment.Status.PENDING).iterator():
        if sync_payment(payment).status != Payment.Status.PENDING:
            synced += 1

    # A paid order stays in ``paid`` until the letter really went out (issue_paid_order moves
    # it on). If the broker or SMTP was down, queue it again; the dedup key makes it safe.
    now = timezone.now()
    stuck = Order.objects.filter(
        status=Order.Status.PAID,
        paid_at__lt=now - timedelta(minutes=UNSENT_GRACE_MINUTES),
        paid_at__gt=now - timedelta(hours=UNSENT_GIVE_UP_HOURS),
    )
    requeued = 0
    for order in stuck.iterator():
        # Each attempt stamps fresh PDF copies, so retry at most every REQUEUE_COOLDOWN_SECONDS.
        if not cache.add(f"requeue-letter:{order.pk}", 1, timeout=REQUEUE_COOLDOWN_SECONDS):
            continue
        send_order_files.delay(str(order.pk))
        requeued += 1
    return {"synced": synced, "requeued": requeued}


def expire_pending() -> int:
    """Unpaid orders older than an hour become expired.

    Before giving up on an order, ask the provider once more: a customer who paid at the
    last minute must not lose the order just because the webhook was missed.
    """
    cutoff = timezone.now() - timedelta(minutes=PAYMENT_MINUTES)
    count = 0
    pending = Order.objects.filter(status=Order.Status.PENDING, created_at__lt=cutoff)
    for order in pending.iterator():
        for payment in order.payments.filter(status=Payment.Status.PENDING):
            sync_payment(payment)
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

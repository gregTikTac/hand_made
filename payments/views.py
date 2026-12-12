"""Payment confirmation page and the YooKassa webhook endpoint."""

import logging

from django.conf import settings
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from orders.models import Order
from orders.views import LAST_ORDER_SESSION_KEY
from payments.providers.yookassa import is_known_webhook_ip
from payments.services import PaymentError, handle_webhook, mark_result, start_payment

logger = logging.getLogger(__name__)


def _order(request):
    order_id = request.session.get(LAST_ORDER_SESSION_KEY)
    if not order_id:
        return None
    return Order.objects.filter(pk=order_id).first()


def _client_ip(request) -> str:
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "")


def pay(request):
    """Start (or resume) payment. Real provider: redirect to its form.

    Mock provider (dev only): render a local stand-in page so the flow can be
    exercised without real YooKassa credentials.
    """
    order = _order(request)
    if order is None:
        return redirect("orders:cart")
    if order.status not in {Order.Status.CREATED, Order.Status.PENDING}:
        return redirect("orders:done")

    try:
        payment, redirect_url = start_payment(order)
    except PaymentError:
        logger.error("Payment creation failed", extra={"order_id": str(order.pk)})
        return render(request, "payments/failed.html", {"order": order})

    if redirect_url:
        return redirect(redirect_url)

    if request.method == "POST":
        if getattr(settings, "PAYMENT_PROVIDER", "mock") != "mock":
            return HttpResponseBadRequest("not allowed")
        outcome = "canceled" if request.POST.get("action") == "cancel" else "succeeded"
        mark_result(payment.pk, status=outcome, amount_kopecks=payment.amount)
        if outcome == "canceled":
            return redirect("payments:failed")
        return redirect("orders:done")

    return render(request, "payments/pay.html", {"order": order, "payment": payment})


def failed(request):
    """Payment failed / canceled page."""
    order = _order(request)
    return render(request, "payments/failed.html", {"order": order})


@csrf_exempt
@require_POST
def yookassa_webhook(request):
    """YooKassa calls this after any payment event. Always answers 200 once parsed,
    per https://yookassa.ru/developers/using-api/webhooks — any other status makes
    YooKassa retry the same notification for 24 hours.
    """
    ip = _client_ip(request)
    if ip and not is_known_webhook_ip(ip):
        logger.warning("YooKassa webhook from unexpected IP", extra={"ip": ip})
        # Still processed: get_payment() re-checks with the API regardless, so a
        # spoofed IP cannot forge a payment, only waste one lookup.

    try:
        handle_webhook(request.body)
    except PaymentError as exc:
        logger.warning("YooKassa webhook: %s", exc)
        return HttpResponse("ok")  # unknown/duplicate payment id — nothing to retry
    except Exception:
        logger.exception("YooKassa webhook processing failed")
        return HttpResponse("ok")  # swallow and let the next poll/retry catch up
    return HttpResponse("ok")

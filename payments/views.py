"""The stand-in payment page and its signed notification."""

import json

from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from orders.views import LAST_ORDER_SESSION_KEY
from payments.models import Payment
from payments.services import PaymentError, apply_result, parse_notification, start_payment


def _order(request):
    from orders.models import Order

    order_id = request.session.get(LAST_ORDER_SESSION_KEY)
    if not order_id:
        return None
    return Order.objects.filter(pk=order_id).first()


def pay(request):
    """Confirm page. Only the browser that just checked out can press the button."""
    order = _order(request)
    if order is None:
        return redirect("orders:cart")
    if order.status not in {"created", "pending"}:
        return redirect("orders:done")
    payment = start_payment(order)
    if request.method == "POST":
        outcome = "canceled" if request.POST.get("action") == "cancel" else "succeeded"
        apply_result(payment.pk, amount=payment.amount, outcome=outcome)
        if outcome == "canceled":
            return redirect("payments:failed")
        return redirect("orders:done")
    return render(request, "payments/pay.html", {"order": order, "payment": payment})


def failed(request):
    order = _order(request)
    return render(request, "payments/failed.html", {"order": order})


@csrf_exempt
@require_POST
def notify(request):
    """Signed result from the local provider. A repeat is accepted and ignored."""
    try:
        parse_notification(request.body, request.headers.get("X-Local-Signature", ""))
    except (PaymentError, Payment.DoesNotExist):
        return HttpResponseBadRequest("bad notification")
    return HttpResponse("ok")


def notification_body(payment_id, amount: int, outcome: str) -> bytes:
    return json.dumps(
        {"payment_id": str(payment_id), "amount": amount, "outcome": outcome}
    ).encode()

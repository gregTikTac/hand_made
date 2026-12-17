"""Cart and guest checkout. Payment starts in stage 4; here the order is only created."""

import logging

from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods, require_POST
from django_ratelimit.decorators import ratelimit

from catalog.files import source_pdfs
from catalog.models import Product
from delivery.services import get_active_links, links_for_order, signed_urls
from orders import cart
from orders.forms import CheckoutForm
from orders.models import Order
from orders.selectors import load_cart
from orders.services import PriceChangedError, parse_seen, place_order, prices_match, seen_token

logger = logging.getLogger(__name__)

LAST_ORDER_SESSION_KEY = "last_order_id"


def _client_ip(request):
    return request.META.get("REMOTE_ADDR") or None


def cart_page(request):
    summary = load_cart(request.session)
    form = CheckoutForm()
    return render(
        request,
        "orders/cart.html",
        {
            "summary": summary,
            "form": form,
            "seen_token": seen_token(summary.lines),
            "price_changed": False,
        },
    )


@require_POST
def add(request, product_id):
    product = get_object_or_404(Product.objects.published(), pk=product_id)
    cart.add(request.session, product.pk)
    if request.headers.get("HX-Request"):
        button_css = request.POST.get("css", "")
        if button_css not in {"btn btn--sm", "btn btn--block", "btn"}:
            button_css = "btn btn--sm"
        return render(request, "orders/_added.html", {"button_css": button_css})
    return redirect("orders:cart")


@require_POST
def remove(request, product_id):
    cart.remove(request.session, product_id)
    summary = load_cart(request.session)
    if request.headers.get("HX-Request"):
        return render(
            request,
            "orders/_cart_body.html",
            {
                "summary": summary,
                "form": CheckoutForm(),
                "seen_token": seen_token(summary.lines),
                "price_changed": False,
                "oob": True,
            },
        )
    return redirect("orders:cart")


@ratelimit(key="ip", rate="8/m", method="POST", block=False)
def checkout(request):
    """Create the order. A second submit is required when a price moved since the page was rendered."""
    if request.method != "POST":
        return redirect("orders:cart")
    summary = load_cart(request.session)
    if not summary.lines:
        return redirect("orders:cart")
    if getattr(request, "limited", False):
        form = CheckoutForm(request.POST)
        return render(
            request,
            "orders/cart.html",
            {
                "summary": summary,
                "form": form,
                "seen_token": seen_token(summary.lines),
                "price_changed": False,
                "rate_limited": True,
            },
            status=429,
        )

    form = CheckoutForm(request.POST)
    seen = parse_seen(request.POST.get("seen", ""))
    changed = form.is_valid() and not prices_match(summary.lines, seen)
    if not form.is_valid() or changed:
        return render(
            request,
            "orders/cart.html",
            {
                "summary": summary,
                "form": form,
                "seen_token": seen_token(summary.lines),
                "price_changed": changed,
            },
        )

    products = [line.product for line in summary.lines]
    try:
        order = place_order(
            products=products,
            seen=seen,
            email=form.cleaned_data["email"],
            marketing=False,
            ip=_client_ip(request),
            user_agent=request.META.get("HTTP_USER_AGENT", ""),
        )
    except PriceChangedError:
        summary = load_cart(request.session)
        return render(
            request,
            "orders/cart.html",
            {
                "summary": summary,
                "form": form,
                "seen_token": seen_token(summary.lines),
                "price_changed": True,
            },
        )

    cart.clear(request.session)
    request.session[LAST_ORDER_SESSION_KEY] = str(order.pk)
    from contextlib import suppress

    from payments.services import PaymentError, start_payment

    with suppress(PaymentError):
        # The /pay/ page retries and shows a friendly error if it still fails.
        start_payment(order)
    return redirect("payments:pay")


def done(request):
    """Where YooKassa sends the customer back. Shows the real state of the order.

    The webhook may be late or missing, so a still-unpaid order is checked against the
    provider right here (same safe path as the webhook: status comes from the API).
    Paid orders also show download links when the files are ready.
    """
    from payments.services import sync_order_payments

    order_id = request.session.get(LAST_ORDER_SESSION_KEY)
    order = Order.objects.filter(pk=order_id).first() if order_id else None
    if order is None:
        return redirect("orders:cart")
    if order.status == Order.Status.PENDING:
        order = sync_order_payments(order)

    paid_states = {
        Order.Status.PAID,
        Order.Status.FULFILLED,
        Order.Status.AWAITING_RELEASE,
    }
    links = []
    files_ready = False
    if order.status in paid_states:
        has_files = any(source_pdfs(item.product) for item in order.items.select_related("product"))
        active = get_active_links(order)
        if active.exists():
            links = signed_urls(active)
            files_ready = True
        elif has_files:
            # If the worker has not finished yet, create the links here so the customer
            # sees the download button immediately. The Celery task is idempotent.
            try:
                links = links_for_order(order)
            except Exception:
                logger.exception("done: failed to build links for order %s", order.number)
                links = []
            if links:
                files_ready = True
        else:
            files_ready = True  # preorder: no files yet, nothing to download

    return render(
        request,
        "orders/done.html",
        {
            "order": order,
            "is_paid": order.status in paid_states,
            "is_waiting": order.status in {Order.Status.CREATED, Order.Status.PENDING},
            "links": links,
            "files_ready": files_ready,
        },
    )


@require_http_methods(["GET", "POST"])
@ratelimit(key="ip", rate="5/h", method="POST", block=False)
def lookup(request):
    """Recover purchase links with order number and email. No hint whether the order exists."""
    links = []
    rate_limited = False
    form_submitted = False
    if request.method == "POST":
        form_submitted = True
        if getattr(request, "limited", False):
            rate_limited = True
        else:
            email = (request.POST.get("email") or "").strip()
            number = (request.POST.get("number") or "").strip()
            order = (
                Order.objects.filter(
                    number=number,
                    email__iexact=email,
                    status__in={
                        Order.Status.PAID,
                        Order.Status.FULFILLED,
                        Order.Status.AWAITING_RELEASE,
                    },
                )
                .prefetch_related("items__product")
                .first()
            )
            if order is not None:
                try:
                    links = links_for_order(order, reset=False)
                except Exception:
                    logger.exception("lookup: failed to build links for order %s", order.number)
                    links = []
    return render(
        request,
        "orders/lookup.html",
        {
            "links": links,
            "rate_limited": rate_limited,
            "form_submitted": form_submitted,
        },
    )

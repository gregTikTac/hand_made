"""End-to-end payment flow: the mock button, YooKassa webhooks, and expiry.

The mock-provider path exercises the full HTTP flow (checkout -> /pay/ -> webhook-free
button). The YooKassa path patches ``get_payment_provider`` so no network call is made
here — the adapter itself is covered by ``test_yookassa_provider.py``.
"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core import mail
from django.core.files.base import ContentFile
from django.urls import reverse
from django.utils import timezone

from catalog.factories import ProductFactory
from delivery.tests.test_delivery import real_pdf
from orders.models import Order
from orders.services import place_order, transition
from orders.tests.test_cart import add, checkout
from payments.models import Payment
from payments.providers.base import PaymentProviderError, PaymentResult, PaymentStatus
from payments.services import (
    PaymentError,
    expire_pending,
    handle_webhook,
    mark_result,
    reconcile_payments,
    start_payment,
    sync_payment,
)
from payments.tasks import expire_unpaid_orders
from payments.tasks import reconcile_payments as reconcile_payments_task

pytestmark = pytest.mark.django_db


def sellable():
    product = ProductFactory()
    product.pdf_file.save("schema.pdf", ContentFile(real_pdf()), save=True)
    return product


def _placed_order(product):
    return place_order(
        products=[product],
        seen={product.pk: product.base_price},
        email="buyer@example.com",
        marketing=False,
        ip="127.0.0.1",
        user_agent="test",
    )


def _pending_payment():
    payment_order = _placed_order(sellable())
    transition(payment_order, "pay")
    return Payment.objects.create(
        order=payment_order,
        provider="yookassa",
        provider_payment_id="pay-1",
        idempotence_key="idem-1",
        amount=payment_order.total,
        status=Payment.Status.PENDING,
    )


# ---------------------------------------------------------------------------
# Mock provider: the full HTTP flow, no network calls at all.
# ---------------------------------------------------------------------------


def test_mock_pay_button_sends_the_letter_once(client):
    product = sellable()
    add(client, product)
    checkout(client, product, product.base_price)
    response = client.post(reverse("payments:pay"), {"action": "pay"})
    assert response.status_code == 302
    assert response.url == reverse("orders:done")
    order = Order.objects.get()
    assert order.status == Order.Status.FULFILLED
    assert order.paid_at is not None
    assert len(mail.outbox) == 1
    client.post(reverse("payments:pay"), {"action": "pay"})
    assert len(mail.outbox) == 1
    assert Payment.objects.get().status == Payment.Status.SUCCEEDED


def test_mock_pay_creates_download_links(client):
    product = sellable()
    add(client, product)
    checkout(client, product, product.base_price)
    client.post(reverse("payments:pay"), {"action": "pay"})
    order = Order.objects.get()
    assert order.status == Order.Status.FULFILLED
    from delivery.models import DownloadLink

    links = DownloadLink.objects.filter(order_item__order=order)
    assert links.exists()
    assert order.emails.filter(status="sent").exists()


def test_mock_cancel_does_not_send_a_letter(client):
    product = ProductFactory()
    add(client, product)
    checkout(client, product, product.base_price)
    response = client.post(reverse("payments:pay"), {"action": "cancel"})
    assert response.url == reverse("payments:failed")
    assert Order.objects.get().status == Order.Status.CANCELED
    assert mail.outbox == []


def test_pay_page_redirects_to_cart_without_a_session_order(client):
    assert client.get(reverse("payments:pay")).url == reverse("orders:cart")


def test_pay_page_redirects_to_done_once_already_paid(client):
    product = sellable()
    add(client, product)
    checkout(client, product, product.base_price)
    client.post(reverse("payments:pay"), {"action": "pay"})
    assert client.get(reverse("payments:pay")).url == reverse("orders:done")


def test_yookassa_redirect_is_followed_from_the_pay_page(client, settings):
    settings.PAYMENT_PROVIDER = "yookassa"
    settings.YOOKASSA_SHOP_ID = "shop"
    settings.YOOKASSA_API_KEY = "test_key"
    product = sellable()
    add(client, product)
    fake_result = PaymentResult(
        provider_payment_id="pay-1",
        redirect_url="https://yoomoney.ru/pay/1",
        status="pending",
        raw_data={"confirmation": {"confirmation_url": "https://yoomoney.ru/pay/1"}},
    )
    with patch("payments.services.get_payment_provider") as get_provider:
        get_provider.return_value.create_payment.return_value = fake_result
        checkout(client, product, product.base_price)
        pay_response = client.get(reverse("payments:pay"))
    assert pay_response.status_code == 302
    assert pay_response.url == "https://yoomoney.ru/pay/1"


def test_yookassa_provider_rejects_the_mock_only_post(client, settings):
    settings.PAYMENT_PROVIDER = "yookassa"
    settings.YOOKASSA_SHOP_ID = "shop"
    settings.YOOKASSA_API_KEY = "test_key"
    payment = _pending_payment()
    session = client.session
    session["last_order_id"] = str(payment.order_id)
    session.save()
    with patch("payments.views.start_payment", return_value=(payment, None)):
        response = client.post(reverse("payments:pay"), {"action": "pay"})
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# start_payment: provider failure and idempotent resume.
# ---------------------------------------------------------------------------


def test_start_payment_marks_failed_and_raises_on_provider_error(settings):
    settings.PAYMENT_PROVIDER = "yookassa"
    settings.YOOKASSA_SHOP_ID = "shop"
    settings.YOOKASSA_API_KEY = "test_key"
    order = _placed_order(sellable())
    with patch("payments.services.get_payment_provider") as get_provider:
        get_provider.return_value.create_payment.side_effect = PaymentProviderError("boom")
        with pytest.raises(PaymentError):
            start_payment(order)
    assert Payment.objects.get().status == Payment.Status.FAILED


def test_start_payment_resumes_the_pending_payment_with_its_redirect_url(settings):
    settings.PAYMENT_PROVIDER = "yookassa"
    settings.YOOKASSA_SHOP_ID = "shop"
    settings.YOOKASSA_API_KEY = "test_key"
    order = _placed_order(sellable())
    fake_result = PaymentResult(
        provider_payment_id="pay-1",
        redirect_url="https://yoomoney.ru/pay/1",
        status="pending",
        raw_data={"confirmation": {"confirmation_url": "https://yoomoney.ru/pay/1"}},
    )
    with patch("payments.services.get_payment_provider") as get_provider:
        get_provider.return_value.create_payment.return_value = fake_result
        _, first_url = start_payment(order)
        _, second_url = start_payment(order)
    assert first_url == second_url == "https://yoomoney.ru/pay/1"
    assert Payment.objects.count() == 1


# ---------------------------------------------------------------------------
# handle_webhook / mark_result: the webhook body is never trusted on its own.
# ---------------------------------------------------------------------------


def test_handle_webhook_fetches_authoritative_status_and_pays(settings):
    settings.PAYMENT_PROVIDER = "yookassa"
    payment = _pending_payment()
    with patch("payments.services.get_payment_provider") as get_provider:
        provider = get_provider.return_value
        provider.extract_payment_id.return_value = "pay-1"
        provider.get_payment.return_value = PaymentStatus(
            status="succeeded", amount_kopecks=payment.amount, raw_data={"status": "succeeded"}
        )
        handle_webhook(b"irrelevant body")
    payment.refresh_from_db()
    assert payment.status == Payment.Status.SUCCEEDED
    payment.order.refresh_from_db()
    assert payment.order.status == Order.Status.FULFILLED
    assert len(mail.outbox) == 1


def test_handle_webhook_unknown_payment_id_raises_payment_error(settings):
    settings.PAYMENT_PROVIDER = "yookassa"
    with patch("payments.services.get_payment_provider") as get_provider:
        get_provider.return_value.extract_payment_id.return_value = "missing"
        with pytest.raises(PaymentError):
            handle_webhook(b"irrelevant body")


def test_webhook_view_always_answers_ok_even_for_unknown_payment(client):
    response = client.post(
        reverse("payments:yookassa_webhook"),
        data=b'{"object":{"id":"missing"}}',
        content_type="application/json",
    )
    assert response.status_code == 200


def test_webhook_view_swallows_unexpected_provider_errors(client):
    with patch("payments.views.handle_webhook", side_effect=RuntimeError("boom")):
        response = client.post(
            reverse("payments:yookassa_webhook"), data=b"{}", content_type="application/json"
        )
    assert response.status_code == 200


def test_webhook_from_unknown_ip_is_still_processed(client):
    response = client.post(
        reverse("payments:yookassa_webhook"),
        data=b'{"object":{"id":"missing"}}',
        content_type="application/json",
        REMOTE_ADDR="8.8.8.8",
    )
    assert response.status_code == 200


def test_mark_result_rejects_a_mismatched_amount():
    payment = _pending_payment()
    mark_result(payment.pk, status="succeeded", amount_kopecks=1)
    payment.refresh_from_db()
    assert payment.status == Payment.Status.FAILED
    payment.order.refresh_from_db()
    assert payment.order.status == Order.Status.NEEDS_REVIEW
    assert mail.outbox == []


def test_mark_result_canceled_does_not_send_mail():
    payment = _pending_payment()
    mark_result(payment.pk, status="canceled", amount_kopecks=payment.amount)
    payment.order.refresh_from_db()
    assert payment.order.status == Order.Status.CANCELED
    assert mail.outbox == []


def test_mark_result_unexpected_status_raises():
    payment = _pending_payment()
    with pytest.raises(PaymentError):
        mark_result(payment.pk, status="waiting_for_capture", amount_kopecks=payment.amount)


def test_mark_result_resends_when_order_already_paid_but_mail_never_went_out():
    payment = _pending_payment()
    mark_result(payment.pk, status="succeeded", amount_kopecks=payment.amount)
    assert len(mail.outbox) == 1
    result = mark_result(payment.pk, status="succeeded", amount_kopecks=payment.amount)
    assert result.status == Payment.Status.SUCCEEDED


# ---------------------------------------------------------------------------
# Expiry sweep.
# ---------------------------------------------------------------------------


def test_pending_order_expires_after_an_hour():
    payment = _pending_payment()
    order = payment.order
    Order.objects.filter(pk=order.pk).update(created_at=timezone.now() - timedelta(hours=2))
    assert expire_pending() == 1
    order.refresh_from_db()
    assert order.status == Order.Status.EXPIRED
    payment.refresh_from_db()
    assert payment.status == Payment.Status.CANCELED
    assert expire_pending() == 0
    assert expire_unpaid_orders() == 0


# ---------------------------------------------------------------------------
# Safety net for a missed webhook: sync on return, periodic sweep, expiry re-check.
# ---------------------------------------------------------------------------


def _provider_says(status, amount):
    return patch(
        "payments.services.get_payment_provider",
        return_value=type(
            "P",
            (),
            {
                "get_payment": lambda self, pid: PaymentStatus(
                    status=status, amount_kopecks=amount, raw_data={"status": status}
                )
            },
        )(),
    )


def test_sync_payment_pays_the_order_without_a_webhook():
    payment = _pending_payment()
    with _provider_says("succeeded", payment.amount):
        result = sync_payment(payment)
    assert result.status == Payment.Status.SUCCEEDED
    payment.order.refresh_from_db()
    assert payment.order.status == Order.Status.FULFILLED
    assert len(mail.outbox) == 1


def test_sync_payment_leaves_a_still_pending_payment_alone():
    payment = _pending_payment()
    with _provider_says("pending", payment.amount):
        result = sync_payment(payment)
    assert result.status == Payment.Status.PENDING
    assert mail.outbox == []


def test_sync_payment_swallows_a_provider_outage():
    payment = _pending_payment()
    with patch("payments.services.get_payment_provider") as get_provider:
        get_provider.return_value.get_payment.side_effect = PaymentProviderError("down")
        result = sync_payment(payment)
    assert result.status == Payment.Status.PENDING


def test_sync_payment_with_a_wrong_amount_flags_the_order_not_pays_it():
    payment = _pending_payment()
    with _provider_says("succeeded", 1):
        sync_payment(payment)
    payment.order.refresh_from_db()
    assert payment.order.status == Order.Status.NEEDS_REVIEW
    assert mail.outbox == []


def test_done_page_confirms_a_payment_whose_webhook_never_came(client):
    payment = _pending_payment()
    session = client.session
    session["last_order_id"] = str(payment.order_id)
    session.save()
    with _provider_says("succeeded", payment.amount):
        response = client.get(reverse("orders:done"))
    assert response.status_code == 200
    assert "оплачен" in response.content.decode()
    assert len(mail.outbox) == 1


def test_done_page_says_waiting_while_the_bank_has_not_confirmed(client):
    payment = _pending_payment()
    session = client.session
    session["last_order_id"] = str(payment.order_id)
    session.save()
    with _provider_says("pending", payment.amount):
        response = client.get(reverse("orders:done"))
    body = response.content.decode()
    assert "Ждём подтверждения" in body
    assert "Заказ " + payment.order.number + " оплачен" not in body
    assert mail.outbox == []


def test_done_page_does_not_claim_payment_for_a_canceled_order(client):
    payment = _pending_payment()
    session = client.session
    session["last_order_id"] = str(payment.order_id)
    session.save()
    with _provider_says("canceled", payment.amount):
        response = client.get(reverse("orders:done"))
    assert "не оплачен" in response.content.decode()


def test_reconcile_confirms_pending_payments_and_is_idempotent():
    payment = _pending_payment()
    with _provider_says("succeeded", payment.amount):
        assert reconcile_payments()["synced"] == 1
        assert reconcile_payments_task()["synced"] == 0
    assert len(mail.outbox) == 1


def test_reconcile_requeues_a_paid_order_whose_letter_never_went_out():
    payment = _pending_payment()
    order = payment.order
    with patch("payments.services.send_order_files") as send:
        mark_result(payment.pk, status="succeeded", amount_kopecks=payment.amount)
        send.delay.assert_called_once()
    order.refresh_from_db()
    assert order.status == Order.Status.PAID  # letter never went out
    Order.objects.filter(pk=order.pk).update(paid_at=timezone.now() - timedelta(minutes=10))
    result = reconcile_payments()
    assert result["requeued"] == 1
    order.refresh_from_db()
    assert order.status == Order.Status.FULFILLED
    assert len(mail.outbox) == 1
    assert reconcile_payments()["requeued"] == 0


def test_reconcile_ignores_a_freshly_paid_order():
    payment = _pending_payment()
    with patch("payments.services.send_order_files"):
        mark_result(payment.pk, status="succeeded", amount_kopecks=payment.amount)
    assert reconcile_payments()["requeued"] == 0


def test_expiry_rechecks_the_provider_before_giving_up():
    payment = _pending_payment()
    Order.objects.filter(pk=payment.order_id).update(created_at=timezone.now() - timedelta(hours=2))
    with _provider_says("succeeded", payment.amount):
        assert expire_pending() == 0
    payment.order.refresh_from_db()
    assert payment.order.status == Order.Status.FULFILLED

"""Local payment: the button, a signed repeat, a bad amount, and the hour limit."""

import json
from datetime import timedelta

import pytest
from django.core import mail
from django.core.files.base import ContentFile
from django.urls import reverse
from django.utils import timezone

from catalog.factories import ProductFactory
from delivery.tests.test_delivery import real_pdf
from orders.models import Order
from orders.tests.test_cart import add, checkout
from payments.models import Payment
from payments.services import expire_pending, sign_body
from payments.tasks import expire_unpaid_orders
from payments.views import notification_body

pytestmark = pytest.mark.django_db


def sellable():
    product = ProductFactory()
    product.pdf_file.save("schema.pdf", ContentFile(real_pdf()), save=True)
    return product


def test_pay_button_sends_the_letter_once(client):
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
    done = client.get(reverse("orders:done"))
    assert order.number in done.content.decode()
    client.post(reverse("payments:pay"), {"action": "pay"})
    assert len(mail.outbox) == 1
    assert Payment.objects.get().status == Payment.Status.SUCCEEDED


def test_cancel_does_not_send_a_letter(client):
    product = ProductFactory()
    add(client, product)
    checkout(client, product, product.base_price)
    response = client.post(reverse("payments:pay"), {"action": "cancel"})
    assert response.url == reverse("payments:failed")
    assert Order.objects.get().status == Order.Status.CANCELED
    assert mail.outbox == []


def test_repeat_notification_is_accepted_and_does_not_send_again(client):
    product = sellable()
    add(client, product)
    checkout(client, product, product.base_price)
    payment = Payment.objects.get()
    body = notification_body(payment.pk, payment.amount, "succeeded")
    headers = {"HTTP_X_LOCAL_SIGNATURE": sign_body(body)}
    first = client.post(
        reverse("payments:notify"), data=body, content_type="application/json", **headers
    )
    second = client.post(
        reverse("payments:notify"), data=body, content_type="application/json", **headers
    )
    assert first.status_code == 200
    assert second.status_code == 200
    assert len(mail.outbox) == 1
    assert Order.objects.get().status == Order.Status.FULFILLED


def test_bad_signature_and_wrong_amount_do_not_pay(client):
    product = ProductFactory(base_price=45000)
    add(client, product)
    checkout(client, product, 45000)
    payment = Payment.objects.get()
    body = notification_body(payment.pk, payment.amount, "succeeded")
    bad = client.post(
        reverse("payments:notify"),
        data=body,
        content_type="application/json",
        HTTP_X_LOCAL_SIGNATURE="nope",
    )
    assert bad.status_code == 400
    assert Order.objects.get().status == Order.Status.PENDING
    wrong = notification_body(payment.pk, 1, "succeeded")
    response = client.post(
        reverse("payments:notify"),
        data=wrong,
        content_type="application/json",
        HTTP_X_LOCAL_SIGNATURE=sign_body(wrong),
    )
    assert response.status_code == 200
    order = Order.objects.get()
    assert order.status == Order.Status.NEEDS_REVIEW
    assert order.paid_at is None
    assert mail.outbox == []
    assert json.loads(wrong)["amount"] == 1


def test_pending_order_expires_after_an_hour(client):
    product = ProductFactory()
    add(client, product)
    checkout(client, product, product.base_price)
    order = Order.objects.get()
    Order.objects.filter(pk=order.pk).update(created_at=timezone.now() - timedelta(hours=2))
    assert expire_pending() == 1
    order.refresh_from_db()
    assert order.status == Order.Status.EXPIRED
    assert Payment.objects.get().status == Payment.Status.CANCELED
    assert expire_pending() == 0
    assert expire_unpaid_orders() == 0

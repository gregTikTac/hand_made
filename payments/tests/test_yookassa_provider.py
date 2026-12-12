"""YooKassa adapter: amount conversion, payment creation, and status refetch.

No real network calls: ``requests.post``/``requests.get`` are patched per test.
"""

from unittest.mock import Mock, patch

import pytest

from payments.providers.base import PaymentProviderError
from payments.providers.yookassa import YooKassaProvider, is_known_webhook_ip

pytestmark = pytest.mark.django_db


def provider(settings):
    settings.YOOKASSA_SHOP_ID = "1533622"
    settings.YOOKASSA_API_KEY = "test_secret_key"
    return YooKassaProvider()


def _response(json_data, status=200):
    resp = Mock()
    resp.status_code = status
    resp.json.return_value = json_data
    resp.text = str(json_data)
    resp.raise_for_status = Mock()
    if status >= 400:
        import requests

        resp.raise_for_status.side_effect = requests.HTTPError(response=resp)
    return resp


def test_requires_credentials(settings):
    settings.YOOKASSA_SHOP_ID = ""
    settings.YOOKASSA_API_KEY = ""
    with pytest.raises(PaymentProviderError):
        YooKassaProvider()


@pytest.mark.parametrize(
    "kopecks,expected",
    [(10000, "100.00"), (12345, "123.45"), (1, "0.01"), (99, "0.99")],
)
def test_amount_str_round_trips_kopecks(kopecks, expected):
    assert YooKassaProvider._amount_str(kopecks) == expected
    assert YooKassaProvider._amount_kopecks(expected) == kopecks


def test_create_payment_uses_basic_auth_and_decimal_amount(settings):
    p = provider(settings)
    fake = _response(
        {
            "id": "2d71e73c-0006-5000-8000-1a7f1b00f1f1",
            "status": "pending",
            "amount": {"value": "100.00", "currency": "RUB"},
            "confirmation": {
                "type": "redirect",
                "confirmation_url": "https://yoomoney.ru/pay/xyz",
            },
        }
    )
    with patch("payments.providers.yookassa.requests.post", return_value=fake) as post:
        result = p.create_payment(
            order_id="order-1",
            amount_kopecks=10000,
            email="buyer@example.com",
            return_url="https://shop.example/orders/done/",
            idempotence_key="idem-1",
        )
    assert result.provider_payment_id == "2d71e73c-0006-5000-8000-1a7f1b00f1f1"
    assert result.redirect_url == "https://yoomoney.ru/pay/xyz"
    kwargs = post.call_args.kwargs
    assert kwargs["auth"] == ("1533622", "test_secret_key")
    assert kwargs["headers"]["Idempotence-Key"] == "idem-1"
    assert kwargs["json"]["amount"]["value"] == "100.00"
    assert isinstance(kwargs["json"]["amount"]["value"], str)


def test_create_payment_raises_on_http_error(settings):
    p = provider(settings)
    fake = _response({"type": "error", "description": "bad request"}, status=400)
    with (
        patch("payments.providers.yookassa.requests.post", return_value=fake),
        pytest.raises(PaymentProviderError),
    ):
        p.create_payment(
            order_id="order-1",
            amount_kopecks=10000,
            email="buyer@example.com",
            return_url="https://shop.example/orders/done/",
            idempotence_key="idem-1",
        )


def test_get_payment_reports_authoritative_status(settings):
    p = provider(settings)
    fake = _response(
        {
            "id": "2d71e73c-0006-5000-8000-1a7f1b00f1f1",
            "status": "succeeded",
            "amount": {"value": "100.00", "currency": "RUB"},
        }
    )
    with patch("payments.providers.yookassa.requests.get", return_value=fake):
        status = p.get_payment("2d71e73c-0006-5000-8000-1a7f1b00f1f1")
    assert status.status == "succeeded"
    assert status.amount_kopecks == 10000


def test_extract_payment_id_from_webhook_body():
    body = (
        b'{"type":"notification","event":"payment.succeeded",'
        b'"object":{"id":"2d71e73c-0006-5000-8000-1a7f1b00f1f1","status":"succeeded"}}'
    )
    # extract_payment_id never touches the network; __init__ needs no credentials check
    # bypassed, so build without triggering the credentials guard via object.__new__.
    p = YooKassaProvider.__new__(YooKassaProvider)
    assert p.extract_payment_id(body) == "2d71e73c-0006-5000-8000-1a7f1b00f1f1"


def test_extract_payment_id_rejects_malformed_body():
    p = YooKassaProvider.__new__(YooKassaProvider)
    with pytest.raises(PaymentProviderError):
        p.extract_payment_id(b"not json")


def test_refund_payment_sends_amount_and_idempotence_key(settings):
    p = provider(settings)
    fake = _response({"id": "refund-1", "status": "succeeded"})
    with patch("payments.providers.yookassa.requests.post", return_value=fake) as post:
        assert p.refund_payment("2d71e73c-0006-5000-8000-1a7f1b00f1f1", 10000) is True
    kwargs = post.call_args.kwargs
    assert kwargs["json"]["payment_id"] == "2d71e73c-0006-5000-8000-1a7f1b00f1f1"
    assert kwargs["json"]["amount"]["value"] == "100.00"
    assert kwargs["headers"]["Idempotence-Key"]


def test_refund_payment_returns_false_on_error(settings):
    p = provider(settings)
    fake = _response({"type": "error"}, status=400)
    with patch("payments.providers.yookassa.requests.post", return_value=fake):
        assert p.refund_payment("missing", 10000) is False


@pytest.mark.parametrize(
    "ip,expected",
    [
        ("185.71.76.5", True),
        ("77.75.156.11", True),
        ("8.8.8.8", False),
        ("not-an-ip", False),
    ],
)
def test_known_webhook_ip_ranges(ip, expected):
    assert is_known_webhook_ip(ip) is expected

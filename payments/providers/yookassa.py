"""YooKassa payment provider adapter.

Reference (verified against the live docs, 2026-12-12):
- Create payment:  https://yookassa.ru/developers/payment-acceptance/getting-started/quick-start
- Webhooks:        https://yookassa.ru/developers/using-api/webhooks
- API reference:   https://yookassa.ru/developers/api

Key facts that drive this implementation:
- There is one API host for both test and live shops: ``https://api.yookassa.ru/v3``.
  There is no ``sandbox.yookassa.ru``. A shop is "test" or "live" depending on which
  shopId/secret key pair you use, not the URL.
- Authentication is HTTP Basic Auth: shopId as the username, secret key as the password.
- Money is passed as a *string* with two decimal places, e.g. ``"100.00"``, never a float.
- YooKassa does **not** sign shop-API webhooks with an HMAC secret. The documented way to
  trust a webhook is: (a) optionally check the source IP against YooKassa's published
  ranges, and (b) always re-fetch the payment by id from the API and act on that response,
  never on the webhook body alone. We do both here.
"""

import ipaddress
import json
import logging

import requests
from django.conf import settings

from payments.providers.base import (
    PaymentProvider,
    PaymentProviderError,
    PaymentResult,
    PaymentStatus,
)

logger = logging.getLogger(__name__)

API_URL = "https://api.yookassa.ru/v3"

# Published by YooKassa for webhook source-IP checks (defense in depth only —
# https://yookassa.ru/developers/using-api/webhooks).
WEBHOOK_IP_RANGES = (
    "185.71.76.0/27",
    "185.71.77.0/27",
    "77.75.153.0/25",
    "77.75.156.11/32",
    "77.75.156.35/32",
    "77.75.154.128/25",
    "2a02:5180::/32",
)


def is_known_webhook_ip(ip: str) -> bool:
    """True if ``ip`` is inside one of YooKassa's published webhook ranges."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in ipaddress.ip_network(net) for net in WEBHOOK_IP_RANGES)


class YooKassaProvider(PaymentProvider):
    """YooKassa payment provider, talking to the real v3 API."""

    def __init__(self):
        self.shop_id = settings.YOOKASSA_SHOP_ID
        self.api_key = settings.YOOKASSA_API_KEY
        if not self.shop_id or not self.api_key:
            raise PaymentProviderError(
                "YooKassa credentials not configured: "
                "YOOKASSA_SHOP_ID and YOOKASSA_API_KEY required"
            )
        self._auth = (self.shop_id, self.api_key)

    @staticmethod
    def _amount_str(kopecks: int) -> str:
        """Integer kopecks -> YooKassa's decimal-string rubles, e.g. 12345 -> '123.45'."""
        rubles, rest = divmod(int(kopecks), 100)
        return f"{rubles}.{rest:02d}"

    @staticmethod
    def _amount_kopecks(value: str) -> int:
        """YooKassa's decimal-string rubles -> integer kopecks, e.g. '123.45' -> 12345."""
        rubles, _, fraction = value.partition(".")
        fraction = (fraction + "00")[:2]
        return int(rubles) * 100 + int(fraction)

    def create_payment(
        self,
        order_id: str,
        amount_kopecks: int,
        email: str,
        return_url: str,
        idempotence_key: str,
    ) -> PaymentResult:
        """POST /payments — https://yookassa.ru/developers/api#create_payment."""
        payload = {
            "amount": {"value": self._amount_str(amount_kopecks), "currency": "RUB"},
            "capture": True,
            "confirmation": {"type": "redirect", "return_url": return_url},
            "description": f"Заказ {order_id}"[:128],
            "receipt": {
                "customer": {"email": email},
                "items": [
                    {
                        "description": f"Заказ {order_id}"[:128],
                        "quantity": "1",
                        "amount": {
                            "value": self._amount_str(amount_kopecks),
                            "currency": "RUB",
                        },
                        "vat_code": 1,
                        "payment_subject": "service",
                        "payment_mode": "full_payment",
                    }
                ],
            },
            "metadata": {"order_id": order_id},
        }
        try:
            response = requests.post(
                f"{API_URL}/payments",
                json=payload,
                auth=self._auth,
                headers={"Idempotence-Key": idempotence_key},
                timeout=10,
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            body = getattr(exc.response, "text", "")
            logger.error(
                "YooKassa create_payment failed",
                extra={"order_id": order_id, "error": str(exc), "body": body[:500]},
            )
            raise PaymentProviderError(f"Failed to create YooKassa payment: {exc}") from exc

        data = response.json()
        return PaymentResult(
            provider_payment_id=data["id"],
            redirect_url=data.get("confirmation", {}).get("confirmation_url"),
            status=data["status"],
            raw_data=data,
        )

    def extract_payment_id(self, body: bytes) -> str:
        """Read ``object.id`` out of the webhook body. Not trusted on its own."""
        try:
            payload = json.loads(body.decode())
            return payload["object"]["id"]
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise PaymentProviderError(f"Malformed webhook body: {exc}") from exc

    def get_payment(self, provider_payment_id: str) -> PaymentStatus:
        """GET /payments/{id} — the authoritative source of truth for status."""
        try:
            response = requests.get(
                f"{API_URL}/payments/{provider_payment_id}",
                auth=self._auth,
                timeout=10,
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            raise PaymentProviderError(f"Failed to fetch YooKassa payment: {exc}") from exc

        data = response.json()
        return PaymentStatus(
            status=data["status"],
            amount_kopecks=self._amount_kopecks(data["amount"]["value"]),
            raw_data=data,
        )

    def refund_payment(
        self, provider_payment_id: str, amount_kopecks: int, reason: str = ""
    ) -> bool:
        """POST /refunds — https://yookassa.ru/developers/api#create_refund."""
        payload = {
            "payment_id": provider_payment_id,
            "amount": {"value": self._amount_str(amount_kopecks), "currency": "RUB"},
        }
        if reason:
            payload["description"] = reason[:250]
        try:
            response = requests.post(
                f"{API_URL}/refunds",
                json=payload,
                auth=self._auth,
                headers={"Idempotence-Key": f"refund-{provider_payment_id}"},
                timeout=10,
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            logger.error(
                "YooKassa refund failed",
                extra={"payment_id": provider_payment_id, "error": str(exc)},
            )
            return False
        logger.info(
            "YooKassa refund initiated",
            extra={"payment_id": provider_payment_id, "refund_id": response.json().get("id")},
        )
        return True


def get_payment_provider() -> PaymentProvider:
    """Factory: return the provider configured by ``PAYMENT_PROVIDER``."""
    name = getattr(settings, "PAYMENT_PROVIDER", "mock")
    if name == "yookassa":
        return YooKassaProvider()
    if name == "mock":
        from payments.providers.mock import MockPaymentProvider

        return MockPaymentProvider()
    raise PaymentProviderError(f"Unknown payment provider: {name}")

"""Abstract base class for payment providers."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


@dataclass
class PaymentResult:
    """Result of creating a payment."""

    provider_payment_id: str
    """Unique payment ID from the provider."""

    redirect_url: str | None = None
    """URL to redirect the customer to for payment. None for providers with no redirect."""

    status: str = "pending"
    """Payment status right after creation: pending, succeeded, canceled."""

    raw_data: dict[str, Any] | None = None
    """Raw response from provider for debugging."""


@dataclass
class PaymentStatus:
    """Authoritative status of a payment, read back from the provider's API."""

    status: str
    """pending, succeeded, canceled, waiting_for_capture."""

    amount_kopecks: int
    """Amount the provider actually has on file for this payment, in kopecks."""

    raw_data: dict[str, Any] | None = None


class PaymentProvider(ABC):
    """Abstract payment provider. Each provider implements this interface.

    There is no cryptographic webhook signature with YooKassa's shop API
    (that exists only for OAuth partner integrations). The safe pattern is:
    the webhook only tells us *which* payment to look at; we always ask the
    provider's API for the authoritative status before trusting anything
    (see https://yookassa.ru/developers/using-api/webhooks — "Проверка
    подлинности уведомлений").
    """

    @abstractmethod
    def create_payment(
        self,
        order_id: str,
        amount_kopecks: int,
        email: str,
        return_url: str,
        idempotence_key: str,
    ) -> PaymentResult:
        """Create a payment and return the redirect URL to the payment form.

        Raises:
            PaymentProviderError: If payment creation fails.
        """

    @abstractmethod
    def extract_payment_id(self, body: bytes) -> str:
        """Pull the provider's payment id out of a webhook body.

        This does not verify anything: the id is only used to look up our
        own Payment row and then re-check status via ``get_payment``.

        Raises:
            PaymentProviderError: If the body is not parseable.
        """

    @abstractmethod
    def get_payment(self, provider_payment_id: str) -> PaymentStatus:
        """Fetch the authoritative payment status directly from the provider's API.

        Raises:
            PaymentProviderError: If the request fails.
        """

    @abstractmethod
    def refund_payment(
        self, provider_payment_id: str, amount_kopecks: int, reason: str = ""
    ) -> bool:
        """Initiate a refund for ``amount_kopecks`` of a succeeded payment.

        Raises:
            PaymentProviderError: If the refund cannot be initiated.
        """


class PaymentProviderError(Exception):
    """Generic payment provider error."""

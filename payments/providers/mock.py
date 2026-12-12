"""Mock payment provider for local development without real YooKassa credentials.

The browser is redirected to a local stand-in page (payments/pay.html) instead of a
real payment form. Pressing the button there posts back to the same view, which marks
the payment succeeded/canceled directly — there is no webhook round-trip to simulate.
"""

from payments.providers.base import (
    PaymentProvider,
    PaymentProviderError,
    PaymentResult,
    PaymentStatus,
)


class MockPaymentProvider(PaymentProvider):
    """Local stand-in. No network calls, no webhook; the pay page drives the outcome."""

    def create_payment(
        self,
        order_id: str,
        amount_kopecks: int,
        email: str,
        return_url: str,
        idempotence_key: str,
    ) -> PaymentResult:
        return PaymentResult(
            provider_payment_id=f"mock_{idempotence_key}",
            redirect_url=None,  # payments.views.pay renders the local stand-in form instead
            status="pending",
            raw_data={"mock": True},
        )

    def extract_payment_id(self, body: bytes) -> str:
        raise PaymentProviderError("Mock provider has no webhooks")

    def get_payment(self, provider_payment_id: str) -> PaymentStatus:
        raise PaymentProviderError("Mock provider has no remote status to fetch")

    def refund_payment(
        self, provider_payment_id: str, amount_kopecks: int, reason: str = ""
    ) -> bool:
        return True

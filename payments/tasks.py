"""Hourly sweep of unpaid orders."""

from celery import shared_task


@shared_task
def expire_unpaid_orders() -> int:
    from payments.services import expire_pending

    return expire_pending()

"""Periodic sweeps: expire unpaid orders, confirm missed payments, re-queue unsent letters."""

from celery import shared_task


@shared_task
def expire_unpaid_orders() -> int:
    from payments.services import expire_pending

    return expire_pending()


@shared_task
def reconcile_payments() -> dict[str, int]:
    """Idempotent: every step goes through ``mark_result`` / the letter dedup key."""
    from payments.services import reconcile_payments as run

    return run()

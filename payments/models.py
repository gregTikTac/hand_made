"""A payment attempt. The shop charges the order total snapshotted at checkout."""

import uuid

from django.db import models

from core.fields import KopecksField


class Payment(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Ожидает"
        SUCCEEDED = "succeeded", "Оплачен"
        CANCELED = "canceled", "Отменён"
        FAILED = "failed", "Ошибка"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order = models.ForeignKey(
        "orders.Order",
        verbose_name="Заказ",
        on_delete=models.PROTECT,
        related_name="payments",
    )
    provider = models.CharField("Провайдер", max_length=20)
    provider_payment_id = models.CharField("ID у провайдера", max_length=64, unique=True)
    idempotence_key = models.CharField("Ключ идемпотентности", max_length=64, unique=True)
    amount = KopecksField("Сумма")
    status = models.CharField(
        "Статус", max_length=16, choices=Status.choices, default=Status.PENDING
    )
    raw_payload = models.JSONField("Сырой ответ", default=dict, blank=True)
    created_at = models.DateTimeField("Создан", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлён", auto_now=True)

    class Meta:
        verbose_name = "платёж"
        verbose_name_plural = "платежи"
        ordering = ("-created_at",)

    def __str__(self) -> str:
        return f"{self.provider}:{self.provider_payment_id}"

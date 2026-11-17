from django.contrib import admin
from unfold.admin import ModelAdmin

from payments.models import Payment


@admin.register(Payment)
class PaymentAdmin(ModelAdmin):
    list_display = ("order", "provider", "amount", "status", "created_at")
    list_filter = ("status", "provider")
    search_fields = ("order__number", "order__email", "provider_payment_id")
    readonly_fields = (
        "order",
        "provider",
        "provider_payment_id",
        "idempotence_key",
        "amount",
        "status",
        "raw_payload",
        "created_at",
        "updated_at",
    )

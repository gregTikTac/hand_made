from django.urls import path

from payments import views

app_name = "payments"

urlpatterns = [
    path("pay/", views.pay, name="pay"),
    path("pay/failed/", views.failed, name="failed"),
    path("api/payments/webhook/yookassa/", views.yookassa_webhook, name="yookassa_webhook"),
]

from django.urls import path

from payments import views

app_name = "payments"

urlpatterns = [
    path("pay/", views.pay, name="pay"),
    path("pay/failed/", views.failed, name="failed"),
    path("payments/local/notify/", views.notify, name="notify"),
]

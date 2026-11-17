from django.apps import AppConfig


class CoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "core"
    verbose_name = "Настройки сайта"

    def ready(self):
        from django.contrib import admin

        from core.admin_otp import AdminOTPAuthenticationForm

        admin.site.login_form = AdminOTPAuthenticationForm

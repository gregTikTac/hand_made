"""Staff login asks for an app code only after a device is confirmed."""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django_otp.oath import totp
from django_otp.plugins.otp_totp.models import TOTPDevice


def staff(username):
    return get_user_model().objects.create_superuser(
        username, f"{username}@example.com", "long-password-1"
    )


class AdminOTPLoginTests(TestCase):
    def test_login_page_shows_the_code_field(self):
        response = self.client.get(reverse("admin:login"))
        self.assertContains(response, "Код из приложения")

    def test_staff_without_a_device_signs_in_with_the_password(self):
        staff("boss")
        response = self.client.post(
            reverse("admin:login"),
            {"username": "boss", "password": "long-password-1", "otp_token": "", "next": "/admin/"},
        )
        self.assertEqual(response.status_code, 302)

    def test_staff_with_a_device_needs_the_current_code(self):
        user = staff("keeper")
        device = TOTPDevice.objects.create(user=user, confirmed=True, name="phone")
        url = reverse("admin:login")
        refused = self.client.post(
            url,
            {
                "username": "keeper",
                "password": "long-password-1",
                "otp_token": "",
                "next": "/admin/",
            },
        )
        self.assertEqual(refused.status_code, 200)
        code = f"{totp(device.bin_key):06d}"
        accepted = self.client.post(
            url,
            {
                "username": "keeper",
                "password": "long-password-1",
                "otp_token": code,
                "next": "/admin/",
            },
        )
        self.assertEqual(accepted.status_code, 302)

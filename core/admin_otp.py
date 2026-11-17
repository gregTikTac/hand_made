"""Admin login asks for an app code when the staff member has one set up.

A colleague without a device still signs in with the password, then adds a
TOTP device in the admin. The code field is on the form either way, so the
login screen shows where the code goes.
"""

from django import forms
from django_otp import devices_for_user
from django_otp.forms import OTPAuthenticationFormMixin
from unfold.forms import AuthenticationForm


class AdminOTPAuthenticationForm(OTPAuthenticationFormMixin, AuthenticationForm):
    otp_device = forms.CharField(required=False, widget=forms.Select)
    otp_token = forms.CharField(
        required=False,
        label="Код из приложения",
        widget=forms.TextInput(attrs={"autocomplete": "one-time-code", "inputmode": "numeric"}),
    )
    otp_challenge = forms.CharField(required=False)

    def clean(self):
        cleaned = super().clean()
        user = self.get_user()
        if user is not None and devices_for_user(user):
            self.clean_otp(user)
        return cleaned

from django.conf import settings
from django.utils import timezone
from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import AuthenticationFailed


class ExpiringTokenAuthentication(TokenAuthentication):
    """Token login that stops working TOKEN_LIFETIME after the token was made."""

    def authenticate_credentials(self, key):
        user, token = super().authenticate_credentials(key)
        if timezone.now() - token.created >= settings.TOKEN_LIFETIME:
            raise AuthenticationFailed('Token has expired. Please log in again.')
        return user, token

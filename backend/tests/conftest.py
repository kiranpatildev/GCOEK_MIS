import pytest


@pytest.fixture(autouse=True)
def disable_ssl_redirect_globally(settings):
    settings.SECURE_SSL_REDIRECT = False

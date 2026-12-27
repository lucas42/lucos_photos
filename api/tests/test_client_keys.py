"""CLIENT_KEYS entries: only unscoped keys open the key-authenticated routes."""

import pytest

from app.auth import _is_valid_key


@pytest.fixture(autouse=True)
def client_keys(monkeypatch):
    monkeypatch.setenv("CLIENT_KEYS", "wide:production=widekey;narrow:production=narrowkey|photos:read")


@pytest.mark.parametrize("token", ["narrowkey", "narrowkey|photos:read", "narrowkey|", "widekey|photos:read"])
@pytest.mark.parametrize("scheme", ["Bearer", "key"])
def test_scoped_key_is_refused(scheme, token):
    assert _is_valid_key(f"{scheme} {token}") is False


def test_unscoped_key_is_accepted():
    assert _is_valid_key("Bearer widekey") is True


@pytest.mark.parametrize("token", ["narrowkey", "narrowkey|photos:read"])
@pytest.mark.parametrize("method,path", [
    ("POST", "/photos"),                 # key only
    ("POST", "/webhooks/loganne"),       # key only
    ("GET", "/photos"),                  # key or session
])
def test_scoped_key_opens_no_route(client, monkeypatch, method, path, token):
    monkeypatch.setenv("CLIENT_KEYS", "narrow:production=narrowkey|photos:read")
    response = client.request(method, path, headers={"Authorization": f"Bearer {token}"}, follow_redirects=False)
    assert response.status_code in (302, 401, 403)

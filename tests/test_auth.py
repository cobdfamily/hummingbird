"""Auth-dependency coverage: parses Basic header, validates against the
active plugin (or env credentials in standalone mode), caches positive
results, and rejects missing / wrong / malformed creds with 401.
Fixtures: conftest.py. The sign-in limits: test_login_routes.py and
test_login_gate.py."""

from __future__ import annotations

import base64

from auth_helpers import basic


# ---------------------------------------------------------------------------
# Missing / malformed Authorization header -> 401
# ---------------------------------------------------------------------------


def test_missing_header_returns_401(standalone_client):
    r = standalone_client.get("/protocols/hummingbird/v1/bookshelf/list")
    assert r.status_code == 401
    assert r.headers.get("WWW-Authenticate") == "Basic"


def test_non_basic_scheme_returns_401(standalone_client):
    """Bearer / Session / etc. aren't recognised by this dependency."""
    r = standalone_client.get(
        "/protocols/hummingbird/v1/bookshelf/list",
        headers={"Authorization": "Bearer abc"},
    )
    assert r.status_code == 401


def test_malformed_base64_returns_401(standalone_client):
    r = standalone_client.get(
        "/protocols/hummingbird/v1/bookshelf/list",
        headers={"Authorization": "Basic !!!not-base64!!!"},
    )
    assert r.status_code == 401


def test_basic_without_colon_returns_401(standalone_client):
    encoded = base64.b64encode(b"alicesecret").decode()
    r = standalone_client.get(
        "/protocols/hummingbird/v1/bookshelf/list",
        headers={"Authorization": f"Basic {encoded}"},
    )
    assert r.status_code == 401


# ---------------------------------------------------------------------------
# Standalone-mode validation (env creds)
# ---------------------------------------------------------------------------


def test_valid_env_credentials_pass(standalone_client):
    r = standalone_client.get(
        "/protocols/hummingbird/v1/bookshelf/list",
        headers=basic("alice", "secret"),
    )
    assert r.status_code == 200
    assert r.json()["username"] == "alice"


def test_wrong_password_returns_401(standalone_client):
    r = standalone_client.get(
        "/protocols/hummingbird/v1/bookshelf/list",
        headers=basic("alice", "wrong"),
    )
    assert r.status_code == 401


def test_wrong_username_returns_401(standalone_client):
    r = standalone_client.get(
        "/protocols/hummingbird/v1/bookshelf/list",
        headers=basic("eve", "secret"),
    )
    assert r.status_code == 401


# ---------------------------------------------------------------------------
# Plugin-mode validation: caching avoids spamming the plugin
# ---------------------------------------------------------------------------

def test_plugin_validates_and_caches(plugin_client):
    """First REST hit triggers plugin.authenticate; subsequent hits within
    TTL_SECONDS reuse the cache and don't re-invoke the plugin."""
    client, plugin, _ = plugin_client
    headers = basic("bob", "pw")
    r1 = client.get("/protocols/hummingbird/v1/bookshelf/list", headers=headers)
    assert r1.status_code == 200
    assert plugin.auth_calls == 1
    r2 = client.get("/protocols/hummingbird/v1/bookshelf/list", headers=headers)
    assert r2.status_code == 200
    # Cache hit -- plugin.authenticate not re-invoked.
    assert plugin.auth_calls == 1


def test_cache_expiry_re_invokes_plugin(plugin_client, monkeypatch):
    """Once the TTL elapses, the next request re-validates with the plugin."""
    client, plugin, auth = plugin_client
    headers = basic("bob", "pw")
    client.get("/protocols/hummingbird/v1/bookshelf/list", headers=headers)
    assert plugin.auth_calls == 1
    # Fast-forward past the TTL.
    import time
    real_monotonic = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real_monotonic() + auth.TTL_SECONDS + 1)
    client.get("/protocols/hummingbird/v1/bookshelf/list", headers=headers)
    assert plugin.auth_calls == 2


def test_plugin_rejection_returns_401(plugin_client):
    client, plugin, _ = plugin_client
    plugin.authenticate_returns = False
    r = client.get(
        "/protocols/hummingbird/v1/bookshelf/list",
        headers=basic("bob", "wrong"),
    )
    assert r.status_code == 401
    assert plugin.auth_calls == 1


def test_login_populates_cache(plugin_client):
    """/login -> success -> auth cache is pre-populated so the next REST
    hit doesn't re-trigger plugin.authenticate."""
    client, plugin, _ = plugin_client
    r = client.post(
        "/protocols/hummingbird/v1/login",
        json={"username": "bob", "password": "pw"},
    )
    assert r.status_code == 200
    assert plugin.auth_calls == 1
    # Subsequent REST request with the same creds is served from cache.
    r = client.get(
        "/protocols/hummingbird/v1/bookshelf/list",
        headers=basic("bob", "pw"),
    )
    assert r.status_code == 200
    assert plugin.auth_calls == 1


# ---------------------------------------------------------------------------
# The one credential check every sign-in path shares
# ---------------------------------------------------------------------------


def test_login_records_the_plugin_as_what_accepted_it(plugin_client):
    import hummingbird.storage as storage

    client, _, _ = plugin_client
    r = client.post(
        "/protocols/hummingbird/v1/login",
        json={"username": "bob", "password": "pw"},
    )

    assert r.status_code == 200
    assert storage.read_session("bob")["via"] == "plugin"


def test_standalone_login_records_env_as_what_accepted_it(standalone_client):
    import hummingbird.storage as storage

    r = standalone_client.post(
        "/protocols/hummingbird/v1/login",
        json={"username": "alice", "password": "secret"},
    )

    assert r.status_code == 200
    assert storage.read_session("alice")["via"] == "env"




def test_env_credentials_with_accents_sign_in(standalone_client, monkeypatch):
    """compare_digest refuses non-ASCII str; the check compares bytes."""
    import hummingbird.auth as auth

    monkeypatch.setattr(auth.settings, "password", "pässwörd")
    r = standalone_client.post(
        "/protocols/hummingbird/v1/login",
        json={"username": "alice", "password": "pässwörd"},
    )

    assert r.status_code == 200


def test_a_wrong_password_with_accents_is_a_plain_401(standalone_client):
    r = standalone_client.post(
        "/protocols/hummingbird/v1/login",
        json={"username": "alice", "password": "sécret"},
    )

    assert r.status_code == 401


def test_a_lone_surrogate_in_a_password_is_a_plain_401(standalone_client):
    """JSON can carry "\\ud800", which plain UTF-8 can't encode."""
    r = standalone_client.post(
        "/protocols/hummingbird/v1/login",
        content='{"username": "alice", "password": "\\ud800"}',
        headers={"Content-Type": "application/json"},
    )

    assert r.status_code == 401

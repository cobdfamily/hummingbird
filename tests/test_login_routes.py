"""The sign-in gate through the routes: /login, Basic auth on the REST
routes and KADOS authenticate all share one gate, a cached sign-in never
reaches it, and only public client addresses are held against anyone.
The gate on its own: test_login_gate.py. Fixtures: conftest.py."""

from __future__ import annotations

from fastapi.testclient import TestClient

from auth_helpers import basic, from_public_address


def _fail_logins(client, user: str, times: int) -> None:
    for _ in range(times):
        r = client.post(
            "/protocols/hummingbird/v1/login",
            json={"username": user, "password": "wrong"},
        )
        assert r.status_code == 401


def test_login_is_refused_with_429_after_repeated_failures(plugin_client):
    from hummingbird.login_gate import FIRST_WAIT_SECONDS, StrikeKind

    client, plugin, _ = plugin_client
    plugin.correct_password = "pw"
    _fail_logins(client, "bob", StrikeKind.USERNAME.free_failures + 1)
    calls_before = plugin.auth_calls

    r = client.post(
        "/protocols/hummingbird/v1/login",
        json={"username": "bob", "password": "pw"},
    )

    assert r.status_code == 429
    assert r.headers["Retry-After"] == str(int(FIRST_WAIT_SECONDS))
    # The library was never asked
    assert plugin.auth_calls == calls_before


def test_basic_auth_is_refused_with_429_too(plugin_client):
    from hummingbird.login_gate import StrikeKind

    client, plugin, _ = plugin_client
    plugin.correct_password = "pw"
    _fail_logins(client, "bob", StrikeKind.USERNAME.free_failures + 1)

    r = client.get(
        "/protocols/hummingbird/v1/bookshelf/list",
        headers=basic("bob", "pw"),
    )

    assert r.status_code == 429
    assert "Retry-After" in r.headers


def test_a_signed_in_app_keeps_working_while_its_username_waits(plugin_client):
    """Someone hammering bob's name mustn't lock out bob's app, whose
    password is already in the cache."""
    from hummingbird.login_gate import StrikeKind

    client, plugin, _ = plugin_client
    plugin.correct_password = "pw"
    r = client.post(
        "/protocols/hummingbird/v1/login",
        json={"username": "bob", "password": "pw"},
    )
    assert r.status_code == 200
    _fail_logins(client, "bob", StrikeKind.USERNAME.free_failures + 1)

    r = client.get(
        "/protocols/hummingbird/v1/bookshelf/list",
        headers=basic("bob", "pw"),
    )

    assert r.status_code == 200


def test_kados_authenticate_is_refused_with_429(plugin_client):
    from hummingbird.login_gate import StrikeKind

    client, plugin, _ = plugin_client
    plugin.correct_password = "pw"
    _fail_logins(client, "bob", StrikeKind.USERNAME.free_failures + 1)

    r = client.post(
        "/protocols/kados/v1/methods/authenticate/",
        json={"method": "authenticate", "data": {"username": "bob", "password": "pw"}},
    )

    assert r.status_code == 429
    assert "Retry-After" in r.headers


def test_kados_failures_count_toward_the_same_wait(plugin_client):
    from hummingbird.login_gate import StrikeKind

    client, plugin, _ = plugin_client
    plugin.correct_password = "pw"
    for _ in range(StrikeKind.USERNAME.free_failures + 1):
        r = client.post(
            "/protocols/kados/v1/methods/authenticate/",
            json={"method": "authenticate", "data": {"username": "bob", "password": "wrong"}},
        )
        assert r.json()["data"] == {"authenticated": False}

    r = client.post(
        "/protocols/hummingbird/v1/login",
        json={"username": "bob", "password": "pw"},
    )

    assert r.status_code == 429


def test_login_always_asks_the_library_never_the_cache(plugin_client):
    """A password changed at the library must stop working at the next
    sign-in, even inside the cache's TTL."""
    client, plugin, _ = plugin_client
    plugin.correct_password = "old"
    r = client.post(
        "/protocols/hummingbird/v1/login",
        json={"username": "bob", "password": "old"},
    )
    assert r.status_code == 200
    plugin.correct_password = "new"

    r = client.post(
        "/protocols/hummingbird/v1/login",
        json={"username": "bob", "password": "old"},
    )

    assert r.status_code == 401


def test_login_answers_504_when_the_library_is_unreachable(plugin_client):
    """An outage at the library is not a wrong password: apps must be able
    to tell "try again" from "check your password"."""
    client, plugin, _ = plugin_client
    plugin.library_unreachable = True

    r = client.post(
        "/protocols/hummingbird/v1/login",
        json={"username": "bob", "password": "pw"},
    )

    assert r.status_code == 504


def test_an_unreachable_library_holds_nothing_against_the_name(plugin_client):
    """Once the library is back, the right password works at once, however
    many checks failed during the outage."""
    from hummingbird.login_gate import StrikeKind

    client, plugin, _ = plugin_client
    client = from_public_address(client)
    plugin.correct_password = "pw"
    plugin.library_unreachable = True
    for _ in range(StrikeKind.CLIENT.free_failures + 1):
        r = client.post(
            "/protocols/hummingbird/v1/login",
            json={"username": "bob", "password": "pw"},
        )
        assert r.status_code == 504
    plugin.library_unreachable = False

    r = client.post(
        "/protocols/hummingbird/v1/login",
        json={"username": "bob", "password": "pw"},
    )

    assert r.status_code == 200


def test_basic_auth_answers_504_when_the_library_is_unreachable(plugin_client):
    """Not 401: the app would read that as an expired sign-in and ask for
    the password again."""
    client, plugin, _ = plugin_client
    plugin.library_unreachable = True

    r = client.get(
        "/protocols/hummingbird/v1/bookshelf/list",
        headers=basic("bob", "pw"),
    )

    assert r.status_code == 504


def test_kados_authenticate_answers_504_when_the_library_is_unreachable(plugin_client):
    client, plugin, _ = plugin_client
    plugin.library_unreachable = True

    r = client.post(
        "/protocols/kados/v1/methods/authenticate/",
        json={"method": "authenticate", "data": {"username": "bob", "password": "pw"}},
    )

    assert r.status_code == 504


def test_one_address_spraying_usernames_at_login_waits(plugin_client):
    from hummingbird.login_gate import StrikeKind

    client, plugin, _ = plugin_client
    client = from_public_address(client)
    plugin.correct_password = "pw"
    for number in range(StrikeKind.CLIENT.free_failures + 1):
        _fail_logins(client, f"user{number}", 1)

    r = client.post(
        "/protocols/hummingbird/v1/login",
        json={"username": "someone-new", "password": "pw"},
    )

    assert r.status_code == 429


def test_one_address_spraying_usernames_at_kados_waits(plugin_client):
    from hummingbird.login_gate import StrikeKind

    client, plugin, _ = plugin_client
    client = from_public_address(client)
    plugin.correct_password = "pw"
    for number in range(StrikeKind.CLIENT.free_failures + 1):
        client.post(
            "/protocols/kados/v1/methods/authenticate/",
            json={"method": "authenticate", "data": {"username": f"user{number}", "password": "wrong"}},
        )

    r = client.post(
        "/protocols/kados/v1/methods/authenticate/",
        json={"method": "authenticate", "data": {"username": "someone-new", "password": "pw"}},
    )

    assert r.status_code == 429


def test_one_address_spraying_basic_auth_waits(plugin_client):
    from hummingbird.login_gate import StrikeKind

    client, plugin, _ = plugin_client
    client = from_public_address(client)
    plugin.correct_password = "pw"
    for number in range(StrikeKind.CLIENT.free_failures + 1):
        client.get(
            "/protocols/hummingbird/v1/bookshelf/list",
            headers=basic(f"user{number}", "wrong"),
        )

    r = client.get(
        "/protocols/hummingbird/v1/bookshelf/list",
        headers=basic("someone-new", "pw"),
    )

    assert r.status_code == 429


def test_a_private_address_is_not_held_against_everyone_behind_it(plugin_client):
    """Behind a proxy that hides callers, every request comes from one
    private address; one person's failures mustn't lock out the rest."""
    from hummingbird.login_gate import StrikeKind

    client, plugin, _ = plugin_client
    client = TestClient(client.app, client=("172.18.0.1", 50000))
    plugin.correct_password = "pw"
    for number in range(StrikeKind.CLIENT.free_failures + 1):
        _fail_logins(client, f"user{number}", 1)

    r = client.post(
        "/protocols/hummingbird/v1/login",
        json={"username": "someone-new", "password": "pw"},
    )

    assert r.status_code == 200


def test_kados_credentials_that_arent_text_are_refused_without_a_check(plugin_client):
    client, plugin, _ = plugin_client

    for data in ({"username": 12345, "password": "pw"}, {"username": "bob", "password": ["pw"]}):
        r = client.post(
            "/protocols/kados/v1/methods/authenticate/",
            json={"method": "authenticate", "data": data},
        )
        assert r.status_code == 200
        assert r.json()["data"] == {"authenticated": False}

    assert plugin.auth_calls == 0


def test_an_overlong_name_or_password_is_refused_without_a_check(plugin_client):
    """A huge name would be kept whole as a strike key; it's refused first."""
    import hummingbird.auth as auth
    import hummingbird.storage as storage

    client, plugin, _ = plugin_client
    too_long_name = "a" * (storage.MAX_USERNAME_BYTES + 1)
    too_long_password = "p" * (auth.MAX_PASSWORD_LENGTH + 1)

    for username, password in ((too_long_name, "pw"), ("bob", too_long_password)):
        r = client.post(
            "/protocols/hummingbird/v1/login",
            json={"username": username, "password": password},
        )
        assert r.status_code == 401
        r = client.get("/protocols/hummingbird/v1/bookshelf/list", headers=basic(username, password))
        assert r.status_code == 401

    assert plugin.auth_calls == 0
    assert len(auth._GATE._strikes) == 0


def test_the_longest_allowed_name_signs_in(plugin_client):
    import hummingbird.storage as storage

    client, plugin, _ = plugin_client
    r = client.post(
        "/protocols/hummingbird/v1/login",
        json={"username": "a" * storage.MAX_USERNAME_BYTES, "password": "pw"},
    )

    assert r.status_code == 200
    assert plugin.auth_calls == 1


def test_the_name_limit_counts_bytes_not_letters(plugin_client):
    """An accented letter is two bytes in a file name."""
    import hummingbird.storage as storage

    client, plugin, _ = plugin_client
    r = client.post(
        "/protocols/hummingbird/v1/login",
        json={"username": "é" * (storage.MAX_USERNAME_BYTES // 2 + 1), "password": "pw"},
    )

    assert r.status_code == 401
    assert plugin.auth_calls == 0

"""Fixtures shared by the auth and sign-in limit tests: the app rebuilt
from a clean environment, standalone or with a counting plugin."""

from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient

from auth_helpers import CountingPlugin


def _reload_app(tmp_path, monkeypatch, *, username: str, password: str):
    """Reloads the whole module tree against a fresh data dir and the given
    env credentials, so module-level state (caches, the sign-in gate)
    starts empty. Returns the reloaded main, plugins and auth modules."""
    monkeypatch.setenv("HUMMINGBIRD_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HUMMINGBIRD_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("HUMMINGBIRD_USERNAME", username)
    monkeypatch.setenv("HUMMINGBIRD_PASSWORD", password)
    monkeypatch.setenv("HUMMINGBIRD_PLUGIN", "")
    import hummingbird.auth as auth
    import hummingbird.config as config
    import hummingbird.download as download
    import hummingbird.plugins as plugins
    import hummingbird.storage as storage
    importlib.reload(config)
    importlib.reload(storage)
    importlib.reload(download)
    importlib.reload(plugins)
    importlib.reload(auth)
    import hummingbird.protocols.kados.methods as kd_methods
    import hummingbird.protocols.kados.router as kd_router
    import hummingbird.protocols.hummingbird.router as hb_router
    importlib.reload(kd_methods)
    importlib.reload(kd_router)
    importlib.reload(hb_router)
    import hummingbird.main as main
    importlib.reload(main)
    return main, plugins, auth


@pytest.fixture
def standalone_client(tmp_path, monkeypatch):
    """Standalone mode: no plugin, env credentials are alice/secret."""
    main, _, _ = _reload_app(tmp_path, monkeypatch, username="alice", password="secret")
    return TestClient(main.app)


@pytest.fixture
def plugin_client(tmp_path, monkeypatch):
    """A CountingPlugin as the active plugin, no env credentials.
    Returns (client, plugin, auth module)."""
    main, plugins, auth = _reload_app(tmp_path, monkeypatch, username="", password="")
    counting = CountingPlugin()
    plugins._active = counting
    plugins._loaded = True
    return TestClient(main.app), counting, auth

"""Helpers the auth and sign-in limit tests share: a Basic auth header, a
plugin that counts its sign-in checks, and a client at a public address."""

from __future__ import annotations

import base64

from fastapi.testclient import TestClient


# A public address (TestClient's default, "testclient", isn't an address at all)
PUBLIC_ADDRESS = ("81.2.69.160", 50000)


def basic(user: str, pw: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{pw}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def from_public_address(client: TestClient) -> TestClient:
    return TestClient(client.app, client=PUBLIC_ADDRESS)


class CountingPlugin:
    """Counts authenticate() invocations so we can verify the cache."""

    name = "counting"

    def __init__(self):
        self.auth_calls = 0
        self.authenticate_returns = True
        # When set, only this password is accepted
        self.correct_password = None
        # When set, every check fails as if the library were down
        self.library_unreachable = False

    async def authenticate(self, username, password):
        from hummingbird.plugins import LibraryUnreachable

        self.auth_calls += 1
        if self.library_unreachable:
            raise LibraryUnreachable("nnels.ca timed out")
        if self.correct_password is not None:
            return password == self.correct_password
        return self.authenticate_returns

    async def list_bookshelf(self, username):
        return []

    async def add_to_bookshelf(self, username, node_id):
        return True

    async def remove_from_bookshelf(self, username, node_id):
        return True

    async def search(self, username, query, formats, page):
        from hummingbird.models import SearchResult
        return SearchResult(query=query, page=page, books=[])

    async def set_bookmark(self, username, content_id, bookmark):
        return True

    async def get_bookmark(self, username, content_id):
        return {}

    async def download(self, username, fmt, node_id, cache_dir):
        raise NotImplementedError

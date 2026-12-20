# hummingbird

[![test](https://github.com/cobdfamily/hummingbird/actions/workflows/test.yml/badge.svg)](https://github.com/cobdfamily/hummingbird/actions/workflows/test.yml)

HTTP server for accessible-library workflows with a Hummingbird
v1 REST surface, a Kolibre KADOS-compatible RPC endpoint, and a
plugin architecture via entry points.

> Deploying hummingbird in production? See **[DEPLOYMENT.md](DEPLOYMENT.md)**
> for the full checklist (image pull from the kibble registry,
> configure / run / verify, upgrades).

Two protocol surfaces mount on the same FastAPI app:

| Path | Purpose |
| --- | --- |
| `/protocols/hummingbird/v1/...` | Clean path-based REST: login, bookshelf, search, download |
| `/protocols/kados/v1/methods/{name}/` | RPC surface compatible with Kolibre KADOS via `@cobdfamily/openapi-kados` |

## Plugin model

Hummingbird is fully functional with no plugin — bookshelves live
in JSON files on disk, sessions live in JSON files on disk, `/login`
checks credentials from `.env`, `/search` returns an empty list, and
`/download` serves from a public HTTP source if one is configured.

A plugin can override exactly seven hooks:

```python
class Plugin:
    async def authenticate(self, username, password) -> bool: ...
    async def list_bookshelf(self, username) -> list[BookRecord]: ...
    async def add_to_bookshelf(self, username, node_id) -> bool: ...
    async def remove_from_bookshelf(self, username, node_id) -> bool: ...
    async def search(self, username, query, formats, page) -> SearchResult: ...
    async def set_bookmark(self, username, content_id, bookmark) -> bool: ...
    async def get_bookmark(self, username, content_id) -> dict: ...
```

Every hook is optional — a plugin may `raise NotImplementedError`
from any hook to defer to the default storage backend. The
bookmark hooks in particular are a good candidate for deferral
when the underlying library has no upstream bookmark API:
return `NotImplementedError` and hummingbird's JSON storage
provides cross-device sync for free.

Two exceptions tell Hummingbird something a plain return can't:

- `hummingbird.plugins.SessionExpired`, from any hook, when the
  library has signed the user out. Hummingbird answers 401 so the app
  signs in again.
- `hummingbird.plugins.LibraryUnreachable`, from `authenticate`, when
  the library couldn't be reached or didn't answer in time. Hummingbird
  answers 504 and counts no failed sign-in, so an outage doesn't look
  like a wrong password or leave anyone locked out once it's over.

Plugins are discovered via the `hummingbird.plugins` entry-point
group. In a plugin's `pyproject.toml`:

```toml
[project.entry-points."hummingbird.plugins"]
nnels = "nnels.plugin:NnelsPlugin"
```

Select an active plugin with `HUMMINGBIRD_PLUGIN=nnels` in `.env`.
Leave unset to run standalone.

The reference NNELS plugin lives at `cobdfamily/nnels`.

## Configure

```
HUMMINGBIRD_USERNAME=...          # used by /login default when no plugin
HUMMINGBIRD_PASSWORD=...
HUMMINGBIRD_PLUGIN=nnels          # optional; entry-point name
HUMMINGBIRD_PUBLIC_CONTENT_URL=   # optional; fallback source for /download
HUMMINGBIRD_PUBLIC_BASE_URL=      # set in production: the https address clients reach; download links are built on it
HUMMINGBIRD_DATA_DIR=./data
HUMMINGBIRD_CACHE_DIR=./cache

KADOS_API_KEY=                    # optional; gates the kados RPC surface
                                  # via X-API-Key when set
```

## Sign-in limits

Every sign-in check that misses the 15-minute credential cache goes
through one gate, whichever surface it came in on (`/login`, Basic
auth on the REST routes, KADOS `authenticate`). With the NNELS plugin
each check is a headless browser logging in to nnels.ca, so the gate
keeps an open server from being used to hammer the library:

- at most 2 checks at once; one that waits more than 30 s for a slot
  gets **503** with `Retry-After`
- a username past 3 failures, or a public client address past 10,
  waits before its next check (30 s, doubling to 15 min), and gets
  **429** with `Retry-After` meanwhile; failures are forgotten an hour
  after the last one
- only public client addresses count. Behind a proxy, let uvicorn
  read `X-Forwarded-For` (`FORWARDED_ALLOW_IPS`); behind one that
  hides callers altogether, every request looks private and only the
  per-username limit and the 2-at-once cap apply

## Run

```
uv sync
uv run hummingbird
# or: uv run uvicorn hummingbird.main:app --reload
```

Docs at `/docs` and `/redocs`. `/` returns
`{"service":"hummingbird","status":"ok","version":"<n>"}`
for liveness probes.

## Tests

```
uv run pytest -q
uv run pytest --cov   # with branch coverage
```

Coverage gate is set at 92%.

## Routes

```
POST  /protocols/hummingbird/v1/login
GET   /protocols/hummingbird/v1/bookshelf/list
POST  /protocols/hummingbird/v1/bookshelf/add/{id}
POST  /protocols/hummingbird/v1/bookshelf/remove/{id}
GET   /protocols/hummingbird/v1/bookshelf/bookmark/{id}
POST  /protocols/hummingbird/v1/bookshelf/bookmark/{id}
GET   /protocols/hummingbird/v1/search?q=...&formats=1&formats=2&page=0
GET   /protocols/hummingbird/v1/download/{format}/{id}/
GET   /protocols/hummingbird/v1/download/{format}/{id}/{path:path}

POST  /protocols/kados/v1/methods/{name}/
```

Bookmark payload is opaque JSON — store any shape (DODP-style
``{"position": "smil-1#p3"}``, BookPlayer-style
``{"currentTime": 12.5, "duration": 60.0, "isFinished": false}``,
or anything in between). Storage stamps a server-side
``updated_at`` on write.

Kados payload envelope:

```json
{ "method": "methodName", "data": { ... args ... } }
```

Response envelope:

```json
{ "data": <value> }
```

Auth:
- `X-API-Key: <key>` — app-level, sent on every request when configured
- `Authorization: Session <token>` — user-level, after `authenticate`

## License

AGPL-3.0 — see `LICENSE`.

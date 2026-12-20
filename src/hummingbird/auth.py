"""HTTP Basic auth for the v1 REST surface.

The REST routes (``/protocols/hummingbird/v1/...``) previously gated on a
``?username=`` query param with no password check, which let any caller
who knew a username read or mutate that user's bookshelf. This module
adds a FastAPI dependency that:

  - Parses ``Authorization: Basic <base64(user:pw)>`` from the request.
  - Validates the credentials against the active plugin (or, in
    standalone mode, the env-defined HUMMINGBIRD_USERNAME / PASSWORD).
  - Caches valid (user, password) pairs for a short TTL so we don't
    spawn a full Playwright login on every REST hit -- the NNELS plugin
    takes seconds per `authenticate()` call.

Routes that want auth use ``user: str = Depends(current_user)`` and get
the validated username; missing or wrong creds return 401.

The cache uses constant-time comparison on a SHA-256 hash of the
password rather than the password itself; clearing it is a process
restart.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import logging
from enum import Enum

from fastapi import Header, HTTPException, Request

from . import storage
from ._ttldict import TTLDict
from .config import settings
from .login_gate import LoginGate
from .plugins import LibraryUnreachable, active_plugin

logger = logging.getLogger(__name__)

# How long a successful validation is trusted before we re-check with
# the plugin. 15 minutes matches a typical "I'm actively listening"
# session and bounds the worst-case staleness if the upstream NNELS
# password is rotated.
TTL_SECONDS = 15 * 60

# user -> sha256_hex_of_password. TTLDict handles both expiry and a
# size cap; a flood of unique usernames can't grow the cache without
# bound the way a bare dict could. Single-process only.
_VALIDATED: TTLDict[str, str] = TTLDict(maxsize=4096, ttl_seconds=TTL_SECONDS)


def _hash(pw: str) -> str:
    return hashlib.sha256(pw.encode("utf-8")).hexdigest()


def _cache_valid(user: str, pw: str) -> bool:
    pw_hash = _VALIDATED.get(user)
    if pw_hash is None:
        return False
    return hmac.compare_digest(pw_hash, _hash(pw))


def _remember(user: str, pw: str) -> None:
    _VALIDATED.set(user, _hash(pw))


def _forget(user: str) -> None:
    _VALIDATED.pop(user)


# The longest password passed on to the plugin, which types it into a
# browser. Far past any real one.
MAX_PASSWORD_LENGTH = 1024

# The answer when the library didn't answer a sign-in check: a gateway
# timeout, so apps say "try again" instead of "wrong password".
HTTP_GATEWAY_TIMEOUT = 504
LIBRARY_UNREACHABLE_DETAIL = "the library didn't answer, try again in a moment"

# Every sign-in check that misses the cache goes through this one gate:
# REST Basic auth, /login and KADOS authenticate alike. See login_gate.
_GATE = LoginGate()


class AcceptedBy(Enum):
    """Which backend accepted a sign-in, recorded on the session."""

    PLUGIN = "plugin"
    ENV = "env"


def _matches_env(user: str, pw: str) -> bool:
    """Standalone credentials from the environment, compared in constant time. As UTF-8 bytes:
    compare_digest refuses a str with any non-ASCII character in it, which would turn a valid
    accented password into an error. surrogatepass, because JSON can carry a lone surrogate
    ("\\ud800") that plain UTF-8 can't encode, and that must be a wrong password, not a 500."""
    env_user = settings.username
    env_pw = settings.password
    if not env_user or not env_pw:
        return False
    users_match = hmac.compare_digest(_utf8(user), _utf8(env_user))
    pws_match = hmac.compare_digest(_utf8(pw), _utf8(env_pw))
    return users_match and pws_match


def _utf8(text: str) -> bytes:
    return text.encode("utf-8", "surrogatepass")


async def _accepted_by(user: str, pw: str) -> AcceptedBy | None:
    """Asks the active plugin, or the env credentials when there's no plugin or it leaves
    authentication to Hummingbird. No cache, no gate: callers go through ``check_login``."""
    plugin = active_plugin()
    if plugin is not None:
        try:
            ok = bool(await plugin.authenticate(user, pw))
        except NotImplementedError:
            ok = None
        if ok is not None:
            return AcceptedBy.PLUGIN if ok else None
    if _matches_env(user, pw):
        return AcceptedBy.ENV
    return None


async def check_login(user: str, pw: str, client: str | None) -> AcceptedBy | None:
    """A fresh check of (user, pw), skipping the cache, through the sign-in gate. Remembers a
    success for ``TTL_SECONDS``. Raises ``LoginRefused`` when the gate turns it away, and a 504
    when the plugin couldn't reach the library (the gate counts that as no failure)."""
    if not user or not pw:
        return None
    # A name storage can't keep would fail after the sign-in anyway, and the
    # gate would otherwise hold the whole string as a strike key: ten
    # thousand huge names could fill the memory
    if len(_utf8(user)) > storage.MAX_USERNAME_BYTES or len(pw) > MAX_PASSWORD_LENGTH:
        return None
    try:
        accepted = await _GATE.check(user, client, lambda: _accepted_by(user, pw))
    except LibraryUnreachable as error:
        logger.warning("the library didn't answer a sign-in check: %s", error)
        raise HTTPException(HTTP_GATEWAY_TIMEOUT, LIBRARY_UNREACHABLE_DETAIL) from error
    if accepted is not None:
        _remember(user, pw)
    return accepted


async def validate_credentials(user: str, pw: str, client: str | None = None) -> bool:
    """Return True if (user, pw) is valid for the active plugin or for
    standalone env credentials. Caches positive results for ``TTL_SECONDS``;
    a cache hit never reaches the gate, so someone hammering a username
    can't lock out its owner's already-signed-in app."""
    if not user or not pw:
        return False
    if _cache_valid(user, pw):
        return True
    return await check_login(user, pw, client) is not None


def client_host(request: Request) -> str | None:
    """The caller's address for the sign-in gate, or None when there isn't one worth holding
    against anybody.

    Only a public address counts. A private or loopback one means a proxy that hides the real
    caller (barbet's ingress shows every visitor as the Docker gateway, 172.18.0.1) or someone
    on the server's own network; counting it would make one person's failures count against
    everyone behind it. uvicorn resolves X-Forwarded-For only from proxies listed in
    FORWARDED_ALLOW_IPS."""
    if request.client is None:
        return None
    host = request.client.host
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    if not address.is_global:
        return None
    return host


def remember_login(user: str, pw: str) -> None:
    """Record an already-validated (user, pw) pair so subsequent REST
    calls within ``TTL_SECONDS`` don't re-trigger the plugin's expensive
    `authenticate()` (Playwright login, network round-trip).
    Called by ``/login`` after a successful sign-in."""
    _remember(user, pw)


def forget_login(user: str) -> None:
    _forget(user)


def _parse_basic(authorization: str | None) -> tuple[str, str] | None:
    if not authorization:
        return None
    prefix = "Basic "
    if not authorization.startswith(prefix):
        return None
    encoded = authorization[len(prefix):].strip()
    try:
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None
    if ":" not in decoded:
        return None
    user, pw = decoded.split(":", 1)
    return user, pw


async def current_user(
    request: Request,
    authorization: str | None = Header(default=None),
) -> str:
    """FastAPI dependency: returns the authenticated username, or 401.

    REST routes wire this in as ``user: str = Depends(current_user)`` and
    use ``user`` as the canonical identity for the request. Any
    ``?username=`` query param is ignored -- the password-validated
    username is authoritative.
    """
    creds = _parse_basic(authorization)
    if creds is None:
        raise HTTPException(
            status_code=401,
            detail="missing or malformed Authorization: Basic header",
            headers={"WWW-Authenticate": "Basic"},
        )
    user, pw = creds
    if not await validate_credentials(user, pw, client_host(request)):
        # Constant-time-ish: don't leak whether the user exists vs the
        # password was wrong. Always the same response.
        raise HTTPException(
            status_code=401,
            detail="authentication failed",
            headers={"WWW-Authenticate": "Basic"},
        )
    return user


async def current_user_basic_or_session(
    request: Request,
    authorization: str | None = Header(default=None),
) -> str:
    """Accept EITHER Basic auth (REST clients like BookPlayer) OR a
    KADOS-issued Session token (DAISY-Online clients).

    Routes that serve content the KADOS surface points at (the
    `/resources` and `/download` endpoints whose URIs leak out
    through ``getContentResources``) need this -- a DODP client
    authenticated against /protocols/kados/v1 with a Session token
    can't re-auth via Basic to fetch each resource. Without this
    helper the client gets a 401 + WWW-Authenticate: Basic challenge
    that it can't satisfy.
    """
    if authorization and authorization.startswith("Session "):
        token = authorization[len("Session "):].strip() or None
        # Lazy import: protocols.kados.router imports plugins which
        # imports config; keeping this off the auth import chain
        # avoids a cycle at module init.
        from .protocols.kados.router import session_user
        user = session_user(token)
        if user is not None:
            return user
        raise HTTPException(
            status_code=401,
            detail="invalid or expired Session token",
            # No WWW-Authenticate: Basic challenge here -- the caller
            # explicitly chose Session auth and a Basic challenge would
            # mislead a DODP client into prompting the user for a
            # password it doesn't need.
        )
    # Fall back to the standard Basic-auth dependency.
    return await current_user(request, authorization)

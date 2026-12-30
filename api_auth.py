"""API token authentication, roles and audit logging for api.py.

Two roles exist:

- ``admin`` can call every endpoint, including ones that change the network.
- ``read`` can only call endpoints that look at state (GET).

Clients send ``Authorization: Bearer <token>``. A token comes from either:

- ``POST /auth/login``, using a username and password from
  ``config/api-accounts.yaml``, which is kept out of git (copy it from
  ``config/api-accounts.yaml.example``). It expires, and is lost when the API
  restarts.
- ``python api.py --create-tokens``. Only the SHA-256 hash is stored, in a YAML
  file kept out of git (see ``config/api-tokens.yaml.example``).

If neither file provides an admin, or either file is broken, the API refuses to
start, so it never runs without authentication.

Every request is written as one JSON line to an audit log: who called, what,
from where, and whether it was allowed. Tokens are never written to the log.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from typing import Any

import yaml
from fastapi import HTTPException, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

ROLES = ("admin", "read")
AUDIT_SCOPE_KEY = "teras.audit"
# Swagger UI and the schema are public and would flood the log.
UNAUDITED_PATHS = ("/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json")
SESSION_SECONDS = 3600
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


class AuthConfigError(RuntimeError):
    """The token or login file is missing or invalid."""


@dataclass(frozen=True)
class Account:
    name: str
    role: str
    token_sha256: str


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def make_account(name: str, role: str, token: str) -> Account:
    """Build an account from a plain token (used by tests and token creation)."""
    return Account(name=name, role=role, token_sha256=hash_token(token))


def load_accounts(path: str) -> dict[str, Account]:
    """Read and check the token file. Raise AuthConfigError if it is unusable."""
    try:
        with open(path, encoding="utf-8") as stream:
            document = yaml.safe_load(stream) or {}
    except FileNotFoundError as exc:
        raise AuthConfigError(
            f"API token file {path} not found. Create it with: "
            "python api.py --create-tokens"
        ) from exc
    except (OSError, yaml.YAMLError) as exc:
        raise AuthConfigError(f"Cannot read API token file {path}: {exc}") from exc

    entries = document.get("accounts") if isinstance(document, dict) else None
    if not isinstance(entries, dict) or not entries:
        raise AuthConfigError(f"API token file {path} has no 'accounts' section")

    accounts: dict[str, Account] = {}
    for name, entry in entries.items():
        if not isinstance(entry, dict):
            raise AuthConfigError(f"Account {name!r} in {path} must be a mapping")
        role = entry.get("role")
        digest = str(entry.get("token_sha256", "")).lower()
        if role not in ROLES:
            raise AuthConfigError(f"Account {name!r} has role {role!r}; use one of {ROLES}")
        if not _SHA256_HEX.match(digest):
            raise AuthConfigError(f"Account {name!r} needs a 64-character token_sha256")
        accounts[str(name)] = Account(name=str(name), role=role, token_sha256=digest)

    validate_accounts(accounts)
    return accounts


@dataclass(frozen=True)
class Login:
    name: str
    role: str
    password: str


def load_logins(path: str) -> dict[str, Login]:
    """Read the username/password file. A missing file means no logins."""
    try:
        with open(path, encoding="utf-8") as stream:
            document = yaml.safe_load(stream) or {}
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise AuthConfigError(f"Cannot read login file {path}: {exc}") from exc

    entries = document.get("accounts") if isinstance(document, dict) else None
    if not isinstance(entries, dict) or not entries:
        raise AuthConfigError(f"Login file {path} has no 'accounts' section")

    logins: dict[str, Login] = {}
    for name, entry in entries.items():
        if not isinstance(entry, dict):
            raise AuthConfigError(f"Login {name!r} in {path} must be a mapping")
        role, password = entry.get("role"), entry.get("password")
        if role not in ROLES:
            raise AuthConfigError(f"Login {name!r} has role {role!r}; use one of {ROLES}")
        if not isinstance(password, str) or not password:
            raise AuthConfigError(f"Login {name!r} in {path} needs a password in quotes")
        logins[str(name)] = Login(name=str(name), role=role, password=password)
    return logins


def load_credentials(
    token_file: str, login_file: str
) -> tuple[dict[str, Account], dict[str, Login]]:
    """Load both files. Raise AuthConfigError unless one of them has an admin."""
    logins = load_logins(login_file)
    has_admin = any(login.role == "admin" for login in logins.values())
    if has_admin and not os.path.lexists(token_file):
        return {}, logins
    if not logins and not os.path.lexists(token_file):
        raise AuthConfigError(
            f"Login file {login_file} not found. Copy config/api-accounts.yaml.example "
            "to config/api-accounts.yaml and set the passwords"
        )
    return load_accounts(token_file), logins


def check_login(logins: dict[str, Login], username: str, password: str) -> Login | None:
    """Return the login if the username and password match."""
    login = logins.get(username)
    expected = login.password if login else ""
    matches = hmac.compare_digest(
        hash_token(password).encode(), hash_token(expected).encode()
    )
    return login if login and matches else None


class SessionStore:
    """Tokens issued by POST /auth/login. Only their hashes are kept, in memory."""

    def __init__(self, lifetime: int = SESSION_SECONDS):
        self.lifetime = lifetime
        self._sessions: dict[str, tuple[Account, float]] = {}

    def create(self, login: Login) -> str:
        now = monotonic()
        self._sessions = {
            digest: session
            for digest, session in self._sessions.items()
            if session[1] > now
        }
        token = secrets.token_urlsafe(32)
        account = make_account(login.name, login.role, token)
        self._sessions[account.token_sha256] = (account, now + self.lifetime)
        return token

    def authenticate(self, token: str) -> Account | None:
        account, expires = self._sessions.get(hash_token(token), (None, 0.0))
        return account if monotonic() < expires else None


def validate_accounts(accounts: dict[str, Account]) -> None:
    if not any(account.role == "admin" for account in accounts.values()):
        raise AuthConfigError("At least one account must have the admin role")
    digests = [account.token_sha256 for account in accounts.values()]
    if len(set(digests)) != len(digests):
        raise AuthConfigError("Each account must have its own token")


def create_token_file(path: str, force: bool = False) -> dict[str, str]:
    """Create an admin and a reader token, store their hashes, return the tokens."""
    target = Path(path)
    if target.exists() and not force:
        raise AuthConfigError(f"{path} already exists. Use --force to replace both tokens.")
    tokens = {"admin": secrets.token_urlsafe(32), "reader": secrets.token_urlsafe(32)}
    roles = {"admin": "admin", "reader": "read"}
    document = {
        "accounts": {
            name: {"role": roles[name], "token_sha256": hash_token(token)}
            for name, token in tokens.items()
        }
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    # Owner-only permissions from the start; the hashes are not public.
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write("# Generated by `python api.py --create-tokens`. Only hashes are stored.\n")
        yaml.safe_dump(document, stream, sort_keys=False)
    os.chmod(target, 0o600)
    return tokens


def authenticate(accounts: dict[str, Account], token: str) -> Account | None:
    """Return the account for a token, comparing every hash in constant time."""
    digest = hash_token(token)
    found = None
    for account in accounts.values():
        if hmac.compare_digest(digest, account.token_sha256):
            found = account
    return found


def _audit_record(request: Request) -> dict[str, Any]:
    return request.scope.setdefault(AUDIT_SCOPE_KEY, {})


def add_audit_detail(request: Request, **detail: Any) -> None:
    """Attach extra facts (such as a plan id) to this request's audit line."""
    _audit_record(request).setdefault("detail", {}).update(detail)


bearer_scheme = HTTPBearer(
    auto_error=False,
    description="Token from POST /auth/login or --create-tokens",
)


def require_role(*roles: str):
    async def dependency(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
    ) -> Account:
        record = _audit_record(request)
        unauthorized = HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid API token",
            headers={"WWW-Authenticate": "Bearer"},
        )
        if credentials is None:
            record["outcome"] = "unauthenticated"
            record["reason"] = "missing token"
            raise unauthorized
        token = credentials.credentials
        account = authenticate(
            request.app.state.accounts, token
        ) or request.app.state.sessions.authenticate(token)
        if account is None:
            record["outcome"] = "unauthenticated"
            record["reason"] = "invalid token"
            raise unauthorized
        record["account"] = account.name
        record["role"] = account.role
        if account.role not in roles:
            record["outcome"] = "denied"
            record["reason"] = f"role {account.role} cannot use this endpoint"
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"The {account.role} role cannot use this endpoint",
            )
        record["outcome"] = "allowed"
        return account

    dependency.roles = roles
    return dependency


require_read = require_role("admin", "read")
require_admin = require_role("admin")


ROLE_LABELS = {
    (): "No token needed",
    ("admin",): "Admin only",
    ("admin", "read"): "Admin or reader",
}


def route_roles(route) -> tuple[str, ...]:
    """Roles a route accepts, found from its require_role dependency; () means public."""
    pending = list(route.dependant.dependencies)
    while pending:
        dependant = pending.pop()
        roles = getattr(dependant.call, "roles", None)
        if roles is not None:
            return tuple(roles)
        pending.extend(dependant.dependencies)
    return ()


def label_routes(app) -> None:
    """Show each endpoint's required role in the OpenAPI schema and Swagger UI."""
    from fastapi.routing import APIRoute

    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.include_in_schema:
            continue
        roles = route_roles(route)
        label = ROLE_LABELS.get(roles, " or ".join(roles))
        note = f"**Required role:** {label}."
        route.description = f"{note}\n\n{route.description}" if route.description else note
        route.openapi_extra = {**(route.openapi_extra or {}), "x-required-roles": list(roles)}


def endpoint_permissions(app, role: str) -> tuple[list[dict], list[dict]]:
    """Split the API's endpoints into those this role can and cannot call."""
    from fastapi.routing import APIRoute

    allowed, denied = [], []
    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.include_in_schema:
            continue
        roles = route_roles(route)
        for method in sorted(route.methods):
            entry = {
                "method": method,
                "path": route.path,
                "summary": route.summary or route.name,
                "required_roles": list(roles),
            }
            (allowed if not roles or role in roles else denied).append(entry)
    return allowed, denied


class AuditLog:
    """Append-only JSON Lines audit file, safe to use from several threads."""

    def __init__(self, path: str):
        self.path = Path(path)
        self._lock = threading.Lock()

    def open(self) -> None:
        """Make sure the log can be written. Raise before the API starts if not."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._lock, self.path.open("a", encoding="utf-8"):
                pass
            os.chmod(self.path, 0o600)
        except OSError as exc:
            raise AuthConfigError(f"Cannot write audit log {self.path}: {exc}") from exc

    def write(self, entry: dict[str, Any]) -> None:
        line = json.dumps(entry, sort_keys=False, default=str)
        with self._lock, self.path.open("a", encoding="utf-8") as stream:
            stream.write(line + "\n")

    def tail(self, limit: int) -> list[dict[str, Any]]:
        """Return the newest entries, oldest first."""
        with self._lock:
            try:
                with self.path.open(encoding="utf-8") as stream:
                    lines = deque(stream, maxlen=limit)
            except FileNotFoundError:
                return []
        return [json.loads(line) for line in lines if line.strip()]


class AuditMiddleware:
    """ASGI middleware that writes one audit line for every HTTP request."""

    def __init__(self, app, audit_log: AuditLog):
        self.app = app
        self.audit_log = audit_log

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in UNAUDITED_PATHS:
            await self.app(scope, receive, send)
            return

        record: dict[str, Any] = {}
        scope[AUDIT_SCOPE_KEY] = record
        started = monotonic()
        response_status = {"code": 500}

        async def send_and_capture(message):
            if message["type"] == "http.response.start":
                response_status["code"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_and_capture)
        finally:
            client = scope.get("client")
            entry = {
                "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "account": record.get("account", "anonymous"),
                "role": record.get("role"),
                "client": client[0] if client else None,
                "method": scope["method"],
                "path": scope["path"],
                "query": scope.get("query_string", b"").decode("latin-1") or None,
                "status": response_status["code"],
                "outcome": record.get("outcome", "public"),
                "reason": record.get("reason"),
                "detail": record.get("detail"),
                "duration_ms": round((monotonic() - started) * 1000, 1),
            }
            self.audit_log.write(entry)

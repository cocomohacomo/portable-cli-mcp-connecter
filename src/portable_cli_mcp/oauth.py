"""Single-owner OAuth 2.1 authorization server for the public MCP endpoint.

There are no user accounts. The owner proves control of the host by running
``portable-cli-mcp oauth-code`` there and typing the resulting one-time code on
the consent page. That code also carries the scopes being granted, so a remote
client can never widen its own permissions. Without an outstanding code nothing
can be authorized.

Only digests of codes and tokens are stored.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit

from .security import SecurityError, scope_allows

CONNECT_SCOPE = "mcp:connect"
# The hosted Claude apps use exactly this callback.
# https://claude.com/docs/connectors/building/authentication#callback-urls
ALLOWED_REDIRECT_URIS = ("https://claude.ai/api/mcp/auth_callback",)

OWNER_CODE_TTL = 600
AUTHORIZATION_CODE_TTL = 120
ACCESS_TOKEN_TTL = 3600
REFRESH_TOKEN_TTL = 30 * 86400
UNUSED_CLIENT_TTL = 3600
MAX_UNUSED_CLIENTS = 200

_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_PKCE_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
_PKCE_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")
_PUBLIC_HOST = re.compile(r"(?=.{4,253}\Z)[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+")


class OAuthError(RuntimeError):
    """A protocol error that is safe to return to the client."""

    def __init__(self, code: str, description: str) -> None:
        super().__init__(description)
        self.code = code


class _PageError(RuntimeError):
    """An authorization error that must not be redirected to the client."""


@dataclass(frozen=True)
class OAuthResponse:
    status: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _normalize_owner_code(value: str) -> str:
    return re.sub(r"[\s-]", "", value).upper()


def normalize_public_url(value: str) -> str:
    """Return the canonical ``https://host[:port]`` origin or raise ValueError."""
    parsed = urlsplit(value.strip())
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if (
        parsed.scheme != "https" or parsed.username is not None or parsed.password is not None
        or parsed.path not in ("", "/") or parsed.query or parsed.fragment
    ):
        raise ValueError("public URL must look like https://host with no path, query or credentials")
    if not _PUBLIC_HOST.fullmatch(host) or host.rsplit(".", 1)[1].isdigit():
        raise ValueError("public URL must use a public DNS host name")
    return f"https://{host}" if port in (None, 443) else f"https://{host}:{port}"


class OAuthStore:
    """Durable, digest-only storage for owner codes, clients, grants and tokens."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                raise SecurityError("OAuth database requires SQLite WAL mode")
            db.execute("""CREATE TABLE IF NOT EXISTS oauth_owner_codes(
                code_hash TEXT PRIMARY KEY, scopes_json TEXT NOT NULL, expires_at REAL NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS oauth_clients(
                client_id TEXT PRIMARY KEY, client_name TEXT NOT NULL,
                redirect_uris_json TEXT NOT NULL, created_at REAL NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS oauth_grants(
                grant_id TEXT PRIMARY KEY, client_id TEXT NOT NULL, resource TEXT NOT NULL,
                scopes_json TEXT NOT NULL, created_at REAL NOT NULL, revoked_at REAL)""")
            # kind is 'code', 'access' or 'refresh'. used_at marks a redeemed
            # code or rotated refresh token so that a replay can be detected.
            db.execute("""CREATE TABLE IF NOT EXISTS oauth_tokens(
                token_hash TEXT PRIMARY KEY, kind TEXT NOT NULL, grant_id TEXT NOT NULL,
                expires_at REAL NOT NULL, used_at REAL, redirect_uri TEXT, code_challenge TEXT)""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_oauth_tokens_grant ON oauth_tokens(grant_id)")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA synchronous=FULL")
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def _transaction(self):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")

    def issue_owner_code(self, scopes: Iterable[str]) -> str:
        """Create a one-time code, replacing any code that is still outstanding."""
        requested = set(scopes)
        if not requested or any(
            not isinstance(s, str) or not re.fullmatch(r"[\x21\x23-\x5b\x5d-\x7e]{1,240}", s)
            for s in requested
        ):
            raise ValueError("at least one valid scope is required")
        code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(16))
        with self._transaction() as db:
            db.execute("DELETE FROM oauth_owner_codes")
            db.execute("INSERT INTO oauth_owner_codes VALUES(?,?,?)",
                       (_digest(code), json.dumps(sorted(requested | {CONNECT_SCOPE})),
                        time.time() + OWNER_CODE_TTL))
        return "-".join(code[i:i + 4] for i in range(0, 16, 4))

    def owner_code_outstanding(self) -> bool:
        """Whether a code was issued that is neither used nor expired."""
        with self._connect() as db:
            return db.execute("SELECT 1 FROM oauth_owner_codes WHERE expires_at>?", (time.time(),)).fetchone() is not None

    def register_client(self, name: str, redirect_uris: list[str]) -> str:
        client_id = "pcmc_client_" + secrets.token_urlsafe(18)
        now = time.time()
        unused = "client_id NOT IN (SELECT client_id FROM oauth_grants)"
        with self._transaction() as db:
            # Registration is unauthenticated, so abandoned entries stay bounded.
            db.execute(f"DELETE FROM oauth_clients WHERE created_at<? AND {unused}",
                       (now - UNUSED_CLIENT_TTL,))
            db.execute(f"""DELETE FROM oauth_clients WHERE client_id IN (
                SELECT client_id FROM oauth_clients WHERE {unused}
                ORDER BY created_at DESC LIMIT -1 OFFSET ?)""", (MAX_UNUSED_CLIENTS - 1,))
            db.execute("INSERT INTO oauth_clients VALUES(?,?,?,?)",
                       (client_id, name, json.dumps(redirect_uris), now))
        return client_id

    def client(self, client_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM oauth_clients WHERE client_id=?", (client_id,)).fetchone()
        if row is None:
            return None
        return {"client_name": row["client_name"], "redirect_uris": json.loads(row["redirect_uris_json"])}

    def approve(self, owner_code: str, *, client_id: str, redirect_uri: str,
                code_challenge: str, resource: str) -> str | None:
        """Consume an owner code and return an authorization code, or None."""
        now = time.time()
        code_hash = _digest(_normalize_owner_code(owner_code))
        with self._transaction() as db:
            row = db.execute("SELECT scopes_json FROM oauth_owner_codes WHERE code_hash=? AND expires_at>?",
                             (code_hash, now)).fetchone()
            if row is None:
                return None
            db.execute("DELETE FROM oauth_owner_codes WHERE code_hash=?", (code_hash,))
            grant_id = secrets.token_hex(12)
            code = secrets.token_urlsafe(36)
            db.execute("INSERT INTO oauth_grants VALUES(?,?,?,?,?,NULL)",
                       (grant_id, client_id, resource, row["scopes_json"], now))
            db.execute("INSERT INTO oauth_tokens VALUES(?,'code',?,?,NULL,?,?)",
                       (_digest(code), grant_id, now + AUTHORIZATION_CODE_TTL, redirect_uri, code_challenge))
        return code

    def exchange(self, kind: str, value: str, *, client_id: str, resource: str,
                 redirect_uri: str | None = None, code_verifier: str | None = None) -> dict[str, Any]:
        """Redeem an authorization code or refresh token for a new token pair."""
        now = time.time()
        failure = OAuthError("invalid_grant", "authorization is invalid, expired or revoked")
        with self._transaction() as db:
            row = db.execute("""SELECT t.*, g.client_id, g.resource, g.scopes_json, g.revoked_at
                FROM oauth_tokens t JOIN oauth_grants g USING(grant_id)
                WHERE t.token_hash=? AND t.kind=?""", (_digest(value), kind)).fetchone()
            valid = (
                row is not None and row["revoked_at"] is None and row["expires_at"] > now
                and row["client_id"] == client_id and row["resource"] == resource
            )
            if valid and kind == "code":
                expected = base64.urlsafe_b64encode(
                    hashlib.sha256((code_verifier or "").encode("ascii")).digest()
                ).rstrip(b"=").decode("ascii")
                valid = row["redirect_uri"] == redirect_uri and secrets.compare_digest(
                    row["code_challenge"], expected)
            replayed = valid and row["used_at"] is not None
            if replayed:
                # Someone else may hold this credential: end the whole grant.
                db.execute("UPDATE oauth_grants SET revoked_at=? WHERE grant_id=?", (now, row["grant_id"]))
            elif valid:
                access, refresh = "pcmo_" + secrets.token_urlsafe(36), "pcmr_" + secrets.token_urlsafe(36)
                db.execute("DELETE FROM oauth_tokens WHERE expires_at<=?", (now,))
                db.execute("UPDATE oauth_tokens SET used_at=? WHERE token_hash=?", (now, row["token_hash"]))
                db.executemany("INSERT INTO oauth_tokens VALUES(?,?,?,?,NULL,NULL,NULL)", (
                    (_digest(access), "access", row["grant_id"], now + ACCESS_TOKEN_TTL),
                    (_digest(refresh), "refresh", row["grant_id"], now + REFRESH_TOKEN_TTL),
                ))
        # Raised only after COMMIT so that a replay revocation is durable.
        if not valid or replayed:
            raise failure
        return {"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_TOKEN_TTL,
                "refresh_token": refresh, "scope": " ".join(json.loads(row["scopes_json"]))}

    def access_grant(self, token: str, resource: str) -> tuple[str, list[str]] | None:
        """Return (grant_id, scopes) for a live access token issued for resource."""
        if not isinstance(token, str) or not token.startswith("pcmo_"):
            return None
        with self._connect() as db:
            row = db.execute("""SELECT g.grant_id, g.scopes_json
                FROM oauth_tokens t JOIN oauth_grants g USING(grant_id)
                WHERE t.token_hash=? AND t.kind='access' AND t.expires_at>?
                  AND g.revoked_at IS NULL AND g.resource=?""",
                (_digest(token), time.time(), resource)).fetchone()
        return None if row is None else (row["grant_id"], json.loads(row["scopes_json"]))

    def grants(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("""SELECT g.grant_id, c.client_name, g.resource, g.scopes_json, g.created_at
                FROM oauth_grants g LEFT JOIN oauth_clients c USING(client_id)
                WHERE g.revoked_at IS NULL AND EXISTS(
                    SELECT 1 FROM oauth_tokens t WHERE t.grant_id=g.grant_id
                    AND t.used_at IS NULL AND t.expires_at>?)
                ORDER BY g.created_at""", (time.time(),)).fetchall()
        return [{"grant_id": row["grant_id"], "client_name": row["client_name"],
                 "resource": row["resource"], "scopes": json.loads(row["scopes_json"]),
                 "created_at": row["created_at"]} for row in rows]

    def revoke(self, grant_id: str | None = None) -> int:
        """Revoke one grant, or every grant and outstanding owner code when omitted."""
        with self._transaction() as db:
            if grant_id is None:
                db.execute("DELETE FROM oauth_owner_codes")
            return db.execute(
                "UPDATE oauth_grants SET revoked_at=? WHERE revoked_at IS NULL AND (? IS NULL OR grant_id=?)",
                (time.time(), grant_id, grant_id)).rowcount


def _parameters(encoded: str) -> dict[str, str]:
    try:
        pairs = parse_qsl(encoded, keep_blank_values=True, max_num_fields=30, errors="strict")
    except ValueError as exc:
        raise OAuthError("invalid_request", "malformed parameters") from exc
    result = dict(pairs)
    if len(result) != len(pairs):
        raise OAuthError("invalid_request", "parameters must not be repeated")
    return result


def _json(status: int, value: dict[str, Any]) -> OAuthResponse:
    return OAuthResponse(status, json.dumps(value).encode("utf-8"), {"Content-Type": "application/json"})


class OAuthProvider:
    """HTTP-facing OAuth endpoints bound to one public MCP URL."""

    def __init__(self, store: OAuthStore, public_url: str) -> None:
        self.store = store
        self.issuer = normalize_public_url(public_url)
        self.host = self.issuer.removeprefix("https://")
        self.resource = f"{self.issuer}/mcp"
        self.challenge = (
            f'Bearer resource_metadata="{self.issuer}/.well-known/oauth-protected-resource/mcp", '
            f'scope="{CONNECT_SCOPE}"'
        )
        self._routes = {
            "/.well-known/oauth-protected-resource": ("GET", self._resource_metadata),
            "/.well-known/oauth-protected-resource/mcp": ("GET", self._resource_metadata),
            "/.well-known/oauth-authorization-server": ("GET", self._server_metadata),
            "/oauth/register": ("POST", self._register),
            "/oauth/authorize": ("GET, POST", self._authorize),
            "/oauth/token": ("POST", self._token),
        }

    def matches_host(self, host_header: str) -> bool:
        host = host_header.lower()
        return host == self.host or (":" not in self.host and host == f"{self.host}:443")

    def handles(self, path: str) -> bool:
        return path in self._routes

    def authenticate(self, token: str) -> bool:
        return self.authorize(token, CONNECT_SCOPE)

    def authorize(self, token: str, scope: str) -> bool:
        grant = self.store.access_grant(token, self.resource)
        return grant is not None and scope_allows(grant[1], scope)

    def grant_id(self, token: str) -> str | None:
        """Identity that stays the same when the client refreshes its token."""
        grant = self.store.access_grant(token, self.resource)
        return None if grant is None else grant[0]

    def handle(self, method: str, path: str, query: str, content_type: str, body: bytes) -> OAuthResponse:
        allowed, handler = self._routes[path]
        if method not in allowed.split(", "):
            return OAuthResponse(405, headers={"Allow": allowed})
        try:
            return handler(method, query, content_type, body)
        except OAuthError as exc:
            return _json(400, {"error": exc.code, "error_description": str(exc)})
        except _PageError as exc:
            return self._page(400, f"<h1>接続できません</h1><p>{html.escape(str(exc))}</p>")

    def _resource_metadata(self, *_request: Any) -> OAuthResponse:
        return _json(200, {
            "resource": self.resource,
            "authorization_servers": [self.issuer],
            "scopes_supported": [CONNECT_SCOPE],
            "bearer_methods_supported": ["header"],
        })

    def _server_metadata(self, *_request: Any) -> OAuthResponse:
        return _json(200, {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/oauth/authorize",
            "token_endpoint": f"{self.issuer}/oauth/token",
            "registration_endpoint": f"{self.issuer}/oauth/register",
            "scopes_supported": [CONNECT_SCOPE, "offline_access"],
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": ["none"],
            "code_challenge_methods_supported": ["S256"],
            "authorization_response_iss_parameter_supported": True,
        })

    def _register(self, _method: str, _query: str, content_type: str, body: bytes) -> OAuthResponse:
        try:
            metadata = json.loads(body) if content_type == "application/json" else None
        except (ValueError, RecursionError):
            metadata = None
        if not isinstance(metadata, dict):
            raise OAuthError("invalid_client_metadata", "a JSON object is required")
        requested = metadata.get("redirect_uris")
        accepted = [uri for uri in ALLOWED_REDIRECT_URIS if isinstance(requested, list) and uri in requested]
        if not accepted:
            raise OAuthError("invalid_redirect_uri", "only the Claude callback URL can be registered")
        name = metadata.get("client_name")
        name = name[:100] if isinstance(name, str) and name.isprintable() and name else "unnamed client"
        return _json(201, {
            "client_id": self.store.register_client(name, accepted),
            "client_id_issued_at": int(time.time()),
            "client_name": name,
            "redirect_uris": accepted,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        })

    def _authorize(self, method: str, query: str, content_type: str, body: bytes) -> OAuthResponse:
        try:
            params = _parameters(query)
        except OAuthError as exc:
            raise _PageError("リクエストの形式が正しくありません。") from exc
        client = self.store.client(params.get("client_id", ""))
        if client is None:
            raise _PageError("登録されていない接続元です。Claudeの画面から接続をやり直してください。")
        redirect_uri = params.get("redirect_uri", "")
        if redirect_uri not in client["redirect_uris"]:
            raise _PageError("許可されていない戻り先URLです。")

        def redirect(**values: str) -> OAuthResponse:
            if "state" in params:
                values["state"] = params["state"]
            values["iss"] = self.issuer
            return OAuthResponse(302, headers={"Location": f"{redirect_uri}?{urlencode(values)}"})

        if params.get("response_type") != "code":
            return redirect(error="unsupported_response_type")
        if params.get("code_challenge_method") != "S256" or not _PKCE_CHALLENGE.fullmatch(
                params.get("code_challenge", "")):
            return redirect(error="invalid_request", error_description="PKCE with S256 is required")
        if params.get("resource", self.resource) != self.resource:
            return redirect(error="invalid_target")
        if method == "GET":
            return self._consent(200, client, redirect_uri)

        # The query string was validated again above, and approval needs the
        # owner's one-time code, so a forged cross-site POST gains nothing.
        if content_type != "application/x-www-form-urlencoded":
            raise _PageError("リクエストの形式が正しくありません。")
        try:
            form = _parameters(body.decode("ascii"))
        except (OAuthError, UnicodeDecodeError) as exc:
            raise _PageError("リクエストの形式が正しくありません。") from exc
        if form.get("action") != "approve":
            return redirect(error="access_denied")
        code = self.store.approve(
            form.get("owner_code", ""), client_id=params["client_id"], redirect_uri=redirect_uri,
            code_challenge=params["code_challenge"], resource=self.resource)
        if code is None:
            return self._consent(403, client, redirect_uri, "接続コードが正しくないか、期限が切れています。")
        return redirect(code=code)

    def _token(self, _method: str, _query: str, content_type: str, body: bytes) -> OAuthResponse:
        if content_type != "application/x-www-form-urlencoded":
            raise OAuthError("invalid_request", "application/x-www-form-urlencoded is required")
        try:
            form = _parameters(body.decode("ascii"))
        except UnicodeDecodeError as exc:
            raise OAuthError("invalid_request", "malformed parameters") from exc
        if form.get("resource", self.resource) != self.resource:
            raise OAuthError("invalid_target", "token was requested for a different resource")
        common = {"client_id": form.get("client_id", ""), "resource": self.resource}
        grant_type = form.get("grant_type")
        if grant_type == "authorization_code":
            verifier = form.get("code_verifier", "")
            if not _PKCE_VERIFIER.fullmatch(verifier):
                raise OAuthError("invalid_request", "a valid code_verifier is required")
            tokens = self.store.exchange(
                "code", form.get("code", ""), redirect_uri=form.get("redirect_uri"),
                code_verifier=verifier, **common)
        elif grant_type == "refresh_token":
            tokens = self.store.exchange("refresh", form.get("refresh_token", ""), **common)
        else:
            raise OAuthError("unsupported_grant_type", "use authorization_code or refresh_token")
        return _json(200, tokens)

    def _consent(self, status: int, client: dict[str, Any], redirect_uri: str,
                 error: str | None = None) -> OAuthResponse:
        alert = f'<p class="error" role="alert">{html.escape(error)}</p>' if error else ""
        return self._page(status, f"""<h1>このPCのCLIへの接続を許可しますか？</h1>
<dl><dt>接続元（自己申告の名前）</dt><dd>{html.escape(client["client_name"])}</dd>
<dt>許可後の戻り先</dt><dd>{html.escape(urlsplit(redirect_uri).hostname or "")}</dd>
<dt>接続先</dt><dd>{html.escape(self.resource)}</dd></dl>
<p>許可される操作は、接続コードの発行時に指定した範囲だけです。</p>
<p><strong>自分でClaudeから接続を始めた場合だけ</strong>、コードを入力してください。</p>
{alert}<form method="post">
<label for="owner_code">接続コード（PCの「Portable CLI コネクター」の「接続コードを発行」か、<code>portable-cli-mcp oauth-code</code> で発行）</label>
<input id="owner_code" name="owner_code" autocomplete="off" autocapitalize="characters" spellcheck="false" maxlength="40" autofocus>
<button name="action" value="approve">許可する</button>
<button name="action" value="deny" class="secondary">拒否する</button>
</form>""")

    @staticmethod
    def _page(status: int, content: str) -> OAuthResponse:
        document = f"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>portable-cli-mcp 接続の許可</title><style>
body{{font:16px/1.6 system-ui,sans-serif;max-width:34rem;margin:2rem auto;padding:0 1rem;color:#222;background:#fff}}
h1{{font-size:1.35rem}}dt{{color:#555;font-size:.875rem}}dd{{margin:0 0 .6rem;font-weight:600;overflow-wrap:anywhere}}
label{{display:block}}input{{box-sizing:border-box;width:100%;font:1.2rem monospace;padding:.6rem;margin:.4rem 0 1rem}}
button{{font:inherit;padding:.6rem 1.2rem;border:1px solid #1f4fa3;border-radius:6px;background:#1f4fa3;color:#fff}}
.secondary{{background:#fff;color:#1f4fa3}}.error{{color:#b00020;font-weight:600}}
</style></head><body>{content}</body></html>"""
        return OAuthResponse(status, document.encode("utf-8"), {
            "Content-Type": "text/html; charset=utf-8",
            # Browsers apply form-action to the redirect after submission too.
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
                                       "form-action 'self' https://claude.ai; frame-ancestors 'none'",
            "X-Frame-Options": "DENY",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        })

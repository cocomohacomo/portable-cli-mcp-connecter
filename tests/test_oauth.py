import asyncio
import base64
import contextlib
import hashlib
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlencode, urlsplit

from portable_cli_mcp import cli, oauth
from portable_cli_mcp.http_transport import MCPStreamableHTTPServer
from portable_cli_mcp.oauth import OAuthProvider, OAuthStore, normalize_public_url
from portable_cli_mcp.security import TokenBroker

HOST = "pcmc.example.com"
ISSUER = f"https://{HOST}"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
FORM = "application/x-www-form-urlencoded"


class ScopedGateway:
    """Lists the tools a token may use, as the real gateway does."""

    def __init__(self, authorizer):
        self.authorizer = authorizer

    def list_tools(self, token):
        return [{"name": name.replace(":", "__"), "inputSchema": {"type": "object"}}
                for name in ("claude:send", "antigravity:send") if self.authorizer(token, name)]


class PublicURLTests(unittest.TestCase):
    def test_canonical_origin(self):
        self.assertEqual(normalize_public_url("https://PCMC.example.com:443/"), ISSUER)
        self.assertEqual(normalize_public_url(ISSUER + ":8443"), ISSUER + ":8443")

    def test_unsafe_urls_are_rejected(self):
        for value in ("http://pcmc.example.com", "https://localhost", "https://127.0.0.1", "https://[::1]",
                      "https://u:p@pcmc.example.com", ISSUER + "/mcp", ISSUER + "?a=b", ISSUER + "#a",
                      'https://a".example.com', "pcmc.example.com", ""):
            with self.subTest(value), self.assertRaises(ValueError):
                normalize_public_url(value)


class OAuthHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "security.sqlite3"
        self.broker = TokenBroker(self.path)
        self.store = OAuthStore(self.path)
        await self.start_server(OAuthProvider(self.store, ISSUER))

    async def start_server(self, provider):
        self.provider = provider
        self.server = MCPStreamableHTTPServer(
            ScopedGateway(lambda token, scope: self.broker.authorize(token, scope)
                          or (provider is not None and provider.authorize(token, scope))),
            port=0, oauth=provider, token_validator=self.broker.authenticate)
        await self.server.start()
        self.port = self.server.sockets[0].getsockname()[1]
        self.addAsyncCleanup(self.server.close)

    async def request(self, method, target, *, body=b"", host=HOST, **headers):
        if isinstance(body, dict):
            headers.setdefault("content_type", FORM)
            body = urlencode(body).encode()
        lines = [f"{method} {target} HTTP/1.1", f"Host: {host}", f"Content-Length: {len(body)}"]
        lines += [f"{key.replace('_', '-')}: {value}" for key, value in headers.items()]
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            writer.write("\r\n".join(lines).encode() + b"\r\n\r\n" + body)
            head, _, content = (await asyncio.wait_for(reader.read(), 10)).partition(b"\r\n\r\n")
        finally:
            writer.close()
            await writer.wait_closed()
        status, *fields = head.decode().split("\r\n")
        return (int(status.split()[1]),
                {k.lower(): v for k, v in (item.split(": ", 1) for item in fields)}, content)

    async def rpc(self, token, method="initialize", *, host=HOST, **headers):
        if token is not None:
            headers["authorization"] = f"Bearer {token}"
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method}).encode()
        return await self.request("POST", "/mcp", body=body, host=host, content_type="application/json",
                                  accept="application/json, text/event-stream", **headers)

    async def register(self, **metadata):
        metadata.setdefault("redirect_uris", [CALLBACK])
        return await self.request("POST", "/oauth/register", body=json.dumps(metadata).encode(),
                                  content_type="application/json")

    async def authorize_target(self, **changes):
        if "client_id" not in changes:
            changes["client_id"] = json.loads((await self.register(client_name="Claude"))[2])["client_id"]
        self.client_id = changes["client_id"]
        params = {"response_type": "code", "redirect_uri": CALLBACK, "state": "s&1", "code_challenge": CHALLENGE,
                  "code_challenge_method": "S256", "resource": ISSUER + "/mcp", "scope": "mcp:connect", **changes}
        return "/oauth/authorize?" + urlencode({k: v for k, v in params.items() if v is not None})

    async def approve(self, *scopes):
        target = await self.authorize_target()
        status, headers, _ = await self.request("POST", target, body={
            "owner_code": self.store.issue_owner_code(scopes or ("claude:send",)), "action": "approve"})
        self.assertEqual(status, 302)
        return self.redirect_params(headers)["code"]

    def redirect_params(self, headers):
        self.assertTrue(headers["location"].startswith(CALLBACK + "?"))
        values = {k: v[0] for k, v in parse_qs(urlsplit(headers["location"]).query).items()}
        self.assertEqual((values["state"], values["iss"]), ("s&1", ISSUER))
        return values

    async def token(self, **form):
        form = {"client_id": self.client_id, "resource": ISSUER + "/mcp", **form}
        status, headers, body = await self.request("POST", "/oauth/token", body=form)
        self.assertEqual(headers["cache-control"], "no-store")
        return status, json.loads(body)

    async def redeem(self, code, /, **changes):
        return await self.token(**{"grant_type": "authorization_code", "code": code,
                                   "redirect_uri": CALLBACK, "code_verifier": VERIFIER, **changes})

    async def connect(self, *scopes):
        status, tokens = await self.redeem(await self.approve(*scopes))
        self.assertEqual(status, 200)
        return tokens

    async def assert_rejected(self, token, **kwargs):
        status, headers, _ = await self.rpc(token, **kwargs)
        self.assertEqual(status, 401)
        return headers

    async def test_requests_without_a_valid_token_are_limited_per_client(self):
        token = (await self.connect("claude:send"))["access_token"]
        spam = {"x_forwarded_for": "1.1.1.1, 203.0.113.9"}
        statuses = [(await self.rpc("wrong", **spam))[0] for _ in range(31)]
        self.assertEqual(statuses, [401] * 30 + [429])
        status, headers, _ = await self.request("GET", "/.well-known/oauth-authorization-server", **spam)
        self.assertEqual((status, headers["retry-after"]), (429, "60"))
        # A forged first entry does not help; other clients and valid tokens are unaffected.
        self.assertEqual((await self.rpc("wrong", x_forwarded_for="9.9.9.9, 203.0.113.9"))[0], 429)
        self.assertEqual((await self.rpc("wrong", x_forwarded_for="198.51.100.1"))[0], 401)
        self.assertEqual((await self.rpc(token, **spam))[0], 200)

    async def test_public_origin_policy(self):
        token = (await self.connect("claude:send"))["access_token"]
        for origin, expected in (("https://claude.ai", 200), (ISSUER, 200), ("https://evil.example", 403),
                                 ("http://localhost", 403)):
            with self.subTest(origin):
                self.assertEqual((await self.rpc(token, origin=origin))[0], expected)

    # Successful connection

    async def test_full_flow_from_challenge_to_tool_list(self):
        headers = await self.assert_rejected(None)
        metadata_url = headers["www-authenticate"].split('resource_metadata="')[1].split('"')[0]
        resource = json.loads((await self.request("GET", urlsplit(metadata_url).path))[2])
        self.assertEqual(resource["resource"], ISSUER + "/mcp")
        self.assertEqual(resource["authorization_servers"], [ISSUER])
        server = json.loads((await self.request("GET", "/.well-known/oauth-authorization-server"))[2])
        self.assertEqual(server["issuer"], ISSUER)
        self.assertEqual(server["code_challenge_methods_supported"], ["S256"])

        status, headers, page = await self.request("GET", await self.authorize_target())
        self.assertEqual(status, 200)
        self.assertIn("claude.ai", page.decode())
        self.assertIn("frame-ancestors 'none'", headers["content-security-policy"])

        tokens = await self.connect("claude:send")
        self.assertEqual(tokens["scope"], "claude:send mcp:connect")
        status, headers, _ = await self.rpc(tokens["access_token"])
        self.assertEqual(status, 200)
        status, _, body = await self.rpc(tokens["access_token"], "tools/list",
                                         mcp_session_id=headers["mcp-session-id"])
        self.assertEqual(status, 200)
        self.assertEqual([t["name"] for t in json.loads(body)["result"]["tools"]], ["claude__send"])

    async def test_session_survives_token_refresh(self):
        first = await self.connect()
        session = (await self.rpc(first["access_token"]))[1]["mcp-session-id"]
        status, second = await self.token(grant_type="refresh_token", refresh_token=first["refresh_token"])
        self.assertEqual(status, 200)
        self.assertNotEqual(first["refresh_token"], second["refresh_token"])
        self.assertEqual((await self.rpc(second["access_token"], "ping", mcp_session_id=session))[0], 200)
        other = await self.connect()
        self.assertEqual((await self.rpc(other["access_token"], "ping", mcp_session_id=session))[0], 404)

    # Local token authentication

    async def test_local_token_works_on_loopback_but_not_on_public_host(self):
        local, _ = self.broker.issue(["mcp:connect", "claude:*"])
        self.assertEqual((await self.rpc(local, host="127.0.0.1"))[0], 200)
        await self.assert_rejected(local)

    async def test_without_public_url_nothing_is_exposed(self):
        await self.start_server(None)
        local, _ = self.broker.issue(["mcp:connect"])
        self.assertEqual((await self.rpc(local, host="localhost"))[0], 200)
        self.assertEqual((await self.rpc(local))[0], 400)
        self.assertEqual((await self.assert_rejected(None))["www-authenticate"], "Bearer")
        self.assertEqual((await self.request("GET", "/.well-known/oauth-authorization-server"))[0], 404)

    def test_anonymous_access_cannot_be_combined_with_public_url(self):
        with self.assertRaises(ValueError):
            MCPStreamableHTTPServer(None, oauth=OAuthProvider(self.store, ISSUER), allow_anonymous_loopback=True)

    # Rejections

    async def test_unknown_host_is_rejected(self):
        tokens = await self.connect()
        self.assertEqual((await self.rpc(tokens["access_token"], host="evil.example.com"))[0], 400)
        self.assertEqual((await self.request("GET", "/oauth/authorize", host="evil.example.com"))[0], 404)

    async def test_refresh_token_and_garbage_are_not_access_tokens(self):
        tokens = await self.connect()
        for token in (tokens["refresh_token"], "pcmo_wrong", ""):
            await self.assert_rejected(token)

    async def test_registration_accepts_only_the_claude_callback(self):
        for uris in (["https://evil.example/cb"], [CALLBACK + "/x"], ["http://localhost/callback"], [], None, "x"):
            status, _, body = await self.register(redirect_uris=uris)
            self.assertEqual((status, json.loads(body)["error"]), (400, "invalid_redirect_uri"))
        for body in (b"[]", b"{", b"\xff"):
            self.assertEqual((await self.request("POST", "/oauth/register", body=body,
                                                 content_type="application/json"))[0], 400)

    async def test_registration_storage_is_bounded(self):
        with mock.patch.object(oauth, "MAX_UNUSED_CLIENTS", 3):
            await self.connect()
            connected = self.client_id
            ids = [self.store.register_client("x", [CALLBACK]) for _ in range(5)]
        self.assertEqual([self.store.client(i) is not None for i in ids], [False, False, True, True, True])
        self.assertIsNotNone(self.store.client(connected))

    async def test_untrusted_client_or_redirect_never_redirects(self):
        for changes in ({"client_id": "nope"}, {"redirect_uri": "https://evil.example/cb"}, {"redirect_uri": None}):
            status, headers, _ = await self.request("GET", await self.authorize_target(**changes))
            self.assertEqual(status, 400)
            self.assertNotIn("location", headers)

    async def test_invalid_authorization_parameters(self):
        for changes, error in (({"code_challenge": None}, "invalid_request"),
                               ({"code_challenge_method": "plain"}, "invalid_request"),
                               ({"response_type": "token"}, "unsupported_response_type"),
                               ({"resource": "https://other.example/mcp"}, "invalid_target")):
            # An owner code must not bypass validation on submission either.
            owner_code = self.store.issue_owner_code(["claude:send"])
            for method, body in (("GET", b""), ("POST", {"owner_code": owner_code, "action": "approve"})):
                status, headers, _ = await self.request(method, await self.authorize_target(**changes), body=body)
                self.assertEqual((status, self.redirect_params(headers)["error"]), (302, error))

    async def test_owner_code_is_required_single_use_and_expires(self):
        target = await self.authorize_target()

        async def submit(code):
            return await self.request("POST", target, body={"owner_code": code, "action": "approve"})

        for code in ("", "AAAA-AAAA-AAAA-AAAA"):
            status, headers, _ = await submit(code)
            self.assertEqual(status, 403)
            self.assertNotIn("location", headers)
        code = self.store.issue_owner_code(["claude:send"])
        self.assertEqual((await submit(code.lower().replace("-", " ")))[0], 302)
        self.assertEqual((await submit(code))[0], 403)
        replaced = self.store.issue_owner_code(["claude:send"])
        code = self.store.issue_owner_code(["claude:send"])
        self.assertEqual((await submit(replaced))[0], 403)
        with mock.patch.object(oauth.time, "time", return_value=time.time() + oauth.OWNER_CODE_TTL + 1):
            self.assertEqual((await submit(code))[0], 403)

    async def test_owner_can_deny(self):
        code = self.store.issue_owner_code(["claude:send"])
        status, headers, _ = await self.request("POST", await self.authorize_target(),
                                                body={"owner_code": code, "action": "deny"})
        self.assertEqual((status, self.redirect_params(headers)["error"]), (302, "access_denied"))
        self.assertEqual(self.store.grants(), [])

    async def test_client_name_is_escaped(self):
        client_id = json.loads((await self.register(client_name="<script>x</script>"))[2])["client_id"]
        page = (await self.request("GET", await self.authorize_target(client_id=client_id)))[2]
        self.assertNotIn(b"<script>", page)
        self.assertIn(b"&lt;script&gt;", page)

    async def test_code_exchange_rejections(self):
        code = await self.approve()
        for changes, error in (({"code_verifier": "w" * 64}, "invalid_grant"),
                               ({"code_verifier": "short"}, "invalid_request"),
                               ({"client_id": "other"}, "invalid_grant"),
                               ({"redirect_uri": "https://evil.example/cb"}, "invalid_grant"),
                               ({"resource": "https://other.example/mcp"}, "invalid_target"),
                               ({"code": "wrong"}, "invalid_grant"),
                               ({"grant_type": "client_credentials"}, "unsupported_grant_type")):
            status, body = await self.redeem(code, **changes)
            self.assertEqual((status, body["error"]), (400, error), changes)
        with mock.patch.object(oauth.time, "time", return_value=time.time() + oauth.AUTHORIZATION_CODE_TTL + 1):
            self.assertEqual((await self.redeem(code))[1]["error"], "invalid_grant")
        self.assertEqual((await self.redeem(code))[0], 200)

    async def test_code_replay_revokes_the_connection(self):
        code = await self.approve()
        _, tokens = await self.redeem(code)
        self.assertEqual((await self.redeem(code))[1]["error"], "invalid_grant")
        await self.assert_rejected(tokens["access_token"])

    async def test_refresh_replay_revokes_the_connection(self):
        first = await self.connect()
        refresh = {"grant_type": "refresh_token", "refresh_token": first["refresh_token"]}
        _, second = await self.token(**refresh)
        self.assertEqual((await self.token(**refresh))[1]["error"], "invalid_grant")
        await self.assert_rejected(second["access_token"])
        status, body = await self.token(grant_type="refresh_token", refresh_token=second["refresh_token"])
        self.assertEqual((status, body["error"]), (400, "invalid_grant"))

    async def test_access_token_expires_and_can_be_refreshed(self):
        tokens = await self.connect()
        with mock.patch.object(oauth.time, "time", return_value=time.time() + oauth.ACCESS_TOKEN_TTL + 1):
            await self.assert_rejected(tokens["access_token"])
            status, fresh = await self.token(grant_type="refresh_token", refresh_token=tokens["refresh_token"])
            self.assertEqual(status, 200)
            self.assertEqual((await self.rpc(fresh["access_token"]))[0], 200)

    async def test_tokens_do_not_carry_over_to_another_public_url(self):
        tokens = await self.connect()
        self.assertFalse(OAuthProvider(self.store, "https://new.example.com").authenticate(tokens["access_token"]))

    async def test_revocation_applies_immediately(self):
        first, second = await self.connect(), await self.connect()
        grants = [grant["grant_id"] for grant in self.store.grants()]
        self.assertEqual(self.store.revoke(grants[0]), 1)
        await self.assert_rejected(first["access_token"])
        self.assertEqual((await self.rpc(second["access_token"]))[0], 200)
        self.assertEqual(self.store.revoke(), 1)
        await self.assert_rejected(second["access_token"])

    async def test_secrets_are_stored_only_as_digests(self):
        owner_code = self.store.issue_owner_code(["claude:send"])
        tokens = await self.connect()
        stored = b"".join(p.read_bytes() for p in Path(self.directory.name).iterdir())
        for secret in (owner_code, owner_code.replace("-", ""), tokens["access_token"], tokens["refresh_token"]):
            self.assertNotIn(secret.encode(), stored)

    async def test_malformed_requests(self):
        await self.connect()
        for body, content_type in ((b"{}", "application/json"), (b"a=1&a=2", FORM), (b"\xff", FORM)):
            status, _, response = await self.request("POST", "/oauth/token", body=body, content_type=content_type)
            self.assertEqual((status, json.loads(response)["error"]), (400, "invalid_request"))
        self.assertEqual((await self.request("GET", "/oauth/token"))[0], 405)
        self.assertEqual((await self.request("POST", "/oauth/token", body=b"a" * 20_000, content_type=FORM))[0], 413)


class OAuthCommandTests(unittest.TestCase):
    def run_cli(self, *arguments):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            status = cli.main(["--root", self.root, *arguments])
        return status, output.getvalue()

    def test_code_list_and_revoke(self):
        with tempfile.TemporaryDirectory() as self.root:
            self.run_cli("init")
            status, output = self.run_cli("oauth-code", "--scope", "claude:session.send")
            self.assertEqual(status, 0)
            store = OAuthStore(Path(self.root) / "data" / "security.sqlite3")
            self.assertIsNotNone(store.approve(
                json.loads(output)["code"], client_id=store.register_client("Claude", [CALLBACK]),
                redirect_uri=CALLBACK, code_challenge=CHALLENGE, resource=ISSUER + "/mcp"))
            grant, = json.loads(self.run_cli("oauth-list")[1])
            self.assertEqual(grant["scopes"], ["claude:session.send", "mcp:connect"])
            self.assertEqual(json.loads(self.run_cli("oauth-revoke", grant["grant_id"])[1]), {"revoked": 1})
            self.assertEqual(json.loads(self.run_cli("oauth-list")[1]), [])
            self.assertEqual(json.loads(self.run_cli("oauth-revoke", "--all")[1]), {"revoked": 0})

    def test_serve_refuses_an_unsafe_public_url(self):
        with tempfile.TemporaryDirectory() as self.root:
            self.run_cli("init")
            status, output = self.run_cli("serve", "--port", "0", "--public-url", "http://pcmc.example.com")
            self.assertEqual(status, 2)
            self.assertIn("public URL", output)


if __name__ == "__main__":
    unittest.main()

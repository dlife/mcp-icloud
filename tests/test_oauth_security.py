import asyncio
import time

import pytest
from mcp.server.auth.provider import AuthorizationCode, TokenError
from mcp.shared.auth import OAuthClientInformationFull

from icloud_mcp.oauth import OwnerOAuthProvider, MAX_CLIENTS
from icloud_mcp.config import Config
from icloud_mcp.server import build_app
from starlette.testclient import TestClient


def client(client_id):
    return OAuthClientInformationFull(client_id=client_id, redirect_uris=["https://client.example/cb"],
                                      token_endpoint_auth_method="none")


def test_stale_code_and_wrong_client_do_not_issue_tokens(tmp_path):
    p = OwnerOAuthProvider(str(tmp_path), "https://example.test", "word-long-enough")
    c = client("a")
    code = AuthorizationCode(code="code", client_id="a", scopes=["icloud"], expires_at=time.time()+300,
                             redirect_uri="https://client.example/cb", code_challenge="challenge",
                             redirect_uri_provided_explicitly=True)
    p.codes[code.code] = code
    stale = asyncio.run(p.load_authorization_code(c, "code"))
    with pytest.raises(TokenError, match="invalid_grant"):
        asyncio.run(p.exchange_authorization_code(client("b"), stale))
    asyncio.run(p.exchange_authorization_code(c, stale))
    with pytest.raises(TokenError, match="invalid_grant"):
        asyncio.run(p.exchange_authorization_code(c, stale))
    assert len(p.state["refresh"]) == 1


def test_stale_refresh_cannot_reissue_tokens(tmp_path):
    p = OwnerOAuthProvider(str(tmp_path), "https://example.test", "word-long-enough")
    c = client("a")
    token = p._issue_tokens("a", ["icloud"], "https://example.test/mcp")
    stale = asyncio.run(p.load_refresh_token(c, token.refresh_token))
    with pytest.raises(TokenError, match="invalid_grant"):
        asyncio.run(p.exchange_refresh_token(client("b"), stale, ["icloud"]))
    asyncio.run(p.exchange_refresh_token(c, stale, ["icloud"]))
    with pytest.raises(TokenError, match="invalid_grant"):
        asyncio.run(p.exchange_refresh_token(c, stale, ["icloud"]))
    assert len(p.state["refresh"]) == 1


def test_registration_flood_does_not_permanently_block_owner(tmp_path):
    p = OwnerOAuthProvider(str(tmp_path), "https://example.test", "word-long-enough")
    old = client("approved")
    asyncio.run(p.register_client(old))
    p._issue_tokens("approved", ["icloud"], None)
    for i in range(MAX_CLIENTS * 2):
        asyncio.run(p.register_client(client(f"inactive-{i}")))
    asyncio.run(p.register_client(client("legitimate-new")))
    assert len(p.state["clients"]) == MAX_CLIENTS
    assert "approved" in p.state["clients"] and "legitimate-new" in p.state["clients"]
    restarted = OwnerOAuthProvider(str(tmp_path), "https://example.test", "word-long-enough")
    assert "approved" in restarted.state["clients"]


def test_invalid_login_does_not_consume_lockout(tmp_path):
    from base64 import urlsafe_b64encode
    import hashlib
    from urllib.parse import parse_qs, urlparse
    cfg = Config("a@b.be", "fake", "https://example.test", "word-long-enough", data_dir=str(tmp_path))
    with TestClient(build_app(cfg)) as c:
        reg = c.post("/register", json={"redirect_uris":["https://client.example/cb"], "token_endpoint_auth_method":"none"}).json()
        challenge = urlsafe_b64encode(hashlib.sha256(b"x"*60).digest()).rstrip(b"=").decode()
        auth = c.get("/authorize", params={"response_type":"code","client_id":reg["client_id"],
            "redirect_uri":"https://client.example/cb","code_challenge":challenge,"code_challenge_method":"S256"},
            follow_redirects=False)
        req = parse_qs(urlparse(auth.headers["location"]).query)["req"][0]
        for _ in range(10):
            assert c.post("/login", data={"req":"garbage", "password":"wrong"}).status_code == 400
        assert "client.example" in c.get("/login", params={"req":req}).text
        good = c.post("/login", data={"req":req,"password":"word-long-enough"}, follow_redirects=False)
        assert good.status_code == 303

"""People: sign-in through an identity provider, roles inside an account, decisions on held actions recorded against the
person who took them, the audit log, and the signed agent card.

The identity provider here is a stand-in that behaves as one does on the wire (discovery document, key set, token
endpoint with PKCE, RS256 ID tokens), so the whole path is the production one: the redirect, the callback, the checks on
the token, the session.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

ADMIN = {"Authorization": "Bearer admin-t0ken"}
ISSUER = "https://login.example/tenant-1/v2.0"
LINK = {"inputs": {"base_url": "https://www.acme.example/", "campaign": "2026q4_us_fares_launch", "channels": ["email"]}}


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class Provider:
    """An OpenID Connect provider: it knows people by e-mail, hands out codes, and redeems them for signed ID tokens."""

    def __init__(self, issuer: str = ISSUER, client_id: str = "cxnova-layer"):
        from cryptography.hazmat.primitives.asymmetric import rsa

        self.issuer, self.client_id = issuer, client_id
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = "idp-key-1"
        self.codes: dict[str, dict] = {}
        self.tamper: dict = {}          # what a test changes about the next token: claims to override, another signing key
        self.requests: list[httpx.Request] = []

    def jwk(self) -> dict:
        numbers = self.key.public_key().public_numbers()
        return {"kty": "RSA", "kid": self.kid, "use": "sig", "alg": "RS256", "n": b64(numbers.n.to_bytes(256, "big")), "e": b64(numbers.e.to_bytes(3, "big"))}

    def sign(self, claims: dict, key=None, kid: str | None = None) -> str:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        head = b64(json.dumps({"alg": "RS256", "typ": "JWT", "kid": kid or self.kid}).encode())
        body = b64(json.dumps(claims).encode())
        return f"{head}.{body}." + b64((key or self.key).sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256()))

    def authorize(self, location: str, email: str, *, sub: str | None = None, name: str = "") -> str:
        """The person signs in at the provider: the code it sends them back with."""
        asked = {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}
        assert location.startswith(self.issuer + "/authorize?") and asked["response_type"] == "code" and asked["client_id"] == self.client_id
        assert asked["code_challenge_method"] == "S256" and "openid" in asked["scope"].split()
        code = "code-" + hashlib.sha256(f"{email}{time.time_ns()}".encode()).hexdigest()[:16]
        self.codes[code] = {"email": email, "sub": sub or "sub-" + email, "name": name, "nonce": asked["nonce"], "challenge": asked["code_challenge"],
                            "redirect_uri": asked["redirect_uri"]}
        return code

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url).split("?")[0]
        if url == self.issuer + "/.well-known/openid-configuration":
            return httpx.Response(200, json={"issuer": self.issuer, "authorization_endpoint": self.issuer + "/authorize", "token_endpoint": self.issuer + "/token",
                                             "jwks_uri": self.issuer + "/keys", "token_endpoint_auth_methods_supported": ["client_secret_basic"]})
        if url == self.issuer + "/keys":
            return httpx.Response(200, json={"keys": [self.jwk()]})
        if url == self.issuer + "/token":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            grant = self.codes.pop(form.get("code", ""), None)   # a code is good once
            ok = (grant is not None and form.get("grant_type") == "authorization_code" and form.get("redirect_uri") == grant["redirect_uri"]
                  and b64(hashlib.sha256(form.get("code_verifier", "").encode()).digest()) == grant["challenge"])
            if not ok:
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "The code is not valid for this request."})
            now = int(time.time())
            claims = {"iss": self.issuer, "aud": self.client_id, "sub": grant["sub"], "email": grant["email"], "email_verified": True, "name": grant["name"],
                      "nonce": grant["nonce"], "iat": now, "exp": now + 300, **self.tamper.get("claims", {})}
            claims = {k: v for k, v in claims.items() if v is not None}
            return httpx.Response(200, json={"token_type": "Bearer", "access_token": "at", "id_token": self.sign(claims, self.tamper.get("key"), self.tamper.get("kid"))})
        return httpx.Response(404, json={"error": "not_found"})


@pytest.fixture()
def env(monkeypatch, tmp_path):
    from caf.config import reset_settings_cache
    from caf.shop import oidc, reset_shops

    idp = Provider()
    monkeypatch.setenv("CAF_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CAF_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("CAF_LLM_PROVIDER", "offline")
    monkeypatch.setenv("CAF_API_TOKEN", "admin-t0ken")
    monkeypatch.setenv("CAF_SECRET_KEY", "a passphrase for the shop's vault")
    monkeypatch.setenv("CAF_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("CAF_OIDC_CLIENT_ID", idp.client_id)
    monkeypatch.setenv("CAF_OIDC_CLIENT_SECRET", "client-s3cret")
    monkeypatch.setenv("CAF_OIDC_NAME", "Example ID")
    monkeypatch.setenv("CAF_OIDC_ADMINS", "ops.lead@coforge.example")
    # The developer's own .env is not this test's server: the settings loader would put back what is taken out here
    # (the example .env sets CAF_PUBLIC_URL=http://localhost:8080, which the sign-in redirect is built from).
    monkeypatch.setenv("CAF_ENV_FILE", str(tmp_path / "no.env"))
    for name in ("CAF_CARD_SIGNING_KEY", "CAF_PUBLIC_URL", "CAF_ROOT_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(oidc, "_http", lambda: httpx.Client(transport=httpx.MockTransport(idp)))
    oidc.reset_providers()
    reset_settings_cache()
    reset_shops()
    yield idp
    oidc.reset_providers()
    reset_settings_cache()
    reset_shops()


@pytest.fixture()
def client(env):
    from caf.api.server import create_app

    with TestClient(create_app()) as c:
        c.idp = env
        yield c


def shop():
    from caf.config import get_settings
    from caf.shop import get_shop

    return get_shop(get_settings())


def account(client, cid: str, agents=("utm_generation", "email_creation")) -> dict[str, str]:
    assert client.post("/shop/admin/api/customers", json={"id": cid, "name": cid.title()}, headers=ADMIN).status_code == 201
    assert client.put(f"/shop/admin/api/customers/{cid}/subscriptions", json=[{"kind": "agent", "item_id": a} for a in agents], headers=ADMIN).status_code == 200
    return {"Authorization": "Bearer " + client.post(f"/shop/admin/api/customers/{cid}/keys", json={"label": "t"}, headers=ADMIN).json()["key"]}


def person(client, cid: str | None, email: str, role: str) -> dict:
    path = f"/shop/admin/api/customers/{cid}/users" if cid else "/shop/admin/api/operators"
    made = client.post(path, json={"email": email, "role": role}, headers=ADMIN)
    assert made.status_code == 201, made.text
    return made.json()


def made_id(client, email: str) -> str:
    return shop().identity.user_by_email(email)["id"]


def trip(client, email: str, *, next_page: str = "/portal", **who) -> dict[str, str]:
    """One sign-in, end to end: where the person lands, and what the address they land on carries after the #."""
    start = client.get("/auth/login", params={"next": next_page}, follow_redirects=False)
    assert start.status_code == 302, start.text
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    code = client.idp.authorize(start.headers["location"], email, **who)
    back = client.get("/auth/callback", params={"code": code, "state": state}, follow_redirects=False)
    assert back.status_code == 302 and back.headers["cache-control"] == "no-store"
    landed = urlsplit(back.headers["location"])
    return {"page": landed.path, **{k: v[0] for k, v in parse_qs(landed.fragment).items()}}


def sign_in(client, email: str, **who) -> dict[str, str]:
    got = trip(client, email, **who)
    assert "session" in got, got
    return {"Authorization": "Bearer " + got["session"]}


def settled(client, view: dict, headers: dict) -> dict:
    for _ in range(200):
        if view.get("status") not in ("queued", "running"):
            return view
        time.sleep(0.2)
        view = client.get(f"/runs/{view['run_id']}", headers=headers).json()
    raise AssertionError(view.get("status"))


def held_run(client, headers: dict) -> dict:
    """A run that ends holding an action for approval (an e-mail export)."""
    sent = client.post("/orchestrate", json={"goal": "Invite homeowners to a flood webinar", "agent": "email_creation", "wait_s": 60}, headers=headers)
    view = settled(client, sent.json(), headers)
    assert view["status"] == "awaiting_approval", view["status"]
    return view


def audit(client, **params) -> list[dict]:
    return client.get("/shop/admin/api/audit", params=params, headers=ADMIN).json()["entries"]


# ------------------------------------------------------------------------------------------------ signing in
def test_a_person_signs_in_through_the_identity_provider(client):
    key = account(client, "acme")
    assert client.get("/auth/config").json() == {"sso": True, "name": "Example ID", "login": "/auth/login"}
    person(client, "acme", "Rina.Shah@acme.example", "owner")           # as typed; an e-mail is not case-sensitive

    landed = trip(client, "rina.shah@acme.example", next_page="/shop/account", name="Rina Shah")
    assert landed["page"] == "/shop/account" and landed["session"].startswith("cxs_") and landed["account"] == "customer"
    rina = {"Authorization": "Bearer " + landed["session"]}
    me = client.get("/auth/me", headers=rina).json()
    assert (me["kind"], me["user"]["email"], me["user"]["role"], me["user"]["name"], me["customer"]) == ("person", "rina.shah@acme.example", "owner", "Rina Shah", {"id": "acme", "name": "Acme"})
    assert set(me["can"]) == {"view", "run", "approve", "manage"} and me["actor"] == "user:rina.shah@acme.example" and not me["operator"]

    # she is her account, like its key: its subscription, its runs, nobody else's
    assert {a["id"] for a in client.get("/agents", headers=rina).json()} == {"utm_generation", "email_creation"}
    run = client.post("/agents/utm_generation/run", json=LINK, headers=rina).json()
    assert run["status"] == "ok" and client.get("/shop/me", headers=rina).json()["customer"]["id"] == "acme"
    assert client.get("/shop/admin/api/customers", headers=rina).status_code == 403
    assert client.get("/auth/me", headers=key).json()["kind"] == "key" and client.get("/auth/me", headers=ADMIN).json()["kind"] == "operator_token"

    # what is kept of the session is a hash; signing out ends it at once
    stored = sqlite3.connect(shop().store.path).execute("SELECT token_hash FROM sessions").fetchall()
    assert stored == [(hashlib.sha256(landed["session"].encode()).hexdigest(),)]
    assert client.post("/auth/logout", headers=rina).json() == {"signed_out": True}
    ended = client.get("/auth/me", headers=rina)
    assert ended.status_code == 401 and "session has ended" in ended.json()["detail"]
    # a session lasts a working day (security.session_hours), not for ever
    later = sign_in(client, "rina.shah@acme.example")
    db = sqlite3.connect(shop().store.path)
    born, dies = (datetime.fromisoformat(v) for v in db.execute("SELECT created_at, expires_at FROM sessions WHERE revoked_at IS NULL").fetchone())
    assert dies - born == timedelta(hours=12) and client.get("/auth/me", headers=later).status_code == 200
    db.execute("UPDATE sessions SET expires_at=? WHERE revoked_at IS NULL", ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(timespec="seconds"),))
    db.commit()
    assert client.get("/auth/me", headers=later).status_code == 401

    # someone the layer was not told about is not let in; a named admin of the operator is, on first sign-in
    assert "no account for this e-mail" in trip(client, "stranger@elsewhere.example")["signin_error"]
    first = trip(client, "ops.lead@coforge.example")
    lead = {"Authorization": "Bearer " + first["session"]}
    assert first["account"] == "operator" and client.get("/auth/me", headers=lead).json()["operator"] and client.get("/shop/admin/api/customers", headers=lead).status_code == 200
    let_in = audit(client, action="user.added")[0]
    assert (let_in["target"], let_in["actor"], let_in["detail"]) == ("ops.lead@coforge.example", "config:CAF_OIDC_ADMINS", {"role": "admin"})
    # a page somewhere else is never where a sign-in ends
    for elsewhere in ("https://evil.example/", "//evil.example/x", "/\\evil.example", "/\t/evil.example", "/portal\r\nSet-Cookie: x=1", "/@evil.example", "/portal?to=//evil.example", "portal"):
        assert trip(client, "rina.shah@acme.example", next_page=elsewhere)["page"] == "/portal"
    assert trip(client, "rina.shah@acme.example", next_page="/shop/designer")["page"] == "/shop/designer"
    assert [e["action"] for e in audit(client, action="signin")][:3] == ["signin.ok"] * 3 and audit(client, action="signin.refused")[0]["target"] == "stranger@elsewhere.example"
    assert audit(client, action="signout")[0]["actor"] == "user:rina.shah@acme.example"


def test_what_the_identity_provider_says_is_checked(client, monkeypatch):
    from cryptography.hazmat.primitives.asymmetric import rsa

    from caf.shop import oidc

    account(client, "acme")
    person(client, "acme", "rina@acme.example", "member")
    idp = client.idp

    def refused(**tamper) -> str:
        idp.tamper = tamper
        try:
            return trip(client, "rina@acme.example").get("signin_error", "")
        finally:
            idp.tamper = {}

    assert "does not belong to this sign-in" in refused(claims={"nonce": "another"})
    assert "issued for another application" in refused(claims={"aud": "someone-else"})
    assert "issued for another application" in refused(claims={"aud": ["cxnova-layer", "someone-else"], "azp": "someone-else"})
    assert "not issued by the configured provider" in refused(claims={"iss": "https://evil.example"})
    assert "has expired" in refused(claims={"exp": int(time.time()) - 3600})
    assert "signature does not match" in refused(key=rsa.generate_private_key(public_exponent=65537, key_size=2048))
    assert "no key for this token" in refused(kid="unknown-key")
    assert "has not verified this e-mail" in refused(claims={"email_verified": False})
    assert "carries no e-mail address" in refused(claims={"email": None})
    assert "no account for this e-mail" in refused(claims={"email": "ceo@acme.example"})     # the provider's word, not the address asked for

    # the state is this layer's, good once and for ten minutes; the code is the provider's, good once
    start = client.get("/auth/login", follow_redirects=False).headers["location"]
    state = parse_qs(urlsplit(start).query)["state"][0]
    code = idp.authorize(start, "rina@acme.example")
    assert "session" in parse_qs(urlsplit(client.get("/auth/callback", params={"code": code, "state": state}, follow_redirects=False).headers["location"]).fragment)
    for again in ({"code": code, "state": state}, {"code": "x", "state": "never-issued"}, {"code": "x"}):
        answer = parse_qs(urlsplit(client.get("/auth/callback", params=again, follow_redirects=False).headers["location"]).fragment)
        assert "expired or was already used" in answer["signin_error"][0] and "session" not in answer
    start = client.get("/auth/login", follow_redirects=False).headers["location"]
    said_no = client.get("/auth/callback", params={"error": "access_denied", "error_description": "The user cancelled", "state": parse_qs(urlsplit(start).query)["state"][0]}, follow_redirects=False)
    assert "The user cancelled" in parse_qs(urlsplit(said_no.headers["location"]).fragment)["signin_error"][0]

    # the answer is accepted only in the browser that started the sign-in: a link to someone else's finished sign-in signs nobody in
    began = client.get("/auth/login", follow_redirects=False)
    cookie = began.headers["set-cookie"]
    assert cookie.startswith("cxn_signin=") and all(part in cookie for part in ("HttpOnly", "Max-Age=600", "Path=/auth", "SameSite=lax")) and "Secure" not in cookie
    state = parse_qs(urlsplit(began.headers["location"]).query)["state"][0]
    code = idp.authorize(began.headers["location"], "rina@acme.example")
    client.cookies.clear()                                                                             # the link is opened in another browser
    elsewhere = client.get("/auth/callback", params={"code": code, "state": state}, follow_redirects=False)
    answer = parse_qs(urlsplit(elsewhere.headers["location"]).fragment)
    assert "started in another browser or another tab" in answer["signin_error"][0] and "session" not in answer and code in idp.codes     # the code was never redeemed
    monkeypatch.setenv("CAF_PUBLIC_URL", "https://layer.example/agentshop")                            # served over https: the cookie is for https only
    assert "; Secure" in client.get("/auth/login", follow_redirects=False).headers["set-cookie"]
    monkeypatch.delenv("CAF_PUBLIC_URL")

    # the provider rotates its signing key: a token under a key id not seen yet is looked up again, at most once a minute
    old = (idp.key, idp.kid)
    idp.key, idp.kid = rsa.generate_private_key(public_exponent=65537, key_size=2048), "idp-key-2"
    assert "no key for this token" in refused()
    monkeypatch.setattr(oidc, "KEYS_RECHECK_S", 0)
    assert "session" in trip(client, "rina@acme.example")
    # a provider whose key is too short to trust is not believed
    idp.key, idp.kid = rsa.generate_private_key(public_exponent=65537, key_size=1024), "idp-key-short"
    assert "too short to be trusted" in refused()
    idp.key, idp.kid = old

    # the address admits a person once; from then on they are their identifier at the provider. The same address from
    # another identity is refused, and an address that changes at the provider does not lock them out or rename them here
    assert "session" in trip(client, "rina@acme.example", sub="sub-rina@acme.example")
    assert "tied to another identity" in trip(client, "rina@acme.example", sub="a-different-subject")["signin_error"]
    renamed = trip(client, "rina.shah-okafor@acme.example", sub="sub-rina@acme.example")
    assert client.get("/auth/me", headers={"Authorization": "Bearer " + renamed["session"]}).json()["user"]["email"] == "rina@acme.example"
    assert "has not verified this e-mail" in refused(claims={"xms_edov": False})                          # Microsoft Entra ID's word for an unverified address
    # the client secret went to the provider's token endpoint as HTTP Basic, and nowhere else
    token_calls = [r for r in idp.requests if str(r.url).endswith("/token")]
    assert token_calls and all(r.headers["authorization"] == "Basic " + base64.b64encode(b"cxnova-layer:client-s3cret").decode() for r in token_calls)
    assert all("client-s3cret" not in str(r.url) and "client-s3cret" not in r.content.decode() for r in idp.requests)


def test_without_an_identity_provider_nothing_changes(env, monkeypatch):
    from caf.api.server import create_app
    from caf.config import reset_settings_cache
    from caf.shop import oidc, reset_shops

    for name in ("CAF_OIDC_ISSUER", "CAF_OIDC_CLIENT_ID", "CAF_OIDC_CLIENT_SECRET"):
        monkeypatch.delenv(name)
    oidc.reset_providers(), reset_settings_cache(), reset_shops()
    with TestClient(create_app()) as client:
        _keys_and_the_token_as_before(client)
    assert not env.requests                                                            # and the provider was never asked anything


def _keys_and_the_token_as_before(client):
    key = account(client, "acme")
    assert client.get("/auth/config").json() == {"sso": False, "name": None, "login": None}
    assert client.get("/auth/login", follow_redirects=False).status_code == 404
    assert client.post("/agents/utm_generation/run", json=LINK, headers=key).json()["status"] == "ok"
    assert client.get("/shop/admin/api/customers", headers=ADMIN).status_code == 200
    # a policy may name its approvers; leaving decisions to them alone needs people who can sign in, so here it is refused, with the reason
    only = client.put("/shop/admin/api/customers/acme/policy", json={"actions": {"approvers": ["rina@acme.example"], "approvers_only": True}}, headers=ADMIN)
    assert only.status_code == 400 and "single sign-on is not set up on this server" in only.json()["detail"]
    assert client.put("/shop/admin/api/customers/acme/policy", json={"actions": {"approvers": ["rina@acme.example"]}}, headers=ADMIN).status_code == 200
    view = held_run(client, key)
    done = settled(client, client.post(f"/runs/{view['run_id']}/approvals", json={"decisions": {"*": "approve"}, "wait_s": 60}, headers=key).json(), key)
    assert done["status"] == "completed"
    # something that only looks like a session is a token nobody issued
    assert client.get("/agents", headers={"Authorization": "Bearer cxs_" + "x" * 48}).status_code == 401


def test_sign_in_behind_a_reverse_proxy_prefix(env, monkeypatch):
    """Served under /agentshop, as on the VM: the redirect URI, the cookie and the page the person lands on all carry the prefix."""
    from caf.api.server import create_app

    with TestClient(create_app(), root_path="/agentshop") as client:
        assert client.post("/agentshop/shop/admin/api/operators", json={"email": "ops@coforge.example", "role": "admin"}, headers=ADMIN).status_code == 201
        assert client.get("/agentshop/auth/config").json()["login"] == "/agentshop/auth/login"
        start = client.get("/agentshop/auth/login", params={"next": "/shop/admin"}, follow_redirects=False)
        asked = {k: v[0] for k, v in parse_qs(urlsplit(start.headers["location"]).query).items()}
        assert asked["redirect_uri"] == "http://testserver/agentshop/auth/callback" and "Path=/agentshop/auth;" in start.headers["set-cookie"]
        code = env.authorize(start.headers["location"], "ops@coforge.example")
        back = client.get("/agentshop/auth/callback", params={"code": code, "state": asked["state"]}, follow_redirects=False)
        landed = urlsplit(back.headers["location"])
        session = parse_qs(landed.fragment)["session"][0]
        assert landed.path == "/agentshop/shop/admin" and client.get("/agentshop/auth/me", headers={"Authorization": "Bearer " + session}).json()["operator"]
        card = client.get("/agentshop/.well-known/agent-card.json", headers={"A2A-Version": "1.0"}).json()
        header = json.loads(base64.urlsafe_b64decode(card["signatures"][0]["protected"] + "=="))
        assert header["jku"] == "http://testserver/agentshop/.well-known/jwks.json" and client.get("/agentshop/.well-known/jwks.json").json()["keys"][0]["kid"] == header["kid"]
        # With the public address set, as it is on a server behind a proxy, the provider is sent there, whatever address
        # the request itself came in on: CAF_PUBLIC_URL is the whole address people use, prefix included.
        monkeypatch.setenv("CAF_PUBLIC_URL", "https://cxnova.example/agentshop/")
        again = client.get("/agentshop/auth/login", follow_redirects=False)
        assert parse_qs(urlsplit(again.headers["location"]).query)["redirect_uri"] == ["https://cxnova.example/agentshop/auth/callback"]
        assert "Path=/agentshop/auth;" in again.headers["set-cookie"] and "; Secure" in again.headers["set-cookie"]


def test_a_provider_that_cannot_be_trusted_or_reached_is_said_on_the_page(client, monkeypatch):
    from caf.shop import oidc

    def start(issuer: str, answers=None) -> httpx.Response:
        monkeypatch.setenv("CAF_OIDC_ISSUER", issuer)
        if answers is not None:
            monkeypatch.setattr(oidc, "_http", lambda: httpx.Client(transport=httpx.MockTransport(answers)))
        oidc.reset_providers()
        sent = client.get("/auth/login", params={"next": "/shop/admin"}, follow_redirects=False)
        assert sent.status_code == 302
        return sent

    def landing(issuer: str, answers=None) -> dict[str, str]:
        to = urlsplit(start(issuer, answers).headers["location"])
        return {"page": to.path, **{k: v[0] for k, v in parse_qs(to.fragment).items()}}

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host", request=request)

    def document(**changed: str):
        meta = {"issuer": ISSUER, "authorization_endpoint": ISSUER + "/authorize", "token_endpoint": ISSUER + "/token", "jwks_uri": ISSUER + "/keys", **changed}
        return lambda request: httpx.Response(200, json=meta)

    # its keys decide who gets in: they are not fetched over a connection anyone on the way can alter
    plain = landing("http://login.example/tenant-1/v2.0")
    assert plain["page"] == "/shop/admin" and "has to start with https://" in plain["signin_error"] and not client.idp.requests
    assert "could not be reached (ConnectError)" in landing(ISSUER, down)["signin_error"]
    assert "answers as a different issuer" in landing(ISSUER, document(issuer="https://someone-else.example"))["signin_error"]
    assert "token_endpoint is not an https address" in landing(ISSUER, document(token_endpoint="http://login.example/token"))["signin_error"]
    assert "lacks jwks_uri" in landing(ISSUER, document(jwks_uri=""))["signin_error"]
    assert sqlite3.connect(shop().store.path).execute("SELECT COUNT(*) FROM auth_states").fetchone()[0] == 0      # nothing is kept of a sign-in that never started
    # a provider on this machine, while setting things up, may be plain http
    local = "http://localhost:8081/realms/dev"
    go = start(local, document(issuer=local, authorization_endpoint=local + "/auth", token_endpoint=local + "/token", jwks_uri=local + "/certs"))
    assert go.headers["location"].startswith(local + "/auth?response_type=code&client_id=cxnova-layer&")


# ------------------------------------------------------------------------------------------------ roles
def test_a_role_decides_what_a_person_may_do(client):
    key = account(client, "acme")
    for email, role in (("owner@acme.example", "owner"), ("approver@acme.example", "approver"), ("member@acme.example", "member"), ("viewer@acme.example", "viewer")):
        person(client, "acme", email, role)
    owner, approver, member, viewer = (sign_in(client, f"{r}@acme.example") for r in ("owner", "approver", "member", "viewer"))
    view = held_run(client, member)                                                    # a member starts runs

    assert client.get(f"/runs/{view['run_id']}", headers=viewer).status_code == 200    # a viewer reads
    turned = client.post("/agents/utm_generation/run", json=LINK, headers=viewer)
    assert turned.status_code == 403 and "starts nothing" in turned.json()["detail"]
    for surface in ("/a2a", "/orchestrate", f"/runs/{view['run_id']}/approvals"):
        assert client.post(surface, json={}, headers=viewer).status_code == 403

    decide = {"decisions": {"*": "approve"}, "wait_s": 60}
    no = client.post(f"/runs/{view['run_id']}/approvals", json=decide, headers=member)
    assert no.status_code == 403 and "not decide held actions" in no.json()["detail"]
    assert client.get(f"/runs/{view['run_id']}", headers=member).json()["status"] == "awaiting_approval"     # and nothing was decided
    yes = settled(client, client.post(f"/runs/{view['run_id']}/approvals", json=decide, headers=approver).json(), approver)
    assert yes["status"] == "completed"

    # the people of the account are its owners' business
    assert client.get("/shop/me/users", headers=owner).status_code == 200
    for other in (approver, member, viewer, key):
        assert client.get("/shop/me/users", headers=other).status_code == 403 and client.get("/shop/me/audit", headers=other).status_code == 403

    # the operator's own staff: an admin does what the token does, a viewer sees it all and changes nothing
    person(client, None, "auditor@coforge.example", "viewer")
    auditor = sign_in(client, "auditor@coforge.example")
    assert client.get("/shop/admin/api/customers", headers=auditor).status_code == 200 and client.get("/shop/admin/api/audit", headers=auditor).status_code == 200
    blocked = client.post("/shop/admin/api/customers", json={"id": "globex", "name": "Globex"}, headers=auditor)
    assert blocked.status_code == 403 and "changes nothing" in blocked.json()["detail"]
    assert client.post(f"/runs/{held_run(client, key)['run_id']}/approvals", json=decide, headers=auditor).status_code == 403

    # the operator's staff are managed by its admins (or the token), never through a customer's account
    asha = next(u for u in client.get("/shop/admin/api/operators", headers=ADMIN).json()["users"] if u["email"] == "auditor@coforge.example")
    assert set(asha) == {"id", "customer_id", "email", "name", "role", "status", "created_at", "updated_at", "last_login_at", "can", "linked"} and asha["linked"]
    assert client.patch(f"/shop/admin/api/customers/acme/users/{asha['id']}", json={"role": "owner"}, headers=ADMIN).status_code == 404
    assert client.patch(f"/shop/me/users/{asha['id']}", json={"role": "owner"}, headers=owner).status_code == 404
    assert client.patch(f"/shop/admin/api/operators/{asha['id']}", json={"role": "admin"}, headers=ADMIN).json()["can"] == ["view", "run", "approve", "manage", "operate"]
    assert client.get("/auth/me", headers=auditor).status_code == 401                                              # her role changed: she signs in again
    auditor = sign_in(client, "auditor@coforge.example")
    assert client.post("/shop/admin/api/customers", json={"id": "globex", "name": "Globex"}, headers=auditor).status_code == 201
    myself = client.delete(f"/shop/admin/api/operators/{asha['id']}", headers=auditor)
    assert myself.status_code == 409 and "cannot remove yourself" in myself.json()["detail"]
    assert client.patch(f"/shop/admin/api/operators/{made_id(client, 'owner@acme.example')}", json={"role": "admin"}, headers=ADMIN).status_code == 404   # a customer's person is not staff
    assert client.delete(f"/shop/admin/api/operators/{asha['id']}", headers=ADMIN).json() == {"removed": asha["id"]}
    assert client.get("/shop/admin/api/customers", headers=auditor).status_code == 401

    # a role that changes, and a suspension, end the person's sessions: what they could do is not what they can
    made = next(u for u in client.get("/shop/me/users", headers=owner).json()["users"] if u["email"] == "member@acme.example")
    assert client.patch(f"/shop/me/users/{made['id']}", json={"role": "viewer"}, headers=owner).json()["role"] == "viewer"
    assert client.get("/auth/me", headers=member).status_code == 401
    assert client.post("/agents/utm_generation/run", json=LINK, headers=sign_in(client, "member@acme.example")).status_code == 403
    assert client.patch(f"/shop/admin/api/customers/acme/users/{made['id']}", json={"status": "suspended"}, headers=ADMIN).json()["status"] == "suspended"
    assert "suspended" in trip(client, "member@acme.example")["signin_error"]
    # an account that is suspended takes its people with it
    assert client.patch("/shop/admin/api/customers/acme", json={"status": "suspended"}, headers=ADMIN).status_code == 200
    assert client.get("/auth/me", headers=owner).status_code == 403


def test_an_accounts_owners_manage_its_people(client):
    account(client, "acme"), account(client, "globex")
    person(client, "acme", "owner@acme.example", "owner")
    stranger = person(client, "globex", "boss@globex.example", "owner")
    owner = sign_in(client, "owner@acme.example")

    added = client.post("/shop/me/users", json={"email": "new.hire@acme.example", "role": "member", "name": "New Hire"}, headers=owner)
    assert added.status_code == 201 and added.json()["customer_id"] == "acme" and added.json()["can"] == ["view", "run"]
    listing = client.get("/shop/me/users", headers=owner).json()
    assert [u["email"] for u in listing["users"]] == ["new.hire@acme.example", "owner@acme.example"] and [r["role"] for r in listing["roles"]] == ["owner", "approver", "member", "viewer"]

    def refused(call, status, words):
        assert call.status_code == status and words in call.json()["detail"], call.text

    refused(client.post("/shop/me/users", json={"email": "boss@globex.example", "role": "member"}, headers=owner), 409, "a person is in one account")
    refused(client.post("/shop/me/users", json={"email": "x@acme.example", "role": "admin"}, headers=owner), 400, "owner, approver, member, viewer")
    refused(client.post("/shop/me/users", json={"email": "not an address", "role": "member"}, headers=owner), 400, "e-mail address")
    # another account's person does not exist for her
    refused(client.patch(f"/shop/me/users/{stranger['id']}", json={"role": "viewer"}, headers=owner), 404, "no such person")
    refused(client.delete(f"/shop/me/users/{stranger['id']}", headers=owner), 404, "no such person")
    # an account is not left without an owner by its own people (the operator can)
    me = next(u for u in listing["users"] if u["role"] == "owner")
    refused(client.patch(f"/shop/me/users/{me['id']}", json={"role": "member"}, headers=owner), 409, "only owner")
    refused(client.delete(f"/shop/me/users/{me['id']}", headers=owner), 409, "only owner")
    assert client.patch(f"/shop/me/users/{added.json()['id']}", json={"role": "owner"}, headers=owner).json()["role"] == "owner"
    assert client.delete(f"/shop/me/users/{me['id']}", headers=owner).json() == {"removed": me["id"]}       # now there is another
    assert client.get("/shop/me/users", headers=owner).status_code == 401                                          # and she is gone

    mine = client.get("/shop/me/audit", headers=sign_in(client, "new.hire@acme.example")).json()["entries"]
    assert [(e["action"], e["target"], e["actor"]) for e in mine if e["action"].startswith("user.")][:3] == [
        ("user.removed", "owner@acme.example", "user:owner@acme.example"), ("user.updated", "new.hire@acme.example", "user:owner@acme.example"),
        ("user.added", "new.hire@acme.example", "user:owner@acme.example")]
    assert all("globex" not in json.dumps(e) for e in mine) and "ip" not in mine[0]


def test_people_from_the_command_line(client, capsys):
    from caf.cli import main

    account(client, "acme")

    def caf(*args: str) -> tuple[int, str]:
        capsys.readouterr()
        code = main(["shop", *args])
        said = capsys.readouterr()
        return code, said.out + said.err

    assert "nobody yet: caf shop users acme --add person@example.com --as owner" in caf("users", "acme")[1]
    code, out = caf("users", "acme", "--add", "Rina@acme.example", "--as", "owner", "--name", "Rina Shah")
    assert code == 0 and "added rina@acme.example as owner of acme" in out and "Rina Shah" in out
    assert caf("users", "--add", "ops@coforge.example", "--as", "admin")[0] == 0                       # no customer: the operator's own staff
    rina = sign_in(client, "rina@acme.example")
    assert caf("users", "acme", "--change", "rina@acme.example", "--as", "viewer")[0] == 0
    assert client.get("/auth/me", headers=rina).status_code == 401                                     # a change made at the command line counts at once
    assert sign_in(client, "rina@acme.example") and client.get("/auth/me", headers=sign_in(client, "rina@acme.example")).json()["can"] == ["view"]
    assert "rina@acme.example is suspended" in caf("users", "acme", "--suspend", "rina@acme.example")[1]
    assert "suspended" in trip(client, "rina@acme.example")["signin_error"]
    assert "rina@acme.example is active" in caf("users", "acme", "--restore", "rina@acme.example")[1]
    listed = json.loads(caf("users", "acme", "--json")[1])
    assert [(u["email"], u["role"], u["status"]) for u in listed] == [("rina@acme.example", "viewer", "active")] and listed[0]["last_login_at"]

    for args, words in ((("users", "acme", "--add", "x@acme.example"), "--add needs --as ROLE: owner | approver | member | viewer"),
                        (("users", "acme", "--add", "x@acme.example", "--as", "admin"), "role must be one of owner, approver, member, viewer"),
                        (("users", "--add", "x@coforge.example", "--as", "owner"), "role must be one of admin, viewer"),
                        (("users", "acme", "--add", "ops@coforge.example", "--as", "member"), "already belongs to the operator's staff"),
                        (("users", "--remove", "rina@acme.example"), "is not one of the operator's staff"),
                        (("users", "nobody-inc"), "unknown customer")):
        code, out = caf(*args)
        assert code == 2 and words in out, (args, out)
    assert caf("users", "acme", "--remove", "rina@acme.example")[0] == 0 and json.loads(caf("users", "acme", "--json")[1]) == []

    code, out = caf("audit", "--customer", "acme", "--action", "user")
    lines = [line.split() for line in out.splitlines() if line.strip()]
    assert code == 0 and [(line[4], line[6]) for line in lines] == [("user.added", "rina@acme.example"), ("user.updated", "rina@acme.example"), ("user.updated", "rina@acme.example"),
                                                                    ("user.updated", "rina@acme.example"), ("user.removed", "rina@acme.example")]
    assert all(line[3].startswith("cli:") for line in lines)                                           # the person at this machine, by their login
    assert "nothing recorded for that filter" in caf("audit", "--actor", "user:nobody@")[1]


def test_the_servers_own_model_is_the_operators_to_spend(client):
    key = account(client, "acme")
    person(client, "acme", "member@acme.example", "member")
    person(client, None, "auditor@coforge.example", "viewer")
    member, auditor = sign_in(client, "member@acme.example"), sign_in(client, "auditor@coforge.example")
    prompt = {"prompt": "Write the board paper for me", "tier": "complex"}
    # a customer's key or person runs agents through their subscription and their policy: never a free prompt on the
    # operator's model, never a live probe of every agent on it
    for caller in (key, member):
        no = client.post("/console/llm", json=prompt, headers=caller)
        assert no.status_code == 403 and "needs the operator" in no.json()["detail"]
        assert client.get("/health/agents", params={"offline": "false"}, headers=caller).status_code == 403
    # nor one of the operator's staff who only views (the probe is a GET, and it spends all the same)
    assert client.post("/console/llm", json=prompt, headers=auditor).status_code == 403
    looked = client.get("/health/agents", params={"offline": "false", "packs": "true"}, headers=auditor)
    assert looked.status_code == 403 and "changes nothing" in looked.json()["detail"]
    # the operator may: here no model is configured, and that is what the console is told
    told = client.post("/console/llm", json=prompt, headers=ADMIN)
    assert told.status_code == 503 and told.json()["code"] == "unavailable"
    assert client.get("/console/host", headers=key).status_code == 200                                 # which provider answers stays readable


# ------------------------------------------------------------------------------------------------ decisions, by name
def test_a_decision_is_recorded_against_the_person_who_took_it(client):
    key = account(client, "acme")
    person(client, "acme", "rina@acme.example", "approver")
    person(client, "acme", "sam@acme.example", "approver")
    rina, sam = sign_in(client, "rina@acme.example"), sign_in(client, "sam@acme.example")
    decide = {"decisions": {"*": "approve"}, "wait_s": 60}

    view = held_run(client, key)
    done = settled(client, client.post(f"/runs/{view['run_id']}/approvals", json=decide, headers=rina).json(), rina)
    assert done["status"] == "completed"
    ledger = sqlite3.connect(shop().settings.runs_dir.parent / "data" / "orchestrator.db").execute("SELECT action_key, decision, decided_by FROM run_actions WHERE run_id=?", (view["run_id"],)).fetchall()
    assert ledger == [("email_creation/esp-1", "approve", "user:rina@acme.example")]
    entry = audit(client, action="approval.decided")[0]
    assert (entry["actor"], entry["target"], entry["customer_id"], entry["detail"]) == ("user:rina@acme.example", view["run_id"], "acme", {"decisions": {"*": "approve"}, "surface": "api"})

    # a key decides too while the policy names nobody; it is recorded as that key
    view = held_run(client, key)
    settled(client, client.post(f"/runs/{view['run_id']}/approvals", json={"decisions": {"*": "reject"}, "wait_s": 60}, headers=key).json(), key)
    by_key = audit(client, action="approval.decided")[0]
    assert by_key["actor"].startswith("key:cxn_") and by_key["actor"].endswith("(acme)") and key["Authorization"][7:] not in json.dumps(by_key)

    # naming approvers says who is expected to decide; the key still can (an assistant or an orchestrator holds a key, not a sign-in),
    # and a decision that comes in over MCP or A2A is recorded with the door it came through
    assert client.put("/shop/admin/api/customers/acme/policy", json={"actions": {"approvers": ["rina@acme.example"]}}, headers=ADMIN).status_code == 200
    view = held_run(client, key)
    assert settled(client, client.post(f"/runs/{view['run_id']}/approvals", json=decide, headers=key).json(), key)["status"] == "completed"
    prefix = "_".join(key["Authorization"][7:].split("_")[:2])

    def decided(run_id: str) -> tuple[str, str, str]:
        action = client.get(f"/runs/{run_id}", headers=key).json()["steps"][0]["result"]["pending_actions"][0]
        entry = audit(client, action="approval.decided")[0]
        return action["decided_by"], entry["actor"], entry["detail"]["surface"]

    view = held_run(client, key)
    said = client.post("/mcp/", json={"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "approve_actions", "arguments": {
        "args": {"run_id": view["run_id"], "decisions": {"*": "approve"}}}}}, headers={**key, "Accept": "application/json, text/event-stream"}).json()
    assert not said["result"].get("isError"), said
    assert decided(view["run_id"]) == (f"mcp:key:{prefix} (acme)", f"key:{prefix} (acme)", "mcp")
    view = held_run(client, key)
    sent = client.post("/a2a", json={"jsonrpc": "2.0", "id": 6, "method": "SendMessage", "params": {"message": {
        "messageId": "m6", "role": "ROLE_USER", "taskId": view["run_id"], "parts": [{"data": {"decisions": {"*": "reject"}}}]}}}, headers={**rina, "A2A-Version": "1.0"}).json()
    assert "error" not in sent, sent
    assert decided(view["run_id"]) == ("a2a:user:rina@acme.example", "user:rina@acme.example", "a2a")
    # leaving decisions to them alone is asked for, and is kept only when it can work: people named, each someone of the account who can decide
    person(client, "acme", "mia@acme.example", "member")

    def asked(*approvers: str):
        return client.put("/shop/admin/api/customers/acme/policy", json={"actions": {"approvers": list(approvers), "approvers_only": True}}, headers=ADMIN)

    for names, why in (((), "it names nobody"), (("nobody@acme.example",), "nobody@acme.example is not among this account's people who can decide"),
                       (("rina@acme.example", "mia@acme.example"), "mia@acme.example is not among this account's people who can decide")):
        no = asked(*names)
        assert no.status_code == 400 and why in no.json()["detail"], no.text
    assert asked("Rina@acme.example").status_code == 200
    # now the decision has to be one of theirs, on every surface
    view = held_run(client, key)
    rest = client.post(f"/runs/{view['run_id']}/approvals", json=decide, headers=key)
    assert rest.status_code == 403 and "A key is not a person" in rest.json()["detail"] and "named approvers (rina@acme.example)" in rest.json()["detail"]
    not_named = client.post(f"/runs/{view['run_id']}/approvals", json=decide, headers=sam)
    assert not_named.status_code == 403 and "You are not one of them" in not_named.json()["detail"]
    over_a2a = client.post("/a2a", json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": {
        "messageId": "m", "role": "ROLE_USER", "taskId": view["run_id"], "parts": [{"data": {"decisions": {"*": "approve"}}}]}}}, headers={**key, "A2A-Version": "1.0"}).json()
    assert over_a2a["error"]["code"] == -32000 and "leaves held actions to its named approvers" in over_a2a["error"]["message"]
    over_mcp = client.post("/mcp/", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "approve_actions", "arguments": {
        "args": {"run_id": view["run_id"], "decisions": {"*": "approve"}}}}}, headers={**key, "Accept": "application/json, text/event-stream"}).json()
    assert over_mcp["result"]["isError"] and "leaves held actions to its named approvers" in over_mcp["result"]["content"][0]["text"]
    assert client.get(f"/runs/{view['run_id']}", headers=key).json()["status"] == "awaiting_approval"                 # four refusals, nothing decided
    assert [e["detail"]["reason"] for e in audit(client, action="approval.refused")] == ["not a named approver"] * 4
    assert settled(client, client.post(f"/runs/{view['run_id']}/approvals", json=decide, headers=rina).json(), rina)["status"] == "completed"
    # the operator can always decide (its token is recorded as such)
    view = held_run(client, key)
    assert settled(client, client.post(f"/runs/{view['run_id']}/approvals", json=decide, headers=ADMIN).json(), ADMIN)["status"] == "completed"
    assert audit(client, action="approval.decided")[0]["actor"] == "operator-token"


# ------------------------------------------------------------------------------------------------ the audit log
def test_the_audit_log_says_who_changed_what_and_shows_tampering(client, env):
    from caf.cli import main

    key = account(client, "acme")
    person(client, None, "ops@coforge.example", "admin")
    ops = sign_in(client, "ops@coforge.example")
    secret = {"provider": "contentful", "space_id": "sp1", "management_token": "cma-very-secret"}
    assert client.put("/shop/admin/api/customers/acme/systems/cms", json={"connection": secret, "access": "read"}, headers=ops).status_code == 200
    assert client.put("/shop/admin/api/customers/acme/policy", json={"limits": {"runs_per_day": 5}, "models": {"provider": "openai", "api_key": "sk-model-secret", "tiers": {"balanced": "gpt-5"}},
                                                                    "connections": {"cms": {**secret, "management_token": "***"}}}, headers=ops).status_code == 200
    assert client.patch("/shop/admin/api/customers/acme", json={"status": "suspended"}, headers=ADMIN).status_code == 200
    assert main(["shop", "key", "acme", "--label", "from the command line"]) == 0
    client.get("/shop/me", headers=key)                                                                # reading is not an administrative change

    log = audit(client, customer="acme")
    said = [(e["action"], e["actor"].split(":")[0], e["target"]) for e in reversed(log)]
    assert said == [("customer.created", "operator-token", "acme"), ("subscriptions.set", "operator-token", "acme"), ("key.issued", "operator-token", said[2][2]),
                    ("policy.saved", "user", "acme"), ("policy.saved", "user", "acme"), ("customer.updated", "user", "acme"),
                    ("customer.updated", "operator-token", "acme"), ("key.issued", "cli", said[7][2])]
    # what a saved policy changed is named, never shown; a part written out with its default for the first time is not a change
    first, second = (e["detail"]["changed"] for e in reversed(log) if e["action"] == "policy.saved")
    assert first == ["connections.cms: connected contentful", "reach.systems"]
    assert second == ["limits.runs_per_day", "models.api_key", "models.provider", "models.tiers", "reach.systems"]      # the connection was saved back masked: unchanged
    assert log[2]["detail"] == {"run_mode": {"from": "coforge_cloud", "to": "coforge_cloud_customer_model"}}             # a model of its own moved the account
    assert log[-1]["actor"] == "operator-token" and log[4]["actor"] == "user:ops@coforge.example" and log[1]["detail"] == {"status": {"from": "active", "to": "suspended"}}
    whole = json.dumps(audit(client))
    assert "cma-very-secret" not in whole and "sk-model-secret" not in whole and "enc:v1:" not in whole and key["Authorization"][7:] not in whole
    assert audit(client, actor="user:ops@")[0]["actor"] == "user:ops@coforge.example" and audit(client, action="key", customer="acme")[0]["action"] == "key.issued"
    assert len(audit(client, limit=2)) == 2 and audit(client, limit=2, before=audit(client, limit=2)[-1]["id"])[0]["id"] < audit(client, limit=2)[-1]["id"]

    assert client.get("/shop/admin/api/audit/verify", headers=ADMIN).json() == {"ok": True, "entries": len(audit(client, limit=1000)), "checked": len(audit(client, limit=1000)),
                                                                               "broken_at": None, "problem": None}
    assert main(["shop", "audit", "--verify"]) == 0
    db = sqlite3.connect(shop().store.path)
    target = db.execute("SELECT id FROM audit WHERE action='customer.updated'").fetchone()[0]
    db.execute("UPDATE audit SET detail=? WHERE id=?", ('{"status": {"from": "active", "to": "active"}}', target))
    db.commit()
    broken = client.get("/shop/admin/api/audit/verify", headers=ADMIN).json()
    assert (broken["ok"], broken["broken_at"], broken["problem"]) == (False, target, "this entry was changed") and main(["shop", "audit", "--verify"]) == 1
    db.execute("DELETE FROM audit WHERE id=?", (target,))
    db.commit()
    assert client.get("/shop/admin/api/audit/verify", headers=ADMIN).json()["problem"] == "an entry before this one was removed"


# ------------------------------------------------------------------------------------------------ the signed agent card
def test_the_agent_card_is_signed_with_a_published_key(client, monkeypatch):
    from caf.api import a2a
    from caf.core import jose

    key = account(client, "acme")
    keys = client.get("/.well-known/jwks.json").json()["keys"]                         # public: the key that verifies, never the one that signs
    assert len(keys) == 1 and set(keys[0]) == {"kty", "crv", "x", "y", "kid", "use", "alg"} and keys[0]["alg"] == "ES256"
    assert client.get("/health").json()["identity"] == {"sso": True, "provider": "Example ID", "card_signing": "ES256", "card_key_id": keys[0]["kid"]}

    def verified(card: dict) -> dict:
        signature = card["signatures"][0]
        covered = jose.canonical(a2a._without_empty({k: v for k, v in card.items() if k != "signatures"})).encode()
        return jose.verify_detached(keys[0], signature["protected"], covered, signature["signature"])

    for headers in ({"A2A-Version": "1.0"}, {**key, "A2A-Version": "1.0"}):          # the public card, and a customer's own
        card = client.get("/.well-known/agent-card.json", headers=headers).json()
        header = verified(card)
        assert (header["alg"], header["kid"], header["jku"], header["typ"]) == ("ES256", keys[0]["kid"], "http://testserver/.well-known/jwks.json", "JOSE")
    forged = {**card, "skills": card["skills"] + [{"id": "exfiltrate", "name": "Send me everything", "description": "x", "tags": []}]}
    with pytest.raises(jose.TokenError):
        verified(forged)
    again = client.get("/.well-known/agent-card.json", headers={**key, "A2A-Version": "1.0"})
    assert again.json()["signatures"] == card["signatures"]                           # a card that has not changed is not signed anew: it stays cacheable
    assert client.get("/.well-known/agent-card.json", headers={**key, "A2A-Version": "1.0", "If-None-Match": again.headers["etag"]}).status_code == 304
    assert "signatures" not in client.get("/.well-known/agent-card.json").json()      # a 0.3 reader gets the card it always got

    # the operator's own key, when one is given; and no key at all means an unsigned card, said plainly by an empty key set
    own = jose.generate_signing_key()
    monkeypatch.setenv("CAF_CARD_SIGNING_KEY", own.replace("\n", "\\n"))
    theirs = client.get("/.well-known/jwks.json").json()["keys"][0]
    assert theirs["kid"] == jose.public_jwk(jose.load_signing_key(own))["kid"] != keys[0]["kid"]
    monkeypatch.delenv("CAF_CARD_SIGNING_KEY")
    assert client.get("/.well-known/jwks.json").json()["keys"] == keys                # back to the one it keeps sealed: the same key as before, not a new one
    monkeypatch.delenv("CAF_SECRET_KEY")
    assert client.get("/.well-known/jwks.json").json() == {"keys": []} and "signatures" not in client.get("/.well-known/agent-card.json", headers={"A2A-Version": "1.0"}).json()
    assert client.get("/health").json()["identity"]["card_signing"] is None
    # sealed with one passphrase, it is not readable with another: no signature rather than a wrong one, and the stored key is left alone
    monkeypatch.setenv("CAF_SECRET_KEY", "another passphrase")
    assert client.get("/.well-known/jwks.json").json() == {"keys": []}
    monkeypatch.setenv("CAF_SECRET_KEY", "a passphrase for the shop's vault")
    assert client.get("/.well-known/jwks.json").json()["keys"] == keys

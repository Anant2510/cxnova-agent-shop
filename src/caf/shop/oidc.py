"""Sign-in through the organisation's identity provider (OpenID Connect, authorization code flow with PKCE).

The provider is the operator's choice (`security.oidc` in config/settings.yaml, or the CAF_OIDC_* variables): Microsoft
Entra ID, Okta, Auth0, Google, Keycloak, anything that publishes `/.well-known/openid-configuration`. This layer is a
confidential client when a client secret is set and a public one (PKCE alone) when it is not.

What is checked on the way back: the `state` this layer issued (once, within ten minutes); the ID token's signature
against the provider's published keys; that the provider issued it, for this client, for this sign-in (`nonce`), and
that it is in date; and that the provider vouches for an e-mail address (`email_verified`, or Microsoft's `xms_edov`,
not false). The address admits a person once; after that they are known by the provider's identifier for them
(`sub`), see `caf.shop.identity.Identity.signed_in`.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from ..core import jose


KEYS_FRESH_S = 6 * 3600    # how long the provider's keys are kept before they are read again
KEYS_RECHECK_S = 60        # how often an unknown key id sends this layer back to the provider (providers rotate their keys)


class SignInError(ValueError):
    """A sign-in that did not go through, with a reason a person can act on."""


def _secure(url: str) -> bool:
    """https, or this machine itself (a provider run locally while setting things up)."""
    parts = urlsplit(str(url or ""))
    return parts.scheme == "https" or (parts.scheme == "http" and (parts.hostname or "") in ("localhost", "127.0.0.1", "::1"))


def _http() -> httpx.Client:
    """The client that talks to the identity provider (replaced by a stand-in in the tests)."""
    return httpx.Client(timeout=15, follow_redirects=False, headers={"accept": "application/json"})


class Provider:
    """One identity provider, as the operator configured it."""

    def __init__(self, config: dict[str, Any]):
        self.issuer = str(config.get("issuer") or "").strip().rstrip("/")
        self.client_id = str(config.get("client_id") or "").strip()
        self.client_secret = str(config.get("client_secret") or "").strip()
        self.scopes = str(config.get("scopes") or "openid email profile").strip()
        self.name = str(config.get("name") or "").strip() or "single sign-on"
        raw = config.get("admins") or ""
        self.admins = tuple(a.strip().lower() for a in (raw.split(",") if isinstance(raw, str) else raw) if str(a).strip())
        self.email_claims = tuple(c.strip() for c in str(config.get("email_claim") or "email,preferred_username,upn").split(",") if c.strip())
        self._meta: dict[str, Any] | None = None
        self._keys: tuple[float, list[dict[str, Any]]] = (0.0, [])
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.issuer and self.client_id)

    # ---- what the provider publishes
    def metadata(self) -> dict[str, Any]:
        with self._lock:
            if self._meta is None:
                if not _secure(self.issuer):   # its keys decide who gets in: they are not fetched over a connection anyone can alter
                    raise SignInError("The identity provider's address (CAF_OIDC_ISSUER) has to start with https://.")
                try:
                    with _http() as http:
                        resp = http.get(f"{self.issuer}/.well-known/openid-configuration")
                    resp.raise_for_status()
                    meta = resp.json()
                except (httpx.HTTPError, ValueError) as exc:
                    raise SignInError(f"The identity provider could not be reached ({type(exc).__name__}). Try again in a moment.") from exc
                if str(meta.get("issuer") or "").rstrip("/") != self.issuer:
                    raise SignInError("The identity provider answers as a different issuer than the one configured (CAF_OIDC_ISSUER).")
                missing = [k for k in ("authorization_endpoint", "token_endpoint", "jwks_uri") if not meta.get(k)]
                if missing:
                    raise SignInError(f"The identity provider's configuration lacks {', '.join(missing)}.")
                plain = [k for k in ("authorization_endpoint", "token_endpoint", "jwks_uri") if not _secure(meta[k])]
                if plain:
                    raise SignInError(f"The identity provider's {', '.join(plain)} is not an https address.")
                self._meta = meta
            return self._meta

    def keys(self, kid: str | None = None) -> list[dict[str, Any]]:
        """The provider's signing keys. Fetched again (at most once a minute) when a token names a key not seen yet:
        providers rotate their keys."""
        with self._lock:
            fetched, keys = self._keys
        age = time.monotonic() - fetched
        known = bool(keys) and (not kid or any(k.get("kid") == kid for k in keys))
        if keys and ((known and age < KEYS_FRESH_S) or (not known and age < KEYS_RECHECK_S)):
            return keys   # current; or a key id not seen was already looked for within the last minute
        try:
            with _http() as http:
                resp = http.get(self.metadata()["jwks_uri"])
            resp.raise_for_status()
            keys = [k for k in (resp.json().get("keys") or []) if isinstance(k, dict)]
        except (httpx.HTTPError, ValueError) as exc:
            raise SignInError(f"The identity provider's keys could not be read ({type(exc).__name__}).") from exc
        with self._lock:
            self._keys = (time.monotonic(), keys)
        return keys

    # ---- the two legs of a sign-in
    def authorization_url(self, *, redirect_uri: str, state: str, nonce: str, challenge: str) -> str:
        query = {"response_type": "code", "client_id": self.client_id, "redirect_uri": redirect_uri, "scope": self.scopes, "state": state,
                 "nonce": nonce, "code_challenge": challenge, "code_challenge_method": "S256"}
        endpoint = self.metadata()["authorization_endpoint"]
        return endpoint + ("&" if "?" in endpoint else "?") + urlencode(query)

    def redeem(self, *, code: str, verifier: str, redirect_uri: str, nonce: str) -> dict[str, Any]:
        """Exchange the code for tokens and return what the ID token says about the person: {email, subject, name, issuer}."""
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri, "client_id": self.client_id, "code_verifier": verifier}
        auth = None
        if self.client_secret:
            methods = self.metadata().get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
            if "client_secret_basic" in methods:
                auth = (self.client_id, self.client_secret)
            else:
                form["client_secret"] = self.client_secret
        try:
            with _http() as http:
                resp = http.post(self.metadata()["token_endpoint"], data=form, auth=auth)
            body = resp.json() if resp.content else {}
        except (httpx.HTTPError, ValueError) as exc:
            raise SignInError(f"The identity provider did not complete the sign-in ({type(exc).__name__}).") from exc
        if resp.status_code >= 400 or not isinstance(body, dict) or not body.get("id_token"):
            reason = str((body or {}).get("error_description") or (body or {}).get("error") or f"HTTP {resp.status_code}")[:200] if isinstance(body, dict) else "no token"
            raise SignInError(f"The identity provider refused the sign-in: {reason}")
        try:
            claims = jose.verify_token(str(body["id_token"]), self.keys, issuer=self.issuer, audience=self.client_id, nonce=nonce)
        except jose.TokenError as exc:
            raise SignInError(f"The sign-in could not be verified: {exc}.") from exc
        if claims.get("email_verified") is False or claims.get("xms_edov") is False:   # xms_edov: Microsoft Entra ID's word for the same
            raise SignInError("The identity provider has not verified this e-mail address.")
        email = next((str(claims[c]).strip().lower() for c in self.email_claims if isinstance(claims.get(c), str) and "@" in claims[c]), "")
        if not email or not claims.get("sub"):
            raise SignInError("The identity provider did not say who signed in: its token carries no e-mail address. Add the `email` scope "
                              "(and, on Microsoft Entra ID, the optional `email` claim) to this application.")
        return {"email": email, "subject": str(claims["sub"]), "issuer": self.issuer, "name": str(claims.get("name") or "").strip()}


_PROVIDERS: dict[tuple[str, str, str], Provider] = {}
_LOCK = threading.Lock()


def provider_for(settings: Any) -> Provider:
    """The configured provider (not enabled when no issuer and client id are set). One per configuration, so what it
    learnt from the provider (endpoints, keys) is kept between sign-ins."""
    block = dict(((getattr(settings, "security", None) or {}).get("oidc")) or {})
    for key, env in (("issuer", "CAF_OIDC_ISSUER"), ("client_id", "CAF_OIDC_CLIENT_ID"), ("client_secret", "CAF_OIDC_CLIENT_SECRET"),
                     ("scopes", "CAF_OIDC_SCOPES"), ("name", "CAF_OIDC_NAME"), ("admins", "CAF_OIDC_ADMINS"), ("email_claim", "CAF_OIDC_EMAIL_CLAIM")):
        if os.environ.get(env):
            block[key] = os.environ[env]
    ident = (str(block.get("issuer") or ""), str(block.get("client_id") or ""), str(sorted((k, str(v)) for k, v in block.items())))
    with _LOCK:
        if ident not in _PROVIDERS:
            _PROVIDERS[ident] = Provider(block)
        return _PROVIDERS[ident]


def reset_providers() -> None:
    with _LOCK:
        _PROVIDERS.clear()

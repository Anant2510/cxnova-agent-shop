"""Sign-in routes, the people of an account, and the audit log.

    GET  /auth/config     is single sign-on set up here, and under what name
    GET  /auth/login      start a sign-in: redirects to the identity provider
    GET  /auth/callback   the provider's answer: a session is started and handed to the page that asked
    POST /auth/logout     end the session
    GET  /auth/me         who the caller is and what they may do

    /shop/admin/api/customers/{id}/users, /shop/admin/api/operators     people, managed by the operator
    /shop/me/users                                                       an account's people, managed by its owners
    /shop/admin/api/audit, /shop/me/audit                                who changed what
"""

from __future__ import annotations

import os
import re
from typing import Any
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from . import context as shop_context
from .identity import CAN, CUSTOMER_ROLES, OPERATOR_ROLES, ROLE_SAYS, role_can
from .oidc import SignInError, provider_for
from .service import ShopService
from .store import ShopError


class UserIn(BaseModel):
    email: str
    role: str = Field(description="owner | approver | member | viewer for a customer account; admin | viewer for the operator's staff")
    name: str = ""


class UserPatch(BaseModel):
    role: str | None = None
    status: str | None = Field(default=None, description="active | suspended")
    name: str | None = None


SIGNIN_COOKIE = "cxn_signin"   # ties a sign-in under way to the browser that started it; ten minutes, this path only
LOCAL_PAGE = re.compile(r"/[A-Za-z0-9][A-Za-z0-9/_.\-]{0,200}")


def _err(exc: ShopError) -> HTTPException:
    return HTTPException(exc.status, str(exc))


def register(app: FastAPI, settings: Any, shop: ShopService) -> None:
    people = shop.identity

    def root(request: Request) -> str:
        return (request.scope.get("root_path") or "").rstrip("/")

    def callback_url(request: Request) -> str:
        """Where the identity provider sends the person back. It has to be the address registered with the provider, so a
        server behind a proxy says its public address in CAF_PUBLIC_URL."""
        return (os.environ.get("CAF_PUBLIC_URL") or str(request.base_url)).rstrip("/") + "/auth/callback"

    def local_page(target: str) -> str:
        """A page of this layer to return to after signing in, never an address somewhere else: a plain path, or the portal."""
        target = str(target or "")
        return target if LOCAL_PAGE.fullmatch(target) else "/portal"

    def secure(request: Request) -> bool:
        return (os.environ.get("CAF_PUBLIC_URL") or str(request.base_url)).lower().startswith("https://")

    def back(request: Request, page: str, **fragment: str) -> RedirectResponse:
        """Send the person to a page of this layer with the outcome after the "#": a fragment never reaches a server or a
        log, and the page takes it out of the address at once."""
        return RedirectResponse(f"{root(request)}{page}#{urlencode(fragment)}", status_code=302,
                                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    def admin(request: Request) -> None:
        if getattr(request.state, "role", "local") not in ("admin", "local"):
            raise HTTPException(403, "This needs the operator: its token, or an operator's sign-in.")

    def owner(request: Request) -> dict[str, Any]:
        """The account whose people the caller manages: a signed-in owner of it (a key is not a person)."""
        customer, user = getattr(request.state, "customer", None), getattr(request.state, "user", None)
        if customer is None or user is None or not role_can(user["role"], "manage"):
            raise HTTPException(403, "The people of an account and its activity log are for the account's owners, signed in.")
        return customer

    # ---------------------------------------------------------------- signing in
    @app.get("/auth/config")
    def auth_config(request: Request) -> dict[str, Any]:
        """Whether people can sign in through an identity provider here (the pages show the button when they can)."""
        provider = provider_for(settings)
        return {"sso": provider.enabled, "name": provider.name if provider.enabled else None,
                "login": f"{root(request)}/auth/login" if provider.enabled else None}

    @app.get("/auth/login", include_in_schema=False)
    def auth_login(request: Request, next: str = Query("/portal")) -> RedirectResponse:
        provider = provider_for(settings)
        if not provider.enabled:
            raise HTTPException(404, "Single sign-on is not set up on this server (CAF_OIDC_ISSUER, CAF_OIDC_CLIENT_ID).")
        page = local_page(next)
        trip = people.new_state(page)
        try:
            url = provider.authorization_url(redirect_uri=callback_url(request), state=trip["state"], nonce=trip["nonce"], challenge=trip["challenge"])
        except SignInError as exc:   # the provider is unreachable or misconfigured: say so on the page they came from
            people.take_state(trip["state"])
            return back(request, page, signin_error=str(exc))
        go = RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})
        # the answer is accepted only in the browser that asked: a link to someone else's finished sign-in signs nobody in
        go.set_cookie(SIGNIN_COOKIE, trip["binding"], max_age=600, path=f"{root(request)}/auth", httponly=True, samesite="lax", secure=secure(request))
        return go

    @app.get("/auth/callback", include_in_schema=False)
    def auth_callback(request: Request, code: str = "", state: str = "", error: str = "", error_description: str = "") -> RedirectResponse:
        def done(response: RedirectResponse) -> RedirectResponse:
            response.delete_cookie(SIGNIN_COOKIE, path=f"{root(request)}/auth")
            return response

        trip = people.take_state(state, request.cookies.get(SIGNIN_COOKIE)) if state else None
        if trip is None:
            return done(back(request, "/portal", signin_error="This sign-in has expired or was already used. Start again."))
        page = local_page(trip["next"])
        if not trip["bound"]:
            return done(back(request, page, signin_error="This sign-in was started in another browser or another tab. Start again here."))
        if error or not code:
            return done(back(request, page, signin_error=f"The identity provider did not sign you in: {(error_description or error or 'no answer')[:200]}"))
        ip = (request.client.host if request.client else "") or ""
        try:
            who = provider_for(settings).redeem(code=code, verifier=trip["verifier"], redirect_uri=callback_url(request), nonce=trip["nonce"])
            user = people.signed_in(email=who["email"], issuer=who["issuer"], subject=who["subject"], name=who["name"],
                                    admins=provider_for(settings).admins)
        except (SignInError, ShopError) as exc:
            return done(back(request, page, signin_error=str(exc)))
        token = people.start_session(user, ip=ip, agent=request.headers.get("user-agent", ""))
        people.record("signin.ok", target=user["email"], customer_id=user["customer_id"] or "", actor=f"user:{user['email']}", ip=ip)
        return done(back(request, page, session=token, account="customer" if user["customer_id"] else "operator"))

    @app.post("/auth/logout")
    def auth_logout(request: Request) -> dict[str, Any]:
        """End the caller's session (the token it was sent with stops working at once)."""
        auth = request.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else request.headers.get("x-api-key", "")
        ended = people.end_session(token) if people.looks_like_session(token) else False
        if ended:
            people.record("signout", target=(getattr(request.state, "user", None) or {}).get("email", ""),
                          customer_id=(getattr(request.state, "customer", None) or {}).get("id", ""))
        return {"signed_out": ended}

    @app.get("/auth/me")
    def auth_me(request: Request) -> dict[str, Any]:
        """Who the caller is: a person (with their role), a customer's key, the operator's token, or a local caller; and
        what that lets them do."""
        role = getattr(request.state, "role", "local")
        customer, user = getattr(request.state, "customer", None), getattr(request.state, "user", None)
        kind = "person" if user else "key" if customer else "operator_token" if role == "admin" else role
        can = list(CAN.get(user["role"], ())) if user else ["view", "run", "approve"] if customer else list(CAN["admin"]) if role in ("admin", "local") else []
        provider = provider_for(settings)
        return {"kind": kind, "operator": role in ("admin", "local"), "can": can,
                "customer": {"id": customer["id"], "name": customer["name"]} if customer else None,
                "user": {k: user[k] for k in ("id", "email", "name", "role", "last_login_at")} if user else None,
                "actor": shop_context.actor(), "sso": {"enabled": provider.enabled, "name": provider.name if provider.enabled else None}}

    # ---------------------------------------------------------------- people: the operator's view
    def roles() -> dict[str, Any]:
        return {"customer": [{"role": r, "can": list(CAN[r]), "says": ROLE_SAYS["customer"][r]} for r in CUSTOMER_ROLES],
                "operator": [{"role": r, "can": list(CAN[r]), "says": ROLE_SAYS["operator"][r]} for r in OPERATOR_ROLES]}

    @app.get("/shop/admin/api/customers/{customer_id}/users")
    def admin_users(request: Request, customer_id: str) -> dict[str, Any]:
        admin(request)
        try:
            shop.store.get_customer(customer_id)
        except ShopError as exc:
            raise _err(exc) from exc
        return {"users": [people.shown(u) for u in people.users(customer_id)], "roles": roles()["customer"], "sso": provider_for(settings).enabled}

    @app.post("/shop/admin/api/customers/{customer_id}/users", status_code=201)
    def admin_add_user(request: Request, customer_id: str, body: UserIn) -> dict[str, Any]:
        """Let a person into a customer's account. They sign in through the identity provider with this e-mail."""
        admin(request)
        try:
            return people.shown(people.add_user(body.email, role=body.role, customer_id=customer_id, name=body.name))
        except ShopError as exc:
            raise _err(exc) from exc

    @app.patch("/shop/admin/api/customers/{customer_id}/users/{user_id}")
    def admin_patch_user(request: Request, customer_id: str, user_id: str, body: UserPatch) -> dict[str, Any]:
        admin(request)
        try:
            return people.shown(people.update_user(user_id, role=body.role, status=body.status, name=body.name, within=customer_id))
        except ShopError as exc:
            raise _err(exc) from exc

    @app.delete("/shop/admin/api/customers/{customer_id}/users/{user_id}")
    def admin_remove_user(request: Request, customer_id: str, user_id: str) -> dict[str, Any]:
        admin(request)
        try:
            people.remove_user(user_id, within=customer_id)
        except ShopError as exc:
            raise _err(exc) from exc
        return {"removed": user_id}

    @app.get("/shop/admin/api/operators")
    def admin_operators(request: Request) -> dict[str, Any]:
        """The operator's own staff who sign in (the operator token stays the way in when nobody can)."""
        admin(request)
        provider = provider_for(settings)
        return {"users": [people.shown(u) for u in people.users(None)], "roles": roles()["operator"], "sso": provider.enabled, "named_admins": list(provider.admins)}

    @app.post("/shop/admin/api/operators", status_code=201)
    def admin_add_operator(request: Request, body: UserIn) -> dict[str, Any]:
        admin(request)
        try:
            return people.shown(people.add_user(body.email, role=body.role, name=body.name))
        except ShopError as exc:
            raise _err(exc) from exc

    @app.patch("/shop/admin/api/operators/{user_id}")
    def admin_patch_operator(request: Request, user_id: str, body: UserPatch) -> dict[str, Any]:
        admin(request)
        try:
            return people.shown(people.update_user(user_id, role=body.role, status=body.status, name=body.name, within=""))
        except ShopError as exc:
            raise _err(exc) from exc

    @app.delete("/shop/admin/api/operators/{user_id}")
    def admin_remove_operator(request: Request, user_id: str) -> dict[str, Any]:
        admin(request)
        try:
            if (getattr(request.state, "user", None) or {}).get("id") == user_id:
                raise ShopError("You cannot remove yourself: another admin, or the operator token, can.", 409)
            people.remove_user(user_id, within="")
        except ShopError as exc:
            raise _err(exc) from exc
        return {"removed": user_id}

    # ---------------------------------------------------------------- people: an account's owners manage their own
    @app.get("/shop/me/users")
    def my_users(request: Request) -> dict[str, Any]:
        customer = owner(request)
        return {"users": [people.shown(u) for u in people.users(customer["id"])], "roles": roles()["customer"], "sso": provider_for(settings).enabled}

    @app.post("/shop/me/users", status_code=201)
    def my_add_user(request: Request, body: UserIn) -> dict[str, Any]:
        customer = owner(request)
        try:
            return people.shown(people.add_user(body.email, role=body.role, customer_id=customer["id"], name=body.name))
        except ShopError as exc:
            raise _err(exc) from exc

    @app.patch("/shop/me/users/{user_id}")
    def my_patch_user(request: Request, user_id: str, body: UserPatch) -> dict[str, Any]:
        customer = owner(request)
        try:
            return people.shown(people.update_user(user_id, role=body.role, status=body.status, name=body.name, within=customer["id"], keep_an_owner=True))
        except ShopError as exc:
            raise _err(exc) from exc

    @app.delete("/shop/me/users/{user_id}")
    def my_remove_user(request: Request, user_id: str) -> dict[str, Any]:
        customer = owner(request)
        try:
            people.remove_user(user_id, within=customer["id"], keep_an_owner=True)
        except ShopError as exc:
            raise _err(exc) from exc
        return {"removed": user_id}

    # ---------------------------------------------------------------- the audit log
    @app.get("/shop/admin/api/audit")
    def admin_audit(request: Request, customer: str | None = None, action: str | None = Query(None, description="starts with, e.g. policy, user, key, approval"),
                    actor: str | None = Query(None, description="starts with, e.g. user:rina@"), since: str | None = Query(None, description="ISO date or time"),
                    limit: int = Query(200, ge=1, le=1000), before: int | None = Query(None, description="page back from this entry id")) -> dict[str, Any]:
        """Who changed what, newest first: accounts, keys, subscriptions, policies, connected systems, people, flows,
        sign-ins and every decision on a held action."""
        admin(request)
        return {"entries": people.audit(customer_id=customer, action=action, actor=actor, since=since, limit=limit, before=before)}

    @app.get("/shop/admin/api/audit/verify")
    def admin_audit_verify(request: Request) -> dict[str, Any]:
        """Check the log's chain: every entry carries the hash of the one before it, so a changed or removed entry shows."""
        admin(request)
        return people.verify()

    @app.get("/shop/me/audit")
    def my_audit(request: Request, action: str | None = None, limit: int = Query(200, ge=1, le=1000), before: int | None = None) -> dict[str, Any]:
        """What was changed on your account and decided on its runs, and by whom."""
        customer = owner(request)
        return {"entries": [{k: e[k] for k in ("id", "ts", "actor", "action", "target", "detail")}
                            for e in people.audit(customer_id=customer["id"], action=action, limit=limit, before=before)]}

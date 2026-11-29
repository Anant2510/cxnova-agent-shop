"""Shop routes on the API service: the storefront, the customer's account and the operator's admin API.

    Public      GET  /shop, /shop/agents/{id}, /shop/flows/{id}, /shop/account, /shop/admin   the pages
                GET  /shop/catalog, /shop/catalog/{agent_id}, /shop/catalog/flows/{flow_id}    listings with indicative prices
                POST /shop/requests                                                            an access request from the storefront
    Customer    GET  /shop/me, /shop/me/usage                                                  (bearer: the customer's key)
    Admin       /shop/admin/api/...  customers, keys, subscriptions, policy, check, usage, requests, flows (the flow builder)
                                                                                               (bearer: CAF_API_TOKEN, or local)
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from ..branding import PRODUCT
from .service import ShopService
from .store import RUN_MODES, ShopError

WEB = Path(__file__).parent / "web"


class CustomerIn(BaseModel):
    id: str
    name: str
    run_mode: str = "coforge_cloud"
    contact: str = ""
    notes: str = ""


class CustomerPatch(BaseModel):
    name: str | None = None
    run_mode: str | None = None
    status: str | None = None
    contact: str | None = None
    notes: str | None = None


class KeyIn(BaseModel):
    label: str = ""


class SubscriptionItem(BaseModel):
    kind: str = Field(description="agent | flow | all")
    item_id: str = "*"
    ends_at: str | None = Field(default=None, description="YYYY-MM-DD, empty = open-ended")


class FlowIn(BaseModel):
    id: str
    name: str
    description: str = ""
    inputs: list[dict[str, Any]] = Field(default_factory=list, description="[{name, description, required, example}]")
    steps: list[dict[str, Any]] = Field(description="[{id, agent, purpose, inputs, needs}] in dependency order")
    triggers: list[str] = Field(default_factory=list)
    price: dict[str, Any] | None = None
    layout: dict[str, dict[str, float]] = Field(default_factory=dict, description="the designer's canvas: {step id: {x, y}}")
    status: str | None = Field(default=None, description="draft | published; unchanged when omitted")


class CloneIn(BaseModel):
    new_id: str
    name: str | None = None


class SystemIn(BaseModel):
    connection: dict[str, Any] | None = Field(default=None, description="The customer's own system for this kind: {provider, and that "
                                              "provider's settings}. A credential given as *** keeps the one stored. Omit to leave "
                                              "the connection as it is.")
    access: str | None = Field(default=None, description="What the agents may do with this kind of system: none | read | read_write")


class WorkspaceIn(BaseModel):
    text: str = Field(description="The workspace as YAML or JSON: the organisation, its sites, platforms and standards, and under `skills` "
                                  "its own versions of this layer's skills", max_length=200_000)


class FlowTestIn(BaseModel):
    inputs: dict[str, Any] = Field(default_factory=dict, description="Overrides for the sample inputs")
    customer_id: str | None = Field(default=None, description="Run on this customer's model instead of the shop's")
    wait_s: float | None = Field(default=None, ge=0, le=3600, description="Seconds to wait before answering with the run so far "
                                 "(default orchestrator.run_wait_s); follow a run still going with GET /runs/{run_id}")


class RequestIn(BaseModel):
    name: str
    email: str
    company: str = ""
    items: list[str] = Field(default_factory=list)
    run_mode: str = ""
    message: str = ""


class TriggerIn(BaseModel):
    kind: str = Field(description="schedule or webhook")
    name: str
    flow: str | None = Field(default=None, description="The flow to run (or `agent`)")
    agent: str | None = None
    goal: str = ""
    inputs: dict[str, Any] = Field(default_factory=dict)
    cron: str = Field(default="", description="For a schedule: minute hour day-of-month month day-of-week, e.g. '0 8 * * 1-5'")
    timezone: str = "UTC"


class TriggerPatch(BaseModel):
    status: str = Field(description="active or paused")


def _err(exc: ShopError) -> HTTPException:
    return HTTPException(exc.status, str(exc))


def role_of(request: Request) -> str:
    return getattr(request.state, "role", "local")


def customer_of(request: Request) -> dict[str, Any] | None:
    return getattr(request.state, "customer", None)


def require_admin(request: Request, *, change: bool = False) -> None:
    """The operator: its token, one of its staff signed in, or a local caller. `change`: for something that changes or
    spends even though it is asked for with a GET, so one of the staff who only views is turned away too (every other
    change of theirs is refused before it gets here)."""
    if role_of(request) not in ("admin", "local"):
        raise HTTPException(403, "This needs the operator: its token (CAF_API_TOKEN) or an operator's sign-in, not a customer's key or person.")
    user = getattr(request.state, "user", None)
    if change and user is not None and "operate" not in (user.get("can") or ()):
        raise HTTPException(403, "Your role sees everything and changes nothing. An operator admin can change it.")


def require_customer(request: Request) -> dict[str, Any]:
    c = customer_of(request)
    if c is None:
        raise HTTPException(401, "Send your customer key as 'Authorization: Bearer <key>'.")
    return c


def register(app: FastAPI, settings: Any, shop: ShopService, orchestrator: Any = None) -> None:
    def page(request: Request, name: str) -> HTMLResponse:
        base = (request.scope.get("root_path") or "").rstrip("/")  # behind a reverse-proxy prefix the links keep working
        html = (WEB / name).read_text(encoding="utf-8")
        html = html.replace("{{PRODUCT}}", PRODUCT.name).replace("{{COMPANY}}", PRODUCT.company).replace("{{BASE}}", base)
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

    # ---------------------------------------------------------------- pages and static files
    @app.get("/shop", response_class=HTMLResponse, include_in_schema=False)
    def storefront(request: Request) -> HTMLResponse:
        return page(request, "shop.html")

    @app.get("/shop/agents/{agent_id}", response_class=HTMLResponse, include_in_schema=False)
    def listing_page(request: Request, agent_id: str) -> HTMLResponse:
        return page(request, "agent.html")

    @app.get("/shop/flows/{flow_id}", response_class=HTMLResponse, include_in_schema=False)
    def flow_page(request: Request, flow_id: str) -> HTMLResponse:
        return page(request, "flow.html")

    @app.get("/shop/account", response_class=HTMLResponse, include_in_schema=False)
    def account_page(request: Request) -> HTMLResponse:
        return page(request, "account.html")

    @app.get("/shop/admin", response_class=HTMLResponse, include_in_schema=False)
    def admin_page(request: Request) -> HTMLResponse:
        return page(request, "admin.html")

    @app.get("/admin", include_in_schema=False)
    def admin_redirect(request: Request) -> RedirectResponse:
        """The address people guess for the admin console lands on it."""
        return RedirectResponse(f"{(request.scope.get('root_path') or '').rstrip('/')}/shop/admin")

    @app.get("/shop/designer", response_class=HTMLResponse, include_in_schema=False)
    def designer_page(request: Request) -> HTMLResponse:
        """The orchestration designer: agents on a canvas, connections between them, check, test, publish (operator)."""
        return page(request, "designer.html")

    @app.get("/portal", response_class=HTMLResponse, include_in_schema=False)
    def portal_page(request: Request) -> HTMLResponse:
        """The portal: overview, launch, runs (live, step by step), approvals, agents, flows, health and customers in one place."""
        return page(request, "portal.html")

    @app.get("/shop/runs", response_class=HTMLResponse, include_in_schema=False)
    def runs_page(request: Request) -> HTMLResponse:
        """Earlier address of the run viewer: the portal's Runs view (it understands the old #run=<id>&step=<id> links)."""
        return page(request, "portal.html")

    @app.get("/shop/static/{name}", include_in_schema=False)
    def static_file(name: str) -> FileResponse:
        target = (WEB / name).resolve()
        if not target.is_relative_to(WEB.resolve()) or not target.is_file() or target.suffix not in (".css", ".js", ".svg", ".png"):
            raise HTTPException(404, "not found")
        return FileResponse(target, headers={"Cache-Control": "no-cache"})

    # ---------------------------------------------------------------- public catalog
    @app.get("/shop/catalog")
    def shop_catalog() -> dict[str, Any]:
        """Every agent and published flow with its indicative price (public)."""
        from ..packs import list_packs

        return {**shop.listings(), "product": PRODUCT.as_dict(), "packs": list_packs()}

    @app.get("/shop/catalog/flows/{flow_id}")
    def shop_flow_listing(flow_id: str) -> dict[str, Any]:
        """A published flow: steps, stages, inputs, the agents it drives and its indicative price (public)."""
        flow = shop.flow(flow_id)
        if flow is None or not flow.published:
            raise HTTPException(404, f"unknown flow '{flow_id}'")
        listing = shop.flow_listing(flow)
        names = {a["id"]: a for a in shop.listings()["agents"]}
        listing["agent_cards"] = [names[a] for a in listing["agents"] if a in names]
        return listing

    @app.get("/shop/catalog/{agent_id}")
    def shop_listing(agent_id: str) -> dict[str, Any]:
        try:
            return shop.listing(agent_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/shop/requests", status_code=201)
    def access_request(req: RequestIn) -> dict[str, Any]:
        """An access request from the storefront; the operator sees it in the admin console."""
        try:
            rec = shop.store.add_request(name=req.name, email=req.email, company=req.company, items=req.items,
                                         run_mode=req.run_mode, message=req.message)
        except ShopError as exc:
            raise _err(exc) from exc
        return {"id": rec["id"], "status": rec["status"], "message": "Thanks. We will be in touch with your access details."}

    # ---------------------------------------------------------------- the customer's account
    @app.get("/shop/me")
    def me(request: Request) -> dict[str, Any]:
        """Your subscriptions, entitled agents, policy, usage this month and how to connect."""
        c = require_customer(request)
        return shop.account_view(c, str(request.base_url).rstrip("/"))

    @app.get("/shop/me/usage")
    def my_usage(request: Request, month: str | None = Query(None, pattern=r"^\d{4}-\d{2}$")) -> dict[str, Any]:
        c = require_customer(request)
        return {**shop.store.usage_summary(c["id"], month), "budget": shop.budget_view(c)}

    # ---------------------------------------------------------------- the caller's workspace, and the skills
    def workspace_owner(request: Request, *, change: bool = False) -> str:
        """Whose workspace this request is about: the account's, for its key or one of its people; the operator's own for
        the operator. Changing it takes the key, an owner of the account signed in, or an operator who can change things."""
        from ..packs import workspace
        from .identity import role_can

        c = customer_of(request)
        if c is None:
            require_admin(request, change=change)
            return workspace.OPERATOR
        user = getattr(request.state, "user", None)
        if change and user is not None and not role_can(user["role"], "manage"):
            raise HTTPException(403, "An account's workspace is changed by one of its owners, or with its key.")
        return c["id"]

    def workspace_view(owner: str) -> dict[str, Any]:
        import yaml

        from .. import skills_export
        from ..packs import workspace

        account = None if owner == workspace.OPERATOR else owner
        facts = workspace.load(owner, shop.settings)
        dump = lambda value: yaml.safe_dump(value, sort_keys=False, allow_unicode=True, width=110)  # noqa: E731
        return {"owner": owner, "saved": bool(facts), "workspace": facts, "yaml": dump(facts) if facts else "", "template": dump(workspace.TEMPLATE),
                "skills": [{k: s[k] for k in ("name", "slug", "title", "description", "whose", "lines")} for s in skills_export.skills_for(shop.settings, account)]}

    def workspace_save(owner: str, text: str) -> dict[str, Any]:
        from ..packs import workspace

        try:
            facts = workspace.save(owner, text, shop.settings)
        except ValueError as exc:   # said in words: what in it is not a workspace, or which skill has another shape
            raise HTTPException(422, str(exc)) from exc
        shop.identity.record("workspace.saved", target=owner, customer_id="" if owner == workspace.OPERATOR else owner, detail={"parts": sorted(facts)})
        return workspace_view(owner)

    def workspace_clear(owner: str) -> dict[str, Any]:
        from ..packs import workspace

        if workspace.clear(owner, shop.settings):
            shop.identity.record("workspace.cleared", target=owner, customer_id="" if owner == workspace.OPERATOR else owner)
        return workspace_view(owner)

    @app.get("/shop/workspace")
    def my_workspace(request: Request) -> dict[str, Any]:
        """Your workspace (your organisation's estate and your own versions of this layer's skills), the template to start
        from, and every skill with whose version your agents read: yours, this layer's, or the demo company's."""
        return workspace_view(workspace_owner(request))

    @app.put("/shop/workspace")
    def save_my_workspace(request: Request, body: WorkspaceIn) -> dict[str, Any]:
        """Save your workspace from YAML or JSON. It replaces the one saved before; your next run reads it."""
        return workspace_save(workspace_owner(request, change=True), body.text)

    @app.delete("/shop/workspace")
    def clear_my_workspace(request: Request) -> dict[str, Any]:
        return workspace_clear(workspace_owner(request, change=True))

    @app.get("/shop/skills/export.zip")
    def skills_archive(request: Request, account: str | None = Query(None, description="The operator's: export as this account reads them"),
                       only: str | None = Query(None, description="comma-separated skill names")) -> Response:
        """The skills in the Agent Skills format (agentskills.io), one folder per skill, as a zip: your own versions laid over
        this layer's. Any agent that reads that format can work by the same rules."""
        from .. import skills_export
        from ..packs import workspace

        owner = workspace_owner(request)
        if owner == workspace.OPERATOR:
            who = account or None
            if who:
                try:
                    shop.store.get_customer(who)
                except ShopError as exc:
                    raise _err(exc) from exc
        else:
            who = owner
        try:
            data = skills_export.archive(shop.settings, who, only.split(",") if only else None)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return Response(data, media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="skills-{who or "layer"}.zip"'})

    @app.get("/shop/admin/api/customers/{customer_id}/workspace")
    def admin_workspace(request: Request, customer_id: str) -> dict[str, Any]:
        require_admin(request)
        try:
            shop.store.get_customer(customer_id)
        except ShopError as exc:
            raise _err(exc) from exc
        return workspace_view(customer_id)

    @app.put("/shop/admin/api/customers/{customer_id}/workspace")
    def admin_save_workspace(request: Request, customer_id: str, body: WorkspaceIn) -> dict[str, Any]:
        require_admin(request)
        try:
            shop.store.get_customer(customer_id)
        except ShopError as exc:
            raise _err(exc) from exc
        return workspace_save(customer_id, body.text)

    @app.delete("/shop/admin/api/customers/{customer_id}/workspace")
    def admin_clear_workspace(request: Request, customer_id: str) -> dict[str, Any]:
        require_admin(request)
        try:
            shop.store.get_customer(customer_id)
        except ShopError as exc:
            raise _err(exc) from exc
        return workspace_clear(customer_id)

    # ---------------------------------------------------------------- admin
    @app.get("/shop/admin/api/overview")
    def admin_overview(request: Request) -> dict[str, Any]:
        require_admin(request)
        customers = shop.store.list_customers()
        return {"product": PRODUCT.as_dict(), "customers": len(customers),
                "active": sum(1 for c in customers if c["status"] == "active"),
                "requests_new": len(shop.store.list_requests("new")), "usage": shop.store.usage_summary(),
                "alerts": shop.store.alerts(limit=20), "currency": shop.currency,
                "run_modes": RUN_MODES, "provider": shop.settings.llm.resolved_provider()}

    @app.get("/shop/admin/api/customers")
    def admin_customers(request: Request) -> list[dict[str, Any]]:
        require_admin(request)
        out = []
        for c in shop.store.list_customers():
            out.append({**c, "policy": shop.policy_of(c).redacted(), "subscriptions": shop.store.list_subscriptions(c["id"]),
                        "entitled_agents": sorted(shop.entitled_agents(c)), "entitled_flows": shop.entitled_flows(c),
                        "keys": shop.store.list_keys(c["id"]), "warning": shop.model_warning(c)})
        return out

    @app.post("/shop/admin/api/demo")
    def admin_demo_customers(request: Request, rotate_keys: bool = Query(False)) -> dict[str, Any]:
        """Create (or reset to their demo state) the two demo customers: Harbor Bank, whose analysts use the IntelliSight agents as MCP
        tools from their assistant, and Xperion Airways, whose own orchestrator delegates VoyagerAI journeys over A2A. The answer carries
        each one's story, what it rents, how it connects and, when a key was issued by this call, the key: it is shown once."""
        from .demo import seed_demo

        require_admin(request)
        try:
            return seed_demo(shop, base_url=str(request.base_url).rstrip("/"), rotate_keys=rotate_keys)
        except ShopError as exc:
            raise _err(exc) from exc

    @app.get("/shop/admin/api/demo")
    def admin_demo_state(request: Request) -> dict[str, Any]:
        """Which demo customers exist (no change)."""
        from .demo import DEMO_CUSTOMERS, DOORS

        require_admin(request)
        have = {c["id"] for c in shop.store.list_customers()}
        return {"customers": [{"id": d["id"], "name": d["name"], "door": d["door"], "exists": d["id"] in have} for d in DEMO_CUSTOMERS], "doors": DOORS}

    @app.post("/shop/admin/api/customers", status_code=201)
    def admin_add_customer(request: Request, body: CustomerIn) -> dict[str, Any]:
        """Create a customer. Run mode 2 is not chosen here: it follows from a policy that names the customer's model (PUT .../policy)."""
        require_admin(request)
        try:
            shop.check_run_mode(body.run_mode, None)
            return shop.store.add_customer(body.id, body.name, run_mode=body.run_mode, contact=body.contact, notes=body.notes)
        except ShopError as exc:
            raise _err(exc) from exc

    @app.get("/shop/admin/api/customers/{customer_id}")
    def admin_customer(request: Request, customer_id: str) -> dict[str, Any]:
        require_admin(request)
        try:
            c = shop.store.get_customer(customer_id)
        except ShopError as exc:
            raise _err(exc) from exc
        return {**c, "policy": shop.policy_of(c).redacted(), "subscriptions": shop.store.list_subscriptions(customer_id),
                "entitled_agents": sorted(shop.entitled_agents(c)), "entitled_playbooks": shop.entitled_flows(c),
                "entitled_flows": shop.entitled_flows(c), "warning": shop.model_warning(c),
                "keys": shop.store.list_keys(customer_id), "usage": shop.store.usage_summary(customer_id), "budget": shop.budget_view(c),
                "retention": shop.retention(customer_id),
                "triggers": [with_address(request, t) for t in shop.triggers.list(customer_id)],
                "notifications": shop.store.notifications(customer_id, 20),
                "recent": shop.store.recent_usage(customer_id, 30), "connection": shop.connection_info(c, str(request.base_url).rstrip("/")),
                "systems": shop.systems_view(c)}

    @app.patch("/shop/admin/api/customers/{customer_id}")
    def admin_patch_customer(request: Request, customer_id: str, body: CustomerPatch) -> dict[str, Any]:
        """Change name, status, contact, notes; a run mode the policy contradicts is refused (409) with what to do instead."""
        require_admin(request)
        fields = {k: v for k, v in body.model_dump().items() if v is not None}
        try:
            run_mode = fields.pop("run_mode", None)
            c = shop.store.update_customer(customer_id, **fields) if fields else shop.store.get_customer(customer_id)
            if run_mode is not None:
                c = shop.set_run_mode(customer_id, run_mode)
            return {**c, "warning": shop.model_warning(c)}
        except ShopError as exc:
            raise _err(exc) from exc

    @app.post("/shop/admin/api/customers/{customer_id}/keys", status_code=201)
    def admin_issue_key(request: Request, customer_id: str, body: KeyIn = Body(default_factory=KeyIn)) -> dict[str, Any]:
        """Issue a key. The full key is in this answer only; afterwards only its prefix is known."""
        require_admin(request)
        try:
            full, rec = shop.store.issue_key(customer_id, body.label)
        except ShopError as exc:
            raise _err(exc) from exc
        return {**rec, "key": full}

    @app.delete("/shop/admin/api/customers/{customer_id}/keys/{key_id}")
    def admin_revoke_key(request: Request, customer_id: str, key_id: str) -> dict[str, Any]:
        require_admin(request)
        try:
            shop.store.revoke_key(customer_id, key_id)
        except ShopError as exc:
            raise _err(exc) from exc
        return {"revoked": key_id}

    # ---------------------------------------------------------------- triggers and what was told
    def with_address(request: Request, trigger: dict[str, Any]) -> dict[str, Any]:
        from ..notify import public_url
        from .triggers import hook_path

        base = public_url() if os.environ.get("CAF_PUBLIC_URL") else str(request.base_url).rstrip("/")
        return {**trigger, **({"url": base + hook_path(trigger["id"])} if trigger["kind"] == "webhook" else {})}

    @app.get("/shop/admin/api/customers/{customer_id}/triggers")
    def admin_triggers(request: Request, customer_id: str) -> list[dict[str, Any]]:
        require_admin(request)
        return [with_address(request, t) for t in shop.triggers.list(customer_id)]

    @app.post("/shop/admin/api/customers/{customer_id}/triggers", status_code=201)
    def admin_add_trigger(request: Request, customer_id: str, body: TriggerIn) -> dict[str, Any]:
        """A schedule or a webhook that starts a flow or an agent for this account. A webhook's secret is in this answer
        only."""
        require_admin(request, change=True)
        if bool(body.flow) == bool(body.agent):
            raise HTTPException(400, "name what the trigger starts: a flow or an agent, one of them")
        try:
            made = shop.triggers.add(customer_id, kind=body.kind, name=body.name, target_kind="flow" if body.flow else "agent",
                                     target_id=body.flow or body.agent or "", goal=body.goal, inputs=body.inputs, cron=body.cron, tz=body.timezone)
        except ShopError as exc:
            raise _err(exc) from exc
        return with_address(request, made)

    @app.patch("/shop/admin/api/customers/{customer_id}/triggers/{trigger_id}")
    def admin_set_trigger(request: Request, customer_id: str, trigger_id: str, body: TriggerPatch) -> dict[str, Any]:
        require_admin(request, change=True)
        try:
            return with_address(request, shop.triggers.set_status(trigger_id, body.status, customer_id))
        except ShopError as exc:
            raise _err(exc) from exc

    @app.delete("/shop/admin/api/customers/{customer_id}/triggers/{trigger_id}")
    def admin_delete_trigger(request: Request, customer_id: str, trigger_id: str) -> dict[str, Any]:
        require_admin(request, change=True)
        try:
            shop.triggers.delete(trigger_id, customer_id)
        except ShopError as exc:
            raise _err(exc) from exc
        return {"removed": trigger_id}

    @app.post("/shop/admin/api/customers/{customer_id}/notify/test")
    def admin_notify_test(request: Request, customer_id: str) -> dict[str, Any]:
        """Send a test message to every channel the account's policy names, and say what became of each."""
        require_admin(request, change=True)
        try:
            c = shop.store.get_customer(customer_id)
        except ShopError as exc:
            raise _err(exc) from exc
        started = shop.notifier.tell("test", c, {}, wait=True)
        told = {n["id"]: n for n in shop.store.notifications(customer_id, 20)}
        return {"deliveries": [{**d, "status": told.get(d["id"], {}).get("status"), "error": told.get(d["id"], {}).get("error")} for d in started]}

    @app.put("/shop/admin/api/customers/{customer_id}/subscriptions")
    def admin_subscriptions(request: Request, customer_id: str, items: list[SubscriptionItem]) -> dict[str, Any]:
        require_admin(request)
        try:
            subs = shop.store.set_subscriptions(customer_id, [i.model_dump() for i in items])
        except ShopError as exc:
            raise _err(exc) from exc
        c = shop.store.get_customer(customer_id)
        return {"subscriptions": subs, "entitled_agents": sorted(shop.entitled_agents(c)), "entitled_playbooks": shop.entitled_flows(c),
                "entitled_flows": shop.entitled_flows(c)}

    @app.put("/shop/admin/api/customers/{customer_id}/policy")
    def admin_policy(request: Request, customer_id: str, policy: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Replace the customer's policy (see config/policies/example-customer.yaml). An inline api_key is encrypted."""
        require_admin(request)
        try:
            c = shop.set_policy(customer_id, policy)
        except ShopError as exc:
            raise _err(exc) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(400, f"policy rejected: {exc}") from exc
        return {"customer": c["id"], "run_mode": c["run_mode"], "policy": shop.policy_of(c).redacted()}

    @app.get("/shop/admin/api/customers/{customer_id}/systems")
    def admin_systems(request: Request, customer_id: str) -> list[dict[str, Any]]:
        """Every kind of system an agent can reach, as it stands for this customer: what serves it in their runs (their own
        connection, this layer's service, demo data, nothing), what the agents may do with it, and what can be connected.
        Credentials are never in the answer."""
        require_admin(request)
        try:
            return shop.systems_view(shop.store.get_customer(customer_id))
        except ShopError as exc:
            raise _err(exc) from exc

    @app.put("/shop/admin/api/customers/{customer_id}/systems/{kind}")
    def admin_set_system(request: Request, customer_id: str, kind: str, body: SystemIn) -> dict[str, Any]:
        """Connect one of the customer's own systems, and/or set what the agents may do with that kind. Credentials are
        stored encrypted (CAF_SECRET_KEY), or named as `<setting>_env`: an environment variable on this server whose name
        starts with the customer's id."""
        require_admin(request)
        try:
            return shop.set_system(customer_id, kind, connection=body.connection, access=body.access)
        except ShopError as exc:
            raise _err(exc) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(400, f"not saved: {exc}") from exc

    @app.delete("/shop/admin/api/customers/{customer_id}/systems/{kind}")
    def admin_disconnect_system(request: Request, customer_id: str, kind: str) -> dict[str, Any]:
        """Disconnect the customer's own system for this kind and delete its stored credentials. Their runs go back to
        what this layer offers for the kind."""
        require_admin(request)
        try:
            return shop.set_system(customer_id, kind, disconnect=True)
        except ShopError as exc:
            raise _err(exc) from exc

    @app.post("/shop/admin/api/customers/{customer_id}/check")
    def admin_check(request: Request, customer_id: str, only: str | None = Query(None, description="comma-separated agent ids"),
                    tier: str | None = Query(None, description="force one tier, e.g. fast")) -> dict[str, Any]:
        """Run the subscribed agents' self-tests on this customer's model and keep the result on the customer."""
        require_admin(request)
        try:
            c = shop.store.get_customer(customer_id)
            return shop.check_agents(c, [a.strip() for a in only.split(",") if a.strip()] if only else None, tier=tier)
        except ShopError as exc:
            raise _err(exc) from exc

    @app.get("/shop/admin/api/governance")
    def admin_governance(request: Request, account: str | None = None, since: str | None = Query(None, description="YYYY-MM-DD; default: 30 days back"),
                         until: str | None = Query(None, description="YYYY-MM-DD; default: now"),
                         format: str = Query("json", pattern="^(json|markdown)$")) -> Any:
        """The governance report (caf.governance): the agents as an inventory of AI systems, how this installation is set,
        and what happened in the period, for one account or for all. Read from records and settings; no model is called."""
        require_admin(request)
        from .. import governance

        try:
            doc = governance.report(shop.settings, since=since, until=until, account=account)
        except ShopError as exc:
            raise _err(exc) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return Response(governance.render(doc), media_type="text/markdown; charset=utf-8") if format == "markdown" else doc

    @app.get("/shop/admin/api/usage")
    def admin_usage(request: Request, customer: str | None = None, month: str | None = Query(None, pattern=r"^\d{4}-\d{2}$")) -> dict[str, Any]:
        require_admin(request)
        return shop.store.usage_summary(customer, month)

    @app.get("/shop/admin/api/requests")
    def admin_requests(request: Request, status: str | None = None) -> list[dict[str, Any]]:
        require_admin(request)
        return shop.store.list_requests(status)

    @app.patch("/shop/admin/api/requests/{request_id}")
    def admin_request_status(request: Request, request_id: int, status: str = Body(..., embed=True)) -> dict[str, Any]:
        require_admin(request)
        try:
            shop.store.set_request_status(request_id, status)
        except ShopError as exc:
            raise _err(exc) from exc
        return {"id": request_id, "status": status}

    # ---------------------------------------------------------------- admin: the flow builder
    @app.get("/shop/admin/api/flows")
    def admin_flows(request: Request) -> list[dict[str, Any]]:
        """Every flow, built-in (read-only) and custom (drafts included), with steps, stages and subscriber counts."""
        require_admin(request)
        return [{**shop.flow_listing(f), "price_override": f.price} for f in shop.flows()]

    @app.get("/shop/admin/api/flows/{flow_id}")
    def admin_flow(request: Request, flow_id: str) -> dict[str, Any]:
        require_admin(request)
        flow = shop.flow(flow_id)
        if flow is None:
            raise HTTPException(404, f"unknown flow '{flow_id}'")
        d = shop.flow_listing(flow)
        d["price_override"] = flow.price
        d["sample_inputs"] = shop.sample_inputs(flow)
        return d

    @app.post("/shop/admin/api/flows/validate")
    def admin_flow_validate(request: Request, body: FlowIn) -> dict[str, Any]:
        """Check a flow without saving it: problems (if any) and the stages it would run in."""
        require_admin(request)
        from .flows import Flow, validate_flow

        try:
            flow = Flow.model_validate({**body.model_dump(exclude_none=True), "source": "custom"})
        except Exception as exc:
            return {"ok": False, "problems": [str(exc)], "stages": []}
        problems = validate_flow(flow)
        return {"ok": not problems, "problems": problems, "stages": flow.stages() if not problems else [], "agents": flow.agents()}

    @app.put("/shop/admin/api/flows/{flow_id}")
    def admin_save_flow(request: Request, flow_id: str, body: FlowIn, publish: bool | None = Query(None)) -> dict[str, Any]:
        """Create or update a custom flow (the body's id must match the path). ?publish=true publishes in the same call."""
        require_admin(request)
        if body.id != flow_id:
            raise HTTPException(400, "the flow id in the body must match the path")
        try:
            flow = shop.save_flow(body.model_dump(exclude_none=True), publish=publish)
        except ShopError as exc:
            raise _err(exc) from exc
        return shop.flow_listing(flow)

    @app.post("/shop/admin/api/flows/{flow_id}/publish")
    def admin_publish_flow(request: Request, flow_id: str) -> dict[str, Any]:
        require_admin(request)
        try:
            return shop.flow_listing(shop.publish_flow(flow_id, True))
        except ShopError as exc:
            raise _err(exc) from exc

    @app.post("/shop/admin/api/flows/{flow_id}/unpublish")
    def admin_unpublish_flow(request: Request, flow_id: str) -> dict[str, Any]:
        require_admin(request)
        try:
            return shop.flow_listing(shop.publish_flow(flow_id, False))
        except ShopError as exc:
            raise _err(exc) from exc

    @app.post("/shop/admin/api/flows/{flow_id}/clone", status_code=201)
    def admin_clone_flow(request: Request, flow_id: str, body: CloneIn) -> dict[str, Any]:
        require_admin(request)
        try:
            return shop.flow_listing(shop.clone_flow(flow_id, body.new_id, body.name))
        except ShopError as exc:
            raise _err(exc) from exc

    @app.delete("/shop/admin/api/flows/{flow_id}")
    def admin_delete_flow(request: Request, flow_id: str) -> dict[str, Any]:
        require_admin(request)
        try:
            shop.delete_flow(flow_id)
        except ShopError as exc:
            raise _err(exc) from exc
        return {"deleted": flow_id}

    @app.post("/shop/admin/api/flows/{flow_id}/test")
    def admin_test_flow(request: Request, response: Response, flow_id: str,
                        body: FlowTestIn = Body(default_factory=FlowTestIn)) -> dict[str, Any]:
        """Run the flow once with sample inputs (drafts too), on the shop's model or a customer's; returns the run view.
        A test still going after wait_s answers 202: the designer follows it with GET /runs/{run_id}, lighting each step."""
        require_admin(request)
        if orchestrator is None:
            raise HTTPException(503, "no orchestrator on this server")
        from ..orchestrator.service import follow_hint, run_wait_s

        try:
            cust = shop.store.get_customer(body.customer_id) if body.customer_id else None
            view = shop.test_flow(flow_id, orchestrator=orchestrator, inputs=body.inputs, customer=cust,
                                  wait=run_wait_s(shop.settings, body.wait_s))
        except ShopError as exc:
            raise _err(exc) from exc
        if view.get("run_id") and not view.get("settled"):
            response.status_code = 202
        return follow_hint(view, "api")

    @app.exception_handler(ShopError)
    async def shop_error(_request: Request, exc: ShopError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

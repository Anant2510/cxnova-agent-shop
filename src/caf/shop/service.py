"""The shop: customers rent agents and run them under their own policy.

ShopService sits between the surfaces (REST, MCP, A2A, console, CLI) and the framework:

* a bearer token that is a customer key resolves to the customer (the operator's CAF_API_TOKEN stays the admin key)
* a customer sees and runs only the agents and playbooks it subscribed to (entitlements)
* every run of a customer gets a RunContext built from its policy: the customer's own model deployment (run modes
  2 and 3) or the shop's (mode 1), masking of prompts, the allowed websites, and the customer id on the run
* a customer's run reaches that customer's own systems (the policy's `connections`) and the layer's shared services,
  never the operator's or another customer's; what it keeps between runs is kept apart from everyone else's
* every agent result is metered: customer, agent, version, surface, run mode, provider, tokens, duration, outcome
* "check agents" runs the framework's liveness probe on the customer's model, so a customer knows before it
  subscribes which agents pass there
"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

from ..config import Settings
from ..core import LLM, RunContext, all_agents, catalog, current_agent_id, expected_agent_ids, get_agent, new_run_id
from ..core.budget import Budget, lowest
from ..core.pricing import Pricing, money
from ..core.security import service_settings
from ..notify import Notifier
from ..orchestrator.playbooks import Playbook, StepDef, builtin_playbooks, current_flow_id, set_extra_source
from . import context as shop_context
from .flows import Flow, FlowInput, FlowStep, flow_from_playbook, now_iso, validate_flow
from .identity import Identity, role_can
from .policy import CustomerPolicy, PolicyConfigError, load_policy
from .store import RUN_MODES, ShopError, ShopStore
from .triggers import Triggers

SURFACES = ("api", "mcp", "a2a", "console", "cli", "check")


def _example_value(example: str) -> Any:
    """A flow input's example as a value: JSON or a Python literal (a pack's structured example is stored as text), else the text."""
    import ast

    text = (example or "").strip()
    if not text:
        return ""
    for parse in (json.loads, ast.literal_eval):
        try:
            v = parse(text)
            if isinstance(v, (dict, list, int, float, bool)):
                return v
        except Exception:  # noqa: BLE001 - not that notation; try the next
            continue
    return text


class ShopService:
    def __init__(self, settings: Settings, store: ShopStore | None = None):
        self.settings = service_settings(settings)
        self.store = store or ShopStore(settings=settings)
        self.identity = Identity(self.store, self.settings)   # people, sessions, the audit log, the card's signing key
        self.notifier = Notifier(self)                          # telling people where they work: Teams, e-mail, a signed webhook
        self.triggers = Triggers(self)                          # runs that start by themselves: on a schedule, or when a system calls
        self._lock = threading.Lock()
        self._catalog_cfg: dict[str, Any] | None = None
        self._flow_listeners: list[Callable[[ShopService], None]] = []
        self._flows_cache: tuple[tuple[int, int], dict[str, Flow]] | None = None
        # published custom flows are playbooks for the router, the planner and the console
        set_extra_source(self._custom_playbooks)

    # ------------------------------------------------------------------------------- customers
    def customer_for_token(self, token: str) -> dict[str, Any] | None:
        return self.store.customer_for_key(token) if token else None

    def policy_of(self, customer: dict[str, Any]) -> CustomerPolicy:
        return load_policy(customer.get("policy"))

    def set_policy(self, customer_id: str, policy: dict[str, Any] | CustomerPolicy) -> dict[str, Any]:
        """Save the policy. The run mode follows it: a customer model makes the account mode 2, the layer's model makes it mode 1
        (mode 3, the customer's own cloud, is a deployment fact and is left alone). A policy that names a system this layer
        does not have, a setting that is the operator's, or a secret that is not this customer's is refused with the reasons.
        A credential that comes back as the mask keeps the one stored."""
        pol = policy if isinstance(policy, CustomerPolicy) else load_policy(policy)
        before = self.policy_of(self.store.get_customer(customer_id))
        problems = pol.problems(customer_id, self.settings) + self._approver_problems(customer_id, pol)
        if problems:
            raise ShopError("policy rejected: " + "; ".join(problems), 400)
        stored = pol.for_storage(before)
        customer = self.store.update_customer(customer_id, policy=stored)
        if pol.models.uses_customer_model and customer["run_mode"] == "coforge_cloud":
            customer = self.store.update_customer(customer_id, run_mode="coforge_cloud_customer_model")
        elif not pol.models.uses_customer_model and customer["run_mode"] == "coforge_cloud_customer_model":
            customer = self.store.update_customer(customer_id, run_mode="coforge_cloud")
        return customer

    def set_run_mode(self, customer_id: str, run_mode: str) -> dict[str, Any]:
        """Change the run mode where it is a fact of its own. Modes 1 and 2 are decided by the policy's model, so asking for one the
        policy contradicts is refused with what to do instead; mode 3 (this image in the customer's cloud) is set directly."""
        customer = self.store.get_customer(customer_id)
        self.check_run_mode(run_mode, self.policy_of(customer))
        return self.store.update_customer(customer_id, run_mode=run_mode)

    @staticmethod
    def check_run_mode(run_mode: str, policy: CustomerPolicy | None) -> None:
        if run_mode not in RUN_MODES:
            raise ShopError(f"run_mode must be one of {sorted(RUN_MODES)}")
        uses_own = bool(policy and policy.models.uses_customer_model)
        if run_mode == "coforge_cloud_customer_model" and not uses_own:
            raise ShopError("Run mode 2 means the customer's own model answers, and the policy names none. Set models.provider, "
                            "the endpoint, api_key_env and the tiers in the policy: saving it switches the account to mode 2.", 409)
        if run_mode == "coforge_cloud" and uses_own:
            raise ShopError("The policy names the customer's own model, so the account is mode 2. To use the layer's model, save the "
                            "policy with models.provider 'coforge': the account becomes mode 1.", 409)

    def model_warning(self, customer: dict[str, Any]) -> str | None:
        """A sentence when the run mode and the policy's model disagree (an account configured before the two were tied), else None."""
        uses_own = self.policy_of(customer).models.uses_customer_model
        if customer["run_mode"] == "coforge_cloud_customer_model" and not uses_own:
            return "Run mode 2 but the policy names no customer model: runs use the layer's model. Set the model in the policy, or choose run mode 1."
        if customer["run_mode"] == "coforge_cloud" and uses_own:
            return "Run mode 1 but the policy names the customer's own model: runs use that model. Save the policy with provider 'coforge', or choose run mode 2."
        return None

    # ------------------------------------------------------------------------------- entitlements
    def entitled_agents(self, customer: dict[str, Any] | None) -> set[str]:
        """Agent ids the customer may run one by one. None (operator, local console) = every agent.

        Renting a flow does not rent its agents: a flow subscription entitles the customer to run the flow as a
        whole (see run_flow); single agents are rented as agents, or with an "all" subscription.
        """
        if customer is None:
            return {a.spec.id for a in all_agents()}   # the blueprint's agents and every pack's
        subs = self.store.list_subscriptions(customer["id"], active_only=True)
        if any(s["kind"] == "all" for s in subs):
            return {a.spec.id for a in all_agents()}   # the blueprint's agents and every pack's
        return {s["item_id"] for s in subs if s["kind"] == "agent"}

    def entitled_flows(self, customer: dict[str, Any] | None) -> list[str]:
        """Ids of the published flows the customer may run: rented as flows, or every agent of the flow rented."""
        published = [f for f in self.flows() if f.published]
        if customer is None:
            return [f.id for f in published]
        subs = self.store.list_subscriptions(customer["id"], active_only=True)
        if any(s["kind"] == "all" for s in subs):
            return [f.id for f in published]
        rented = {s["item_id"] for s in subs if s["kind"] in ("flow", "playbook")}
        agents = self.entitled_agents(customer)
        return [f.id for f in published if f.id in rented or all(a in agents for a in f.agents())]

    def entitled_playbooks(self, customer: dict[str, Any] | None) -> list[str]:
        return self.entitled_flows(customer)

    def require_entitled(self, customer: dict[str, Any] | None, agent_id: str) -> None:
        """An agent called by an id it had before it was renamed is the agent that is rented under its id today."""
        if customer is not None and current_agent_id(agent_id) not in self.entitled_agents(customer):
            raise ShopError(f"'{agent_id}' is not in your subscription. Subscribed agents: "
                            f"{', '.join(sorted(self.entitled_agents(customer))) or 'none'}", 403)

    def require_entitled_flow(self, customer: dict[str, Any] | None, flow_id: str) -> Flow:
        flow = self.flow(flow_id)
        if flow is None:
            raise ShopError(f"unknown flow '{flow_id}'", 404)
        if customer is not None:
            if not flow.published:
                raise ShopError(f"flow '{flow_id}' is not published", 404)
            if flow.id not in self.entitled_flows(customer):   # flow.id: the flow may have been asked for by an earlier id
                raise ShopError(f"flow '{flow_id}' is not in your subscription. Subscribed flows: "
                                f"{', '.join(self.entitled_flows(customer)) or 'none'}", 403)
        return flow

    # ------------------------------------------------------------------------------- limits
    def check_limits(self, customer: dict[str, Any]) -> None:
        pol = self.policy_of(customer)
        if customer.get("status") != "active":
            raise ShopError("this customer account is not active", 403)
        if pol.limits.runs_per_day and self.store.runs_today(customer["id"]) >= pol.limits.runs_per_day:
            raise ShopError(f"daily limit reached ({pol.limits.runs_per_day} runs per day in your policy)", 429)
        if pol.limits.tokens_per_month:
            used = self.store.usage_summary(customer["id"])["totals"]
            if used["input_tokens"] + used["output_tokens"] >= pol.limits.tokens_per_month:
                raise ShopError(f"monthly token limit reached ({pol.limits.tokens_per_month} tokens in your policy)", 429)
        if pol.limits.spend_per_month:
            spent, currency = self.store.month_cost(customer["id"]), self.currency
            if spent >= pol.limits.spend_per_month:
                raise ShopError(f"monthly spend cap reached ({money(spent, currency)} spent on model calls this month; the cap in your "
                                f"policy is {money(pol.limits.spend_per_month, currency)})", 429)

    def retention(self, customer_id: str) -> dict[str, Any]:
        """How long the account's runs are kept and who said so (caf.shop.lifecycle)."""
        from . import lifecycle

        return lifecycle.retention(self, customer_id)

    # ------------------------------------------------------------------------------- money
    @property
    def currency(self) -> str:
        return Pricing(self.settings.llm.pricing).currency

    def budget_for(self, customer: dict[str, Any], policy: CustomerPolicy | None = None, *, run_id: str | None = None) -> Budget | None:
        """What a run of this customer may spend on model calls: the lower of its policy's cap per run and the
        server's, and what is left of its month. None when nothing caps it. `run_id` names a run being taken up
        again: what it has on the meter already counts towards its own cap."""
        pol = policy or self.policy_of(customer)
        per_run = lowest(pol.limits.spend_per_run, self.settings.llm.run_cap())
        cap = pol.limits.spend_per_month or None
        if per_run is None and cap is None:
            return None
        left = max(0.0, cap - self.store.month_cost(customer["id"])) if cap else None
        return Budget(per_run=per_run, month_left=left, month_cap=cap, currency=self.currency,
                      spent_before=self.store.run_cost(run_id) if run_id else 0.0)

    def budget_view(self, customer: dict[str, Any], policy: CustomerPolicy | None = None) -> dict[str, Any]:
        """Where the account stands against its caps this month, and the marks it has passed."""
        pol = policy or self.policy_of(customer)
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        spent, cap = self.store.month_cost(customer["id"], month), pol.limits.spend_per_month or None
        return {"currency": self.currency, "month": month, "spent": spent, "spend_per_month": cap,
                "left": round(max(0.0, cap - spent), 6) if cap else None, "share": round(spent / cap, 4) if cap else None,
                "spend_per_run": lowest(pol.limits.spend_per_run, self.settings.llm.run_cap()),
                "alert_at": list(pol.limits.alert_at) if cap else [], "alerts": self.store.alerts(customer["id"], period=month)}

    def mark_spend(self, customer: dict[str, Any]) -> list[dict[str, Any]]:
        """After a run is metered: the marks of the monthly cap the account has now passed for the first time
        (`limits.alert_at`). Each is recorded once a month, on the account and in the audit log."""
        pol = self.policy_of(customer)
        cap = pol.limits.spend_per_month
        if not cap:
            return []
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        spent, told = self.store.month_cost(customer["id"], month), []
        for share in pol.limits.alert_at:
            if spent < share * cap:
                continue
            alert = self.store.add_alert(customer["id"], "spend", month, share, {"spent": spent, "cap": cap, "currency": self.currency})
            if alert:
                told.append(alert)
                self.notifier.spend_alert(customer, alert)
                self.identity.record("spend.alert", target=customer["id"], customer_id=customer["id"], actor="the meter",
                                     detail={"month": month, "mark": f"{share:.0%}", "spent": spent, "cap": cap, "currency": self.currency})
        return told

    # ------------------------------------------------------------------------------- run contexts
    def llm_for(self, customer: dict[str, Any] | None, tracer: Any = None) -> LLM | None:
        """An LLM facade for the customer's policy, or None when the shop's default serves as it is."""
        if customer is None:
            return None
        pol = self.policy_of(customer)
        try:
            custom = pol.llm_settings(self.settings.llm)
        except PolicyConfigError as exc:
            raise ShopError(f"model policy cannot be applied: {exc}", 503) from exc
        masker = pol.masker()
        if custom is None and masker is None and pol.models.images_allowed:
            return None
        # the provider is named explicitly: CAF_LLM_PROVIDER on the server must not override a customer's policy
        llm = LLM(custom or self.settings.llm, tracer=tracer, provider=custom.provider if custom else None)
        llm.preprocess = masker
        llm.images_allowed = pol.models.images_allowed
        return llm

    def context_for(self, customer: dict[str, Any] | None, *, run_id: str | None = None, surface: str = "api",
                    options: dict[str, Any] | None = None, allowed_agents: set[str] | None = None) -> RunContext:
        if customer is None:
            return RunContext.create(run_id, self.settings, options=options)
        self.check_limits(customer)
        pol = self.policy_of(customer)
        # the agent check and a flow test try the agents on the customer's model with this layer's sample inputs: they
        # stay on the bundled data and never call a system the customer connected
        settings = self.settings_for(customer, pol, own_systems=surface != "check")
        run_id = run_id or new_run_id(f"c-{customer['id'][:12]}")
        allowed = self.entitled_agents(customer) if allowed_agents is None else set(allowed_agents)
        opts = {**(options or {}), "customer_id": customer["id"], "run_mode": customer["run_mode"],
                "allowed_agents": sorted(allowed), "surface": surface}
        ctx = RunContext.create(run_id, settings, options=opts)
        llm = self.llm_for(customer, tracer=ctx.tracer)
        if llm is not None:  # the customer's own model (or the shop's with masking): the run and its connectors use it
            ctx.llm = llm
            ctx.connectors.llm = llm
        ctx.llm.budget = self.budget_for(customer, pol)   # what this run may spend: its own cap and the rest of the month
        self.store.record_run(ctx.run_id, customer["id"], surface)
        ctx.tracer.event("shop.customer", customer=customer["id"], run_mode=customer["run_mode"], surface=surface,
                         provider=ctx.llm.provider, policy_version=pol.version)
        return ctx

    def owns_run(self, customer: dict[str, Any] | None, run_id: str) -> bool:
        return customer is None or self.store.run_owner(run_id) == customer["id"]

    def settings_for(self, customer: dict[str, Any], policy: CustomerPolicy | None = None, *, own_systems: bool = True) -> Settings:
        """The settings a run of this customer has: its policy's websites, its own connections, what its agents may do
        with each system, and which runs are its own (the only ones whose files it may read). `own_systems=False` leaves
        the customer's connections out (everything else stays): the run is the customer's, on the bundled data."""
        cid = customer["id"]
        settings = (policy or self.policy_of(customer)).settings_for(self.settings, cid, lambda run_id: self.store.run_owner(run_id) == cid)
        return settings if own_systems else settings.model_copy(update={"tenant": {**settings.tenant, "connections": {}}})

    def context_for_run(self, run_id: str) -> RunContext:
        """The context of an existing run this process does not hold (approving or continuing it after a restart):
        a customer's run goes back on the customer's model and policy. No limit check and no new run record: the run
        was counted when it started."""
        owner = self.store.run_owner(run_id)
        if not owner:
            return RunContext.create(run_id, self.settings)
        try:
            customer = self.store.get_customer(owner)
        except ShopError:   # the account is gone: its run still is not the operator's, and reaches no system of anyone's
            alone = load_policy({}).settings_for(self.settings, owner, lambda rid: self.store.run_owner(rid) == owner)
            return RunContext.create(run_id, alone, options={"customer_id": owner})
        return self.customer_context(customer, run_id, surface="resume")

    def customer_context(self, customer: dict[str, Any] | None, run_id: str, *, surface: str) -> RunContext:
        """A context on the customer's model and policy that is not a run of theirs: nothing is recorded or counted
        (plan previews, decisions on a run after a restart). The operator's is the shop's own."""
        if customer is None:
            return RunContext.create(run_id, self.settings)
        pol = self.policy_of(customer)
        opts = {"customer_id": customer["id"], "run_mode": customer["run_mode"], "surface": surface}
        ctx = RunContext.create(run_id, self.settings_for(customer, pol), options=opts)
        llm = self.llm_for(customer, tracer=ctx.tracer)
        if llm is not None:
            ctx.llm = llm
            ctx.connectors.llm = llm
        ctx.llm.budget = self.budget_for(customer, pol, run_id=run_id if surface == "resume" else None)
        return ctx

    # ------------------------------------------------------------------------------- who may decide a held action
    def sign_in_enabled(self) -> bool:
        from .oidc import provider_for

        return provider_for(self.settings).enabled

    def _approver_problems(self, customer_id: str, pol: CustomerPolicy) -> list[str]:
        """Why `actions.approvers_only` cannot be kept as asked: it leaves decisions to named people, so there have to be
        some, they have to be able to sign in, and each has to be someone of this account whose role decides. Checked
        when the policy is saved, so a policy never leaves an account with nobody who can decide."""
        if not pol.actions.approvers_only:
            return []
        named = [str(a).strip().lower() for a in pol.actions.approvers if str(a).strip()]
        if not named:
            return ["actions.approvers_only leaves decisions to the people in actions.approvers, and it names nobody"]
        if not self.sign_in_enabled():
            return ["actions.approvers_only needs people to sign in, and single sign-on is not set up on this server (CAF_OIDC_ISSUER, CAF_OIDC_CLIENT_ID)"]
        can = {u["email"] for u in self.identity.users(customer_id) if u["status"] == "active" and role_can(u["role"], "approve")}
        missing = [a for a in named if a not in can]
        return [f"actions.approvers_only: {', '.join(missing)} {'is' if len(missing) == 1 else 'are'} not among this account's people who can decide "
                "(add them under People as approver or owner first)"] if missing else []

    def require_approver(self, customer: dict[str, Any] | None, run_id: str = "") -> None:
        """Raise unless the caller may approve or reject a held action of this account's run. Asked wherever a decision
        is taken (REST, MCP, A2A).

        A person needs a role that approves (owner, approver; the operator's admin). Where the account's policy leaves
        decisions to its named approvers (`actions.approvers_only`), a decision has to come from one of those people,
        signed in: a key is not a person, and neither is everyone with the role. Otherwise the account's key decides
        too, as it always has. The operator can decide on any run."""
        user = shop_context.user()
        if user is not None and not role_can(user["role"], "approve"):
            why = ("Your role sees everything and changes nothing, so it cannot decide a held action." if not user.get("customer_id") else
                   f"Your role ({user['role']}) can start runs but not decide held actions. An owner of your account can change that.")
            self.identity.record("approval.refused", target=run_id, customer_id=(customer or {}).get("id", ""), detail={"reason": "role"})
            raise ShopError(why, 403)
        if customer is None:
            return   # the operator: its token, or an admin
        actions = self.policy_of(customer).actions
        named = [str(a).strip().lower() for a in actions.approvers if str(a).strip()]
        if not actions.approvers_only or not named:
            return
        if user is None or user["email"] not in named:
            self.identity.record("approval.refused", target=run_id, customer_id=customer["id"], detail={"reason": "not a named approver"})
            raise ShopError("This account's policy leaves held actions to its named approvers (" + ", ".join(named) + "). "
                            + ("A key is not a person: one of them has to sign in and decide." if user is None else "You are not one of them."), 403)

    def note_decision(self, customer: dict[str, Any] | None, run_id: str, decisions: dict[str, Any], *, surface: str) -> None:
        """A decision on held actions, in the audit log (the run's own ledger has it too, with what the action then did)."""
        self.identity.record("approval.decided", target=run_id, customer_id=(customer or {}).get("id") or (self.store.run_owner(run_id) or ""),
                             detail={"decisions": {str(k): str(v) for k, v in (decisions or {}).items()}, "surface": surface})

    # ------------------------------------------------------------------------------- the customer's systems
    def systems_view(self, customer: dict[str, Any]) -> list[dict[str, Any]]:
        """Every kind of system an agent can reach, as it stands for this customer. `serves` says what answers a run of
        theirs: `customer` (their own connection), `layer` (this layer's service or store, or a system the operator
        shares), `demo` (the bundled sample data), `local` (nothing connected: what agents publish is written to this
        account's folder on the server) or `closed` (their policy keeps agents out). With it: what the agents may do,
        whether a connection has the settings it needs, and what can be connected. No system is called to answer this,
        and no credential is in it."""
        from ..connectors import KINDS, SERVICES, STORES, ConnectorHub, all_kinds, external_providers, provider_help
        from ..core import vault

        pol = self.policy_of(customer)
        hub = ConnectorHub(self.settings_for(customer, pol))
        rows = []
        for kind in all_kinds():
            own = pol.connections.get(kind)
            row: dict[str, Any] = {"kind": kind, "name": KINDS.get(kind, (kind.replace("_", " ").capitalize(), ""))[0],
                                   "what": KINDS.get(kind, ("", ""))[1],
                                   "group": "store" if kind in STORES else "service" if kind in SERVICES else "yours",
                                   "connected": bool(own), "connection": vault.mask(own) if own else None,
                                   "provider": (own or {}).get("provider"), "ready": False, "needs": [], "error": None,
                                   "can_connect": [{**hp, "secret": [k for k in hp["needs"] + hp["offers"] if vault.is_secret(k)]}
                                                   for hp in (provider_help(kind, p) for p in external_providers(kind))]}
            try:
                cfg, owner = hub.config_for(kind)
                row["provider"] = hub.provider_for(kind)
                row["access"] = hub.access(kind, row["provider"])
                if row["access"] == "none":
                    row["serves"] = "closed"
                else:
                    conn = hub.get(kind)
                    row["ready"] = bool(conn.available)
                    row["needs"] = [] if row["ready"] else [k for k in getattr(type(conn), "required", ()) or () if not conn.config.get(k)]
                    bundled = row["group"] == "yours" and hub._is_bundled(kind, cfg)   # no system of anyone's behind it
                    row["serves"] = ("customer" if owner == "customer" else
                                     "demo" if bundled and cfg.get("path") else "local" if bundled else "layer")
            except Exception as exc:  # noqa: BLE001 - a connection whose stored credential cannot be read, a provider that is gone
                row.update(access=hub.access(kind), serves="customer" if own else "layer", error=str(exc))
            rows.append(row)
        return rows

    def set_system(self, customer_id: str, kind: str, *, connection: dict[str, Any] | None = None, access: str | None = None,
                   disconnect: bool = False) -> dict[str, Any]:
        """Connect one of the customer's systems (`connection`: the provider and its settings; a credential given as the
        mask keeps the one stored), disconnect it, or set what the agents may do with that kind. The rest of the policy
        stays as it is. Returns that kind's row of the systems view."""
        customer = self.store.get_customer(customer_id)
        policy = json.loads(json.dumps(customer.get("policy") or {}))   # as stored: credentials still encrypted
        if disconnect:
            (policy.get("connections") or {}).pop(kind, None)
        elif connection is not None:
            if not isinstance(connection, dict) or not str(connection.get("provider") or "").strip():
                raise ShopError("a connection names its provider and that provider's settings")
            policy.setdefault("connections", {})[kind] = {k: v for k, v in connection.items() if v not in (None, "")}
        if access is not None:
            reach = policy.setdefault("reach", {})
            levels = dict(reach.get("systems") or {})
            if access == "read_write":
                levels.pop(kind, None)   # the default: not named
            else:
                levels[kind] = access
            reach["systems"] = levels
        customer = self.set_policy(customer_id, policy)
        return next((r for r in self.systems_view(customer) if r["kind"] == kind), {"kind": kind})

    def meter(self, customer: dict[str, Any] | None, *, surface: str, provider: str = "") -> Callable[[dict[str, Any]], None] | None:
        """A callback for whenever a run settles (``Orchestrator.start(on_settled=...)``): its steps go on the meter, and
        the people it concerns are told (an action waits, it failed: caf.notify)."""
        def settled(view: dict[str, Any]) -> None:
            if customer is not None:
                self.record_view(customer, view, surface=surface, provider=provider)
            try:
                self.notifier.run_settled(customer, view)
            except Exception:  # noqa: BLE001 - telling people never undoes or stops a run
                pass

        return settled

    # ------------------------------------------------------------------------------- metering
    def record_result(self, customer: dict[str, Any] | None, run_id: str, result: Any, *, surface: str, provider: str = "",
                      step_id: str = "") -> bool:
        if customer is None:
            return False
        data = result if isinstance(result, dict) else result.model_dump(mode="json")
        version = ""
        try:
            version = get_agent(data.get("agent_id", "")).spec.version
        except KeyError:
            pass
        new = self.store.record_usage(customer_id=customer["id"], run_id=run_id, agent_id=data.get("agent_id", "?"), surface=surface,
                                      run_mode=customer["run_mode"], status=data.get("status", "?"), metrics=data.get("metrics") or {},
                                      agent_version=version, provider=provider, step_id=step_id)
        if new and (data.get("metrics") or {}).get("cost_usd"):
            try:
                self.mark_spend(customer)
            except Exception:  # noqa: BLE001 - an alert that cannot be written must not undo the metering of a run
                pass
        return new

    def record_view(self, customer: dict[str, Any] | None, view: dict[str, Any], *, surface: str, provider: str = "") -> None:
        """Meter every finished step of an orchestrated run, once per step: a flow that runs the same agent in five
        steps is metered five times, and metering the same run again (each poll, each settle) adds nothing."""
        if customer is None or not view.get("run_id"):
            return
        run_id = view["run_id"]
        done = self.store.metered_steps(run_id)
        for step in view.get("steps", []):
            r = step.get("result")
            sid = step.get("id") or ""
            if not r or not sid or sid in done or r.get("status") in ("pending", "running"):
                continue
            if self.record_result(customer, run_id, r, surface=surface, provider=provider, step_id=sid):
                done.add(sid)

    # ------------------------------------------------------------------------------- the agent check
    def check_agents(self, customer: dict[str, Any], only: list[str] | None = None, *, tier: str | None = None,
                     max_workers: int = 3) -> dict[str, Any]:
        """Run every subscribed agent's self-test on the customer's model and keep the result on the customer record."""
        from ..health import probe_agent

        ids = only or sorted(self.entitled_agents(customer)) or expected_agent_ids()   # nothing rented yet: the blueprint's
        ctx = self.context_for(customer, run_id=new_run_id(f"check-{customer['id'][:10]}"), surface="check",
                               options={"tier_override": tier} if tier else None)
        started = datetime.now(timezone.utc)
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            rows = list(pool.map(lambda a: probe_agent(a, ctx), ids))
        for row in rows:
            self.store.record_usage(customer_id=customer["id"], run_id=ctx.run_id, agent_id=row["agent_id"], surface="check",
                                    run_mode=customer["run_mode"], status=row["status"], provider=ctx.llm.provider,
                                    metrics={"llm_calls": row.get("llm_calls", 0), "duration_ms": row.get("duration_ms", 0)})
        passed = [r["agent_id"] for r in rows if r["live"]]
        report = {"checked_at": started.isoformat(timespec="seconds"), "run_id": ctx.run_id, "provider": ctx.llm.provider,
                  "models": ctx.llm.describe().get("models", {}), "passed": len(passed), "total": len(rows),
                  "agents": [{k: r.get(k) for k in ("agent_id", "name", "live", "status", "summary", "error", "degraded_reasons",
                                                      "duration_ms", "llm_calls")} for r in rows]}
        self.store.update_customer(customer["id"], last_check=report)
        self.identity.record("agents.checked", target=customer["id"], customer_id=customer["id"],   # it spends on the customer's model
                             detail={"passed": report.get("passed"), "total": report.get("total"), "provider": report.get("provider")})
        return report

    # ------------------------------------------------------------------------------- flows (orchestrations)
    def _custom_flows(self) -> dict[str, Flow]:
        """Custom flows from the database, cached until the file changes (the CLI writes to the same file)."""
        try:
            st = self.store.path.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            stamp = (0, 0)
        cached = self._flows_cache
        if cached is not None and cached[0] == stamp:
            return cached[1]
        flows: dict[str, Flow] = {}
        for raw in self.store.list_flows():
            try:
                flows[raw["id"]] = Flow.model_validate(raw)
            except Exception:  # a record from a newer release this code cannot read: skip, never crash the shop
                continue
        self._flows_cache = (stamp, flows)
        return flows

    def _custom_playbooks(self) -> dict[str, Playbook]:
        out: dict[str, Playbook] = {}
        for f in self._custom_flows().values():
            if f.published:
                out[f.id] = Playbook(id=f.id, name=f.name, description=f.description, triggers=list(f.triggers),
                                     inputs=[i.name for i in f.inputs],
                                     steps=[StepDef(id=s.id, agent=s.agent, purpose=s.purpose, inputs=dict(s.inputs), needs=list(s.needs))
                                            for s in f.steps])
        return out

    def flows(self) -> list[Flow]:
        """Every flow: the built-in playbooks (published, read-only) then the custom ones (drafts included)."""
        builtin = [flow_from_playbook(pb) for pb in builtin_playbooks().values()]
        custom = [f for fid, f in self._custom_flows().items() if fid not in builtin_playbooks()]
        return builtin + custom

    def flow(self, flow_id: str) -> Flow | None:
        """The flow with this id, or with this earlier id (a pack's flow that was renamed still answers to the id it had)."""
        flow_id = current_flow_id(flow_id) or flow_id
        pb = builtin_playbooks().get(flow_id)
        if pb is not None:
            return flow_from_playbook(pb)
        return self._custom_flows().get(flow_id)

    def on_flows_changed(self, listener: Callable[[ShopService], None]) -> None:
        """Register a callback for flow changes (the MCP server keeps its run_flow_<id> tools in step)."""
        self._flow_listeners.append(listener)

    def _flows_changed(self) -> None:
        self._flows_cache = None
        for fn in list(self._flow_listeners):
            try:
                fn(self)
            except Exception:
                pass

    def save_flow(self, data: dict[str, Any] | Flow, *, publish: bool | None = None) -> Flow:
        """Create or update a custom flow. Invalid flows are refused with every problem listed (400)."""
        try:
            flow = data if isinstance(data, Flow) else Flow.model_validate({**data, "source": "custom"})
        except Exception as exc:
            raise ShopError(f"invalid flow: {exc}", 400) from exc
        if flow.id in builtin_playbooks():
            raise ShopError(f"'{flow.id}' is a built-in flow; clone it under another id to change it", 409)
        if current_flow_id(flow.id) != flow.id:   # whoever still calls that id means the built-in flow
            raise ShopError(f"'{flow.id}' is the earlier id of the built-in flow '{current_flow_id(flow.id)}', and still runs it; choose another id", 409)
        problems = validate_flow(flow)
        if problems:
            raise ShopError("flow has problems: " + "; ".join(problems), 400)
        existing = self._custom_flows().get(flow.id)
        if publish is not None:
            status = "published" if publish else "draft"
        elif isinstance(data, dict) and "status" in data:
            status = flow.status
        else:
            status = existing.status if existing else flow.status
        published_at = existing.published_at if existing else None
        if status == "published" and not published_at:
            published_at = now_iso()
        dump = flow.model_dump()
        dump.update(status=status, source="custom", published_at=published_at)
        saved = self.store.save_flow(dump)
        self._flows_changed()
        return Flow.model_validate(saved)

    def publish_flow(self, flow_id: str, published: bool = True) -> Flow:
        flow = self.flow(flow_id)
        if flow is None:
            raise ShopError(f"unknown flow '{flow_id}'", 404)
        if flow.source == "builtin":
            raise ShopError("built-in flows are always published; clone one to make a flow of your own", 409)
        problems = validate_flow(flow) if published else []
        if problems:
            raise ShopError("flow cannot be published: " + "; ".join(problems), 400)
        saved = self.store.set_flow_status(flow_id, "published" if published else "draft", published_at=now_iso() if published else None)
        self._flows_changed()
        return Flow.model_validate(saved)

    def delete_flow(self, flow_id: str) -> None:
        flow = self.flow(flow_id)
        if flow is None:
            raise ShopError(f"unknown flow '{flow_id}'", 404)
        if flow.source == "builtin":
            raise ShopError("built-in flows cannot be deleted", 409)
        self.store.delete_flow(flow_id)
        self._flows_changed()

    def clone_flow(self, flow_id: str, new_id: str, name: str | None = None) -> Flow:
        src = self.flow(flow_id)
        if src is None:
            raise ShopError(f"unknown flow '{flow_id}'", 404)
        if self.flow(new_id) is not None:
            raise ShopError(f"flow '{new_id}' already exists", 409)
        data = src.model_dump()
        data.update(id=new_id, name=name or f"{src.name} (copy)", status="draft", source="custom", version=1, triggers=[],
                    created_at=None, updated_at=None, published_at=None)
        return self.save_flow(data)

    def flow_listing(self, flow: Flow) -> dict[str, Any]:
        """A flow as the storefront and the account page show it: steps with agent names, stages, price."""
        names = {a.spec.id: a.spec.name for a in all_agents()}
        d = flow.listing()
        d["steps"] = [{**s, "agent_name": names.get(s["agent"], s["agent"])} for s in d["steps"]]
        d["agent_names"] = [names.get(a, a) for a in d["agents"]]
        d["price"] = self.price_of("flow", flow.id)
        d["subscribers"] = len(self.store.flow_subscribers(flow.id)) if flow.source == "custom" else None
        return d

    def sample_inputs(self, flow: Flow) -> dict[str, Any]:
        """Shared inputs for a test run: the flow's examples, then each agent's self-test input (first wins)."""
        inputs: dict[str, Any] = {i.name: i.example for i in flow.inputs if i.example}
        for aid in flow.agents():
            try:
                for k, v in get_agent(aid).selftest_input().items():
                    inputs.setdefault(k, v)
            except KeyError:
                continue
        return inputs

    def run_flow(self, customer: dict[str, Any] | None, flow_id: str, inputs: dict[str, Any] | None, *, orchestrator: Any,
                 goal: str | None = None, auto_approve: bool | None = None, surface: str = "api",
                 options: dict[str, Any] | None = None, wait: float | None = None) -> dict[str, Any]:
        """Run a whole flow for a customer (or the operator): entitlement, required inputs, metering.

        ``wait``: None runs the flow on this thread; seconds run it on the orchestrator's worker pool and return the
        run as it stands after at most that long. Every step is metered once, when the run settles."""
        flow = self.require_entitled_flow(customer, flow_id)
        flow_id = flow.id   # today's id, whichever the caller used
        inputs = dict(inputs or {})
        missing = [i.name for i in flow.inputs if i.required and inputs.get(i.name) in (None, "", [], {})]
        if missing:
            raise ShopError(f"flow '{flow_id}' needs input(s): {', '.join(missing)}", 400)
        allowed = (self.entitled_agents(customer) | set(flow.agents())) if customer is not None else None
        ctx = self.context_for(customer, surface=surface, options={**(options or {}), "flow_id": flow_id}, allowed_agents=allowed)
        ctx.tracer.event("shop.flow", flow=flow_id, version=flow.version, source=flow.source)
        view = orchestrator.start(goal or flow.name, inputs=inputs, plan=flow.plan().model_dump(), auto_approve=auto_approve, ctx=ctx,
                                  wait=wait, on_settled=self.meter(customer, surface=surface, provider=ctx.llm.provider))
        view["flow"] = {"id": flow.id, "name": flow.name, "version": flow.version}
        self.record_view(customer, view, surface=surface, provider=ctx.llm.provider)   # steps done so far (idempotent)
        return view

    def test_flow(self, flow_id: str, *, orchestrator: Any, inputs: dict[str, Any] | None = None,
                  customer: dict[str, Any] | None = None, wait: float | None = None) -> dict[str, Any]:
        """The operator's test run of a flow (drafts included) with sample inputs, optionally on a customer's model.
        With ``wait`` the test runs on the worker pool; follow it with the orchestrator's view (GET /runs/{id})."""
        flow = self.flow(flow_id)
        if flow is None:
            raise ShopError(f"unknown flow '{flow_id}'", 404)
        flow_id = flow.id   # today's id, whichever the caller used
        shared = {**self.sample_inputs(flow), **(inputs or {})}
        allowed = (self.entitled_agents(customer) | set(flow.agents())) if customer is not None else None
        ctx = self.context_for(customer, run_id=new_run_id(f"flowtest-{flow_id[:12]}"), surface="check", allowed_agents=allowed)
        ctx.tracer.event("shop.flow.test", flow=flow_id, version=flow.version)
        view = orchestrator.start(flow.description or flow.name, inputs=shared, plan=flow.plan().model_dump(), auto_approve=True, ctx=ctx,
                                  wait=wait)
        view["flow"] = {"id": flow.id, "name": flow.name, "version": flow.version}
        view["sample_inputs"] = shared
        view.update(flow_test_counts(view))
        return view

    # ------------------------------------------------------------------------------- storefront
    def catalog_config(self) -> dict[str, Any]:
        if self._catalog_cfg is None:
            path = Path(self.settings.home) / "config" / "shop_catalog.yaml"
            self._catalog_cfg = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
        return self._catalog_cfg or {}

    def price_of(self, kind: str, item_id: str) -> dict[str, Any]:
        """Indicative price: a custom flow's own price, else config/shop_catalog.yaml (agents / bundles), else the defaults."""
        cfg = self.catalog_config()
        base = dict(cfg.get("defaults") or {})
        if kind == "agent":
            item = dict((cfg.get("agents") or {}).get(item_id) or {})
        else:  # flow / bundle: the yaml names built-in flows under "bundles"; custom flows carry a price of their own
            item = dict((cfg.get("bundles") or {}).get(item_id) or {})
            custom = self._custom_flows().get(item_id)
            if custom is not None and custom.price:
                item.update({k: v for k, v in custom.price.items() if v not in (None, "")})
            if not item:
                item = dict(cfg.get("flow_defaults") or {})
        return {"currency": cfg.get("currency", "USD"), "monthly": item.get("monthly", base.get("monthly")),
                "included_runs": item.get("included_runs", base.get("included_runs")), "per_run": item.get("per_run", base.get("per_run")),
                "outcome": item.get("outcome"), "tagline": item.get("tagline"), "note": cfg.get("pricing_note")}

    def listings(self) -> dict[str, Any]:
        """Every agent and published flow as the storefront shows them (public: no customer data)."""
        from ..core.model_router import get_router

        agents_by_id = {a.spec.id: a for a in all_agents()}
        routes = get_router(self.settings).table(list(agents_by_id.values()))
        tiers_by_agent: dict[str, set[str]] = {}
        for row in routes:
            tiers_by_agent.setdefault(row["agent"], set()).add(row["tier"])
        from ..evaluate import scores

        measured = scores(self.settings)   # {agent: {score, basis, evaluated_at}} for the agents evaluated on this server
        agents = []
        for entry in catalog():
            a = agents_by_id[entry["id"]]
            agents.append({**entry, "description": a.spec.description, "use_cases": a.spec.use_cases, "produces": a.spec.produces,
                           "version": a.spec.version, "quality": measured.get(entry["id"]),
                           "model_tiers": sorted(tiers_by_agent.get(entry["id"]) or ({a.spec.tier.value} if a.spec.pack != "blueprint" else set())),
                           "price": self.price_of("agent", entry["id"])})
        flows = [self.flow_listing(f) for f in self.flows() if f.published]
        cfg = self.catalog_config()
        return {"agents": agents, "flows": flows, "bundles": flows, "run_modes": cfg.get("run_modes", {}),
                "currency": cfg.get("currency", "USD"), "pricing_note": cfg.get("pricing_note", "")}

    def listing(self, agent_id: str) -> dict[str, Any]:
        from ..core.model_router import get_router

        agent = get_agent(agent_id)
        agent_id = agent.spec.id   # today's id, whichever the caller used
        desc = agent.describe()
        router = get_router(self.settings)
        steps = [r for r in router.table([agent]) if r["agent"] == agent_id]
        if agent.spec.pack != "blueprint":  # a pack agent's model steps are its actions (one modelled call each)
            for action in agent.spec.actions:
                d = router.decide(agent_id, action["id"], agent_tier=agent.spec.tier)
                steps.append({"agent": agent_id, "step": action["id"], "work": "modelled from the pack's skill", "tier": d.tier,
                              "effort": d.effort or "-", "source": d.source, "why": "; ".join(d.reasons)})
        from ..evaluate import measured   # the agent's last kept evaluation: its score, what it rests on, the model and the date

        return {**desc, "model_steps": steps, "price": self.price_of("agent", agent_id),
                "quality": measured(agent_id, self.settings, version=agent.spec.version)}

    # ------------------------------------------------------------------------------- connection details
    def connection_info(self, customer: dict[str, Any], base_url: str, prefer_flow: str | None = None) -> dict[str, Any]:
        """How this customer connects: the REST, MCP and A2A addresses, the tool and skill names its key unlocks, ready-to-send
        samples for its first rented flow (`prefer_flow` picks another rented one) and the guide to choosing a door."""
        from .demo import DOORS, demo_customer

        base = base_url.rstrip("/")
        allowed = sorted(self.entitled_agents(customer))
        flows = self.entitled_flows(customer)
        if prefer_flow is None:   # a demo customer's samples show the flow its story is about
            demo = demo_customer(customer["id"])
            prefer_flow = demo["rents"]["flows"][0] if demo else None
        if prefer_flow in flows:
            flows = [prefer_flow] + [f for f in flows if f != prefer_flow]
        first = allowed[0] if allowed else "campaign_brief_generation"
        rest: dict[str, Any] = {"base_url": base, "docs": f"{base}/docs", "run_agent": f"{base}/agents/{first}/run",
                                "orchestrate": f"{base}/orchestrate", "header": "Authorization: Bearer <your key>"}
        if flows:
            rest["run_flow"] = f"{base}/flows/{flows[0]}/run"
        return {
            "rest": rest,
            "mcp": {"url": f"{base}/mcp",
                    "tools": [f"run_{a}" for a in allowed] + [f"run_flow_{f}" for f in flows] + ["list_agents", "list_flows", "run_flow",
                                                                                                 "orchestrate", "approve_actions", "get_run"],
                    "client_config": {"mcpServers": {"cxnova-orchestration": {"type": "http", "url": f"{base}/mcp",
                                                                         "headers": {"Authorization": "Bearer <your key>"}}}}},
            "a2a": {"agent_card": f"{base}/.well-known/agent-card.json", "endpoint": f"{base}/a2a",
                    "protocol_versions": ["1.0", "0.3"], "headers": {"A2A-Version": "1.0"},
                    "skills": [f"agent:{a}" for a in allowed] + [f"flow:{f}" for f in flows]},
            "portal": f"{base}/portal",
            "console": f"{base}/console",
            "samples": self.connection_samples(base, allowed, flows),
            "doors": DOORS,
            "run_mode": customer["run_mode"], "run_mode_number": RUN_MODES.get(customer["run_mode"], 1),
        }

    def connection_samples(self, base: str, allowed: list[str], flows: list[str]) -> dict[str, Any]:
        """Ready-to-send examples for the customer's first rented flow (or first agent): the REST call, the MCP tool call and the
        A2A message that run it, with the flow's own example inputs. `<your key>` stands for the customer's key."""
        fid = flows[0] if flows else None
        flow = self.flow(fid) if fid else None
        inputs: dict[str, Any] = {i.name: _example_value(i.example) for i in (flow.inputs if flow else []) if i.example}
        if flow:   # a declared input without an example takes the value the flow's own test run would use
            declared = [i.name for i in flow.inputs]
            for k, v in self.sample_inputs(flow).items():
                if k in declared and k not in inputs:
                    inputs[k] = v
        aid = allowed[0] if allowed else None
        agent_inputs: dict[str, Any] = {}
        if aid:
            try:
                agent_inputs = get_agent(aid).selftest_input()
            except Exception:  # noqa: BLE001 - an agent without a self-test input still gets a sample
                agent_inputs = {}
        auth = "-H 'Authorization: Bearer <your key>' -H 'Content-Type: application/json'"
        goal = (flow.name if flow else f"Run {aid}") if (flow or aid) else "What you want done"
        out: dict[str, Any] = {"flow": fid, "agent": aid, "inputs": inputs}
        if flow:
            out["rest_curl"] = f"curl {auth} {base}/flows/{fid}/run -d '{json.dumps({'inputs': inputs, 'wait_s': 60})}'"
            out["mcp_tool_call"] = {"name": f"run_flow_{fid}", "arguments": {"args": {**inputs, "goal": goal}}}
            data_part: dict[str, Any] = {"flow": fid, "inputs": inputs}
        elif aid:
            out["rest_curl"] = f"curl {auth} {base}/agents/{aid}/run -d '{json.dumps({'inputs': agent_inputs})}'"
            out["mcp_tool_call"] = {"name": f"run_{aid}", "arguments": {"inputs": agent_inputs}}
            data_part = {"agent": aid, "inputs": agent_inputs}
        else:
            out["rest_curl"] = f"curl {auth} {base}/orchestrate -d '{json.dumps({'goal': goal})}'"
            out["mcp_tool_call"] = {"name": "orchestrate", "arguments": {"args": {"goal": goal}}}
            data_part = {}
        parts: list[dict[str, Any]] = [{"text": goal}]
        if data_part:
            parts.append({"data": data_part})
        # A2A 1.0, sent with the header A2A-Version: 1.0 (a 0.3 client's message/send and tasks/get are still answered)
        out["a2a_message"] = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                              "params": {"message": {"role": "ROLE_USER", "messageId": "m-1", "parts": parts}}}
        out["a2a_follow"] = {"jsonrpc": "2.0", "id": 2, "method": "GetTask", "params": {"id": "<the task id the answer carried>"}}
        out["a2a_decide"] = {"jsonrpc": "2.0", "id": 3, "method": "SendMessage",
                             "params": {"message": {"role": "ROLE_USER", "messageId": "m-2", "taskId": "<the task id>",
                                                    "parts": [{"data": {"decisions": {"*": "approve"}}}]}}}
        out["rest_follow"] = f"curl -H 'Authorization: Bearer <your key>' {base}/runs/<run_id>"
        return out

    def account_view(self, customer: dict[str, Any], base_url: str) -> dict[str, Any]:
        pol = self.policy_of(customer)
        subs = self.store.list_subscriptions(customer["id"])
        flows = self.entitled_flows(customer)
        return {"customer": {k: customer[k] for k in ("id", "name", "run_mode", "run_mode_number", "status", "created_at")},
                "subscriptions": subs, "entitled_agents": sorted(self.entitled_agents(customer)),
                "entitled_playbooks": flows, "entitled_flows": flows,
                "flows": [self.flow_listing(f) for f in self.flows() if f.id in flows], "policy": pol.redacted(),
                "usage": self.store.usage_summary(customer["id"]), "recent": self.store.recent_usage(customer["id"], 20),
                "budget": self.budget_view(customer, pol), "retention": self.retention(customer["id"]),
                "triggers": self.triggers.list(customer["id"]), "notifications": self.store.notifications(customer["id"], 10),
                "last_check": customer.get("last_check"), "connection": self.connection_info(customer, base_url),
                "systems": self.systems_view(customer), "keys": self.store.list_keys(customer["id"])}


_SERVICES: dict[str, ShopService] = {}
_SERVICES_LOCK = threading.Lock()


def flow_test_counts(view: dict[str, Any]) -> dict[str, int]:
    """passed / total for a flow test run (also computed by the designer while it follows a run)."""
    steps = view.get("steps", [])
    return {"passed": sum(1 for s in steps if s.get("status") in ("ok", "degraded")), "total": len(steps)}


def get_shop(settings: Settings) -> ShopService:
    """One ShopService per settings home (the API, the console host and the CLI share it)."""
    key = str(settings.home)
    with _SERVICES_LOCK:
        svc = _SERVICES.get(key)
        if svc is None:
            svc = _SERVICES[key] = ShopService(settings)
        return svc


def reset_shops() -> None:
    with _SERVICES_LOCK:
        _SERVICES.clear()

"""MCP server: every agent becomes an MCP tool (run_<agent_id>), every published flow a tool (run_flow_<flow_id>),
plus list_agents / list_flows / run_flow / orchestrate / approve_actions / get_run.

Runs execute on the orchestrator's worker pool: a run tool waits up to orchestrator.run_wait_s and then answers with the
run so far (status running, plus a `next` hint); the client follows it with get_run and can approve held actions with
approve_actions as soon as they appear, while the rest of the run goes on.

Works with MCP SDK 2.x (MCPServer) and 1.x (FastMCP). Run over stdio with `caf mcp`, or mount the
streamable-HTTP app at /mcp inside the API service.

Tools are called by a model, so runs use the 'service' security policy (no private-network fetches, local
files only under security.file_roots), and the model cannot switch approval gates off: held actions need an
explicit approve_actions call, which MCP clients show to the user for confirmation.

A customer key (set on the request by the API's auth middleware) narrows the server to that customer: tools/list
shows only the rented agents and flows, and every call is checked, metered and run under the customer's policy.
Flow tools follow the shop: publishing a flow adds its tool, unpublishing or deleting removes it, without a restart.

In step with the 2026-07-28 revision of the protocol (the SDK carries the wire format): nothing here depends on a
session or a handshake, since who is calling comes with every request; every tool says what calling it does (tool
annotations: reads only, can change something outside, reaches outside systems) and carries a title for people; the
tool list comes in one stable order with a freshness hint, private to the caller because it is the caller's subscription.
"""

from __future__ import annotations

import json
import re
import threading
from typing import Any

from pydantic import BaseModel, Field, create_model

from ..core import RunContext, all_agents, catalog, get_agent
from ..core.security import service_settings
from ..orchestrator.service import RunStateError, follow_hint, run_wait_s
from ..shop import ShopError
from ..shop import context as shop_context

try:  # MCP SDK 2.x
    from mcp.server.mcpserver import MCPServer as _Server
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # pragma: no cover - MCP SDK 1.x
    from mcp.server.fastmcp import FastMCP as _Server  # type: ignore
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore

try:
    from mcp.types import ToolAnnotations
except ImportError:  # pragma: no cover - an SDK from before tool annotations
    ToolAnnotations = None  # type: ignore[assignment,misc]
try:
    from mcp.server.caching import CacheHint
except ImportError:  # pragma: no cover - an SDK from before the 2026-07-28 revision
    CacheHint = None  # type: ignore[assignment,misc]

GENERIC_TOOLS = ("list_agents", "list_flows", "run_flow", "orchestrate", "approve_actions", "get_run")
TOOLS_FRESH_MS = 60_000   # how long a client may keep the tool list before asking again


def tool_hints(title: str, *, read_only: bool = False, destructive: bool = False, idempotent: bool = False,
               open_world: bool = False) -> dict[str, Any]:
    """What a client is told a tool does before it calls it (MCP tool annotations), as keyword arguments for add_tool.

    read_only: it changes nothing, here or elsewhere. destructive: it can change something outside this layer that
    cannot be taken back. idempotent: calling it again with the same arguments changes nothing more. open_world: it
    reaches systems outside this layer (the web, a connector). They are hints for the client's own caution: what a
    caller may do is decided on the server, by its subscription and the approval gates."""
    if ToolAnnotations is None:
        return {}
    return {"title": title, "annotations": ToolAnnotations(title=title, readOnlyHint=read_only, destructiveHint=destructive,
                                                           idempotentHint=idempotent, openWorldHint=open_world)}


def _add(server: Any, fn: Any, *, name: str, description: str, hints: dict[str, Any] | None = None) -> None:
    try:
        server.add_tool(fn, name=name, description=description, **(hints or {}))
    except TypeError:  # pragma: no cover - an SDK whose add_tool takes no title or annotations
        server.add_tool(fn, name=name, description=description)


def _tool_error(exc: Exception) -> ToolError:
    """A ShopError's message reaches the MCP client (the SDK hides other exceptions behind a generic text)."""
    return ToolError(str(exc))


def _shop(settings: Any):
    from ..shop import get_shop

    return get_shop(settings or service_settings())


def _make_runner(agent_id: str, input_model: type[BaseModel], settings: Any = None):
    def runner(inputs: input_model) -> dict[str, Any]:  # type: ignore[valid-type]
        agent = get_agent(agent_id)
        cust = shop_context.customer()  # set by the API's auth middleware when the caller used a customer key
        if cust is None:
            result = agent.run(inputs.model_dump(), RunContext.create(settings=settings or service_settings()))
            return result.model_dump(mode="json")
        shop = _shop(settings)
        try:
            shop.require_entitled(cust, agent_id)
            ctx = shop.context_for(cust, surface="mcp")
        except ShopError as exc:
            raise _tool_error(exc) from exc
        result = agent.run(inputs.model_dump(), ctx)
        shop.record_result(cust, ctx.run_id, result, surface="mcp", provider=ctx.llm.provider)
        data = result.model_dump(mode="json")
        data["run_id"] = ctx.run_id
        return data

    runner.__name__ = f"run_{agent_id}"
    # resolvable without module globals; a typed return gives the tool an output schema, so its result also arrives as
    # structured content a client can read without parsing text
    runner.__annotations__ = {"inputs": input_model, "return": dict[str, Any]}
    return runner


def flow_args_model(flow: Any) -> type[BaseModel]:
    """One pydantic model per flow: a field per declared input (required ones required) plus goal."""
    fields: dict[str, Any] = {}
    for inp in flow.inputs:
        desc = inp.description or inp.name.replace("_", " ")
        if inp.example:
            desc += f" (e.g. {inp.example})"
        fields[inp.name] = (Any, Field(description=desc)) if inp.required else (Any | None, Field(default=None, description=desc))
    fields["goal"] = (str | None, Field(default=None, description="Optional goal text that steers the agents; the flow's name when empty"))
    if not flow.inputs:
        fields["inputs"] = (dict[str, Any], Field(default_factory=dict, description="Shared inputs (url, audience, competitors ...)"))
    name = "Flow_" + re.sub(r"[^A-Za-z0-9]", "_", flow.id).title() + "_Args"
    return create_model(name, **fields)  # type: ignore[call-overload]


def _make_flow_runner(flow_id: str, args_model: type[BaseModel], orch: Any):
    def runner(args: args_model) -> dict[str, Any]:  # type: ignore[valid-type]
        data = args.model_dump()
        goal = data.pop("goal", None)
        inputs = {**(data.pop("inputs", None) or {}), **{k: v for k, v in data.items() if v is not None}}
        try:
            view = _shop(orch.settings).run_flow(shop_context.customer(), flow_id, inputs, orchestrator=orch, goal=goal, surface="mcp",
                                                 wait=run_wait_s(orch.settings))
        except ShopError as exc:
            raise _tool_error(exc) from exc
        return follow_hint(view, "mcp")

    runner.__name__ = f"run_flow_{flow_id}"
    runner.__annotations__ = {"args": args_model, "return": dict[str, Any]}
    return runner


class OrchestrateArgs(BaseModel):
    goal: str = Field(description="What you want done, in plain language")
    playbook: str | None = Field(default=None, description="Optional flow (playbook) id; see list_flows")
    agent: str | None = Field(default=None, description="Optional single agent id")
    inputs: dict[str, Any] = Field(default_factory=dict, description="Shared run inputs (url, audience, competitors ...)")


class RunFlowArgs(BaseModel):
    flow_id: str = Field(description="Flow id from list_flows")
    inputs: dict[str, Any] = Field(default_factory=dict, description="The flow's shared inputs (list_flows shows which it expects)")
    goal: str | None = Field(default=None, description="Optional goal text; the flow's name when empty")


class ApproveArgs(BaseModel):
    run_id: str
    decisions: dict[str, str] = Field(description="{'<step>/<action_id>' | '*': 'approve' | 'reject'}. Works while the run is still "
                                                  "going (approved actions execute at once) and when it waits at the approval gate")


class GetRunArgs(BaseModel):
    run_id: str = Field(description="The run_id a run_flow / orchestrate / run_flow_<id> call returned")


class ShopMCPServer(_Server):  # type: ignore[misc,valid-type]
    """MCPServer whose tools/list is the caller's entitlement (a customer sees its rented agents and flows only)."""

    shop_settings: Any = None

    async def list_tools(self) -> list[Any]:  # type: ignore[override]
        tools = await super().list_tools()
        cust = shop_context.customer()
        if cust is not None:
            shop = _shop(self.shop_settings)
            agents = {f"run_{a}" for a in shop.entitled_agents(cust)}
            flows = {f"run_flow_{f}" for f in shop.entitled_flows(cust)}
            tools = [t for t in tools if t.name in GENERIC_TOOLS or t.name in agents or t.name in flows]
        # one order every time (the general tools, then the rest by name): a client can cache the list, and a model's
        # prompt cache is not broken by a flow that was republished and so registered again at the end
        rank = {name: i for i, name in enumerate(GENERIC_TOOLS)}
        return sorted(tools, key=lambda t: (rank.get(t.name, len(rank)), t.name))

    async def call_tool(self, name: str, arguments: dict[str, Any], *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        """A client that kept the tool name of an agent or a flow that was renamed since goes on working: the call
        reaches today's tool, with the same checks. Only today's names are listed."""
        return await super().call_tool(todays_tool(name), arguments, *args, **kwargs)


def todays_tool(name: str) -> str:
    """run_<agent id> and run_flow_<flow id> as they are named today, for a name made from an earlier id
    (caf.packs.model.former_ids). Any other name comes back as it is."""
    from ..packs.model import former_ids

    former = former_ids()
    if name.startswith("run_flow_") and name[len("run_flow_"):] in former["flow"]:
        return "run_flow_" + former["flow"][name[len("run_flow_"):]]
    if name.startswith("run_") and name[len("run_"):] in former["agent"]:
        return "run_" + former["agent"][name[len("run_"):]]
    return name


def build_mcp(orchestrator: Any = None) -> Any:
    from ..orchestrator import Orchestrator

    from .. import __version__
    from ..branding import PRODUCT

    orch = orchestrator or Orchestrator(service_settings())
    instructions = ("Run the agents in your subscription directly (run_<agent>), run a rented orchestration flow (run_flow_<flow>), or "
                    "orchestrate a goal across them. A long run answers while it is still going: follow it with get_run. Actions that "
                    "publish or send are held: decide them with approve_actions.")
    try:   # the server says who it is, and that a caller's tool list is that caller's own and how long it stays fresh
        hints = {"tools/list": CacheHint(ttl_ms=TOOLS_FRESH_MS, scope="private")} if CacheHint is not None else None
        server = ShopMCPServer("cxnova-orchestration", title=PRODUCT.name, version=__version__, instructions=instructions, cache_hints=hints)
    except TypeError:  # pragma: no cover - an SDK whose server takes neither
        server = ShopMCPServer("cxnova-orchestration", instructions=instructions)
    server.shop_settings = orch.settings
    acts_unasked = bool(getattr(orch.settings, "auto_approve", False))   # the operator let held actions execute without a decision
    shop = _shop(orch.settings)

    def list_agents() -> str:
        """List the agents available to you with id, category, kind and summary."""
        cust = shop_context.customer()
        allowed = shop.entitled_agents(cust) if cust is not None else None
        return json.dumps([a for a in catalog() if allowed is None or a["id"] in allowed], indent=2)

    _add(server, list_agents, name="list_agents", description="List the agents available to you (id, category, kind, summary)",
         hints=tool_hints("List agents", read_only=True, idempotent=True))

    def list_flows() -> str:
        """List the orchestration flows available to you: id, name, description, expected inputs, steps and stages."""
        cust = shop_context.customer()
        allowed = set(shop.entitled_flows(cust))
        rows = []
        for f in shop.flows():
            if f.id in allowed:
                d = f.listing()
                rows.append({k: d[k] for k in ("id", "name", "description", "inputs", "agents", "stages", "tool")})
        return json.dumps(rows, indent=2)

    _add(server, list_flows, name="list_flows", description="List the orchestration flows available to you (id, inputs, steps, tool name)",
         hints=tool_hints("List flows", read_only=True, idempotent=True))

    def run_flow(args: RunFlowArgs) -> dict[str, Any]:
        try:
            view = shop.run_flow(shop_context.customer(), args.flow_id, args.inputs, orchestrator=orch, goal=args.goal, surface="mcp",
                                 wait=run_wait_s(orch.settings))
        except ShopError as exc:
            raise _tool_error(exc) from exc
        return follow_hint(view, "mcp")

    _add(server, run_flow, name="run_flow", description="Run an orchestration flow by id with its shared inputs; returns the run view",
         hints=tool_hints("Run a flow", destructive=acts_unasked, open_world=True))

    def orchestrate(args: OrchestrateArgs) -> dict[str, Any]:
        cust = shop_context.customer()
        wait = run_wait_s(orch.settings)
        try:
            if cust is None:
                return follow_hint(orch.start(args.goal, inputs=args.inputs, agent=args.agent, playbook=args.playbook, auto_approve=None,
                                              wait=wait), "mcp")
            if args.playbook:  # a rented flow runs as a whole, its agents included
                return follow_hint(shop.run_flow(cust, args.playbook, args.inputs, orchestrator=orch, goal=args.goal, surface="mcp",
                                                 wait=wait), "mcp")
            if args.agent:
                shop.require_entitled(cust, args.agent)
            ctx = shop.context_for(cust, surface="mcp")
            view = orch.start(args.goal, inputs=args.inputs, agent=args.agent, playbook=None, auto_approve=None, ctx=ctx, wait=wait,
                              on_settled=shop.meter(cust, surface="mcp", provider=ctx.llm.provider))
        except ShopError as exc:
            raise _tool_error(exc) from exc
        except (KeyError, ValueError) as exc:
            raise ToolError(str(exc)) from exc
        shop.record_view(cust, view, surface="mcp", provider=ctx.llm.provider)
        return follow_hint(view, "mcp")

    _add(server, orchestrate, name="orchestrate", description="Plan and run a multi-agent workflow for a goal; returns the run view",
         hints=tool_hints("Orchestrate a goal", destructive=acts_unasked, open_world=True))

    def approve(args: ApproveArgs) -> dict[str, Any]:
        cust = shop_context.customer()
        if cust is not None and not shop.owns_run(cust, args.run_id):
            raise ToolError(f"Unknown run '{args.run_id}'")
        actor = shop_context.actor()   # a person by e-mail, a key by its prefix
        if not actor or actor in ("customer", "admin", "local"):
            actor = f"customer:{cust['id']}" if cust else "operator"
        try:
            shop.require_approver(cust, args.run_id)   # the same check of who may decide as on REST and A2A
            view = orch.resume(args.run_id, args.decisions, wait=run_wait_s(orch.settings), actor=f"mcp:{actor}",
                               on_settled=shop.meter(cust, surface="mcp"))
        except ShopError as exc:
            raise _tool_error(exc) from exc
        except KeyError as exc:
            raise ToolError(f"Unknown run '{args.run_id}'") from exc
        except RunStateError as exc:
            raise ToolError(str(exc)) from exc
        shop.record_view(cust, view, surface="mcp")
        shop.note_decision(cust, args.run_id, args.decisions, surface="mcp")
        return follow_hint(view, "mcp")

    _add(server, approve, name="approve_actions", description="Approve or reject publish-type actions held by a run: while it is "
                                                              "still going (they execute at once) or at its approval gate",
         hints=tool_hints("Decide held actions", destructive=True, idempotent=True, open_world=True))   # an approved action publishes or sends

    def get_run(args: GetRunArgs) -> dict[str, Any]:
        cust = shop_context.customer()
        if cust is not None and not shop.owns_run(cust, args.run_id):
            raise ToolError(f"Unknown run '{args.run_id}'")
        try:
            return follow_hint(orch.view(args.run_id), "mcp")
        except KeyError as exc:
            raise ToolError(f"Unknown run '{args.run_id}'") from exc

    _add(server, get_run, name="get_run", description="Follow a run: its status (queued, running, awaiting_approval, completed, "
                                                      "failed, stalled), each step's result so far and the actions waiting for approval",
         hints=tool_hints("Follow a run", read_only=True, idempotent=True))

    agent_tools: set[str] = set()

    def sync_agent_tools() -> None:
        """One run_<agent_id> tool per agent of the catalog; kept in step when the workshop makes or removes an agent."""
        wanted = {a.spec.id: a for a in all_agents()}
        for aid in list(agent_tools):
            if aid not in wanted:
                try:
                    server.remove_tool(f"run_{aid}")
                except Exception:
                    pass
                agent_tools.discard(aid)
        for aid, agent in wanted.items():
            if aid in agent_tools:
                continue
            # a run is metered and kept, so it is not read-only; what it publishes or sends is held for approve_actions
            _add(server, _make_runner(aid, agent.Input, orch.settings), name=f"run_{aid}",
                 description=f"{agent.spec.name}: {agent.spec.summary}"[:1000],
                 hints=tool_hints(agent.spec.name, destructive=acts_unasked and bool(agent.spec.side_effects),
                                  open_world=bool(agent.spec.connectors)))
            agent_tools.add(aid)

    sync_agent_tools()
    server.sync_agent_tools = sync_agent_tools  # type: ignore[attr-defined]

    # ---- flow tools follow the shop: one run_flow_<id> per published flow, kept in step with publish/unpublish/delete
    lock = threading.Lock()
    current: dict[str, int] = {}

    def sync_flow_tools(_shop: Any = None) -> None:
        with lock:
            wanted = {f.id: f for f in shop.flows() if f.published}
            for fid in list(current):
                if fid not in wanted or wanted[fid].version != current[fid]:
                    try:
                        server.remove_tool(f"run_flow_{fid}")
                    except Exception:
                        pass
                    del current[fid]
            for fid, flow in wanted.items():
                if fid in current:
                    continue
                desc = f"Flow '{flow.name}'" + (f": {flow.description}" if flow.description else "") + ". Steps: " + \
                    " → ".join(" + ".join(st) for st in flow.stages())
                _add(server, _make_flow_runner(fid, flow_args_model(flow), orch), name=f"run_flow_{fid}", description=desc[:1000],
                     hints=tool_hints(flow.name, destructive=acts_unasked, open_world=True))
                current[fid] = flow.version

    sync_flow_tools()
    shop.on_flows_changed(sync_flow_tools)
    server.sync_flow_tools = sync_flow_tools  # type: ignore[attr-defined]
    return server


def main() -> None:  # pragma: no cover - entry point
    build_mcp().run("stdio")

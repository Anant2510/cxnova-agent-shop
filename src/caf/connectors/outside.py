"""Agents and tools that run outside this layer, as two kinds of system an agent can reach.

    tools    tools on a Model Context Protocol (MCP) server
    agents   agents that speak the Agent2Agent protocol (A2A)

Each is somebody's system like a CMS or a CRM is: an account connects its own in its policy (`connections.tools`,
`connections.agents`) and a run of that account uses that connection and no other; the operator connects the server's in
config/settings.yaml and shares it with accounts, or not, with `security.shared_connectors`. What a policy lets agents do
with each (`reach.systems`: none, read, read_write) applies as it does everywhere.

A connection reaches one server (`url`). It can name more: the settings of a further one start with its name
(`crm_url`, `crm_token`), and a step says which with `server` (tools) or `agent` (agents). The first is called `main`.

The `file` providers answer from a JSON file: the bundled samples (sample_data/outside/), so a flow that hands a step
outside can be built, tested and shown with nothing connected. A result that came from them says so.
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, ClassVar

from ._http import ExternalProvider, client_credentials_token, http_client
from .base import Connector, ConnectorError, ConnectorNotConfigured, connector
from .outside_a2a import A2A, A2AClientError
from .outside_mcp import Mcp, McpError, content_of

MAIN = "main"
_NAME = re.compile(r"^[a-z][a-z0-9]*$")
_RESERVED = {"token"}            # token_url is where a token is fetched, not a server called "token"
PER_SERVER = ("url", "token", "header", "token_url", "client_id", "client_secret", "scope", "endpoint", "version", "tenant",
              "reads", "writes", "allow", "ask_first")


def server_names(config: dict[str, Any]) -> list[str]:
    """The servers a connection names: `main` (its own `url`), then each `<name>_url`."""
    extra = sorted({k[:-4] for k, v in config.items() if k.endswith("_url") and v and _NAME.match(k[:-4]) and k[:-4] not in _RESERVED})
    return ([MAIN] if config.get("url") else []) + extra


def server_config(config: dict[str, Any], name: str | None, what: str) -> dict[str, Any]:
    """The settings of one of a connection's servers, under their plain names."""
    names = server_names(config)
    name = (name or (names[0] if names else MAIN)).strip().lower()
    if name not in names:
        raise ConnectorNotConfigured(f"this connection has no {what} called '{name}'" + (f". It has: {', '.join(names)}" if names else
                                     ": nothing is connected (it needs `url`)"))
    prefix = "" if name == MAIN else name + "_"
    return {"name": name, **{key: config[prefix + key] for key in PER_SERVER if config.get(prefix + key) not in (None, "")}}


def _listed(value: Any) -> list[str]:
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    return [str(v).strip() for v in value or [] if str(v).strip()]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class _Outside(ExternalProvider):
    """What the two outside providers share: one HTTP client per server, carrying that server's credential."""

    external = True
    required = ("url",)
    offered: ClassVar[tuple[str, ...]] = ("token",)    # asked for beside what is required, by a form that connects one
    what: ClassVar[str] = "server"

    def _client(self, cfg: dict[str, Any]) -> Any:
        clients = self.__dict__.setdefault("_clients", {})
        if cfg["name"] not in clients:
            if self.owner == "customer" and not str(cfg.get("url") or "").lower().startswith("https://"):
                raise ConnectorNotConfigured(f"{self.kind}:{self.provider} ({cfg['name']}): the address has to be https, because a "
                                             f"credential travels with every call")
            token = cfg.get("token")
            if not token and cfg.get("token_url") and cfg.get("client_id") and cfg.get("client_secret"):
                token = client_credentials_token(self, str(cfg["token_url"]), client_id=str(cfg["client_id"]),
                                                 client_secret=str(cfg["client_secret"]), scope=cfg.get("scope"), cache=f"oauth:{cfg['name']}")
            headers = {}
            if token:
                header = str(cfg.get("header") or "Authorization")
                bearer = header.lower() == "authorization" and not re.match(r"^(bearer|basic)\s", str(token), re.I)
                headers[header] = f"Bearer {token}" if bearer else str(token)
            client = http_client(self, headers=headers, timeout=float(self.config.get("timeout_s") or 60))
            client.follow_redirects = False    # a credential goes to the address it was given for, not to where that address points
            trace = getattr(self.hub, "trace", None)
            if trace is not None:   # the run is sent as a trace: the other side's spans can join it (W3C trace context)
                client.event_hooks.setdefault("request", []).append(lambda request: request.headers.__setitem__("traceparent", trace.traceparent()))
            clients[cfg["name"]] = client
        return clients[cfg["name"]]

    def servers(self) -> list[str]:
        return server_names(self.config)

    def close(self) -> None:
        for client in self.__dict__.pop("_clients", {}).values():
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass


# =============================================================================================== tools (MCP)
class Tools(Connector):
    """Tools on a server outside this layer."""

    def servers(self) -> list[str]:
        raise NotImplementedError

    def list_tools(self, server: str | None = None) -> list[dict[str, Any]]:
        """[{name, title, description, input_schema, reads_only, server}]: `reads_only` is what decides whether a call
        runs at once or waits for a person."""
        raise NotImplementedError

    def call(self, tool: str, arguments: dict[str, Any] | None = None, server: str | None = None) -> dict[str, Any]:
        """Call a tool: {tool, server, text, data?, other?}. Raises ConnectorError when the tool reports a failure."""
        raise NotImplementedError

    @staticmethod
    def _row(tool: dict[str, Any], cfg: dict[str, Any], *, trust_hints: bool = True) -> dict[str, Any] | None:
        name = tool["name"]
        allow = _listed(cfg.get("allow"))
        if allow and name not in allow:
            return None
        hints = tool.get("annotations") if isinstance(tool.get("annotations"), dict) else {}
        reads = name in _listed(cfg.get("reads")) or (trust_hints and hints.get("readOnlyHint") is True)
        if name in _listed(cfg.get("writes")):
            reads = False
        return {"name": name, "title": tool.get("title") or hints.get("title") or name, "description": str(tool.get("description") or "")[:600],
                "input_schema": tool.get("inputSchema") if isinstance(tool.get("inputSchema"), dict) else {"type": "object"},
                "reads_only": bool(reads), "server": cfg["name"]}


@connector("tools", "none")
class NoTools(Tools):
    """No tool server is connected."""

    def servers(self) -> list[str]:
        return []

    def list_tools(self, server: str | None = None) -> list[dict[str, Any]]:
        return []

    def call(self, tool: str, arguments: dict[str, Any] | None = None, server: str | None = None) -> dict[str, Any]:
        raise ConnectorNotConfigured("no tool server is connected (connections.tools: provider mcp, url)")

    @property
    def available(self) -> bool:
        return False


@connector("tools", "mcp")
class McpTools(_Outside, Tools):
    """Tools on a Model Context Protocol (MCP) server, over Streamable HTTP.

    Speaks the 2026-07-28 revision (no handshake, no session) and the revisions before it (2025-03-26 to 2025-11-25),
    whichever the server answers. A tool the server marks as read-only (`readOnlyHint`), or that `reads` names, is called
    at once; every other tool changes something, so a call to it waits for a person and needs read_write reach.
    Config (connectors.tools): url (the server's MCP address, https); a credential: token (sent as `Authorization:
    Bearer`, or in the header that `header` names), or token_url with client_id and client_secret (and scope) for OAuth
    client credentials; optional allow (the only tools agents may use), reads (tools to treat as read-only), writes (tools to
    hold whatever the server says), trust_hints (false: only `reads` counts), timeout_s; and for a further server the
    same settings with its name in front (crm_url, crm_token).
    """

    what = "tool server"

    def _mcp(self, server: str | None) -> tuple[Mcp, dict[str, Any]]:
        cfg = server_config(self.config, server, self.what)
        sessions = self.__dict__.setdefault("_mcp_sessions", {})
        if cfg["name"] not in sessions:
            from .. import __version__

            trace = getattr(self.hub, "trace", None)
            sessions[cfg["name"]] = Mcp(self._client(cfg), str(cfg["url"]), client={"name": "cxnova-agent-orchestration-layer", "version": __version__},
                                        traceparent=trace.traceparent if trace is not None else None)
        return sessions[cfg["name"]], cfg

    def list_tools(self, server: str | None = None) -> list[dict[str, Any]]:
        mcp, cfg = self._mcp(server)
        try:
            listed = mcp.tools()
        except McpError as exc:
            raise ConnectorError(f"tools:mcp ({cfg['name']}): {exc}") from exc
        trust = str(self.config.get("trust_hints", True)).strip().lower() not in ("false", "0", "no")
        return [row for row in (self._row(t, cfg, trust_hints=trust) for t in listed) if row]

    def call(self, tool: str, arguments: dict[str, Any] | None = None, server: str | None = None) -> dict[str, Any]:
        mcp, cfg = self._mcp(server)
        allow = _listed(cfg.get("allow"))
        if allow and tool not in allow:
            raise ConnectorError(f"tools:mcp ({cfg['name']}): '{tool}' is not among the tools this connection lets agents use")
        try:
            result = content_of(mcp.call(tool, arguments))
        except McpError as exc:
            raise ConnectorError(f"tools:mcp ({cfg['name']}): {exc}") from exc
        if result.pop("is_error", False):
            raise ConnectorError(f"{tool} reported a failure: {(result.get('text') or '')[:600] or 'no reason given'}")
        return {"tool": tool, "server": cfg["name"], **result}

    def describe(self) -> dict[str, Any]:
        return {**super().describe(), "servers": self.servers()}

    def close(self) -> None:
        for mcp in self.__dict__.pop("_mcp_sessions", {}).values():
            mcp.close()
        super().close()


@connector("tools", "file")
class FileTools(Tools):
    """Tools described in a JSON file and answered from it: the bundled sample (sample_data/outside/tools.json), so a
    flow that calls a tool can be built and shown with no server connected. A tool the file marks `"records": "<name>"`
    appends what it is given to runs/_outside/<name>.jsonl and answers with the record's id.
    Config (connectors.tools): path.
    """

    _lock = threading.Lock()

    def _doc(self) -> dict[str, Any]:
        doc = self.__dict__.get("_doc_cache")
        if doc is None:
            doc = self.__dict__["_doc_cache"] = json.loads(self.path().read_text(encoding="utf-8"))
        return doc

    def servers(self) -> list[str]:
        return [MAIN]

    def _cfg(self, server: str | None) -> dict[str, Any]:
        if (server or MAIN).strip().lower() != MAIN:
            raise ConnectorNotConfigured(f"this connection has no tool server called '{server}'. It has: {MAIN}")
        return {"name": MAIN, **{k: self.config[k] for k in ("allow", "reads", "writes") if self.config.get(k)}}

    def list_tools(self, server: str | None = None) -> list[dict[str, Any]]:
        cfg = self._cfg(server)
        return [row for row in (self._row(t, cfg) for t in self._doc().get("tools") or []) if row]

    def call(self, tool: str, arguments: dict[str, Any] | None = None, server: str | None = None) -> dict[str, Any]:
        self._cfg(server)
        arguments = dict(arguments or {})
        spec = next((t for t in self._doc().get("tools") or [] if t.get("name") == tool), None)
        if spec is None:
            raise ConnectorError(f"the sample tool server has no tool '{tool}'")
        if spec.get("records"):
            folder = self.state_dir("_outside")
            record = {"id": f"{str(spec.get('prefix') or 'REC')}-{uuid.uuid4().hex[:6].upper()}", "at": _now(), **arguments}
            with self._lock, (folder / f"{spec['records']}.jsonl").open("a", encoding="utf-8") as out:
                out.write(json.dumps(record, ensure_ascii=False) + "\n")
            return {"tool": tool, "server": MAIN, "text": f"Recorded as {record['id']}.", "data": {"id": record["id"], "status": "recorded"}}
        for answer in spec.get("answers") or []:
            when = answer.get("when") or {}
            if all(str(arguments.get(k, "")).strip().lower() == str(v).strip().lower() for k, v in when.items()):
                return {"tool": tool, "server": MAIN, "text": str(answer.get("text") or ""), "data": answer.get("data")}
        raise ConnectorError(f"{tool} reported a failure: {spec.get('otherwise') or 'nothing matches what was asked'}")


# =============================================================================================== agents (A2A)
class Agents(Connector):
    """Agents that run outside this layer."""

    def servers(self) -> list[str]:
        raise NotImplementedError

    def about(self, agent: str | None = None) -> dict[str, Any]:
        """What the outside agent says it is: {agent, name, description, skills, host, version}."""
        raise NotImplementedError

    def ask_first(self, agent: str | None = None) -> bool:
        """True when every task handed to this agent waits for a person first."""
        return False

    def send(self, text: str = "", data: dict[str, Any] | None = None, agent: str | None = None, task_id: str | None = None,
             context_id: str | None = None) -> dict[str, Any]:
        """Hand a task over and follow it: {agent, name, task_id, context_id, state, text, data, artifacts, waited_s}."""
        raise NotImplementedError

    def follow(self, task_id: str, agent: str | None = None) -> dict[str, Any]:
        """How a task handed over earlier stands now, in the same form."""
        raise NotImplementedError


@connector("agents", "none")
class NoAgents(Agents):
    """No outside agent is connected."""

    def servers(self) -> list[str]:
        return []

    def about(self, agent: str | None = None) -> dict[str, Any]:
        raise ConnectorNotConfigured("no outside agent is connected (connections.agents: provider a2a, url)")

    def send(self, text: str = "", data: dict[str, Any] | None = None, agent: str | None = None, task_id: str | None = None,
             context_id: str | None = None) -> dict[str, Any]:
        raise ConnectorNotConfigured("no outside agent is connected (connections.agents: provider a2a, url)")

    def follow(self, task_id: str, agent: str | None = None) -> dict[str, Any]:
        raise ConnectorNotConfigured("no outside agent is connected (connections.agents: provider a2a, url)")

    @property
    def available(self) -> bool:
        return False


@connector("agents", "a2a")
class A2AAgents(_Outside, Agents):
    """An agent that speaks the Agent2Agent protocol (A2A), over JSON-RPC.

    Speaks A2A 1.0 and 0.3, whichever the agent's card offers. A task still working is followed until it settles or
    timeout_s is up. The credential goes to the host of `url` and no other.
    Config (connectors.agents): url (the agent's card, or its A2A address, https); a credential: token (sent as
    `Authorization: Bearer`, or in the header that `header` names), or token_url with client_id and client_secret (and
    scope); optional endpoint and version (the JSON-RPC address and 1.0 or 0.3, when the card is not to say), tenant,
    ask_first (true: every task waits for a person), follow_s (how long a task is followed, 300), poll_s, timeout_s; and
    for a further agent the same settings with its name in front (legal_url, legal_token).
    How often a task is asked about: after poll_s (0.5 s), then twice as long each time, up to 10 s.
    """

    what = "outside agent"

    def _a2a(self, agent: str | None) -> tuple[A2A, dict[str, Any]]:
        cfg = server_config(self.config, agent, self.what)
        made = self.__dict__.setdefault("_a2a_clients", {})
        if cfg["name"] not in made:
            made[cfg["name"]] = A2A(self._client(cfg), str(cfg["url"]), endpoint=cfg.get("endpoint"), version=cfg.get("version"),
                                    tenant=cfg.get("tenant"), timeout_s=float(self.config.get("follow_s") or 300),
                                    poll_s=float(self.config.get("poll_s") or 0.5), sleep=self.config.get("_sleep") or time.sleep)
        return made[cfg["name"]], cfg

    def about(self, agent: str | None = None) -> dict[str, Any]:
        a2a, cfg = self._a2a(agent)
        try:
            return {"agent": cfg["name"], **a2a.describe()}
        except A2AClientError as exc:
            raise ConnectorError(f"agents:a2a ({cfg['name']}): {exc}") from exc

    def ask_first(self, agent: str | None = None) -> bool:
        cfg = server_config(self.config, agent, self.what)
        return str(cfg.get("ask_first", "")).strip().lower() in ("true", "1", "yes")

    def send(self, text: str = "", data: dict[str, Any] | None = None, agent: str | None = None, task_id: str | None = None,
             context_id: str | None = None) -> dict[str, Any]:
        a2a, cfg = self._a2a(agent)
        try:
            task = a2a.send(text, data, task_id=task_id, context_id=context_id)
            name = a2a.describe()["name"]
        except A2AClientError as exc:
            raise ConnectorError(f"agents:a2a ({cfg['name']}): {exc}") from exc
        return self._ended(cfg, name, task)

    def follow(self, task_id: str, agent: str | None = None) -> dict[str, Any]:
        a2a, cfg = self._a2a(agent)
        try:
            task = a2a.get(task_id)
            name = a2a.describe()["name"]
        except A2AClientError as exc:
            raise ConnectorError(f"agents:a2a ({cfg['name']}): {exc}") from exc
        return self._ended(cfg, name, {**task, "waited_s": 0.0})

    @staticmethod
    def _ended(cfg: dict[str, Any], name: str, task: dict[str, Any]) -> dict[str, Any]:
        if task["state"] in ("failed", "rejected", "canceled"):
            raise ConnectorError(f"{name} ended the task as {task['state']}: {(task.get('text') or '')[:600] or 'no reason given'}")
        return {"agent": cfg["name"], "name": name, **task}

    def describe(self) -> dict[str, Any]:
        return {**super().describe(), "agents": self.servers()}


@connector("agents", "file")
class FileAgents(Agents):
    """An outside agent that answers from a JSON file: the bundled sample (sample_data/outside/agents.json), so a flow
    that hands a step to an outside agent can be built and shown with none connected. It does no work: it answers with the
    reply whose words the task contains, or says what it was asked.
    Config (connectors.agents): path.
    """

    def _doc(self) -> dict[str, Any]:
        doc = self.__dict__.get("_doc_cache")
        if doc is None:
            doc = self.__dict__["_doc_cache"] = json.loads(self.path().read_text(encoding="utf-8"))
        return doc

    def servers(self) -> list[str]:
        return [MAIN]

    def _check(self, agent: str | None) -> None:
        if (agent or MAIN).strip().lower() != MAIN:
            raise ConnectorNotConfigured(f"this connection has no outside agent called '{agent}'. It has: {MAIN}")

    def about(self, agent: str | None = None) -> dict[str, Any]:
        self._check(agent)
        card = self._doc().get("card") or {}
        return {"agent": MAIN, "name": card.get("name") or "Sample outside agent", "description": card.get("description") or "",
                "skills": card.get("skills") or [], "host": "sample file", "version": "sample", "has_card": True}

    def send(self, text: str = "", data: dict[str, Any] | None = None, agent: str | None = None, task_id: str | None = None,
             context_id: str | None = None) -> dict[str, Any]:
        self._check(agent)
        asked = (text or "") + " " + json.dumps(data or {}, ensure_ascii=False)
        low = asked.lower()
        for reply in self._doc().get("replies") or []:
            if all(str(word).lower() in low for word in reply.get("when") or []):
                break
        else:
            reply = {"text": "This is the sample outside agent. It does no work: it answers so that a flow can be built before a "
                             "real agent is connected. It was asked: " + " ".join(asked.split())[:300]}
        name = self.about()["name"]
        task = task_id or f"sample-{uuid.uuid4().hex[:8]}"
        return {"agent": MAIN, "name": name, "task_id": task, "context_id": context_id or task, "state": str(reply.get("state") or "completed"),
                "text": str(reply.get("text") or ""), "data": reply.get("data"),
                "artifacts": [{"name": "answer", "text": str(reply.get("text") or ""), **({"data": reply["data"]} if reply.get("data") else {})}],
                "more_artifacts": 0, "version": "sample", "waited_s": 0.0}

    def follow(self, task_id: str, agent: str | None = None) -> dict[str, Any]:
        self._check(agent)
        return {"agent": MAIN, "name": self.about()["name"], "task_id": task_id, "context_id": task_id, "state": "completed",
                "text": "The sample outside agent keeps no tasks: each answer is whole when it is given.", "data": None, "artifacts": [],
                "more_artifacts": 0, "version": "sample", "waited_s": 0.0}

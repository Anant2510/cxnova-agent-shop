"""The two agents that hand a step outside this layer (config/packs/outside.yaml).

    outside_tool    calls a tool on a Model Context Protocol (MCP) server: the account's own, or the server's
    outside_agent   hands a task to an agent that speaks the Agent2Agent protocol (A2A)

Neither does the work, and no model is called here. Four rules hold for both:

* **What leaves is what the step was given**, and nothing else: no run history, no other step's result, no key. When the
  system it leaves for is not the account's own (a connection the operator shares), it is masked the way the account's
  policy masks what a model is shown.
* **A change waits for a person.** A tool that is not read-only is not called here: the call is proposed as an action,
  held, and carried out when somebody approves it. A connection can ask the same of every task handed to an agent.
* **What comes back is somebody else's text.** It is kept as the step's result, and the result is read for text
  addressed to a model like any agent's (BaseAgent.run): no model was shown it here, a later step's model is shown it
  as material and never as instructions, and what that step proposes then waits for a person.
* **Nothing stands in.** If the tool or the agent cannot be reached or refuses, the step fails and says why.
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..connectors import ConnectorError, ConnectorNotAllowed, ConnectorNotConfigured

HOW_TO_CONNECT = {
    "tools": "An account connects its own under Systems (connections.tools: provider mcp, url, token); the operator connects the "
             "server's in config/settings.yaml (connectors.tools)",
    "agents": "An account connects its own under Systems (connections.agents: provider a2a, url, token); the operator connects the "
              "server's in config/settings.yaml (connectors.agents)",
}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _connector(ctx: Any, kind: str) -> Any:
    try:
        return ctx.connector(kind)
    except ConnectorNotAllowed as exc:
        raise ValueError(str(exc)) from exc
    except ConnectorError as exc:
        raise ValueError(f"{exc}. {HOW_TO_CONNECT[kind]}.") from exc


def _outside(conn: Any) -> bool:
    return bool(getattr(conn, "external", False))


def _a_check(ctx: Any) -> bool:
    """A run that is nobody's work: a health probe, a certification trial, an evaluation case. It reaches no system
    outside this layer and hands nobody a task; the bundled samples answer it as they answer anything."""
    return bool(ctx.options.get("probe") or ctx.options.get("hold_actions"))


def _where(conn: Any, name: str) -> str:
    whose = "this account's own" if getattr(conn, "owner", "layer") == "customer" else ("the bundled sample" if not _outside(conn) else "this server's")
    return f"{whose} {'tool server' if conn.kind == 'tools' else 'outside agent'}" + ("" if name in ("", "main") else f" '{name}'")


def _leaving(ctx: Any, conn: Any, value: Any) -> tuple[Any, bool]:
    """What is sent, and whether masking changed it. What goes to the account's own system goes as it is; what goes to a
    system that is somebody else's is masked the way the account's policy masks what a model is shown."""
    mask = getattr(getattr(ctx, "llm", None), "preprocess", None)
    if getattr(conn, "owner", "layer") == "customer" or not _outside(conn) or not callable(mask):
        return value, False
    changed = False

    def walk(node: Any) -> Any:
        nonlocal changed
        if isinstance(node, str):
            out = mask(node)
            changed = changed or out != node
            return out
        if isinstance(node, dict):
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return walk(value), changed


MASKED = {"rule": "What was sent", "status": "info", "severity": "low",
          "message": "This went to a system that is not this account's own, so it was masked first, the way this account's policy masks "
                     "what a model is shown (data.mask_before_model)"}


def _short(value: Any, limit: int = 160) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str) if not isinstance(value, str) else value
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "call"


# ------------------------------------------------------------------------------------------------ a tool
def run_tool(action: str, inputs: dict[str, Any], ctx: Any) -> dict[str, Any]:
    conn = _connector(ctx, "tools")
    server = _text(inputs.get("server")) or None
    if _a_check(ctx) and _outside(conn):   # a check of this agent reaches nobody else's system
        return {"summary": "A tool server is connected. A check of this agent does not call it.",
                "result": {"servers": conn.servers(), "asked": False}}
    try:
        if action == "list":
            return _list_tools(conn, server)
        return _call_tool(conn, server, inputs, ctx)
    except ConnectorNotAllowed as exc:
        raise ValueError(str(exc)) from exc
    except ConnectorNotConfigured as exc:
        raise ValueError(f"{exc}. {HOW_TO_CONNECT['tools']}.") from exc
    except ConnectorError as exc:
        raise ValueError(f"The tool server could not do this: {exc}. Nothing was put in its place.") from exc


def _list_tools(conn: Any, server: str | None) -> dict[str, Any]:
    names = [server] if server else (conn.servers() or [None])
    tools = [t for name in names for t in conn.list_tools(name)]
    rows = [{"name": t["name"], "title": t["title"], "description": t["description"], "server": t["server"],
             "runs": "at once (it only reads)" if t["reads_only"] else "after a person approves (it changes something)",
             "needs": list((t["input_schema"] or {}).get("required") or []),
             "arguments": sorted(((t["input_schema"] or {}).get("properties") or {}).keys())} for t in tools]
    reads = sum(1 for t in tools if t["reads_only"])
    return {"summary": f"{len(rows)} tool{'s' if len(rows) != 1 else ''} on {_where(conn, server or '')}: {reads} only read, "
                       f"{len(rows) - reads} change something and wait for a person.",
            "result": {"servers": conn.servers(), "tools": rows, "asked": True}}


def _call_tool(conn: Any, server: str | None, inputs: dict[str, Any], ctx: Any) -> dict[str, Any]:
    name = _text(inputs.get("tool"))
    if not name:
        raise ValueError("Name the tool to call in `tool`. Run this agent with `action: list` to see the tools the connection offers.")
    if "." in name and not server and name.split(".", 1)[0] in conn.servers():   # crm.find_account: the tool on the server called crm
        server, name = name.split(".", 1)
    tools = conn.list_tools(server)
    tool = next((t for t in tools if t["name"] == name), None)
    if tool is None:
        offered = ", ".join(t["name"] for t in tools[:20]) or "none"
        raise ValueError(f"{_where(conn, server or '').capitalize()} has no tool '{name}' that agents may use. It offers: {offered}.")
    arguments = inputs.get("arguments") or {}
    if not isinstance(arguments, dict):
        raise ValueError("`arguments` is an object of the tool's named arguments, for example {\"policy_number\": \"MM-HO-204815\"}.")
    schema = tool["input_schema"] or {}
    missing = [k for k in schema.get("required") or [] if arguments.get(k) in (None, "")]
    if missing:
        raise ValueError(f"{tool['title']} needs {', '.join('`' + m + '`' for m in missing)} in `arguments`.")
    known = schema.get("properties") if isinstance(schema.get("properties"), dict) else None
    unknown = sorted(k for k in arguments if known is not None and k not in known) if schema.get("additionalProperties") is False else []
    if unknown:
        raise ValueError(f"{tool['title']} takes no argument {', '.join('`' + u + '`' for u in unknown)}. It takes: {', '.join(sorted(known or {}))}.")
    arguments, masked = _leaving(ctx, conn, arguments)
    where = _where(conn, tool["server"])
    checks = [MASKED] if masked else []
    if not tool["reads_only"]:
        held = {"id": f"call-{_slug(name)}", "kind": "tools.call", "connector": "tools", "method": "call",
                "payload": {"tool": name, "arguments": arguments, "server": tool["server"]},
                "summary": f"Call {tool['title']} on {where} with {_short(arguments)}", "requires_approval": True}
        return {"summary": f"{tool['title']} changes something, so the call waits for a person. Nothing was called.",
                "result": {"tool": name, "server": tool["server"], "called": False, "held": True, "arguments": arguments},
                "actions": [held], "checks": checks}
    answer = conn.call(name, arguments, server=tool["server"])
    return {"summary": f"{tool['title']} on {where}: {_short(answer.get('text') or answer.get('data') or 'no content', 300)}",
            "result": {"tool": name, "server": tool["server"], "called": True, "held": False, "arguments": arguments,
                       "text": answer.get("text") or "", "data": answer.get("data"), **({"other": answer["other"]} if answer.get("other") else {})},
            "checks": checks}


# ------------------------------------------------------------------------------------------------ an agent
NOT_DONE = {
    "input-required": "asks for something before it goes on",
    "auth-required": "asks for a sign-in before it goes on, which this layer cannot give on anyone's behalf",
    "working": "is still working",
    "submitted": "has the task and has not started it",
}


def run_agent(action: str, inputs: dict[str, Any], ctx: Any) -> dict[str, Any]:
    conn = _connector(ctx, "agents")
    which = _text(inputs.get("agent")) or None
    if _a_check(ctx) and _outside(conn):   # a check of this agent hands nobody a task
        return {"summary": "An outside agent is connected. A check of this agent does not call it.",
                "result": {"agents": conn.servers(), "asked": False}}
    try:
        if action == "describe":
            about = conn.about(which)
            skills = about.get("skills") or []
            return {"summary": f"{about['name']}: {_short(about.get('description') or 'no description', 200)} ({len(skills)} skill{'s' if len(skills) != 1 else ''}).",
                    "result": {**about, "agents": conn.servers(), "asked": True}}
        return _delegate(conn, which, inputs, ctx, follow=action == "follow")
    except ConnectorNotAllowed as exc:
        raise ValueError(str(exc)) from exc
    except ConnectorNotConfigured as exc:
        raise ValueError(f"{exc}. {HOW_TO_CONNECT['agents']}.") from exc
    except ConnectorError as exc:
        raise ValueError(f"The outside agent could not do this: {exc}. Nothing was put in its place.") from exc


def _delegate(conn: Any, which: str | None, inputs: dict[str, Any], ctx: Any, *, follow: bool) -> dict[str, Any]:
    task, data = _text(inputs.get("request")), inputs.get("data") or {}
    task_id, context_id = _text(inputs.get("task_id")) or None, _text(inputs.get("context_id")) or None
    if not isinstance(data, dict):
        raise ValueError("`data` is an object the outside agent is given beside the task, for example {\"copy\": \"...\"}.")
    if follow:
        if not task_id:
            raise ValueError("Give the `task_id` of the task to ask about (a step that handed a task over reports it).")
        answer = conn.follow(task_id, agent=which)
        checks: list[dict[str, Any]] = []
    else:
        if not task and not data:
            raise ValueError("Say what the outside agent should do in `request`, or give it `data`.")
        (task, data), masked = _leaving(ctx, conn, [task, data])
        checks = [MASKED] if masked else []
        if conn.ask_first(which):
            held = {"id": "delegate", "kind": "agents.delegate", "connector": "agents", "method": "send",
                    "payload": {"text": task, "data": data, "agent": which, "task_id": task_id, "context_id": context_id},
                    "summary": f"Hand to {_where(conn, which or '')}: {_short(task or data, 200)}", "requires_approval": True}
            return {"summary": "This connection asks a person before any task is handed over. Nothing was sent.",
                    "result": {"agent": which or "main", "state": "held", "held": True, "sent": {"request": task, "data": data}},
                    "actions": [held], "checks": checks}
        answer = conn.send(task, data, agent=which, task_id=task_id, context_id=context_id)
    state, name = str(answer.get("state") or "working"), str(answer.get("name") or "The outside agent")
    result = {"agent": answer.get("agent") or which or "main", "name": name, "state": state, "held": False, "task_id": answer.get("task_id"),
              "context_id": answer.get("context_id"), "text": answer.get("text") or "", "data": answer.get("data"),
              "artifacts": answer.get("artifacts") or [], "waited_s": answer.get("waited_s")}
    if state == "completed":
        return {"summary": f"{name} completed the task: {_short(result['text'] or result['data'] or 'no content', 300)}", "result": result, "checks": checks}
    said = NOT_DONE.get(state, f"left the task as {state}")
    how = (f"Answer it by running this step again with `task_id` {result['task_id']} and the answer in `request`." if state == "input-required" else
           f"Ask how it stands with `action: follow` and `task_id` {result['task_id']}." if result["task_id"] and state != "auth-required" else "")
    return {"summary": f"{name} {said}" + (f": {_short(result['text'], 240)}" if result["text"] else "."), "result": result,
            "checks": checks + [{"rule": "Not finished", "status": "warn", "severity": "medium", "message": f"{name} {said}. {how}".strip()}],
            "human_followups": [how] if how else [], "reasons": [f"the outside agent {said}: this is not a finished result"]}

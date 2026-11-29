"""A client for an agent that speaks the Agent2Agent protocol (A2A), over its JSON-RPC binding.

It speaks the two versions this layer's own A2A endpoint answers:

* **1.0**: `SendMessage`, `GetTask`; a part is told by the member it carries (`text`, `data`); a state is
  `TASK_STATE_COMPLETED`; the answer to SendMessage is `{"task": ...}` or `{"message": ...}`; `A2A-Version: 1.0`.
* **0.3**: `message/send`, `tasks/get`; parts and results carry `kind`; a state is `completed`.

Which one, and where, is read from the agent's card (`supportedInterfaces` of a 1.0 card; `url` and `preferredTransport`
of a 0.3 one). No streaming and no push notifications. A send asks the agent to answer at once with the task as it
stands (1.0 `returnImmediately`, 0.3 `blocking: false`), so no request is held open while the agent works and the
task's id is known from the start; the task is then followed with GetTask until it settles or the time allowed is up.

The credential a connection carries goes to the host it was configured for and to no other: a card that names an
endpoint on another host is refused unless the connection names that endpoint itself.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any
from urllib.parse import urlsplit

V1, V03 = "1.0", "0.3"
WELL_KNOWN = "/.well-known/agent-card.json"
SETTLED = ("completed", "failed", "canceled", "rejected")
WAITING = ("input-required", "auth-required")          # the agent stopped and wants something from the caller
MAX_REPLY = 2_000_000
MAX_TEXT = 100_000
MAX_ARTIFACTS = 20


class A2AClientError(RuntimeError):
    """The agent could not be asked, or what it answered is not an answer this client can use."""


def origin(url: str) -> tuple[str, str, int]:
    parts = urlsplit(str(url))
    return (parts.scheme.lower(), (parts.hostname or "").lower(), parts.port or (443 if parts.scheme.lower() == "https" else 80))


def _version(value: Any) -> str:
    return ".".join(str(value or "").split(".")[:2])


def interfaces(card: dict[str, Any]) -> list[dict[str, Any]]:
    """Where a card says the agent can be reached, whichever version wrote the card: [{url, binding, version, tenant}]."""
    out = []
    for i in card.get("supportedInterfaces") or []:
        if isinstance(i, dict) and i.get("url"):
            out.append({"url": str(i["url"]), "binding": str(i.get("protocolBinding") or "").upper(),
                        "version": _version(i.get("protocolVersion") or V1), "tenant": i.get("tenant")})
    if card.get("url"):   # a 0.3 card (a 1.0 card written for 0.3 readers carries these beside its interfaces)
        version = _version(card.get("protocolVersion") or V03)
        out.append({"url": str(card["url"]), "binding": str(card.get("preferredTransport") or "JSONRPC").upper(), "version": version, "tenant": None})
        for i in card.get("additionalInterfaces") or []:
            if isinstance(i, dict) and i.get("url"):
                out.append({"url": str(i["url"]), "binding": str(i.get("transport") or "").upper(), "version": version, "tenant": None})
    return out


def choose(card: dict[str, Any]) -> dict[str, Any]:
    """The interface this client uses: JSON-RPC, version 1.0 before 0.3."""
    offered = interfaces(card)
    for version in (V1, V03):
        for i in offered:
            if i["binding"] == "JSONRPC" and i["version"] == version:
                return i
    said = ", ".join(sorted({f"{i['binding'] or '?'} {i['version']}" for i in offered})) or "none"
    raise A2AClientError(f"the agent's card offers no JSON-RPC interface in A2A 1.0 or 0.3 (it offers: {said})")


def state_of(value: Any) -> str:
    """A task state in one spelling: completed, failed, canceled, rejected, input-required, auth-required, working, submitted."""
    text = str(value or "").strip()
    if text.upper().startswith("TASK_STATE_"):
        text = text[len("TASK_STATE_"):].replace("_", "-")
    text = text.lower()
    return "working" if text in ("", "unspecified", "unknown") else text


def _parts(message_or_artifact: Any) -> tuple[str, list[Any], list[dict[str, Any]]]:
    """The text, the data values and what else (files, links: named, not carried) of a message or an artifact."""
    text, data, other = [], [], []
    for part in (message_or_artifact or {}).get("parts") or [] if isinstance(message_or_artifact, dict) else []:
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("text"), str):
            text.append(part["text"])
        elif "data" in part and part.get("kind") in (None, "data"):
            data.append(part["data"])
        elif part.get("url") or part.get("raw") or part.get("file"):
            file = part.get("file") if isinstance(part.get("file"), dict) else {}
            other.append({"url": part.get("url") or file.get("uri"), "name": part.get("filename") or file.get("name"),
                          "mediaType": part.get("mediaType") or file.get("mimeType"),
                          "bytes": len(str(part.get("raw") or file.get("bytes") or "")) * 3 // 4})
    return "\n".join(t for t in text if t).strip(), data, other


def settle(result: Any, v1: bool) -> dict[str, Any]:
    """What a send or a get answered, in one form: {task_id, context_id, state, text, data, artifacts}."""
    if not isinstance(result, dict):
        raise A2AClientError("the agent's answer is not a task or a message")
    if v1:
        task, message = result.get("task"), result.get("message")
        if task is None and message is None and "status" in result:   # GetTask answers with the task itself
            task = result
    else:
        task = result if result.get("kind") == "task" or "status" in result else None
        message = result if task is None and (result.get("kind") == "message" or "parts" in result) else None
    if isinstance(task, dict):
        status = task.get("status") if isinstance(task.get("status"), dict) else {}
        said, _, _ = _parts(status.get("message"))
        artifacts = []
        for art in (task.get("artifacts") or [])[:MAX_ARTIFACTS]:
            text, data, other = _parts(art)
            artifacts.append({k: v for k, v in {"id": art.get("artifactId"), "name": art.get("name"), "text": text[:MAX_TEXT],
                                                "data": data[0] if len(data) == 1 else (data or None), "other": other or None}.items() if v not in (None, "")})
        body = "\n\n".join(t for t in [said, *[a.get("text", "") for a in artifacts]] if t)
        first = next((a["data"] for a in artifacts if isinstance(a.get("data"), dict)), None)
        return {"task_id": task.get("id"), "context_id": task.get("contextId"), "state": state_of(status.get("state")),
                "text": body[:MAX_TEXT], "data": first, "artifacts": artifacts,
                "more_artifacts": max(0, len(task.get("artifacts") or []) - MAX_ARTIFACTS)}
    if isinstance(message, dict):   # the agent answered at once, without making a task
        text, data, _ = _parts(message)
        return {"task_id": message.get("taskId"), "context_id": message.get("contextId"), "state": "completed", "text": text[:MAX_TEXT],
                "data": next((d for d in data if isinstance(d, dict)), None), "artifacts": [], "more_artifacts": 0}
    raise A2AClientError("the agent's answer is not a task or a message")


class A2A:
    """One outside agent, as `http` (an httpx.Client that already carries the credential and decides where it may go)
    reaches it. `url` is the agent's card, or its address; `endpoint` (with `version`) names the JSON-RPC address outright."""

    def __init__(self, http: Any, url: str, *, endpoint: str | None = None, version: str | None = None, tenant: str | None = None,
                 timeout_s: float = 300.0, poll_s: float = 0.5, sleep: Any = time.sleep):
        self.http, self.url, self.endpoint = http, str(url).strip(), (str(endpoint).strip() if endpoint else None)
        self.version = _version(version) if version else None
        self.tenant, self.timeout_s, self.poll_s, self.sleep = tenant, float(timeout_s), float(poll_s), sleep
        self._card: dict[str, Any] | None = None
        self._at: tuple[str, str, str | None] | None = None

    # ---- the card ----------------------------------------------------------------------------------
    def card(self) -> dict[str, Any]:
        """The agent's card, or {} when there is none to read (then `endpoint`, or the address itself, is where it is asked)."""
        if self._card is None:
            base = self.url.rstrip("/")
            scheme, host, _ = origin(self.url)
            tried = [self.url] if self.url.lower().split("?")[0].endswith(".json") else [base + WELL_KNOWN]
            root = f"{scheme}://{urlsplit(self.url).netloc}{WELL_KNOWN}"
            if root not in tried:
                tried.append(root)
            self._card = {}
            for address in tried:
                try:
                    resp = self.http.get(address, headers={"accept": "application/json"})
                except Exception as exc:  # noqa: BLE001
                    raise A2AClientError(f"the agent could not be reached ({type(exc).__name__}: {str(exc).split('?')[0][:200]})") from exc
                if resp.status_code in (401, 403):
                    raise A2AClientError(f"the agent refused the credential when its card was asked for (HTTP {resp.status_code})")
                found = _json(resp.content[:MAX_REPLY]) if resp.status_code == 200 else None
                if isinstance(found, dict) and (found.get("supportedInterfaces") or found.get("url") or found.get("skills")):
                    self._card = found
                    break
        return self._card

    def where(self) -> tuple[str, str, str | None]:
        """(the JSON-RPC address, the protocol version, the tenant to name) for this agent."""
        if self._at is None:
            if self.endpoint:   # named outright by the connection: the card is not asked where
                self._at = (self.endpoint, self.version or V1, self.tenant)
            else:
                card = self.card()
                if card:
                    chosen = choose(card)
                    if origin(chosen["url"]) != origin(self.url):
                        raise A2AClientError(f"the card at {origin(self.url)[1]} names an address on {origin(chosen['url'])[1] or 'another host'}. "
                                             f"The credential of this connection goes only to the host it was given for: set `endpoint` to "
                                             f"that address if it is right")
                    self._at = (chosen["url"], chosen["version"], self.tenant or chosen.get("tenant"))
                else:
                    self._at = (self.url, self.version or V1, self.tenant)
        return self._at

    def describe(self) -> dict[str, Any]:
        """What the agent says it is, for a person: its name, what it does and its skills."""
        card = self.card()
        address, version, _ = self.where()
        return {"name": card.get("name") or origin(address)[1], "description": card.get("description") or "", "version": version,
                "host": origin(address)[1], "has_card": bool(card),
                "skills": [{"id": s.get("id"), "name": s.get("name"), "description": s.get("description")} for s in card.get("skills") or [] if isinstance(s, dict)][:60]}

    # ---- asking ------------------------------------------------------------------------------------
    def _rpc(self, method: str, params: dict[str, Any]) -> Any:
        address, version, tenant = self.where()
        if version == V1 and tenant:
            params = {**params, "tenant": tenant}
        headers = {"content-type": "application/json", "accept": "application/json", **({"a2a-version": V1} if version == V1 else {})}
        try:
            resp = self.http.post(address, json={"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": params}, headers=headers)
        except Exception as exc:  # noqa: BLE001
            raise A2AClientError(f"the agent could not be reached ({type(exc).__name__}: {str(exc).split('?')[0][:200]})") from exc
        if resp.status_code in (401, 403):
            raise A2AClientError(f"the agent refused the credential (HTTP {resp.status_code})")
        if len(resp.content) > MAX_REPLY:
            raise A2AClientError(f"the agent's answer is larger than {MAX_REPLY // 1_000_000} MB")
        msg = _json(resp.content)
        if not isinstance(msg, dict) or ("result" not in msg and "error" not in msg):
            raise A2AClientError(f"nothing at this address answers as an A2A agent (HTTP {resp.status_code})")
        if "error" in msg:
            error = msg["error"] if isinstance(msg["error"], dict) else {}
            reason = next((d.get("reason") for d in error.get("data") or [] if isinstance(d, dict) and d.get("reason")), None) \
                if isinstance(error.get("data"), list) else None
            raise A2AClientError(f"{str(error.get('message') or 'the agent refused the request')[:400]}"
                                 f" ({reason or 'code ' + str(error.get('code'))})")
        return msg["result"]

    def get(self, task_id: str) -> dict[str, Any]:
        _, version, _ = self.where()
        return settle(self._rpc("GetTask" if version == V1 else "tasks/get", {"id": task_id}), version == V1)

    def send(self, text: str = "", data: dict[str, Any] | None = None, *, task_id: str | None = None, context_id: str | None = None,
             wait: bool = True) -> dict[str, Any]:
        """Send a message (the task in words, and data beside it) and follow the task until it settles, asks for
        something, or the time allowed is up. `task_id` continues a task that asked for something."""
        _, version, _ = self.where()
        v1 = version == V1
        parts: list[dict[str, Any]] = []
        if text:
            parts.append({"text": text} if v1 else {"kind": "text", "text": text})
        if data:
            parts.append({"data": data, "mediaType": "application/json"} if v1 else {"kind": "data", "data": data})
        if not parts:
            raise A2AClientError("there is nothing to send: give the task in words, or data")
        message: dict[str, Any] = {"messageId": uuid.uuid4().hex, "role": "ROLE_USER" if v1 else "user", "parts": parts}
        if not v1:
            message["kind"] = "message"
        if task_id:
            message["taskId"] = task_id
        if context_id:
            message["contextId"] = context_id
        config: dict[str, Any] = {"acceptedOutputModes": ["text/plain", "application/json"],
                                  **({"returnImmediately": True} if v1 else {"blocking": False})}
        started = time.monotonic()
        task = settle(self._rpc("SendMessage" if v1 else "message/send", {"message": message, "configuration": config}), v1)
        pause = self.poll_s
        while wait and task["state"] not in SETTLED + WAITING and task.get("task_id"):
            if time.monotonic() - started + pause > self.timeout_s:
                break
            self.sleep(pause)
            pause = min(pause * 2, 10.0)   # asked again a little later each time: a short task is back soon, a long one is not hammered
            task = self.get(str(task["task_id"]))
        task["version"] = version
        task["waited_s"] = round(time.monotonic() - started, 1)
        return task


def _json(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8")) if raw and raw.strip() else None
    except (ValueError, UnicodeDecodeError):
        return None

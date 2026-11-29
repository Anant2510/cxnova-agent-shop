"""A client for tools on a Model Context Protocol (MCP) server, over Streamable HTTP.

It speaks both generations of the protocol, because servers of both are in use:

* **2026-07-28**: no handshake and no session. Every request says which revision it speaks and who sends it (`_meta`),
  and mirrors its method and the tool's name into headers (`Mcp-Method`, `Mcp-Name`, and `Mcp-Param-<Name>` for a tool
  parameter its schema marks with `x-mcp-header`).
* **2025-03-26 to 2025-11-25**: `initialize`, then `notifications/initialized`, then requests that carry the revision
  the server chose and the session it gave, if it gave one.

Which one a server speaks is found by asking the new way first (`server/discover`) and falling back to the handshake
when the server does not answer as a 2026-07-28 server does, as the specification says to.

This client declares no capabilities: it gives no sampling, no elicitation and no roots, so a tool that needs input from
a person or a model mid-call is reported as one this layer cannot run. It follows no redirect to another host with its
credential (the HTTP client it is given decides where requests may go) and reads at most MAX_REPLY bytes of an answer.
"""

from __future__ import annotations

import base64
import json
import re
from typing import Any

MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26")      # revisions with the initialize handshake, newest first
META = "io.modelcontextprotocol/"
MODERN_ERRORS = {-32020: "header mismatch", -32021: "missing client capability", -32022: "unsupported protocol version"}
MAX_REPLY = 2_000_000          # bytes of one answer: a tool's result is material for a step, not a file transfer
MAX_TOOLS = 500
_TOKEN = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")    # an HTTP field name (RFC 9110, 5.1)
_SAFE_INT = 2 ** 53 - 1


class McpError(RuntimeError):
    """The server could not be asked, or what it answered is not an answer this client can use."""


def header_value(value: Any) -> str:
    """A value as an HTTP header carries it (2026-07-28, "Value Encoding"): text as it is, a whole number in decimal, true
    or false in lower case; and anything that is not plain visible ASCII, or has spaces at its ends, or looks like the
    encoded form itself, as =?base64?<UTF-8 in Base64>?=."""
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, int):
        if abs(value) > _SAFE_INT:
            raise McpError(f"{value} is outside the whole numbers a header parameter may carry")
        text = str(value)
    else:
        text = str(value)
    plain = all(ch in " \t" or 0x21 <= ord(ch) <= 0x7E for ch in text) and text == text.strip(" \t")
    if plain and not (text.startswith("=?base64?") and text.endswith("?=")):
        return text
    return "=?base64?" + base64.b64encode(text.encode("utf-8")).decode("ascii") + "?="


def param_headers(schema: Any) -> dict[tuple[str, ...], str]:
    """The tool parameters a server wants mirrored into headers: {path of property names: header name part}. Raises
    ValueError when an `x-mcp-header` in the schema breaks the rules (then the tool is not offered at all)."""
    found: dict[tuple[str, ...], str] = {}

    def reachable(node: Any, path: tuple[str, ...]) -> None:
        if not isinstance(node, dict):
            return
        for name, prop in (node.get("properties") or {}).items() if isinstance(node.get("properties"), dict) else ():
            if not isinstance(prop, dict):
                continue
            here = (*path, str(name))
            if "x-mcp-header" in prop:
                mark = prop["x-mcp-header"]
                if not isinstance(mark, str) or not mark or not _TOKEN.match(mark):
                    raise ValueError(f"x-mcp-header on '{'.'.join(here)}' is not a header name")
                if prop.get("type") not in ("string", "integer", "boolean"):
                    raise ValueError(f"x-mcp-header on '{'.'.join(here)}' is on a parameter that is not text, a whole number or true/false")
                if mark.lower() in {m.lower() for m in found.values()}:
                    raise ValueError(f"x-mcp-header '{mark}' is used twice")
                found[here] = mark
            reachable(prop, here)

    def count(node: Any) -> int:
        if isinstance(node, dict):
            return ("x-mcp-header" in node) + sum(count(v) for v in node.values())
        if isinstance(node, list):
            return sum(count(v) for v in node)
        return 0

    reachable(schema, ())
    if count(schema) != len(found):   # one sits where a call's arguments cannot be read off by property names alone
        raise ValueError("an x-mcp-header sits where it cannot be read from a call's arguments (inside a list, a choice or a reference)")
    return found


def _at(arguments: Any, path: tuple[str, ...]) -> Any:
    for name in path:
        if not isinstance(arguments, dict) or name not in arguments:
            return None
        arguments = arguments[name]
    return arguments


def content_of(result: dict[str, Any]) -> dict[str, Any]:
    """A tool's result as a step keeps it: the text, the structured value, and what else came (named, never embedded)."""
    text: list[str] = []
    other: list[dict[str, Any]] = []
    for item in result.get("content") or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "")
        if kind == "text" and isinstance(item.get("text"), str):
            text.append(item["text"])
        elif kind == "resource" and isinstance((item.get("resource") or {}).get("text"), str):
            text.append(item["resource"]["text"])
            other.append({"type": "resource", "uri": (item.get("resource") or {}).get("uri")})
        elif kind == "resource_link":
            other.append({"type": "resource_link", "uri": item.get("uri"), "name": item.get("name")})
        elif kind:   # an image, audio, a file's bytes: named with its size, not carried into the run
            other.append({"type": kind, "mimeType": item.get("mimeType"), "bytes": len(str(item.get("data") or "")) * 3 // 4})
    out: dict[str, Any] = {"text": "\n".join(t for t in text if t).strip(), "is_error": bool(result.get("isError"))}
    if "structuredContent" in result:
        out["data"] = result["structuredContent"]
    if other:
        out["other"] = other
    return out


class Mcp:
    """One MCP server, as `http` (an httpx.Client that already carries the credential and decides where it may go)
    reaches it at `url`."""

    def __init__(self, http: Any, url: str, *, client: dict[str, str] | None = None, traceparent: Any = None):
        self.http, self.url = http, url
        self.traceparent = traceparent       # a function giving the W3C trace context to carry in `_meta`, when the run is traced
        self.client = client or {"name": "cxnova-agent-orchestration-layer", "version": "1"}
        self.era: str | None = None          # modern | legacy, once connect() has found out
        self.version: str | None = None
        self.session: str | None = None
        self.server: dict[str, Any] = {}
        self.rejected: dict[str, str] = {}   # tools the server lists that this client may not offer, and why
        self._tools: list[dict[str, Any]] | None = None
        self._ids = 0

    # ---- one request -------------------------------------------------------------------------------
    def _headers(self, method: str, name: str | None, modern: bool, extra: dict[str, str] | None) -> dict[str, str]:
        headers = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
        if modern:
            headers.update({"mcp-protocol-version": MODERN, "mcp-method": method})
            if name is not None:
                headers["mcp-name"] = header_value(name)
        else:
            if self.version and method != "initialize":
                headers["mcp-protocol-version"] = self.version
            if self.session:
                headers["mcp-session-id"] = self.session
        headers.update(extra or {})
        return headers

    def _exchange(self, method: str, params: dict[str, Any] | None, *, modern: bool, name: str | None = None,
                  extra: dict[str, str] | None = None, notify: bool = False) -> tuple[int, dict[str, Any] | None, Any]:
        """POST one message. Returns (HTTP status, the JSON-RPC answer to it or None, the response headers)."""
        params = dict(params or {})
        if modern:
            params["_meta"] = {**(params.get("_meta") or {}), META + "protocolVersion": MODERN, META + "clientInfo": self.client,
                               META + "clientCapabilities": {}}
            if self.traceparent is not None:   # the revision's own convention for carrying a trace on
                params["_meta"]["traceparent"] = self.traceparent()
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params or not notify:
            body["params"] = params
        if not notify:
            self._ids += 1
            body["id"] = self._ids
        try:
            with self.http.stream("POST", self.url, json=body, headers=self._headers(method, name, modern, extra)) as resp:
                kind = str(resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                if kind == "text/event-stream" and resp.status_code < 400:
                    return resp.status_code, self._from_stream(resp, body.get("id")), resp.headers
                raw = b""
                for chunk in resp.iter_bytes():
                    raw += chunk
                    if len(raw) > MAX_REPLY:
                        raise McpError(f"the server's answer to {method} is larger than {MAX_REPLY // 1_000_000} MB")
                return resp.status_code, _json(raw), resp.headers
        except McpError:
            raise
        except Exception as exc:  # noqa: BLE001 - the network, TLS, a refused address: said in words, without the URL's query
            raise McpError(f"the server could not be reached ({type(exc).__name__}: {str(exc).split('?')[0][:200]})") from exc

    @staticmethod
    def _from_stream(resp: Any, want: Any) -> dict[str, Any] | None:
        """The answer to request `want` from the request's event stream; progress and log notifications before it are passed over."""
        size, data = 0, []

        def answer() -> dict[str, Any] | None:
            msg = _json("\n".join(data).encode("utf-8")) if data else None
            data.clear()
            return msg if isinstance(msg, dict) and msg.get("id") == want and ("result" in msg or "error" in msg) else None

        for line in resp.iter_lines():
            size += len(line) + 1
            if size > MAX_REPLY:
                raise McpError(f"the server's answer is larger than {MAX_REPLY // 1_000_000} MB")
            if not line:
                found = answer()
                if found is not None:
                    return found
            else:   # "data: ..." carries the message; a comment (a keep-alive: a line that starts with a colon) has no field name
                field, _, value = line.partition(":")
                if field == "data":
                    data.append(value[1:] if value.startswith(" ") else value)
        return answer()

    # ---- which generation --------------------------------------------------------------------------
    def connect(self) -> "Mcp":
        if self.era:
            return self
        status, msg, _ = self._exchange("server/discover", {}, modern=True)
        if status in (401, 403):
            raise McpError(f"the server refused the credential (HTTP {status})")
        error = (msg or {}).get("error") if isinstance(msg, dict) else None
        if isinstance(msg, dict) and isinstance(msg.get("result"), dict):
            found = msg["result"]
            versions = [str(v) for v in found.get("supportedVersions") or []]
            if MODERN in versions or not versions:
                self.era, self.version = "modern", MODERN
                self.server = dict(found.get("serverInfo") or (found.get("_meta") or {}).get(META + "serverInfo") or {})
                return self
            if not any(v in LEGACY for v in versions):
                raise McpError(f"the server speaks MCP {', '.join(versions)}; this layer speaks {MODERN} and {', '.join(LEGACY)}")
        elif isinstance(error, dict) and error.get("code") in MODERN_ERRORS:
            supported = [str(v) for v in ((error.get("data") or {}).get("supported") or [])] if isinstance(error.get("data"), dict) else []
            if error.get("code") != -32022 or not any(v in LEGACY for v in supported):
                raise McpError(f"the server did not accept this layer's request ({MODERN_ERRORS[error['code']]}: {str(error.get('message'))[:200]})")
        return self._handshake()

    def _handshake(self) -> "Mcp":
        self.session = self.version = None
        status, msg, headers = self._exchange("initialize", {"protocolVersion": LEGACY[0], "capabilities": {}, "clientInfo": self.client}, modern=False)
        if status in (401, 403):
            raise McpError(f"the server refused the credential (HTTP {status})")
        result = msg.get("result") if isinstance(msg, dict) else None
        if not isinstance(result, dict):
            said = ((msg or {}).get("error") or {}).get("message") if isinstance(msg, dict) else None
            raise McpError(f"nothing at this address answers as an MCP server (HTTP {status}{': ' + str(said)[:200] if said else ''})")
        version = str(result.get("protocolVersion") or "")
        if version not in LEGACY:
            raise McpError(f"the server speaks MCP {version or 'an unnamed revision'}; this layer speaks {MODERN} and {', '.join(LEGACY)}")
        self.era, self.version, self.server = "legacy", version, dict(result.get("serverInfo") or {})
        self.session = headers.get("mcp-session-id") or None
        self._exchange("notifications/initialized", None, modern=False, notify=True)
        return self

    def request(self, method: str, params: dict[str, Any] | None = None, *, name: str | None = None,
                extra: dict[str, str] | None = None) -> dict[str, Any]:
        """The result of one request, in whichever generation the server speaks."""
        self.connect()
        modern = self.era == "modern"
        status, msg, _ = self._exchange(method, params, modern=modern, name=name, extra=extra if modern else None)
        if not modern and status == 404 and self.session:   # the server ended the session: start another, once
            self._handshake()
            status, msg, _ = self._exchange(method, params, modern=False)
        if status in (401, 403):
            raise McpError(f"the server refused the credential (HTTP {status})")
        if not isinstance(msg, dict) or ("result" not in msg and "error" not in msg):
            raise McpError(f"the server gave no answer to {method} (HTTP {status})")
        if "error" in msg:
            error = msg["error"] if isinstance(msg["error"], dict) else {}
            raise McpError(f"{str(error.get('message') or 'the server refused the request')[:400]} (code {error.get('code')})")
        result = msg["result"] if isinstance(msg["result"], dict) else {}
        if result.get("resultType") == "input_required":   # it wants a person or a model to answer something mid-call
            asks = ", ".join(sorted({str((r or {}).get("method") or "input") for r in (result.get("inputRequests") or {}).values()}
                                    if isinstance(result.get("inputRequests"), dict) else {"input"}))
            raise McpError(f"the server asks for {asks} before it answers; this layer gives a tool no input beyond its arguments")
        return result

    # ---- tools -------------------------------------------------------------------------------------
    def tools(self) -> list[dict[str, Any]]:
        """The tools the server lists, in its order. On a 2026-07-28 server a tool whose `x-mcp-header` marks break the
        rules is left out (see `rejected`), as the specification requires of a client."""
        if self._tools is None:
            listed: list[dict[str, Any]] = []
            cursor: str | None = None
            for _ in range(40):
                page = self.request("tools/list", {"cursor": cursor} if cursor else {})
                listed += [t for t in page.get("tools") or [] if isinstance(t, dict) and isinstance(t.get("name"), str) and t["name"]]
                cursor = page.get("nextCursor")
                if not cursor or len(listed) >= MAX_TOOLS:
                    break
            kept = []
            for tool in listed[:MAX_TOOLS]:
                try:
                    if self.era == "modern":
                        param_headers(tool.get("inputSchema"))
                    kept.append(tool)
                except ValueError as exc:
                    self.rejected[tool["name"]] = str(exc)
            self._tools = kept
        return self._tools

    def tool(self, name: str) -> dict[str, Any] | None:
        return next((t for t in self.tools() if t["name"] == name), None)

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Call a tool. Returns its result as the server gave it ({content, structuredContent?, isError?})."""
        arguments = dict(arguments or {})
        extra: dict[str, str] = {}
        self.connect()
        if self.era == "modern":
            tool = self.tool(name)
            if tool is None and name in self.rejected:
                raise McpError(f"'{name}' is not offered: {self.rejected[name]}")
            for path, mark in (param_headers(tool.get("inputSchema")) if tool else {}).items():
                value = _at(arguments, path)
                if value is not None:
                    extra[f"mcp-param-{mark.lower()}"] = header_value(value)
        return self.request("tools/call", {"name": name, "arguments": arguments}, name=name, extra=extra)

    def close(self) -> None:
        """End a session an earlier-revision server gave (best effort; a 2026-07-28 server has none)."""
        if self.era == "legacy" and self.session:
            try:
                self.http.request("DELETE", self.url, headers={"mcp-session-id": self.session, **({"mcp-protocol-version": self.version} if self.version else {})})
            except Exception:  # noqa: BLE001 - a server that does not take DELETE keeps its session until it expires
                pass
            self.session = None


def _json(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8")) if raw.strip() else None
    except (ValueError, UnicodeDecodeError):
        return None

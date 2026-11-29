"""Runs as OpenTelemetry traces.

When an OTLP endpoint is set in the environment (the standard `OTEL_EXPORTER_OTLP_ENDPOINT`, or
`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`), every run is sent there as a trace: the run, each step, each stage, each model
call and each action carried out, named by OpenTelemetry's semantic conventions for generative AI:

    invoke_workflow <flow>      the run (a flow, a plan, or one agent asked for through the orchestrator)
    invoke_agent <agent name>   a step, or an agent run on its own                 gen_ai.agent.id, gen_ai.agent.name
    <agent>.<stage>             a stage of the agent's own graph
    chat <model>                a model call (CLIENT)   gen_ai.provider.name, gen_ai.request.model, gen_ai.usage.*_tokens
    execute_tool <kind>         an action carried out (cms.publish, tools.call ...)   gen_ai.tool.name

No OpenTelemetry package is needed. The spans are built from the events the layer's own tracer records anyway
(caf.core.tracing) and sent as OTLP over HTTP in its JSON encoding, which a Collector takes on the same port and path
as protobuf (4318, /v1/traces).

**What is sent is names, ids, counts, durations and outcomes.** What a run was asked, was given, was shown or produced
is not: no goal, no input, no prompt, no result, no error text. An account is named by its id.

A caller that sends a W3C `traceparent` header gets its own trace continued; any other run's trace id is derived from
its run id. Either way the run's own record says which trace it is (the first line of its trace file), so a run that
waits for an approval and goes on later stays one trace, and a person can find a run's trace from the run. A call that
leaves this layer for an outside agent or tool carries the trace on (`traceparent`). Sending never delays, fails or
stops a run: it happens on a thread of its own, is tried three times, and is given up on.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import logging
import os
import re
import threading
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any
from urllib.parse import unquote, urlsplit

log = logging.getLogger("caf.telemetry")

INTERNAL, SERVER, CLIENT = 1, 2, 3          # SpanKind, as OTLP numbers them
OK, ERROR = 1, 2                             # StatusCode
SCOPE = "cxnova.agent.orchestration"
SERVICE = "cxnova-agent-orchestration-layer"
RETRY = (429, 502, 503, 504)                 # what OTLP/HTTP says may be tried again
TRIES = 3
_TRACEPARENT = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})(-.*)?$")
# how this layer names a model provider -> how the conventions name it (gen_ai.provider.name)
PROVIDERS = {"anthropic": "anthropic", "anthropic_foundry": "azure.ai.inference", "openai": "openai", "azure_openai": "azure.ai.openai",
             "bedrock": "aws.bedrock", "ollama": "ollama", "offline": "cxnova.offline"}

# run ids of what is nobody's work: a health probe, an evaluation case, the agent check and a flow's test run (caf.health,
# caf.evaluate, caf.shop). A certification trial says so in its options (`hold_actions`).
CHECKS = ("health-", "eval-", "check-", "flowtest-")

# the trace a request arrived in (its `traceparent` header), for the run that request starts
incoming: ContextVar[str | None] = ContextVar("caf_traceparent", default=None)

post: Any = None        # a stand-in for the HTTP POST (tests): post(url, content=bytes, headers=dict, timeout=float) -> status code
pause: float = 0.5      # the first wait between tries, doubled each time
_pending: list[threading.Thread] = []
_lock = threading.Lock()
_registered = False
_warned: set[str] = set()


# ------------------------------------------------------------------------------------------------ settings
def _pairs(text: str | None) -> dict[str, str]:
    """`k1=v1,k2=v2` as the OpenTelemetry environment variables write it (values percent-encoded)."""
    out: dict[str, str] = {}
    for item in str(text or "").split(","):
        key, eq, value = item.partition("=")
        if eq and key.strip():
            out[key.strip()] = unquote(value.strip())
    return out


def config(env: Any = None) -> dict[str, Any] | None:
    """Where traces go and how, from the standard OpenTelemetry environment variables; None when nothing is to be sent."""
    env = os.environ if env is None else env
    if str(env.get("OTEL_SDK_DISABLED") or "").strip().lower() == "true":
        return None
    if str(env.get("OTEL_TRACES_EXPORTER") or "otlp").strip().lower() == "none":
        return None
    own, base = str(env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or "").strip(), str(env.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip()
    if not own and not base:
        return None
    url = own or base.rstrip("/") + "/v1/traces"          # the signal's own address is used as it is; the general one gets the path
    protocol = str(env.get("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL") or env.get("OTEL_EXPORTER_OTLP_PROTOCOL") or "http/json").strip().lower()
    if protocol == "grpc" or urlsplit(url).scheme not in ("http", "https"):
        if "protocol" not in _warned:
            _warned.add("protocol")
            log.warning("telemetry is off: this layer sends OTLP over HTTP (JSON), not gRPC. Set OTEL_EXPORTER_OTLP_PROTOCOL=http/json "
                        "and an HTTP endpoint (a Collector's is port 4318)")
        return None
    try:
        timeout = float(env.get("OTEL_EXPORTER_OTLP_TRACES_TIMEOUT") or env.get("OTEL_EXPORTER_OTLP_TIMEOUT") or 10_000) / 1000.0
    except ValueError:
        timeout = 10.0
    resource = _pairs(env.get("OTEL_RESOURCE_ATTRIBUTES"))
    resource["service.name"] = str(env.get("OTEL_SERVICE_NAME") or resource.get("service.name") or SERVICE)
    sampler = str(env.get("OTEL_TRACES_SAMPLER") or "parentbased_always_on").strip().lower()
    try:
        ratio = min(1.0, max(0.0, float(env.get("OTEL_TRACES_SAMPLER_ARG") or 1.0)))
    except ValueError:
        ratio = 1.0
    return {"url": url, "headers": {**_pairs(env.get("OTEL_EXPORTER_OTLP_HEADERS")), **_pairs(env.get("OTEL_EXPORTER_OTLP_TRACES_HEADERS"))},
            "timeout": timeout, "resource": resource, "sampler": sampler, "ratio": ratio}


def describe(env: Any = None) -> dict[str, Any]:
    """Whether runs are sent as traces and where, for /health. The address without its path, and no key."""
    cfg = config(env)
    if cfg is None:
        return {"traces": False}
    parts = urlsplit(cfg["url"])
    return {"traces": True, "to": f"{parts.scheme}://{parts.hostname}" + (f":{parts.port}" if parts.port else ""), "encoding": "OTLP/HTTP JSON",
            "service": cfg["resource"]["service.name"], "content": "none"}


def line(env: Any = None) -> str:
    """The same in one line, for what the service prints when it starts."""
    said = describe(env)
    if not said["traces"]:
        return "not sent (set OTEL_EXPORTER_OTLP_ENDPOINT to send runs to an OpenTelemetry collector)"
    return f"runs are sent to {said['to']} as service '{said['service']}' (OTLP over HTTP in JSON; names and counts, no content)"


def caller_of(header: str | None) -> tuple[str, str, str] | None:
    """A W3C `traceparent` header as (trace id, the caller's span id, flags); None when it is not one. A version this
    layer does not know is read for the four fields every version begins with, as the recommendation asks."""
    found = _TRACEPARENT.match((header or "").strip())
    if not found or found.group(1) == "ff" or (found.group(1) == "00" and found.group(5)):
        return None
    if set(found.group(2)) == {"0"} or set(found.group(3)) == {"0"}:   # all zeroes names no trace and no span
        return None
    return found.group(2), found.group(3), found.group(4)


def sampled(cfg: dict[str, Any], trace_id: str, parent_flags: str | None) -> bool:
    """Whether this trace is sent, by the sampler the environment names. A trace a caller started follows the caller's
    own decision when the sampler is one of the parentbased ones (the default)."""
    name = cfg["sampler"]
    if name.startswith("parentbased_"):
        if parent_flags is not None:
            return int(parent_flags, 16) & 1 == 1
        name = name[len("parentbased_"):]
    if name == "always_off":
        return False
    if name == "traceidratio":
        return int(trace_id[16:], 16) < int(cfg["ratio"] * (1 << 64))
    return True


# ------------------------------------------------------------------------------------------------ the wire format
def _value(value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    return {"stringValue": str(value)}


def _attributes(attrs: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"key": key, "value": _value(value)} for key, value in attrs.items() if value is not None and value != ""]


def payload(spans: list[dict[str, Any]], resource: dict[str, Any]) -> dict[str, Any]:
    """The spans as one OTLP ExportTraceServiceRequest in JSON: ids in hex, times in nanoseconds as decimal text."""
    from .. import __version__

    wire = []
    for s in spans:
        item: dict[str, Any] = {"traceId": s["trace_id"], "spanId": s["span_id"], "name": s["name"], "kind": s["kind"],
                                "startTimeUnixNano": str(s["start"]), "endTimeUnixNano": str(max(s["end"], s["start"])),
                                "attributes": _attributes(s["attributes"])}
        if s.get("parent_id"):
            item["parentSpanId"] = s["parent_id"]
        if s.get("events"):
            item["events"] = [{"timeUnixNano": str(e["time"]), "name": e["name"], "attributes": _attributes(e["attributes"])} for e in s["events"]]
        if s.get("status"):
            item["status"] = {"code": s["status"]}
        wire.append(item)
    return {"resourceSpans": [{"resource": {"attributes": _attributes(resource)},
                               "scopeSpans": [{"scope": {"name": SCOPE, "version": __version__}, "spans": wire}]}]}


def send(cfg: dict[str, Any], body: dict[str, Any]) -> bool:
    """POST one export. Tried again, a little later each time, when the collector says to (429, 502, 503, 504) or cannot
    be reached; given up on after three tries or on any other answer. Never raises."""
    raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
    headers = {**cfg["headers"], "Content-Type": "application/json"}
    wait = pause
    for attempt in range(TRIES):
        try:
            if post is not None:
                status = int(post(cfg["url"], content=raw, headers=headers, timeout=cfg["timeout"]))
            else:
                import httpx

                status = httpx.post(cfg["url"], content=raw, headers=headers, timeout=cfg["timeout"]).status_code
        except Exception as exc:  # noqa: BLE001 - a collector that is down is not this run's problem
            status, said = 0, type(exc).__name__
        else:
            said = f"HTTP {status}"
        if 200 <= status < 300:
            return True
        if status and status not in RETRY:
            break
        if attempt + 1 < TRIES:
            time.sleep(wait)
            wait *= 2
    if "send" not in _warned:   # said once: a collector that stays down would fill the log
        _warned.add("send")
        log.warning("telemetry: traces could not be sent to %s (%s); runs go on, and this is not said again", urlsplit(cfg["url"]).hostname, said)
    return False


def flush(timeout: float = 10.0) -> None:
    """Until what is being sent has been sent (a command that is about to end, a test)."""
    with _lock:
        jobs = list(_pending)
        _pending.clear()
    until = time.monotonic() + timeout
    for job in jobs:
        job.join(max(0.0, until - time.monotonic()))


def _ship(cfg: dict[str, Any], spans: list[dict[str, Any]]) -> None:
    global _registered
    job = threading.Thread(target=send, args=(cfg, payload(spans, cfg["resource"])), daemon=True, name="caf-telemetry")
    with _lock:
        _pending[:] = [t for t in _pending if t.is_alive()]
        _pending.append(job)
        if not _registered:   # a command line that ends right after its run still gets its trace out
            _registered = True
            atexit.register(flush, 5.0)
    job.start()


# ------------------------------------------------------------------------------------------------ one run's spans
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _nanos(stamp: str) -> int:
    """An event's time (ISO 8601, as the tracer writes it) in nanoseconds since 1970, to the microsecond it was written with."""
    try:
        at = datetime.fromisoformat(stamp)
        since = (at if at.tzinfo else at.replace(tzinfo=timezone.utc)) - _EPOCH
        return (since.days * 86_400 + since.seconds) * 1_000_000_000 + since.microseconds * 1_000
    except (TypeError, ValueError):
        return time.time_ns()


def trace_id_of(run_id: str) -> str:
    return hashlib.sha256(f"cxnova-run:{run_id}".encode()).hexdigest()[:32]


def first_span_of(run_id: str) -> str:
    """The id of a run's first span: known from the run id alone, so what happens to the run later hangs under it."""
    return hashlib.sha256(f"cxnova-root:{run_id}".encode()).hexdigest()[:16]


class RunTrace:
    """A tracer listener: turns one run's events into spans as they happen, and ships them when the run settles."""

    def __init__(self, run_id: str, cfg: dict[str, Any], parent: str | None = None, earlier: dict[str, Any] | None = None):
        self.run_id, self.cfg = run_id, cfg
        if earlier:   # the run began before: it stays the trace it was, whoever asks it to go on
            self.trace_id, self.first, self.on, self.caller = earlier["trace_id"], earlier["span_id"], bool(earlier["sampled"]), None
        else:
            seen = caller_of(parent)
            self.trace_id = seen[0] if seen else trace_id_of(run_id)
            self.caller = seen[1] if seen else None             # the caller's span this run hangs under
            self.first = first_span_of(run_id)
            self.on = sampled(cfg, self.trace_id, seen[2] if seen else None)
        self.root: dict[str, Any] | None = None                 # the run's open span (invoke_workflow)
        self.done: list[dict[str, Any]] = []
        self.common: dict[str, Any] = {"cxnova.run.id": run_id}  # on every span of the run: the run, the account, how it came in
        self.flow: str | None = None
        self._stacks: dict[int, list[dict[str, Any]]] = {}      # per thread: its open spans, innermost last
        self._open: list[dict[str, Any]] = []                   # every open span, oldest first
        self._began = earlier is not None                       # the run began before (it goes on now): its first span is already sent
        self._going = False                                     # the run's own graph is at work on this context (it started, or was picked up, here)
        self._lock = threading.RLock()

    # ---- what a call that leaves this layer carries, so the other side's spans join this trace
    def traceparent(self) -> str:
        with self._lock:
            stack = self._stacks.get(threading.get_ident()) or []
            span = stack[-1] if stack else (self.root or (self._open[-1] if self._open else None))
            return f"00-{self.trace_id}-{span['span_id'] if span else self.first}-{'01' if self.on else '00'}"

    # ---- spans
    def _start(self, name: str, kind: int, when: int, attrs: dict[str, Any], *, parent: dict[str, Any] | None = None,
               span_id: str | None = None, parent_id: str | None = None) -> dict[str, Any]:
        stack = self._stacks.setdefault(threading.get_ident(), [])
        over = parent or (stack[-1] if stack else None) or self.root
        span = {"trace_id": self.trace_id, "span_id": span_id or os.urandom(8).hex(), "parent_id": parent_id or (over["span_id"] if over else None),
                "name": name, "kind": kind, "start": when, "end": when, "attributes": {**self.common, **attrs}, "events": [], "status": None,
                "thread": threading.get_ident()}
        stack.append(span)
        self._open.append(span)
        return span

    def _end(self, span: dict[str, Any], when: int, *, error: str | None = None, **attrs: Any) -> None:
        span["end"] = when
        span["attributes"].update({k: v for k, v in attrs.items() if v is not None})
        if error:
            span["status"] = ERROR
            span["attributes"]["error.type"] = error
        for stack in self._stacks.values():
            if span in stack:
                stack.remove(span)
        if span in self._open:
            self._open.remove(span)
            self.done.append(span)

    def _find(self, **match: Any) -> dict[str, Any] | None:
        """The innermost open span with these marks: this thread's first, then any thread's."""
        mine = self._stacks.get(threading.get_ident()) or []
        for span in [*reversed(mine), *reversed(self._open)]:
            if all(span["attributes"].get(k) == v or span.get(k) == v for k, v in match.items()):
                return span
        return None

    def _instant(self, name: str, kind: int, when: int, attrs: dict[str, Any], *, start: int | None = None, error: str | None = None,
                 parent: dict[str, Any] | None = None) -> None:
        stack = self._stacks.get(threading.get_ident()) or []
        over = parent or (stack[-1] if stack else None) or (self._open[-1] if self._open else None) or self.root
        span = {"trace_id": self.trace_id, "span_id": os.urandom(8).hex(), "name": name,
                "parent_id": over["span_id"] if over else (self.first if self._began else self.caller),
                "kind": kind, "start": start if start is not None else when, "end": when, "attributes": {**self.common, **attrs}, "events": [],
                "status": ERROR if error else None}
        if error:
            span["attributes"]["error.type"] = error
        self.done.append(span)

    def _begin(self, when: int, name: str | None = None) -> dict[str, Any]:
        """The run's own span. Its first is known by the run id; one that goes on later (after an approval) hangs under it."""
        again = self._began or name is None
        self._began = True
        attrs = {"gen_ai.operation.name": "invoke_workflow", **({"gen_ai.workflow.name": name, "gen_ai.agent.name": name} if name else {}),
                 **({"cxnova.run.continued": True} if again else {})}
        self.root = self._start("invoke_workflow" + (f" {name}" if name else ""), INTERNAL, when, attrs,
                                span_id=None if again else self.first, parent_id=self.first if again else self.caller)
        return self.root

    def _ship(self) -> None:
        with self._lock:
            spans, self.done = self.done, []
        if spans and self.on:
            _ship(self.cfg, [{k: v for k, v in s.items() if k != "thread"} for s in spans])

    # ---- the listener
    def __call__(self, evt: dict[str, Any]) -> None:
        try:
            with self._lock:
                self._on(evt)
        except Exception:  # noqa: BLE001 - telemetry never breaks a run
            log.debug("telemetry: an event could not be turned into a span", exc_info=True)

    def _on(self, evt: dict[str, Any]) -> None:
        kind, when = str(evt.get("kind") or ""), _nanos(evt.get("ts"))
        if kind == "shop.flow":
            self.flow = str(evt.get("flow") or "") or None
        elif kind == "orchestrator.start":
            request = evt.get("request") if isinstance(evt.get("request"), dict) else {}
            self._begin(when, self.flow or request.get("playbook") or request.get("agent") or "orchestrate")
            self._going = True
        elif kind.startswith("orchestrator.") or kind.startswith("action."):
            if kind == "orchestrator.continue":
                self._going = True
            if self.root is None and (kind.startswith("orchestrator.") or not self._open):
                self._begin(when)                    # the run goes on after an approval, or after it stalled
            self._orchestrated(kind, evt, when)
        elif kind == "agent.start":
            agent = str(evt.get("agent") or "")
            step = self._find(**{"gen_ai.agent.id": agent, "cxnova.kind": "step", "thread": threading.get_ident()})
            if step is None:   # an agent run on its own, or one an agent runs inside itself (a step's span is its agent's)
                self._start(f"invoke_agent {_agent_name(agent)}", INTERNAL, when, {"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.id": agent,
                                                                                 "gen_ai.agent.name": _agent_name(agent), "cxnova.kind": "agent"},
                            span_id=None if (self._open or self._began) else self.first,
                            parent_id=None if self._open else (self.first if self._began else self.caller))
                self._began = True
        elif kind == "agent.end":
            agent, status = str(evt.get("agent") or ""), str(evt.get("status") or "")
            span = self._find(**{"gen_ai.agent.id": agent, "cxnova.kind": "agent"})
            if span is not None:
                self._end(span, when, error="agent_error" if status == "error" else None, **{"cxnova.status": status})
                if not self._open and self.root is None:   # an agent run on its own has settled
                    self._ship()
        elif kind == "span.start":
            agent, stage = str(evt.get("agent") or ""), str(evt.get("stage") or evt.get("name") or "")
            over = self._find(**{"gen_ai.agent.id": agent})
            self._start(str(evt.get("name") or stage), INTERNAL, when, {"cxnova.stage": stage, "cxnova.agent": agent, "cxnova.kind": "stage"}, parent=over)
        elif kind in ("span.end", "span.error"):
            span = self._find(**{"cxnova.kind": "stage", "name": str(evt.get("name") or "")})
            if span is not None:
                self._end(span, when, error=_error_type(evt.get("error")) if kind == "span.error" else None)
        elif kind == "llm.call":
            model, took = str(evt.get("model") or "unknown"), float(evt.get("duration_ms") or 0.0)
            self._instant(f"chat {model}", CLIENT, when, {
                "gen_ai.operation.name": "chat", "gen_ai.provider.name": PROVIDERS.get(str(evt.get("provider") or ""), str(evt.get("provider") or "unknown")),
                "gen_ai.request.model": model, "gen_ai.usage.input_tokens": _whole(evt.get("input_tokens")),
                "gen_ai.usage.output_tokens": _whole(evt.get("output_tokens")), "cxnova.model.tier": evt.get("tier"), "cxnova.model.call": evt.get("call"),
                "cxnova.cost": evt.get("cost_usd")}, start=when - int(took * 1_000_000))
            if self.root is None and not self._open:   # a call outside any run (a plan's preview): there is nothing to wait for
                self._ship()

    def _orchestrated(self, kind: str, evt: dict[str, Any], when: int) -> None:
        root = self.root
        if kind == "orchestrator.plan" and root is not None:
            root["attributes"].update({"cxnova.plan.mode": evt.get("mode"), "cxnova.plan.method": evt.get("method"), "cxnova.plan.steps": len(evt.get("steps") or [])})
        elif kind == "orchestrator.step.start":
            agent = str(evt.get("agent") or "")
            self._start(f"invoke_agent {_agent_name(agent)}", INTERNAL, when, {
                "gen_ai.operation.name": "invoke_agent", "gen_ai.agent.id": agent, "gen_ai.agent.name": _agent_name(agent),
                "cxnova.step.id": evt.get("step"), "cxnova.kind": "step"}, parent=root)
        elif kind == "orchestrator.step.end":
            span = self._find(**{"cxnova.step.id": evt.get("step"), "cxnova.kind": "step"})
            if span is not None:
                status = str(evt.get("status") or "")
                self._end(span, when, error="agent_error" if status == "error" else None, **{"cxnova.status": status})
        elif kind == "orchestrator.step.skipped" and root is not None:
            root["events"].append({"time": when, "name": "step.skipped", "attributes": {"cxnova.step.id": evt.get("step"), "gen_ai.agent.id": evt.get("agent"),
                                                                                         "cxnova.reason": evt.get("reason")}})
        elif kind == "orchestrator.decision" and root is not None:
            root["events"].append({"time": when, "name": "approval.decided", "attributes": {"cxnova.action": evt.get("key"), "cxnova.decision": evt.get("decision")}})
            if not self._going:   # decided while the run waits or has stalled, with nothing of it at work here: this is all there is to send
                self._end(root, when)
                self.root = None
                self._ship()
        elif kind in ("action.done", "action.failed"):
            name = str(evt.get("action") or "action")
            mine = self._stacks.get(threading.get_ident()) or []   # carried out inside its agent's run: under that. Later, on an approval: under the run
            self._instant(f"execute_tool {name}", INTERNAL, when, {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": name, "gen_ai.tool.type": "extension",
                                                                    "gen_ai.tool.call.id": evt.get("id"), "gen_ai.agent.id": evt.get("agent")},
                          error=_error_type(evt.get("error")) if kind == "action.failed" else None, parent=mine[-1] if mine else root)
        elif kind == "orchestrator.error" and root is not None:
            root["status"] = ERROR
            root["attributes"]["error.type"] = _error_type(evt.get("error"))
        elif kind in ("orchestrator.end", "orchestrator.waiting") and root is not None:
            # the run ended, or stopped to wait for a person (it goes on later as the same trace): either way what there is is sent
            status = str(evt.get("status") or "")
            for span in list(self._open):   # a step cut off with the run ends with it
                if span is not root:
                    self._end(span, when)
            self._end(root, when, error="run_failed" if status == "failed" and not root["attributes"].get("error.type") else None,
                      **{"cxnova.run.status": status, "cxnova.run.steps": len(evt.get("steps") or {}) or None, "cxnova.run.held": evt.get("held")})
            self.root, self._going = None, False
            self._ship()


def _whole(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _error_type(error: Any) -> str:
    """The kind of error, never its text: what an agent or a system said can carry what the run worked on."""
    found = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_.]*)\s*[\(:]", str(error or ""))
    return found.group(1).rsplit(".", 1)[-1] if found else "_OTHER"


def _agent_name(agent_id: str) -> str:
    try:
        from .registry import get_agent

        return get_agent(agent_id).spec.name
    except Exception:  # noqa: BLE001 - an agent this layer no longer has: its id is its name
        return agent_id


def _earlier(sink: Any) -> dict[str, Any] | None:
    """The trace this run already is, read from the first lines of its own record (it began before and goes on now)."""
    try:
        if sink is None or not sink.exists():
            return None
        with sink.open(encoding="utf-8") as fh:
            for _, line in zip(range(40), fh):
                evt = json.loads(line)
                if evt.get("kind") == "telemetry.trace" and re.fullmatch(r"[0-9a-f]{32}", str(evt.get("trace_id"))) \
                        and re.fullmatch(r"[0-9a-f]{16}", str(evt.get("span_id"))):
                    return {"trace_id": evt["trace_id"], "span_id": evt["span_id"], "sampled": bool(evt.get("sampled", True))}
    except Exception:  # noqa: BLE001 - a record that cannot be read: the run is traced as a new one
        return None
    return None


def a_check(run_id: str, options: dict[str, Any] | None = None) -> bool:
    """A run that is nobody's work: a health probe, a certification trial, an evaluation case, the agent check and a
    flow's test run. It is not sent: what a check provokes (a battery fails agents on purpose) is not what the service did."""
    o = options or {}
    return bool(o.get("probe") or o.get("hold_actions") or o.get("surface") == "check" or str(run_id).startswith(CHECKS))


def attach(tracer: Any, run_id: str, options: dict[str, Any] | None = None) -> RunTrace | None:
    """Send this run as a trace, when an endpoint is set. Returns the listener (for what leaves the layer to carry its
    trace on), or None when nothing is sent. A run that began earlier (it waited for an approval) stays the trace it was.
    `options` are the run's own: whose it is and how it came in go on every span."""
    cfg = config()
    if cfg is None or a_check(run_id, options):
        return None
    earlier = _earlier(getattr(tracer, "sink", None))
    trace = RunTrace(run_id, cfg, parent=incoming.get(), earlier=earlier)
    trace.common.update({k: v for k, v in {"cxnova.account": (options or {}).get("customer_id"), "cxnova.surface": (options or {}).get("surface")}.items() if v})
    tracer.subscribe(trace)
    if earlier is None:   # said in the run's own record, before its first event: which trace this run is, for whoever looks
        # for it and for when it goes on (a context that records nothing, like a plan's preview, leaves no record for it)
        tracer.preface = {"kind": "telemetry.trace", "trace_id": trace.trace_id, "span_id": trace.first, "sampled": trace.on}
    return trace

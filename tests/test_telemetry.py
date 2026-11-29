"""Runs as OpenTelemetry traces (caf.core.telemetry).

With an OTLP endpoint in the environment a run is sent as a trace named by the semantic conventions for generative AI;
without one nothing is sent. These tests hold the wire format (OTLP over HTTP in JSON), the shape of a trace (a run over
its steps, their stages, the model calls and the actions carried out), that a run which waits and goes on stays one
trace, that a caller's trace is continued and carried on to an outside tool or agent, that nothing a run worked on is
ever in what is sent, that a check of the layer is not sent as if it were work, and that a collector which is down
never touches a run.

Nothing here reaches a network: a recorder stands where the collector would be. No live model is called.
"""

from __future__ import annotations

import json
import logging
import re
import time

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from caf.core import telemetry  # noqa: E402

ADMIN = {"Authorization": "Bearer admin-t0ken"}
LINKS = {"base_url": "https://www.meridian-mutual.example/webinar", "campaign": "2026q4_uk_flood_webinar", "channels": ["email"]}
EMAIL = {"goal": "Write the launch e-mail", "agent": "email_creation", "inputs": {"overview": "Invite homeowners to the flood webinar, with a checklist."}, "wait_s": 60}
OTEL = ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_EXPORTER_OTLP_HEADERS", "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
        "OTEL_EXPORTER_OTLP_PROTOCOL", "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL", "OTEL_EXPORTER_OTLP_TIMEOUT", "OTEL_EXPORTER_OTLP_TRACES_TIMEOUT",
        "OTEL_SERVICE_NAME", "OTEL_RESOURCE_ATTRIBUTES", "OTEL_SDK_DISABLED", "OTEL_TRACES_EXPORTER", "OTEL_TRACES_SAMPLER", "OTEL_TRACES_SAMPLER_ARG")


class Collector:
    """Where a collector would be: every export that would have left, and what it answers (200 once its list is used up)."""

    def __init__(self):
        self.posts: list[dict] = []
        self.answers: list = []

    def __call__(self, url, content=b"", headers=None, timeout=0.0):
        self.posts.append({"url": url, "headers": dict(headers or {}), "raw": content, "body": json.loads(content), "timeout": timeout})
        answer = self.answers.pop(0) if self.answers else 200
        if isinstance(answer, Exception):
            raise answer
        return answer

    def spans(self) -> list[dict]:
        """Every span sent so far, in the order they began. A time is to the millisecond, so a span and what hangs under it
        can begin at the same one (and are sent in the order they ended): of two that did, the one the other hangs under is first."""
        telemetry.flush()
        out = []
        for post in self.posts:
            for resource in post["body"]["resourceSpans"]:
                for scope in resource["scopeSpans"]:
                    for span in scope["spans"]:
                        out.append({**span, "attrs": {a["key"]: next(iter(a["value"].values())) for a in span["attributes"]}})
        over = {s["spanId"]: s.get("parentSpanId") for s in out}

        def depth(span_id: str) -> int:   # how many of these spans it hangs under (a caller's span is not one of them)
            n = 0
            while over.get(span_id) in over and n < len(over):
                span_id, n = over[span_id], n + 1
            return n

        return sorted(out, key=lambda s: (int(s["startTimeUnixNano"]), depth(s["spanId"])))

    def named(self, name: str) -> list[dict]:
        return [s for s in self.spans() if s["name"] == name]

    def text(self) -> str:
        telemetry.flush()
        return "\n".join(p["raw"].decode() for p in self.posts)


@pytest.fixture()
def env(monkeypatch, tmp_path):
    from caf.config import reset_settings_cache
    from caf.shop import reset_shops

    monkeypatch.setenv("CAF_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CAF_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("CAF_LLM_PROVIDER", "offline")
    monkeypatch.setenv("CAF_API_TOKEN", "admin-t0ken")
    monkeypatch.setenv("CAF_SECRET_KEY", "a passphrase for the shop's vault")
    monkeypatch.setenv("CAF_ENV_FILE", str(tmp_path / "no.env"))   # the developer's own .env is not this test's server
    for name in (*OTEL, "CAF_AUTO_APPROVE", "CAF_TOOLS_PROVIDER", "CAF_TOOLS_URL", "CAF_TOOLS_TOKEN", "CAF_AGENTS_PROVIDER", "CAF_AGENTS_URL", "CAF_AGENTS_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(telemetry, "pause", 0.0)
    monkeypatch.setattr(telemetry, "_warned", set())
    reset_settings_cache()
    reset_shops()
    yield tmp_path
    telemetry.flush()
    reset_settings_cache()
    reset_shops()


@pytest.fixture()
def collector(env, monkeypatch):
    """A collector is configured, and a recorder stands where it would be."""
    seen = Collector()
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://otel.cxnova.example:4318")
    monkeypatch.setattr(telemetry, "post", seen)
    return seen


@pytest.fixture()
def client(env):
    from caf.api.server import create_app

    with TestClient(create_app()) as c:
        yield c


def customer(client, cid: str = "acme") -> dict:
    assert client.post("/shop/admin/api/customers", json={"id": cid, "name": cid.title()}, headers=ADMIN).status_code == 201
    assert client.put(f"/shop/admin/api/customers/{cid}/subscriptions", json=[{"kind": "all"}], headers=ADMIN).status_code == 200
    return {"Authorization": "Bearer " + client.post(f"/shop/admin/api/customers/{cid}/keys", json={"label": "t"}, headers=ADMIN).json()["key"]}


def settled(client, view: dict, headers: dict) -> dict:
    for _ in range(300):
        if view.get("status") not in ("queued", "running"):
            return view
        time.sleep(0.1)
        view = client.get(f"/runs/{view['run_id']}", headers=headers).json()
    raise AssertionError("the run did not settle")


def recorded(env, run_id: str) -> list[dict]:
    """The run's own record (runs/<id>/trace.jsonl)."""
    return [json.loads(line) for line in (env / "runs" / run_id / "trace.jsonl").read_text(encoding="utf-8").splitlines()]


# ------------------------------------------------------------------------------------------------ off, and where it goes
def test_nothing_is_sent_unless_an_endpoint_is_set(env, monkeypatch, client):
    from caf.core import RunContext, get_agent

    seen = Collector()
    monkeypatch.setattr(telemetry, "post", seen)
    assert telemetry.config() is None and telemetry.describe() == {"traces": False}
    ctx = RunContext.create()
    assert get_agent("utm_generation").run(LINKS, ctx).status == "ok" and ctx.connectors.trace is None
    telemetry.flush()
    assert seen.posts == [] and not any(e["kind"] == "telemetry.trace" for e in recorded(env, ctx.run_id))
    assert client.get("/health").json()["telemetry"] == {"traces": False}
    # an endpoint that is set and then switched off, or one this layer cannot speak to
    for off in ({"OTEL_SDK_DISABLED": "true"}, {"OTEL_TRACES_EXPORTER": "none"}, {"OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"},
                {"OTEL_EXPORTER_OTLP_ENDPOINT": "collector:4317"}):
        assert telemetry.config({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318", **off}) is None, off
    assert telemetry.config({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318", "OTEL_SDK_DISABLED": "false"})["url"] == "http://collector:4318/v1/traces"


def test_where_traces_go_is_read_the_way_opentelemetry_says(env, monkeypatch, caplog):
    cfg = telemetry.config({"OTEL_EXPORTER_OTLP_ENDPOINT": "https://otel.example:4318/", "OTEL_EXPORTER_OTLP_HEADERS": "authorization=Bearer%20abc,x-team=cx",
                            "OTEL_EXPORTER_OTLP_TRACES_HEADERS": "x-team=nova", "OTEL_RESOURCE_ATTRIBUTES": "deployment.environment.name=prod,service.name=ignored,k=a%2Cb",
                            "OTEL_SERVICE_NAME": "cxnova-prod", "OTEL_EXPORTER_OTLP_TIMEOUT": "2500"})
    assert cfg["url"] == "https://otel.example:4318/v1/traces"                                    # the general address gets the signal's path
    assert cfg["headers"] == {"authorization": "Bearer abc", "x-team": "nova"}                    # percent-decoded; the signal's own win
    assert cfg["resource"] == {"deployment.environment.name": "prod", "service.name": "cxnova-prod", "k": "a,b"} and cfg["timeout"] == 2.5
    own = telemetry.config({"OTEL_EXPORTER_OTLP_ENDPOINT": "https://otel.example:4318", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://api.vendor.example/otlp/traces?x=1"})
    assert own["url"] == "https://api.vendor.example/otlp/traces?x=1"                             # the signal's own address is used as it is
    assert own["resource"] == {"service.name": "cxnova-agent-orchestration-layer"} and own["timeout"] == 10.0 and own["sampler"] == "parentbased_always_on"
    assert telemetry.config({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318", "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf"})["url"] == "http://c:4318/v1/traces"
    # what is set for traces alone is what counts for traces
    both = {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318", "OTEL_EXPORTER_OTLP_TIMEOUT": "2500", "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"}
    assert telemetry.config(both) is None and telemetry.config({**both, "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/json", "OTEL_EXPORTER_OTLP_TRACES_TIMEOUT": "500"})["timeout"] == 0.5
    assert telemetry.config({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318", "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "grpc", "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json"}) is None
    assert telemetry.config({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318", "OTEL_EXPORTER_OTLP_TIMEOUT": "soon", "OTEL_TRACES_SAMPLER_ARG": "half"})["timeout"] == 10.0
    # what /health says of it carries no path and no key
    said = telemetry.describe({"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://api.vendor.example/otlp/traces?key=s3cret", "OTEL_EXPORTER_OTLP_HEADERS": "api-key=s3cret"})
    assert said == {"traces": True, "to": "https://api.vendor.example", "encoding": "OTLP/HTTP JSON", "service": "cxnova-agent-orchestration-layer", "content": "none"}
    with caplog.at_level(logging.WARNING, logger="caf.telemetry"):
        assert telemetry.config({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4317", "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"}) is None
        assert telemetry.config({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4317", "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"}) is None
    assert [r.message for r in caplog.records].count(caplog.records[0].message) == 1 and "not gRPC" in caplog.records[0].message   # said once
    # sampling, by the environment's names
    on = lambda sampler, trace="0" * 31 + "1", flags=None, ratio="1": telemetry.sampled(  # noqa: E731
        telemetry.config({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318", "OTEL_TRACES_SAMPLER": sampler, "OTEL_TRACES_SAMPLER_ARG": ratio}), trace, flags)
    assert on("always_on") and not on("always_off") and on("parentbased_always_off", flags="01") and not on("parentbased_always_on", flags="00")
    assert not on("parentbased_always_off") and on("parentbased_always_on")                        # no caller: the sampler's own word
    assert on("traceidratio", ratio="0.5", trace="0" * 16 + "7" + "f" * 15) and not on("traceidratio", ratio="0.5", trace="0" * 16 + "8" + "0" * 15)
    assert not on("traceidratio", ratio="0") and on("parentbased_traceidratio", ratio="0", flags="01")
    assert on("always_on", flags="00") and not on("always_off", flags="01")                    # only the parentbased ones ask the caller


# ------------------------------------------------------------------------------------------------ the shape of a trace
def test_an_agent_run_is_one_trace_named_by_the_genai_conventions(collector, env):
    from caf import __version__
    from caf.core import RunContext, get_agent

    ctx = RunContext.create()
    assert get_agent("utm_generation").run(LINKS, ctx).status == "ok"
    spans = collector.spans()
    post = collector.posts[0]
    assert len(collector.posts) == 1 and post["url"] == "https://otel.cxnova.example:4318/v1/traces" and post["headers"] == {"Content-Type": "application/json"}
    # the envelope a collector's OTLP/HTTP receiver takes as JSON
    resource = post["body"]["resourceSpans"][0]
    assert resource["resource"]["attributes"] == [{"key": "service.name", "value": {"stringValue": "cxnova-agent-orchestration-layer"}}]
    assert resource["scopeSpans"][0]["scope"] == {"name": "cxnova.agent.orchestration", "version": __version__}
    root = spans[0]
    assert [s["name"] for s in spans] == ["invoke_agent UTM Generation", "utm_generation.resolve_campaign", "utm_generation.build_links", "utm_generation.export"]
    assert root["attrs"] == {"cxnova.run.id": ctx.run_id, "gen_ai.operation.name": "invoke_agent", "gen_ai.agent.id": "utm_generation",
                             "gen_ai.agent.name": "UTM Generation", "cxnova.kind": "agent", "cxnova.status": "ok"}
    assert "parentSpanId" not in root and "status" not in root and all(s["parentSpanId"] == root["spanId"] for s in spans[1:])
    assert all(s["kind"] == 1 and re.fullmatch(r"[0-9a-f]{32}", s["traceId"]) and re.fullmatch(r"[0-9a-f]{16}", s["spanId"]) for s in spans)
    assert len({s["spanId"] for s in spans}) == 4 and len({s["traceId"] for s in spans}) == 1
    for s in spans:   # times are nanoseconds as decimal text, and a span ends no earlier than it starts
        assert isinstance(s["startTimeUnixNano"], str) and int(root["startTimeUnixNano"]) <= int(s["startTimeUnixNano"]) <= int(s["endTimeUnixNano"]) <= int(root["endTimeUnixNano"])
    assert abs(int(root["startTimeUnixNano"]) / 1e9 - time.time()) < 120 and int(root["startTimeUnixNano"]) % 1_000_000 == 0   # to the millisecond the event was written with
    assert spans[1]["attrs"] == {"cxnova.run.id": ctx.run_id, "cxnova.stage": "resolve_campaign", "cxnova.agent": "utm_generation", "cxnova.kind": "stage"}
    # the trace is the run's: its id comes from the run id, and the run's own record says which trace it is, first
    assert (root["traceId"], root["spanId"]) == (telemetry.trace_id_of(ctx.run_id), telemetry.first_span_of(ctx.run_id))
    first = recorded(env, ctx.run_id)[0]
    assert (first["kind"], first["trace_id"], first["span_id"], first["sampled"]) == ("telemetry.trace", root["traceId"], root["spanId"], True)
    assert ctx.connectors.trace.traceparent() == f"00-{root['traceId']}-{root['spanId']}-01"
    # a second agent run on the same context is the same run going on: one more piece of the trace, under its first span
    assert get_agent("utm_generation").run({**LINKS, "channels": ["social"]}, ctx).status == "ok"
    more = [s for s in collector.spans() if s["spanId"] not in {x["spanId"] for x in spans}]
    assert len(collector.posts) == 2 and [s["name"] for s in more][0] == "invoke_agent UTM Generation" and len(more) == 4
    assert more[0]["parentSpanId"] == root["spanId"] and more[0]["traceId"] == root["traceId"] and all(s["parentSpanId"] == more[0]["spanId"] for s in more[1:])


def test_spans_that_began_in_the_same_millisecond_are_read_the_one_above_first(collector):
    """A quick agent's own span and its first stage often begin in the same millisecond, and the stage, which ends first, is
    sent first. What is sent says which hangs under which, so these tests read them in that order whatever the clock did."""
    trace, at = telemetry.RunTrace("run-3", telemetry.config()), "2026-11-28T10:00:00.250+00:00"
    resolve = {"name": "utm_generation.resolve_campaign", "agent": "utm_generation", "stage": "resolve_campaign"}
    build = {"name": "utm_generation.build_links", "agent": "utm_generation", "stage": "build_links"}
    for evt in [{"kind": "agent.start", "agent": "utm_generation"}, {"kind": "span.start", **resolve}, {"kind": "span.end", **resolve},
                {"kind": "span.start", **build}, {"kind": "span.end", **build}, {"kind": "agent.end", "agent": "utm_generation", "status": "ok"}]:
        trace({**evt, "ts": at})
    spans = collector.spans()
    assert [s["name"] for s in spans] == ["invoke_agent UTM Generation", "utm_generation.resolve_campaign", "utm_generation.build_links"]
    assert len({s["startTimeUnixNano"] for s in spans}) == 1 and all(s["parentSpanId"] == spans[0]["spanId"] for s in spans[1:])


def test_an_action_carried_out_at_once_is_a_tool_span_under_its_agent(collector, monkeypatch):
    from caf.config import reset_settings_cache
    from caf.core import RunContext, get_agent

    monkeypatch.setenv("CAF_AUTO_APPROVE", "true")   # a server set to carry out what its agents propose
    reset_settings_cache()
    result = get_agent("email_creation").run({"overview": "Invite homeowners to the flood webinar."}, RunContext.create())
    assert [(a.kind, a.status) for a in result.pending_actions] == [("esp.export", "done")]
    spans = {s["name"]: s for s in collector.spans()}
    tool, agent = spans["execute_tool esp.export"], spans["invoke_agent Email Creation"]
    assert tool["parentSpanId"] == agent["spanId"] and tool["kind"] == 1 and "status" not in tool and len(collector.posts) == 1
    assert {k: v for k, v in tool["attrs"].items() if k.startswith("gen_ai.")} == {
        "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "esp.export", "gen_ai.tool.type": "extension", "gen_ai.tool.call.id": "esp-1",
        "gen_ai.agent.id": "email_creation"}
    assert int(agent["startTimeUnixNano"]) <= int(tool["startTimeUnixNano"]) <= int(agent["endTimeUnixNano"])
    # in an orchestrated run it is under the step that proposed it, not loose under the run
    from caf.api.server import create_app
    from caf.shop import reset_shops

    reset_shops()
    with TestClient(create_app()) as c:
        acme = customer(c)
        view = settled(c, c.post("/orchestrate", json=EMAIL, headers=acme).json(), acme)
    assert view["status"] == "completed"
    mine = {s["name"]: s for s in collector.spans() if s["attrs"]["cxnova.run.id"] == view["run_id"]}
    assert mine["execute_tool esp.export"]["parentSpanId"] == mine["invoke_agent Email Creation"]["spanId"]
    assert mine["invoke_agent Email Creation"]["parentSpanId"] == mine["invoke_workflow email_creation"]["spanId"]


def test_a_flow_is_a_workflow_span_over_its_steps_and_their_model_calls(collector, client):
    acme = customer(client)
    plan = {"mode": "custom", "steps": [{"id": "links", "agent": "utm_generation", "inputs": LINKS},
                                        {"id": "more", "agent": "utm_generation", "inputs": {**LINKS, "channels": ["social"]}},
                                        {"id": "mail", "agent": "email_creation", "needs": ["links", "more"], "inputs": {"overview": "Invite homeowners.", "export": False}}]}
    view = settled(client, client.post("/orchestrate", json={"goal": "Launch kit", "plan": plan, "wait_s": 90}, headers=acme).json(), acme)
    assert view["status"] == "completed"
    spans = collector.spans()
    by_id = {s["spanId"]: s for s in spans}
    root = next(s for s in spans if "parentSpanId" not in s)
    assert root["name"] == "invoke_workflow orchestrate" and root["kind"] == 1 and len({s["traceId"] for s in spans}) == 1
    assert root["attrs"]["gen_ai.agent.name"] == "orchestrate" and root["attrs"]["cxnova.plan.method"] == "explicit"
    assert {k: root["attrs"][k] for k in ("gen_ai.operation.name", "gen_ai.workflow.name", "cxnova.run.id", "cxnova.account", "cxnova.surface", "cxnova.run.status",
                                          "cxnova.plan.mode", "cxnova.plan.steps", "cxnova.run.steps")} == {
        "gen_ai.operation.name": "invoke_workflow", "gen_ai.workflow.name": "orchestrate", "cxnova.run.id": view["run_id"], "cxnova.account": "acme",
        "cxnova.surface": "api", "cxnova.run.status": "completed", "cxnova.plan.mode": "custom", "cxnova.plan.steps": "3", "cxnova.run.steps": "3"}
    steps = {s["attrs"]["cxnova.step.id"]: s for s in spans if s["attrs"].get("cxnova.kind") == "step"}
    assert set(steps) == {"links", "more", "mail"} and all(s["parentSpanId"] == root["spanId"] and s["attrs"]["cxnova.account"] == "acme" for s in steps.values())
    assert (steps["mail"]["name"], steps["mail"]["attrs"]["gen_ai.agent.id"], steps["mail"]["attrs"]["gen_ai.operation.name"]) == ("invoke_agent Email Creation", "email_creation", "invoke_agent")
    assert steps["mail"]["attrs"]["cxnova.status"] == "degraded" and steps["links"]["attrs"]["cxnova.status"] == "ok"
    # the two steps that ran side by side each keep their own stages
    for step in ("links", "more"):
        own = [s["name"] for s in spans if s.get("parentSpanId") == steps[step]["spanId"]]
        assert own == ["utm_generation.resolve_campaign", "utm_generation.build_links", "utm_generation.export"], (step, own)
    # a model call is a client span under the stage that made it
    chat = collector.named("chat offline")
    assert chat and all(c["kind"] == 3 and by_id[c["parentSpanId"]]["name"].startswith("email_creation.") for c in chat)
    assert {k: chat[0]["attrs"].get(k) for k in ("gen_ai.operation.name", "gen_ai.provider.name", "gen_ai.request.model")} == {
        "gen_ai.operation.name": "chat", "gen_ai.provider.name": "cxnova.offline", "gen_ai.request.model": "offline"}
    # a rented flow is named by the flow
    done = client.post("/flows/campaign_launch/run", json={"inputs": {"url": "https://www.meridian-mutual.example/", "audience": "homeowners"}, "wait_s": 120}, headers=acme).json()
    settled(client, done, acme)
    flow = next(s for s in collector.spans() if s["attrs"].get("gen_ai.workflow.name") == "campaign_launch")
    assert flow["name"] == "invoke_workflow campaign_launch" and flow["attrs"]["cxnova.run.id"] == done["run_id"]


def test_what_each_event_becomes(collector):
    """The listener, fed a run's events by hand: the names and numbers the conventions ask for, and no more."""
    trace = telemetry.RunTrace("run-1", telemetry.config())
    at = lambda s: f"2026-11-28T10:00:{s:06.3f}+00:00"  # noqa: E731
    feed = [{"kind": "orchestrator.start", "ts": at(0), "goal": "SECRET goal", "request": {"playbook": "website_audit", "inputs": {"url": "SECRET"}}},
            {"kind": "orchestrator.step.start", "ts": at(1), "step": "seo", "agent": "technical_seo_recommendations"},
            {"kind": "agent.start", "ts": at(1.1), "agent": "technical_seo_recommendations"},
            {"kind": "span.start", "ts": at(1.2), "name": "technical_seo_recommendations.explain", "agent": "technical_seo_recommendations", "stage": "explain"},
            {"kind": "llm.call", "ts": at(4), "call": "structured", "tier": "balanced", "model": "claude-sonnet-4-5", "provider": "anthropic_foundry",
             "duration_ms": 2500.0, "input_tokens": 1200, "output_tokens": 340, "cost_usd": 0.0087},
            {"kind": "span.error", "ts": at(5), "name": "technical_seo_recommendations.explain", "agent": "technical_seo_recommendations", "stage": "explain",
             "error": "ConnectorError('crawler: SECRET page could not be fetched')", "duration_ms": 4000},
            {"kind": "agent.end", "ts": at(5), "agent": "technical_seo_recommendations", "status": "error", "error": "SECRET text of the failure"},
            {"kind": "orchestrator.step.end", "ts": at(5), "step": "seo", "agent": "technical_seo_recommendations", "status": "error"},
            {"kind": "orchestrator.step.skipped", "ts": at(5), "step": "geo", "agent": "geo_recommendations", "reason": "not subscribed"},
            {"kind": "orchestrator.decision", "ts": at(5.5), "key": "seo/tasks", "decision": "approve", "early": True, "by": "user:dana@acme.example"},
            {"kind": "action.failed", "ts": at(6), "agent": "technical_seo_recommendations", "action": "tasks.create", "error": "PermissionError('SECRET')"},
            {"kind": "orchestrator.step.start", "ts": at(6.5), "step": "geo2", "agent": "geo_recommendations"},   # a step the failure cuts off
            {"kind": "orchestrator.error", "ts": at(7), "error": "RuntimeError: SECRET"},
            {"kind": "orchestrator.end", "ts": at(8), "status": "failed", "headline": "SECRET headline", "steps": {"seo": "error"}}]
    for evt in feed:
        trace(evt)
    spans = {s["name"]: s for s in collector.spans()}
    assert list(spans) == ["invoke_workflow website_audit", "invoke_agent Technical SEO Recommendations", "technical_seo_recommendations.explain",
                           "chat claude-sonnet-4-5", "execute_tool tasks.create", "invoke_agent GEO Recommendations"]
    assert len(collector.posts) == 1                                                                # all of it at once, when the run ended
    chat = spans["chat claude-sonnet-4-5"]
    assert chat["kind"] == 3 and chat["parentSpanId"] == spans["technical_seo_recommendations.explain"]["spanId"]
    assert chat["attrs"] == {"cxnova.run.id": "run-1", "gen_ai.operation.name": "chat", "gen_ai.provider.name": "azure.ai.inference", "gen_ai.request.model": "claude-sonnet-4-5",
                             "gen_ai.usage.input_tokens": "1200", "gen_ai.usage.output_tokens": "340", "cxnova.model.tier": "balanced", "cxnova.model.call": "structured",
                             "cxnova.cost": 0.0087}
    assert int(chat["endTimeUnixNano"]) - int(chat["startTimeUnixNano"]) == 2_500_000_000                 # it began when the call did
    assert {p: telemetry.PROVIDERS[p] for p in ("anthropic", "openai", "azure_openai", "bedrock", "ollama")} == {
        "anthropic": "anthropic", "openai": "openai", "azure_openai": "azure.ai.openai", "bedrock": "aws.bedrock", "ollama": "ollama"}
    # what failed says what kind of failure, never its text
    assert (spans["technical_seo_recommendations.explain"]["status"], spans["technical_seo_recommendations.explain"]["attrs"]["error.type"]) == ({"code": 2}, "ConnectorError")
    step = spans["invoke_agent Technical SEO Recommendations"]
    assert (step["status"], step["attrs"]["error.type"], step["attrs"]["cxnova.status"]) == ({"code": 2}, "agent_error", "error")
    tool = spans["execute_tool tasks.create"]
    assert tool["attrs"]["gen_ai.operation.name"] == "execute_tool" and tool["attrs"]["gen_ai.tool.name"] == "tasks.create" and tool["attrs"]["gen_ai.tool.type"] == "extension"
    assert (tool["status"], tool["attrs"]["error.type"]) == ({"code": 2}, "PermissionError")
    root = spans["invoke_workflow website_audit"]
    assert (root["status"], root["attrs"]["error.type"], root["attrs"]["cxnova.run.status"]) == ({"code": 2}, "RuntimeError", "failed")
    cut = spans["invoke_agent GEO Recommendations"]                                                  # what the run cut off ends with the run
    assert (cut["endTimeUnixNano"], cut["parentSpanId"]) == (root["endTimeUnixNano"], root["spanId"]) and "status" not in cut and "cxnova.status" not in cut["attrs"]
    assert root["events"] == [
        {"timeUnixNano": root["events"][0]["timeUnixNano"], "name": "step.skipped", "attributes": [
            {"key": "cxnova.step.id", "value": {"stringValue": "geo"}}, {"key": "gen_ai.agent.id", "value": {"stringValue": "geo_recommendations"}},
            {"key": "cxnova.reason", "value": {"stringValue": "not subscribed"}}]},
        {"timeUnixNano": root["events"][1]["timeUnixNano"], "name": "approval.decided", "attributes": [       # what was decided, not by whom
            {"key": "cxnova.action", "value": {"stringValue": "seo/tasks"}}, {"key": "cxnova.decision", "value": {"stringValue": "approve"}}]}]
    assert "SECRET" not in collector.text() and "dana@" not in collector.text()
    assert telemetry._error_type("no shape at all") == "_OTHER" and telemetry._error_type("caf.connectors.base.ConnectorError: x") == "ConnectorError"

    # a run that stalled and is picked up: what happens then is one more piece of the same trace, sent when it ends
    before = len(collector.posts)
    again = telemetry.RunTrace("run-1", telemetry.config(), earlier={"trace_id": root["traceId"], "span_id": root["spanId"], "sampled": True})
    for evt in [{"kind": "orchestrator.continue", "ts": at(20)}, {"kind": "orchestrator.step.start", "ts": at(21), "step": "geo", "agent": "geo_recommendations"},
                {"kind": "orchestrator.decision", "ts": at(22), "key": "seo/tasks", "decision": "reject", "early": True},
                {"kind": "orchestrator.step.end", "ts": at(23), "step": "geo", "agent": "geo_recommendations", "status": "ok"}]:
        again(evt)
    telemetry.flush()
    assert len(collector.posts) == before                                                         # it is still going: nothing is sent yet
    again({"kind": "orchestrator.end", "ts": at(24), "status": "completed", "steps": {"seo": "error", "geo": "ok"}})
    later = [s for s in collector.spans() if int(s["startTimeUnixNano"]) > int(root["endTimeUnixNano"])]
    assert len(collector.posts) == before + 1 and [s["name"] for s in later] == ["invoke_workflow", "invoke_agent GEO Recommendations"]
    assert (later[0]["traceId"], later[0]["parentSpanId"], later[0]["attrs"]["cxnova.run.continued"]) == (root["traceId"], root["spanId"], True)
    assert [e["name"] for e in later[0]["events"]] == ["approval.decided"] and later[1]["parentSpanId"] == later[0]["spanId"]

    # the same run, when its caller chose not to record: nothing is sent, and what it calls is told so
    quiet = telemetry.RunTrace("run-1", telemetry.config(), earlier={"trace_id": root["traceId"], "span_id": root["spanId"], "sampled": False})
    for evt in [{"kind": "orchestrator.continue", "ts": at(25)}, {"kind": "orchestrator.end", "ts": at(26), "status": "completed"}]:
        quiet(evt)
    telemetry.flush()
    assert len(collector.posts) == before + 1 and quiet.traceparent() == f"00-{root['traceId']}-{root['spanId']}-00"

    # a run that stopped to wait, and a decision taken then: it is sent when it is taken
    paused = telemetry.RunTrace("run-5", telemetry.config())
    for evt in [{"kind": "orchestrator.start", "ts": at(30), "request": {"agent": "email_creation"}}, {"kind": "orchestrator.waiting", "ts": at(31), "status": "awaiting_approval", "held": 2}]:
        paused(evt)
    telemetry.flush()
    before = len(collector.posts)
    for evt in [{"kind": "action.done", "ts": at(32), "agent": "email_creation", "action": "esp.export", "id": "esp-1"},
                {"kind": "orchestrator.decision", "ts": at(33), "key": "a/esp-1", "decision": "approve", "early": True}]:
        paused(evt)
    telemetry.flush()
    assert len(collector.posts) == before + 1 and sorted(s["name"] for s in collector.posts[-1]["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"]) == [
        "execute_tool esp.export", "invoke_workflow"]

    # a run that failed without the graph saying why, and one that ended with errors in it
    for status, expected in (("failed", ({"code": 2}, "run_failed")), ("completed_with_errors", (None, None))):
        ended = telemetry.RunTrace("run-6", telemetry.config())
        for evt in [{"kind": "orchestrator.start", "ts": at(40), "request": {}}, {"kind": "orchestrator.end", "ts": at(41), "status": status, "steps": {}}]:
            ended(evt)
        telemetry.flush()
        span = collector.posts[-1]["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        attrs = {a["key"]: next(iter(a["value"].values())) for a in span["attributes"]}
        assert (span.get("status"), attrs.get("error.type")) == expected and attrs["cxnova.run.status"] == status and "cxnova.run.steps" not in attrs

    # an agent that runs another inside itself: the inner one hangs under the stage that ran it, and all of it is sent once
    nested = telemetry.RunTrace("run-7", telemetry.config())
    before = len(collector.posts)
    for evt in [{"kind": "agent.start", "ts": at(50), "agent": "competitive_insights"},
                {"kind": "span.start", "ts": at(51), "name": "competitive_insights.gather", "agent": "competitive_insights", "stage": "gather"},
                {"kind": "agent.start", "ts": at(52), "agent": "content_summary"},
                {"kind": "agent.end", "ts": at(53), "agent": "content_summary", "status": "error", "error": "SECRET"},
                {"kind": "span.end", "ts": at(54), "name": "competitive_insights.gather", "agent": "competitive_insights", "stage": "gather"}]:
        nested(evt)
    telemetry.flush()
    assert len(collector.posts) == before                                                         # the outer agent is still at work
    nested({"kind": "agent.end", "ts": at(55), "agent": "competitive_insights", "status": "ok"})
    telemetry.flush()
    got = {s["name"]: s for s in collector.posts[-1]["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"]}
    assert len(collector.posts) == before + 1 and set(got) == {"invoke_agent Competitive Insights", "competitive_insights.gather", "invoke_agent Content Summary"}
    outer, inner = got["invoke_agent Competitive Insights"], got["invoke_agent Content Summary"]
    assert inner["parentSpanId"] == got["competitive_insights.gather"]["spanId"] and inner["status"] == {"code": 2} and "status" not in outer
    assert outer["spanId"] == telemetry.first_span_of("run-7") and "parentSpanId" not in outer and "SECRET" not in collector.text()


def test_steps_at_work_side_by_side_keep_their_own_spans(collector):
    """Two steps of the same agent in two threads, their events interleaved, and a stage that a third thread runs."""
    from concurrent.futures import ThreadPoolExecutor

    trace = telemetry.RunTrace("run-8", telemetry.config())
    one, two, three = (ThreadPoolExecutor(max_workers=1) for _ in range(3))

    def feed(thread, kind, second, **data):
        thread.submit(trace, {"kind": kind, "ts": f"2026-11-28T10:00:{second:06.3f}+00:00", **data}).result()

    draft = {"name": "email_creation.draft", "agent": "email_creation", "stage": "draft"}
    fetch = {"name": "competitive_insights.fetch", "agent": "competitive_insights", "stage": "fetch"}
    trace({"kind": "orchestrator.start", "ts": "2026-11-28T10:00:00.000+00:00", "request": {}})
    try:
        feed(one, "orchestrator.step.start", 1.0, step="a", agent="email_creation")
        feed(two, "orchestrator.step.start", 1.1, step="b", agent="email_creation")
        feed(one, "orchestrator.step.start", 1.2, step="c", agent="competitive_insights")
        feed(one, "agent.start", 1.3, agent="email_creation")
        feed(two, "agent.start", 1.4, agent="email_creation")
        feed(one, "span.start", 2.0, **draft)
        feed(two, "span.start", 2.1, **draft)
        feed(three, "span.start", 2.2, **fetch)                       # a stage of step c that another thread runs
        feed(one, "llm.call", 3.0, model="m-one", provider="openai", duration_ms=500)
        feed(two, "llm.call", 3.1, model="m-two", provider="openai", duration_ms=500)
        feed(three, "llm.call", 3.2, model="m-three", provider="openai", duration_ms=500)
        feed(one, "span.end", 3.5, **draft)
        feed(two, "span.end", 4.0, **draft)
        feed(three, "span.end", 4.1, **fetch)
        for thread, step, agent in ((one, "a", "email_creation"), (two, "b", "email_creation"), (one, "c", "competitive_insights")):
            feed(thread, "orchestrator.step.end", 5.0, step=step, agent=agent, status="ok")
    finally:
        for thread in (one, two, three):
            thread.shutdown()
    trace({"kind": "orchestrator.end", "ts": "2026-11-28T10:00:06.000+00:00", "status": "completed", "steps": {"a": "ok", "b": "ok", "c": "ok"}})
    spans = collector.spans()
    by_id = {s["spanId"]: s for s in spans}
    step = {s["attrs"]["cxnova.step.id"]: s for s in spans if s["attrs"].get("cxnova.kind") == "step"}
    assert len(spans) == 10 and len(collector.posts) == 1 and len({s["parentSpanId"] for s in step.values()}) == 1   # a run, three steps, three stages, three calls
    stage_of = {s["parentSpanId"]: s for s in spans if s["attrs"].get("cxnova.kind") == "stage"}                  # by the step each hangs under
    assert set(stage_of) == {step["a"]["spanId"], step["b"]["spanId"], step["c"]["spanId"]}
    for model, of in (("m-one", "a"), ("m-two", "b"), ("m-three", "c")):   # each call under the stage of the step whose thread made it
        call = next(s for s in spans if s["name"] == f"chat {model}")
        assert by_id[call["parentSpanId"]] is stage_of[step[of]["spanId"]], model
    ended = lambda of: int(stage_of[step[of]["spanId"]]["endTimeUnixNano"]) % 60_000_000_000  # noqa: E731
    assert (ended("a"), ended("b"), ended("c")) == (3_500_000_000, 4_000_000_000, 4_100_000_000)      # and each stage ended when its own thread said so


def test_a_model_call_outside_any_run_is_a_trace_of_its_own(collector, env, client):
    """A plan's preview asks a model and runs nothing: the call is sent as it is, and the preview still leaves no record."""
    from caf.core import RunContext

    ctx = RunContext.create()
    assert not (env / "runs" / ctx.run_id).exists()                                                # a context that records nothing leaves nothing
    ctx.llm.complete("Say hello.", tier="fast")
    spans = collector.spans()
    assert len(collector.posts) == 1 and [(s["name"], s["kind"], s["traceId"]) for s in spans] == [("chat offline", 3, telemetry.trace_id_of(ctx.run_id))]
    assert "parentSpanId" not in spans[0] and spans[0]["attrs"]["cxnova.run.id"] == ctx.run_id
    # under the caller's span when the caller is in a trace; under the run's first span when the run began before
    call = {"kind": "llm.call", "ts": "2026-11-28T10:00:01+00:00", "model": "m", "provider": "mistral", "duration_ms": -5, "tier": "", "input_tokens": None}
    for kw, parent in (({"parent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01"}, "b" * 16),
                       ({"earlier": {"trace_id": "c" * 32, "span_id": "d" * 16, "sampled": True}}, "d" * 16)):
        telemetry.RunTrace("run-2", telemetry.config(), **kw)(call)
        assert collector.spans() and collector.posts[-1]["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["parentSpanId"] == parent
    last = collector.posts[-1]["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    assert {a["key"]: next(iter(a["value"].values())) for a in last["attributes"]} == {       # what has no value is left out; a provider is named as it names itself
        "cxnova.run.id": "run-2", "gen_ai.operation.name": "chat", "gen_ai.provider.name": "mistral", "gen_ai.request.model": "m"}
    assert int(last["endTimeUnixNano"]) >= int(last["startTimeUnixNano"])                            # whatever the clock did
    acme = customer(client)
    assert client.post("/plan", json={"goal": "Launch a flood webinar campaign"}, headers=acme).status_code == 200
    assert not [p.name for p in (env / "runs").iterdir() if p.name.startswith(("plan-", "draft-"))]


def test_what_a_run_worked_on_is_never_sent(collector, client):
    acme = customer(client)
    asked = {"goal": "Write to SECRETGOAL about the flood webinar", "agent": "email_creation",
             "inputs": {"overview": "Invite SECRETINPUT homeowners to the flood webinar.", "audience_variants": ["SECRETAUDIENCE landlords"]}, "wait_s": 60}
    view = settled(client, client.post("/orchestrate", json=asked, headers=acme).json(), acme)
    assert view["status"] == "awaiting_approval" and "SECRETINPUT" in json.dumps(view)            # the run itself has all of it
    # an input the agent refuses, with the value in the refusal
    bad = client.post("/agents/utm_generation/run", json={"inputs": {"base_url": "SECRETNOTAURL", "campaign": "x", "channels": ["email"]}}, headers=acme)
    assert bad.status_code in (200, 422)
    sent = collector.text()
    assert collector.posts and "SECRET" not in sent
    assert '"cxnova.account"' in sent and "acme" in sent and "Bearer" not in sent and "cxn_" not in sent   # the account by its id; no key


# ------------------------------------------------------------------------------------------------ one trace over time, and across systems
def test_a_run_that_waits_and_goes_on_is_one_trace(collector, client, env):
    acme = customer(client)
    held = settled(client, client.post("/orchestrate", json=EMAIL, headers=acme).json(), acme)
    assert held["status"] == "awaiting_approval"
    first = collector.spans()
    root = next(s for s in first if "parentSpanId" not in s)
    assert (root["name"], root["attrs"]["cxnova.run.status"], root["attrs"]["cxnova.run.held"]) == ("invoke_workflow email_creation", "awaiting_approval", "1")
    assert root["spanId"] == telemetry.first_span_of(held["run_id"]) and len(collector.posts) == 1   # what there was, was sent when it stopped to wait
    waiting = [e for e in recorded(env, held["run_id"]) if e["kind"] == "orchestrator.waiting"]
    assert waiting and (waiting[0]["status"], waiting[0]["held"]) == ("awaiting_approval", 1)

    done = settled(client, client.post(f"/runs/{held['run_id']}/approvals", json={"decisions": {"*": "approve"}, "wait_s": 60}, headers=acme).json(), acme)
    assert done["status"] == "completed"
    later = [s for s in collector.spans() if s["spanId"] not in {x["spanId"] for x in first}]
    assert later and {s["traceId"] for s in later} == {root["traceId"]}                              # the same trace
    again = next(s for s in later if s["name"] == "invoke_workflow")
    assert again["parentSpanId"] == root["spanId"] and again["attrs"]["cxnova.run.continued"] is True and again["attrs"]["cxnova.run.status"] == "completed"
    assert again["attrs"]["cxnova.account"] == "acme"
    tool = next(s for s in later if s["name"] == "execute_tool esp.export")
    assert tool["attrs"]["gen_ai.tool.name"] == "esp.export" and tool["attrs"]["gen_ai.operation.name"] == "execute_tool" and "status" not in tool
    assert tool["attrs"]["gen_ai.tool.call.id"] == "esp-1" and tool["attrs"]["cxnova.surface"] == "resume"
    assert tool["parentSpanId"] == again["spanId"] and int(again["startTimeUnixNano"]) <= int(tool["startTimeUnixNano"]) <= int(again["endTimeUnixNano"])
    kinds = [e["kind"] for e in recorded(env, held["run_id"])]
    assert kinds.count("telemetry.trace") == 1 and kinds[0] == "telemetry.trace"                     # said once, when the run began
    assert kinds.count("orchestrator.waiting") == 1 and kinds[-1] == "orchestrator.end"               # it waited once; a run that ended does not wait


def test_a_decision_taken_on_its_own_is_sent_when_it_is_taken(collector, client):
    """Two actions are held and one is decided: the run still waits, so what was done is all there is to send for now."""
    acme = customer(client)
    plan = {"mode": "custom", "steps": [{"id": "a", "agent": "email_creation", "inputs": {"overview": "Invite homeowners."}},
                                        {"id": "b", "agent": "email_creation", "inputs": {"overview": "Invite landlords."}}]}
    held = settled(client, client.post("/orchestrate", json={"goal": "Two mails", "plan": plan, "wait_s": 90}, headers=acme).json(), acme)
    assert held["status"] == "awaiting_approval" and [p["key"] for p in held["pending_approvals"]] == ["a/esp-1", "b/esp-1"]
    first = {s["spanId"] for s in collector.spans()}
    root = telemetry.first_span_of(held["run_id"])
    one = client.post(f"/runs/{held['run_id']}/approvals", json={"decisions": {"a/esp-1": "approve"}, "wait_s": 60}, headers=acme).json()
    assert one["status"] == "awaiting_approval" and [p["key"] for p in one["pending_approvals"]] == ["b/esp-1"]
    piece = [s for s in collector.spans() if s["spanId"] not in first]
    assert len(collector.posts) == 2 and sorted(s["name"] for s in piece) == ["execute_tool esp.export", "invoke_workflow"]
    went_on = next(s for s in piece if s["name"] == "invoke_workflow")
    assert went_on["parentSpanId"] == root and went_on["attrs"]["cxnova.run.continued"] is True and "cxnova.run.status" not in went_on["attrs"]
    assert [(e["name"], {a["key"]: a["value"]["stringValue"] for a in e["attributes"]}) for e in went_on["events"]] == [
        ("approval.decided", {"cxnova.action": "a/esp-1", "cxnova.decision": "approve"})]
    assert next(s for s in piece if s["name"] == "execute_tool esp.export")["parentSpanId"] == went_on["spanId"]
    # the other is turned down: the run ends, and nothing more was carried out
    done = settled(client, client.post(f"/runs/{held['run_id']}/approvals", json={"decisions": {"b/esp-1": "reject"}, "wait_s": 60}, headers=acme).json(), acme)
    spans = collector.spans()
    last = [s for s in spans if s["spanId"] not in first and s not in piece and s["spanId"] not in {p["spanId"] for p in piece}]
    assert done["status"] == "completed" and [(s["name"], s["attrs"].get("cxnova.run.status"), s["parentSpanId"]) for s in last] == [("invoke_workflow", "completed", root)]
    assert len([s for s in spans if s["name"].startswith("execute_tool")]) == 1 and len({s["traceId"] for s in spans}) == 1


def test_a_callers_trace_is_continued(collector, client, env):
    acme = customer(client)
    trace_id, caller = "4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7"
    ran = client.post("/agents/utm_generation/run", json={"inputs": LINKS}, headers={**acme, "traceparent": f"00-{trace_id}-{caller}-01"}).json()
    spans = collector.spans()
    root = next(s for s in spans if s["name"] == "invoke_agent UTM Generation")
    assert {s["traceId"] for s in spans} == {trace_id} and root["parentSpanId"] == caller and root["spanId"] == telemetry.first_span_of(ran["run_id"])
    assert recorded(env, ran["run_id"])[0]["trace_id"] == trace_id
    # a run started through the orchestrator, and one that goes on later: still the caller's trace
    held = settled(client, client.post("/orchestrate", json=EMAIL, headers={**acme, "traceparent": f"00-{trace_id}-{caller}-01"}).json(), acme)
    done = settled(client, client.post(f"/runs/{held['run_id']}/approvals", json={"decisions": {"*": "approve"}, "wait_s": 60},
                                       headers={**acme, "traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01"}).json(), acme)   # whoever approves is in a trace of their own
    mine = [s for s in collector.spans() if s["attrs"]["cxnova.run.id"] == held["run_id"]]
    assert done["status"] == "completed" and {s["traceId"] for s in mine} == {trace_id}
    assert next(s for s in mine if s["name"] == "invoke_workflow email_creation")["parentSpanId"] == caller
    # a caller that came in over A2A
    sent = client.post("/a2a", headers={**acme, "A2A-Version": "1.0", "traceparent": f"00-{trace_id}-{caller}-01"}, json={
        "jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": {"messageId": "m-1", "role": "ROLE_USER", "parts": [
            {"data": {"agent": "utm_generation", "inputs": LINKS}}]}}}).json()["result"]["task"]
    for _ in range(100):
        task = [s for s in collector.spans() if s["attrs"]["cxnova.run.id"] == sent["id"] and "cxnova.run.status" in s["attrs"]]
        if task:
            break
        time.sleep(0.1)
    assert [(s["traceId"], s["parentSpanId"], s["attrs"]["cxnova.surface"]) for s in task] == [(trace_id, caller, "a2a")]
    # a system that calls a webhook trigger
    hook = client.post("/shop/admin/api/customers/acme/triggers", headers=ADMIN, json={"kind": "webhook", "name": "Links", "agent": "utm_generation", "inputs": LINKS}).json()
    began = client.post("/hooks/" + hook["id"], json={"id": "evt-1"}, headers={"Authorization": "Bearer " + hook["secret"], "traceparent": f"00-{trace_id}-{caller}-01"}).json()
    for _ in range(100):
        mine = [s for s in collector.spans() if s["attrs"]["cxnova.run.id"] == began["run_id"] and s.get("parentSpanId") == caller]
        if mine:
            break
        time.sleep(0.1)
    assert [(s["traceId"], s["attrs"]["cxnova.surface"], s["attrs"]["cxnova.account"]) for s in mine] == [(trace_id, "webhook", "acme")]
    # a caller that chose not to record its trace is followed in that (the default sampler asks the parent)
    before = len(collector.posts)
    quiet = client.post("/agents/utm_generation/run", json={"inputs": LINKS}, headers={**acme, "traceparent": f"00-{trace_id}-{caller}-00"}).json()
    telemetry.flush()
    assert quiet["status"] == "ok" and len(collector.posts) == before and recorded(env, quiet["run_id"])[0]["sampled"] is False
    # and so is the run that waited in that caller's trace, when it goes on
    hushed = settled(client, client.post("/orchestrate", json=EMAIL, headers={**acme, "traceparent": f"00-{trace_id}-{caller}-00"}).json(), acme)
    assert hushed["status"] == "awaiting_approval"
    assert settled(client, client.post(f"/runs/{hushed['run_id']}/approvals", json={"decisions": {"*": "approve"}, "wait_s": 60}, headers=acme).json(), acme)["status"] == "completed"
    telemetry.flush()
    assert len(collector.posts) == before
    unrecorded = telemetry.RunTrace("run-9", telemetry.config(), parent=f"00-{trace_id}-{caller}-00")
    assert unrecorded.traceparent() == f"00-{trace_id}-{telemetry.first_span_of('run-9')}-00"            # and what it calls is told the same
    # a header that is not a trace context is not one
    for junk in ("garbage", "00-" + "g" * 32 + "-" + "1" * 16 + "-01", f"ff-{trace_id}-{caller}-01", f"00-{trace_id}-{caller}", f"00-{trace_id.upper()}-{caller}-01",
                 f"00-{'0' * 32}-{caller}-01", f"00-{trace_id}-{'0' * 16}-01", f"00-{trace_id}-{caller}-01-more"):
        own = client.post("/agents/utm_generation/run", json={"inputs": LINKS}, headers={**acme, "traceparent": junk}).json()
        assert recorded(env, own["run_id"])[0]["trace_id"] == telemetry.trace_id_of(own["run_id"]), junk
    # a later version of the header is read for what every version begins with
    assert telemetry.caller_of(f"01-{trace_id}-{caller}-01-what-a-later-version-adds") == (trace_id, caller, "01")
    assert telemetry.caller_of(f" 00-{trace_id}-{caller}-00 ") == (trace_id, caller, "00") and telemetry.caller_of(None) is None


def test_what_leaves_for_an_outside_tool_or_agent_carries_the_trace_on(collector, env, monkeypatch):
    import httpx
    from test_outside import FakeAgent, FakeMcp

    from caf.config import reset_settings_cache
    from caf.connectors import ConnectorHub
    from caf.core import RunContext, get_agent
    from caf.core import reload_agents
    from caf.packs import reset_packs

    for name, value in {"CAF_TOOLS_PROVIDER": "mcp", "CAF_TOOLS_URL": "https://tools.partner.example/mcp", "CAF_TOOLS_TOKEN": "tok-acme",
                        "CAF_AGENTS_PROVIDER": "a2a", "CAF_AGENTS_URL": "https://agents.partner.example", "CAF_AGENTS_TOKEN": "tok-partner", "CAF_PACKS_DISABLED": ""}.items():
        monkeypatch.setenv(name, value)
    reset_settings_cache()
    reset_packs()
    reload_agents()
    tools, partner = FakeMcp("modern"), FakeAgent("1.0")
    real = ConnectorHub.config_for

    def config_for(self, kind):
        cfg, owner = real(self, kind)
        stand = {"tools": tools, "agents": partner}.get(kind)
        return ({**cfg, "_transport": httpx.MockTransport(stand), "retry_backoff_s": 0} if stand and cfg.get("provider") in ("mcp", "a2a") else cfg), owner

    monkeypatch.setattr(ConnectorHub, "config_for", config_for)
    try:
        ctx = RunContext.create()
        assert get_agent("outside_tool").run({"tool": "find_account", "arguments": {"name": "ACME"}}, ctx).status == "ok"
        spans = {s["spanId"]: s for s in collector.spans()}
        trace_id = telemetry.trace_id_of(ctx.run_id)
        seen = [(method, heads["traceparent"], body["params"]["_meta"]["traceparent"]) for method, heads, body in tools.seen]
        assert [m for m, _, _ in seen] == ["server/discover", "tools/list", "tools/call"]
        for _, header, meta in seen:   # the header and the revision's own place for it say the same: this trace, under the span that made the call
            version, tid, span_id, flags = header.split("-")
            assert (version, tid, flags) == ("00", trace_id, "01") and header == meta and spans[span_id]["name"] == "outside_tool.run"
        ctx = RunContext.create()
        assert get_agent("outside_agent").run({"request": "Review this."}, ctx).status == "ok"
        headers = [h["traceparent"] for _, h, _ in partner.seen]
        assert headers and all(h.startswith(f"00-{telemetry.trace_id_of(ctx.run_id)}-") and h.endswith("-01") for h in headers)
        # with nothing sent as a trace, nothing is carried
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT")
        tools.seen.clear()
        assert get_agent("outside_tool").run({"tool": "find_account", "arguments": {"name": "ACME"}}, RunContext.create()).status == "ok"
        assert tools.seen and not any("traceparent" in heads or "traceparent" in body["params"]["_meta"] for _, heads, body in tools.seen)
    finally:
        monkeypatch.setenv("CAF_PACKS_DISABLED", "*")
        reset_packs()
        reload_agents()


def test_a_caller_over_mcp_has_its_trace_continued(collector, client):
    pytest.importorskip("mcp")
    acme = customer(client)
    trace_id, caller = "4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7"
    meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"}}
    reply = client.post("/mcp/", json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "run_utm_generation", "arguments": {"inputs": LINKS}, "_meta": meta}},
                        headers={**acme, "accept": "application/json, text/event-stream", "content-type": "application/json", "mcp-protocol-version": "2026-07-28",
                                 "mcp-method": "tools/call", "mcp-name": "run_utm_generation", "traceparent": f"00-{trace_id}-{caller}-01"})
    assert reply.status_code == 200 and "result" in reply.json(), reply.text
    root = next(s for s in collector.spans() if s["name"] == "invoke_agent UTM Generation")
    assert (root["traceId"], root["parentSpanId"], root["attrs"]["cxnova.surface"], root["attrs"]["cxnova.account"]) == (trace_id, caller, "mcp", "acme")


# ------------------------------------------------------------------------------------------------ what is not work
def test_a_check_of_the_layer_is_not_sent_as_work(collector, client, env):
    """A health probe, the agent check on an account, a certification trial, an evaluation case and a flow's test run."""
    from caf.certify import certify
    from caf.config import get_settings
    from caf.core import LLM, get_agent
    from caf.evaluate import _run
    from caf.health import liveness

    customer(client)
    assert liveness(offline=True, only=["utm_generation", "email_creation"])["live"] == 2
    assert client.post("/shop/admin/api/customers/acme/check?only=utm_generation", headers=ADMIN).json()["passed"] == 1
    assert certify(agents=["utm_generation"], fast=True)["agents"][0]["trials"]
    assert _run(get_agent("utm_generation"), LINKS, LLM(get_settings().llm, provider="offline"))["status"] == "ok"
    tried = client.post("/shop/admin/api/flows/campaign_launch/test", json={"wait_s": 120}, headers=ADMIN)
    assert tried.status_code == 200 and tried.json()["status"] in ("completed", "completed_with_errors"), tried.text[:300]
    telemetry.flush()
    assert collector.posts == []
    kinds = {e["kind"] for p in (env / "runs").glob("*/trace.jsonl") for e in map(json.loads, p.read_text(encoding="utf-8").splitlines())}
    assert "agent.end" in kinds and "orchestrator.end" in kinds and "telemetry.trace" not in kinds   # they ran, and none says it is a trace
    # which runs those are: by what they say of themselves, or by the id their kind is given
    check = telemetry.a_check
    assert check("run-1", {"probe": True}) and check("run-1", {"hold_actions": True}) and check("c-acme-1", {"surface": "check"})
    assert all(check(f"{kind}-20261128-101500-ab12cd") for kind in ("health", "eval", "check", "flowtest"))
    assert not any(check(run_id, options) for run_id, options in (("run-1", None), ("orch-1", {}), ("c-check-1", {"surface": "api"}), ("c-acme-1", {"surface": "resume"}),
                                                                    ("c-eval-1", {"surface": "schedule", "auto_approve": True})))


# ------------------------------------------------------------------------------------------------ a collector that is down
def test_a_collector_that_is_down_never_touches_a_run(collector, client, caplog, monkeypatch):
    acme = customer(client)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "authorization=Bearer%20abc")
    collector.answers = [503, ConnectionError("refused"), 502, 429, 200, 400, 401]
    with caplog.at_level(logging.WARNING, logger="caf.telemetry"):
        for expected_posts in (3, 5, 6, 7):   # given up on after three tries; taken on the second; refused outright (not tried again), twice
            ran = client.post("/agents/utm_generation/run", json={"inputs": LINKS}, headers=acme)
            assert ran.status_code == 200 and ran.json()["status"] == "ok"
            telemetry.flush()
            assert len(collector.posts) == expected_posts
    said = [r.message for r in caplog.records if "could not be sent" in r.message]
    assert len(said) == 1 and "otel.cxnova.example" in said[0] and "4318" not in said[0]             # said once, by the host alone
    # the same export is what is tried again
    assert collector.posts[0]["raw"] == collector.posts[1]["raw"] == collector.posts[2]["raw"] and collector.posts[3]["raw"] == collector.posts[4]["raw"]
    assert collector.posts[0]["timeout"] == 10.0 and collector.posts[0]["headers"] == {"authorization": "Bearer abc", "Content-Type": "application/json"}
    # each answer that says "later" is tried again
    for later in (429, 502, 503, 504):
        collector.answers, sent = [later, 200], len(collector.posts)
        assert telemetry.send(telemetry.config(), {"resourceSpans": []}) is True and len(collector.posts) == sent + 2, later
    # what counts as taken: any 2xx
    for answer, taken in ((204, True), (202, True), (400, False), (301, False)):
        collector.answers = [answer]
        assert telemetry.send(telemetry.config(), {"resourceSpans": []}) is taken, answer


def test_the_export_is_an_http_post_a_collector_takes(env, monkeypatch):
    """The one test with a socket: a receiver on this machine, and the POST as it really leaves (no stand-in)."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from caf.core import RunContext, get_agent

    got: list[dict] = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("content-length") or 0))
            got.append({"path": self.path, "type": self.headers.get("content-type"), "key": self.headers.get("x-api-key"), "body": json.loads(body)})
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Receiver)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):   # this machine's proxy is not on the way to itself
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", f"http://127.0.0.1:{server.server_address[1]}")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "x-api-key=k%3D1")
        monkeypatch.setattr(telemetry, "post", None)
        ctx = RunContext.create()
        assert get_agent("utm_generation").run(LINKS, ctx).status == "ok"
        telemetry.flush()
    finally:
        server.shutdown()
        server.server_close()
    assert [(g["path"], g["type"], g["key"]) for g in got] == [("/v1/traces", "application/json", "k=1")]
    spans = got[0]["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert len(spans) == 4 and {s["traceId"] for s in spans} == {telemetry.trace_id_of(ctx.run_id)}


def test_the_service_and_the_portal_say_it(collector, client):
    assert client.get("/health").json()["telemetry"] == {"traces": True, "to": "https://otel.cxnova.example:4318", "encoding": "OTLP/HTTP JSON",
                                                         "service": "cxnova-agent-orchestration-layer", "content": "none"}
    # the line the service prints when it starts
    assert telemetry.line() == "runs are sent to https://otel.cxnova.example:4318 as service 'cxnova-agent-orchestration-layer' (OTLP over HTTP in JSON; names and counts, no content)"
    assert telemetry.line({}) == "not sent (set OTEL_EXPORTER_OTLP_ENDPOINT to send runs to an OpenTelemetry collector)"
    portal = client.get("/shop/static/portal.js").text
    assert '"Sent as OpenTelemetry trace "' in portal and 'e.sampled === false ? "Not sent as a trace' in portal and 'k === "orchestrator.waiting"' in portal

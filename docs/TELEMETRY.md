# Runs as OpenTelemetry traces

A run already keeps its own record (`runs/<run id>/trace.jsonl`, shown in the portal). With an OTLP endpoint set, the
same run is also sent as an **OpenTelemetry trace**, so it shows up in the observability tool your organisation
already uses, next to the systems that called it and the systems it called. Spans are named by OpenTelemetry's
semantic conventions for generative AI.

## Turn it on

In `.env`, with the standard OpenTelemetry variables:

```bash
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318        # an OpenTelemetry Collector's HTTP port; /v1/traces is added
# OTEL_EXPORTER_OTLP_HEADERS=authorization=Bearer%20<token>   # what the endpoint asks for, percent-encoded
# OTEL_SERVICE_NAME=cxnova-prod
# OTEL_RESOURCE_ATTRIBUTES=deployment.environment.name=prod
```

After a restart `/health` says `"telemetry": {"traces": true, "to": "http://localhost:4318", ...}`, and so do the
lines the service prints when it starts and the status a Windows update ends with (`traces: sent to ...`). Nothing is
sent, and nothing changes, while no endpoint is set.

| Variable | What it does here |
|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Where to send. `/v1/traces` is added to it |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | Where to send traces, used exactly as written (wins over the one above) |
| `OTEL_EXPORTER_OTLP_HEADERS`, `OTEL_EXPORTER_OTLP_TRACES_HEADERS` | Headers for every export: `key=value,key2=value2`, values percent-encoded |
| `OTEL_EXPORTER_OTLP_TIMEOUT` | Milliseconds one export may take (10000) |
| `OTEL_SERVICE_NAME`, `OTEL_RESOURCE_ATTRIBUTES` | How this installation is named in your tool (`cxnova-agent-orchestration-layer` unless set) |
| `OTEL_TRACES_SAMPLER`, `OTEL_TRACES_SAMPLER_ARG` | `always_on`, `always_off`, `traceidratio` (with a share between 0 and 1) and their `parentbased_` forms. Default `parentbased_always_on`: every run, except one whose caller chose not to record its own trace |
| `OTEL_SDK_DISABLED=true`, `OTEL_TRACES_EXPORTER=none` | Off, whatever else is set |

No OpenTelemetry package has to be installed. The layer builds the spans from the events it records anyway and sends
them as **OTLP over HTTP in JSON**. An OpenTelemetry Collector takes that on port 4318, and from a Collector the
traces go on to whatever you use (Azure Monitor, Grafana, Datadog, Langfuse and the rest have Collector exporters or
take OTLP). gRPC (port 4317) is not spoken: with `OTEL_EXPORTER_OTLP_PROTOCOL=grpc` nothing is sent and the log says
why. The smallest Collector that shows you the traces:

```yaml
receivers:
  otlp:
    protocols:
      http:
        endpoint: 0.0.0.0:4318
exporters:
  debug:
    verbosity: detailed
service:
  pipelines:
    traces:
      receivers: [otlp]
      exporters: [debug]
```

## What a trace looks like

```
invoke_workflow campaign_launch                 the run
├─ invoke_agent Campaign Brief Generation       a step
│  ├─ campaign_brief_generation.context         a stage of the agent
│  └─ campaign_brief_generation.brief
│     └─ chat claude-sonnet-4-5                 a model call
├─ invoke_agent Email Creation                  (steps that ran side by side overlap)
│  └─ ...
└─ invoke_workflow                              the same run going on after an approval
   └─ execute_tool esp.export                   the action that was carried out
```

| Span | Kind | Attributes |
|---|---|---|
| `invoke_workflow <flow>` | internal | `gen_ai.operation.name=invoke_workflow`, `gen_ai.workflow.name`, `gen_ai.agent.name`, `cxnova.run.status`, `cxnova.run.steps`, `cxnova.plan.mode`, `cxnova.plan.method`, `cxnova.plan.steps`; `cxnova.run.held` (how many actions wait) when it stopped to wait; `cxnova.run.continued` when it is a run going on |
| `invoke_agent <agent name>` | internal | `gen_ai.operation.name=invoke_agent`, `gen_ai.agent.id`, `gen_ai.agent.name`, `cxnova.step.id`, `cxnova.status` |
| `<agent>.<stage>` | internal | `cxnova.stage`, `cxnova.agent` |
| `chat <model>` | client | `gen_ai.operation.name=chat`, `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `cxnova.model.tier`, `cxnova.model.call`, `cxnova.cost` (in the price table's currency) |
| `execute_tool <action>` | internal | `gen_ai.operation.name=execute_tool`, `gen_ai.tool.name` (`cms.publish`, `esp.export`, `tools.call` …), `gen_ai.tool.type=extension`, `gen_ai.tool.call.id` (the action's id), `gen_ai.agent.id` |

The run's span is named by the flow that was run, the playbook, or the one agent that was asked for; a run planned
from a goal alone is `orchestrate`. An agent run on its own (`caf run`, `POST /agents/{id}/run`) has no workflow span:
its `invoke_agent` span is the trace's first.

Every span also carries `cxnova.run.id`, and for an account's run `cxnova.account` (the account's id) and
`cxnova.surface` (how the run came in: `api`, `mcp`, `a2a`, `schedule`, `webhook`; `resume` on what a run does when it
goes on). `cxnova.kind` says which of the layer's things a span is (`step`, `agent`, `stage`). A span that failed has
status error and `error.type`: the kind of error, never its text. A step that was skipped is an event on the run's
span (`step.skipped`), and so is a decision on a held action that was taken apart from the rest, while the run was
still going or while other actions stayed held (`approval.decided`: which action, approved or rejected, not by whom).

`gen_ai.provider.name` is the conventions' name for where the model is served: `anthropic`, `azure.ai.inference`
(Claude on Microsoft Foundry), `azure.ai.openai`, `openai`, `aws.bedrock`, `ollama`; the offline stand-in is
`cxnova.offline`.

## What is sent, and what is not

**Sent:** names (the flow, the agents, the stages, the model, the kind of action), ids (the run, the account, the
step), counts (tokens, steps, actions held), durations, cost, and how each thing ended.

**Not sent:** what a run was asked, was given, was shown or produced. No goal, no input, no prompt, no result, no
error text, no name or address of a person, no key. There is no setting that turns content on.

**Not sent at all: checks of the layer.** A health probe (`caf health`, `/health/agents`), a certification trial
(`caf agents certify`), an evaluation case (`caf agents evaluate`), the agent check on an account and a flow's test
run are nobody's work. A battery fails agents on purpose, and none of that is what the service did, so none of it
reaches your error rates. Their own reports and records are as before.

## One trace, over time and across systems

* **A run is one trace.** Its trace id comes from its run id, and the first line of the run's own record says which
  trace it is (the portal shows it in the run's log: "Sent as OpenTelemetry trace …"). A run that stops to wait for an
  approval sends what there is then; when it goes on, hours later or after a restart, its spans join the same trace.
* **A caller's trace is continued.** A request that carries a W3C `traceparent` header (REST, MCP, A2A, a webhook
  trigger) starts a run inside the caller's trace, under the caller's span. It is the HTTP header that is read: a
  `traceparent` that an MCP client puts only in a request's `_meta` is not.
* **The trace is carried on.** A step handed to an outside agent or tool ([OUTSIDE.md](OUTSIDE.md)) carries
  `traceparent`, as a header and, for an MCP server of the 2026-07-28 revision, in the request's `_meta`, so the other
  side's spans can join. A caller's `tracestate` and baggage are not kept and not passed on.

## When the collector is down

Sending happens on a thread of its own, after the run has settled. An export the collector refuses with 429, 502,
503 or 504, or that cannot be delivered, is tried three times and then dropped; any other refusal is not tried again.
The log says so once. A run is never delayed, failed or stopped by it, and the run's own record is complete either
way. A command (`caf run`, `caf orchestrate`) waits at its end for its trace to go out, for five seconds at most.

## Limits

* **Traces only.** No metrics and no logs are sent. Spend and usage are on the meter ([SPEND.md](SPEND.md)).
* **A run's spans arrive when it settles** (or stops to wait), in one export, not while it runs. If the process dies
  mid-run, that run's spans are not sent; its own record still has every event up to that point.
* **A model call that failed is not a span.** A successful call is; a failed one shows in the status of the stage and
  the agent it failed in.
* **A plan's preview is not a run.** `POST /plan` runs nothing and leaves no record. When it asks a model, that call
  is sent as a trace of one `chat` span.
* **A decision at the end of a run is not an event.** When every held action is decided at once, an approved one
  shows as the `execute_tool` span of what was carried out and a rejected one does not show. Who decided what is in
  the run's record and in the audit log.
* **Only this layer's own work is traced.** The official SDK is not used, so there is no automatic tracing of the HTTP
  and database calls underneath.
* **Steps that run side by side are told apart by the thread that runs them.** A model call an agent makes from a
  helper thread of its own (competitive insights does, one per competitor) is put under the stage that opened last;
  with other steps at work at that moment, that can be another step's stage.
* **The conventions are still in development.** OpenTelemetry marks the `gen_ai.*` names as Development, and moved
  them to a repository of their own in June 2026 (`open-telemetry/semantic-conventions-genai`). The names above are the
  ones in force when this was written (November 2026); expect to adjust dashboards when they settle. The run's span
  carries the flow's name as both `gen_ai.workflow.name` and `gen_ai.agent.name`, because revisions of the conventions
  differ on which of the two names a workflow.

The code is `src/caf/core/telemetry.py`; `tests/test_telemetry.py` holds it to all of the above with a recorder where
the collector would be.

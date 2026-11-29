# Steps done outside this layer: tools on an MCP server, agents that speak A2A

The layer serves its own agents over MCP and A2A ([CUSTOMER_INTEGRATION.md](CUSTOMER_INTEGRATION.md)). This page is the
other direction: a step of a flow that is **done somewhere else**. Two agents make that a step like any other, so it can
be put in a flow, rented, metered, held for approval and audited:

| Agent | What it does | Reaches |
|---|---|---|
| `outside_tool` | Calls a tool on a Model Context Protocol server and hands back what it answers | The kind of system `tools` |
| `outside_agent` | Hands a task to an agent that speaks the Agent2Agent protocol, follows it until it settles, and hands back what it answers | The kind of system `agents` |

Neither does the work, and no model is called here. Which server or agent a run reaches is a **connection**, as for a
CMS or a CRM ([CONNECTORS.md](CONNECTORS.md)): the account's own, or the server's.

## Try it with nothing connected

Out of the box both kinds are served by bundled samples (`sample_data/outside/`): a tool server with three tools and an
outside agent that answers from a file. They reach nothing, and every result that came from them says so.

```bash
caf run outside_tool --set action=list                    # the tools the connection offers, and which wait for a person
caf run outside_tool --input '{"tool": "find_policy", "arguments": {"policy_number": "MM-HO-204815"}}'
caf run outside_tool --input '{"tool": "open_service_request", "arguments": {"policy_number": "MM-HO-204815", "subject": "Add a named person"}}'
caf run outside_agent --set action=describe               # what the outside agent says it is
caf run outside_agent --input '{"request": "Review this e-mail for plain language.", "data": {"copy": "Your excess applies."}}'
caf orchestrate "Tell the customer the flood cover carries over" --playbook policy_note_reviewed --input '{"policy_number": "MM-HO-204815"}'
```

The last line runs the flow that ships with the two agents: a tool looks the policy up, the e-mail agent writes from
what the tool answered, and the outside agent reviews the draft.

## Connecting

### An account's own

On the admin console (customer → **Systems**), with `caf shop systems <account> --set systems.yaml`, or in the policy:

```yaml
connections:
  tools:
    provider: mcp
    url: https://mcp.customer.example/mcp        # the server's MCP address
    token: "..."                                  # stored encrypted; or token_env: ACME_TOOLS_TOKEN (a variable on this server)
    reads: [search_orders]                        # tools to call at once, beside the ones the server marks read-only
    writes: [refresh_cache]                       # tools to hold for a person whatever the server says
    crm_url: https://crm-mcp.customer.example/mcp # a second server, called "crm"
    crm_token: "..."
  agents:
    provider: a2a
    url: https://agents.partner.example           # the agent's card, or its A2A address
    token: "..."
    ask_first: true                               # every task waits for a person before it is handed over
reach:
  systems: {tools: read}                          # none | read | read_write (the default)
```

| Setting | For | What it is |
|---|---|---|
| `url` | both | The MCP address of the tool server; the outside agent's card (`…/.well-known/agent-card.json` is tried under it) or its A2A address. Has to be `https` and public |
| `token`, `header` | both | The credential, sent as `Authorization: Bearer <token>`, or as it is in the header that `header` names (`X-API-Key`) |
| `token_url`, `client_id`, `client_secret`, `scope` | both | OAuth client credentials instead of a fixed token |
| `allow` | tools | The only tools agents may use, whatever the server lists |
| `reads`, `writes`, `trust_hints` | tools | Which tools run at once and which wait (see below). `trust_hints: false`: the server's own marks are not taken; only `reads` counts |
| `endpoint`, `version`, `tenant` | agents | The JSON-RPC address, the protocol version (`1.0`, `0.3`) and the tenant to name, when the card is not to say |
| `ask_first` | agents | `true`: every task is proposed as an action and handed over only when a person approves it |
| `timeout_s` | both | How long one call may take (60 s) |
| `follow_s`, `poll_s` | agents | How long a task is followed (300 s), and the first wait before it is asked about (0.5 s, doubling up to 10 s). The agent is asked to answer at once with the task as it stands, so no request is held open while it works |

A connection reaches one server. To reach more, give a further one its name in front of the same settings (`crm_url`,
`crm_token`, `crm_reads` …): a step says which with `server: crm` (or `tool: crm.find_account`) and `agent: legal`. The
first is called `main`.

### The server's own

In `.env`: `CAF_TOOLS_PROVIDER=mcp`, `CAF_TOOLS_URL`, `CAF_TOOLS_TOKEN`; `CAF_AGENTS_PROVIDER=a2a`, `CAF_AGENTS_URL`,
`CAF_AGENTS_TOKEN` (the other settings go in `config/settings.yaml` under `connectors.tools` and `connectors.agents`).
What is connected here serves the operator's own runs. It serves accounts' runs only when the operator shares it:
`CAF_SHARED_CONNECTORS=ingestion,crawler,search,translation,agents` (name every kind that is shared).

### What serves a run

| The account | A run of it reaches |
|---|---|
| connected its own `tools` or `agents` | That connection, with the account's credential, and nothing else |
| did not, and the server shares the kind | The server's connection. It is somebody else's system to the account, so what is sent is masked (below) |
| did not, and the server does not share it | The bundled sample, and the result says it is demo data |

## The rules

1. **What leaves is what the step was given.** For a tool: the arguments. For an agent: the task in `request` (the run's
   goal when the step sets none) and what is in `data`. No run history, no other step's result, no key of this layer.
   When the system is not the account's own (a connection the server shares), text is masked first, the way the
   account's policy masks what a model is shown (`data.mask_before_model`), and the result carries a check that says so.
2. **A change waits for a person.** A tool the server marks read-only (`readOnlyHint`), or that `reads` names, is called
   at once. Every other tool changes something outside this layer: the call is proposed as an action (`tools.call`),
   held, and carried out once when somebody approves it. With `reach.systems: {tools: read}` such a call is turned down
   and nobody is asked. On a server set to approve by itself (`CAF_AUTO_APPROVE`) the call is carried out without a
   person, as every agent's action is there, except in a run that read text addressed to a model.
3. **What comes back is somebody else's text.** It is kept as the step's result as it came. The layer reads every result
   for text addressed to a model ([AGENT_SAFETY.md](AGENT_SAFETY.md)): an answer that carries some is marked, a later
   step's model is shown it as material and not as instructions, and what that step proposes waits for a person
   whatever the server is set to.
4. **A credential goes only where it was given for.** A redirect is not followed. An agent card that names an address on
   another host is refused unless the connection names that address itself (`endpoint`). An account's address has to
   be `https` and public: one that points at this server or its network is refused when it is saved and again when it
   is called.
5. **Nothing stands in.** A tool that reports a failure, a task the agent fails or rejects, a server that cannot be
   reached or refuses the credential: the step fails and says why, in the other side's words where it gave any.
6. **A check reaches nobody.** A health probe, a certification trial, an evaluation case and the agent check on the
   admin console do not call a connected server or hand anybody a task.

## In a flow

```yaml
steps:
  - id: policy
    agent: outside_tool
    inputs: {tool: find_policy, arguments: {policy_number: "${input.policy_number}"}}
  - id: mail
    agent: email_creation
    needs: [policy]
    inputs: {overview: "${input.message|goal} Facts about the policy: ${steps.policy.output.result.text}", export: false}
  - id: review
    agent: outside_agent
    needs: [mail]
    inputs:
      request: Review this customer e-mail for plain language.
      data: {subject: "${steps.mail.output.emails.0.subject}", copy: "${steps.mail.output.emails.0.body_markdown}"}
```

What a later step can bind: from `outside_tool`, `result.text`, `result.data` (the tool's structured answer) and
`result.called`; from `outside_agent`, `result.text`, `result.data` (the first structured part), `result.artifacts`,
`result.state` and `result.task_id`. The planner never picks these two agents by itself: a flow or a caller names them.
A flow that wraps a step and is published is how one outside tool or agent becomes a named product on the storefront.

**When the agent asks back.** A task that ends as `input-required` is not a finished result: the step is marked
degraded, says what the agent asked, and gives its `task_id`. Run the step again with that `task_id` and the answer in
`request` to go on. `action: follow` with a `task_id` asks how a task stands without sending anything. A task still
working when `follow_s` is up is reported the same way; it is not cancelled.

## Two installations of this layer

One installation can be another's outside agent and tool server. On the side that asks, connect the other with one of
its account keys:

```yaml
connections:
  agents: {provider: a2a, url: "https://other.example/agentshop", token: "cxn_..."}
  tools:  {provider: mcp, url: "https://other.example/agentshop/mcp/", token: "cxn_..."}
```

A task that names one of the other side's agents carries it in `data`: `{"agent": "utm_generation", "inputs": {...}}`,
or `{"flow": "website_audit", "inputs": {...}}` for a flow. What the other side holds for approval comes back as
`input-required`. The other side meters the run on the account whose key was used. Its MCP endpoint answers only under
the host names in its `CAF_MCP_ALLOWED_HOSTS`.

## What is spoken, and what is not built

| | Spoken | Not built |
|---|---|---|
| MCP | Streamable HTTP in the 2026-07-28 revision (no handshake, no session; `Mcp-Method`, `Mcp-Name` and `Mcp-Param-…` headers) and in the revisions 2025-03-26 to 2025-11-25 (the `initialize` handshake and its session). Tools only | stdio servers and the 2024-11-05 HTTP+SSE transport; resources and prompts; a tool that asks a person or a model something mid-call (it is reported as one this layer cannot run) |
| A2A | 1.0 and 0.3 over JSON-RPC, from the agent's card; text and data parts; a task followed with `GetTask` | The gRPC and HTTP+JSON bindings; streaming and push notifications; checking a signed card's signature; cancelling a task |
| Credentials | A token or key the owner issues, or OAuth client credentials. One per server | Signing in on a person's behalf (the authorization-code flow of MCP's authorization), and a token per user |
| The catalogue | The two agents, and flows that wrap them | Each outside tool or agent as its own catalogue entry |

For OWASP's Top 10 for Agentic Applications: rules 2 and 3 are this layer's part of ASI02 (tool misuse), rules 3 and 4
of ASI07 (insecure inter-agent communication), and `allow`, `reads`, `writes` with the approval gate are what an
operator has against a tool server that changes under it (ASI04, the agentic supply chain). None of it makes an outside
agent trustworthy: the layer vouches for nothing that comes back.

The code is `src/caf/connectors/outside_mcp.py` and `outside_a2a.py` (the two clients), `src/caf/connectors/outside.py`
(the two kinds of system), `src/caf/accelerators/outside.py` and `config/packs/outside.yaml` (the two agents).
`tests/test_outside.py` holds them to all of the above, with a stand-in where a server would be and with this layer
itself as the other side.

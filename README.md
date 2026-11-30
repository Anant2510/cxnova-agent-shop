# CX Nova Agent Orchestration Layer

**One layer for every CX Nova agent: design a flow on a canvas, publish it, rent it, run it from your tools on the
model your policy allows.** The layer carries 131 agents: the 28 blueprint agents of the Coforge Agentic Framework
below, plus six **agent packs**: Campaign Studio (18 agents), the SDLC Factory (51 agents), DocuInsights
(19 agents, document and case intelligence, its own engine running as code), IntelliSight (5 agents, its analytics
engines running as code), VoyagerAI (8 agents, the airline CX journey) and the two that hand a step outside the layer
(a tool on an MCP server, an agent that speaks A2A: [docs/OUTSIDE.md](docs/OUTSIDE.md)). Flows are
composed from any of them in the **orchestration designer** (`/shop/designer`): agents are nodes, a wire means
"runs after", and the inspector sets what each step is asked to do. 32 flows ship built in (8 playbooks, 4 Campaign
Studio stages, 9 SDLC Factory stages including the 50-step web release, 4 DocuInsights flows, 2 IntelliSight flows,
4 VoyagerAI journeys, 1 that hands steps outside).

Around that: a storefront with indicative prices, customer accounts with API keys, subscriptions per agent or per
flow, a model policy per customer (its own LLM deployment, masking, allowed websites, limits), usage metering, and
an operator admin console. A customer key on REST, MCP or A2A sees and runs only what that customer rents; a rented
flow is one MCP tool. See [Orchestration layer](#orchestration-layer), [Agent packs](#agent-packs) and
[docs/DEPLOY_VM.md](docs/DEPLOY_VM.md) for the deployment on the CX Nova VM.

## Coforge Agentic Framework (the engine)

A **LangGraph orchestrator that drives all 28 agents** from the *Coforge Independent Blueprint*:
Coforge-owned, vendor-neutral re-implementations of the Optimizely Opal marketing agents. Every agent
is **live**. Each one is a compiled LangGraph sub-graph with a typed contract, runs end-to-end from
its own self-test, and is reachable from the orchestrator, a REST API, MCP, A2A, a CLI and a hosted
browser console.

```
goal ─► route (explicit / Claude planner / deterministic router) ─► plan (DAG)
     ─► parallel fan-out of agent sub-graphs (LangGraph Send) ─► outputs flow downstream
     ─► human approval gate for publish actions (LangGraph interrupt) ─► synthesis
```

* **No lock-in.** Agents ask for a model *tier*, never a vendor model. The same agents run on Anthropic,
  Azure OpenAI, OpenAI, AWS Bedrock, a local Ollama model, or fully offline. Every external system
  (GA4 / Adobe Analytics, AEM / Contentful / WordPress, Braze / AJO / Mailchimp, Optimizely / Adobe Target,
  Jira / Azure DevOps, Zoom, DeepL, Qdrant, Salesforce / HubSpot, Snowflake / BigQuery ...) sits behind a
  connector chosen in configuration.
* **Deterministic where it can be.** Crawling, rule engines, statistics, power analysis, anomaly
  detection, validation and encoding are code. The model writes and explains from computed facts.
* **Configuration over code.** Brand voice, taxonomies, platform limits, rule packs, heuristics,
  glossaries, playbooks and prompts are YAML and Jinja2 files.
* **Humans gate side effects.** CMS publish, ESP export, newswire distribution and variation deploys
  are proposed as actions and executed only after approval. Mandatory gates hold even under auto-approve.
* **Safe as a service.** REST, MCP and A2A runs cannot reach private networks or read local files outside
  `sample_data/` and `runs/`; the API needs `CAF_API_TOKEN` for anything but loopback clients. See
  [Security](docs/ARCHITECTURE.md#security).

## Quick start

Python 3.11 or newer (`python3 --version`; on a Mac, `brew install python@3.12` if it is older).
On macOS or Linux, `./scripts/setup.sh` does the install steps below in one go (virtual environment, dependencies,
Chromium, `.env`) and finishes with `caf health`.

```bash
cd coforge-agentic-framework
python3 -m venv .venv && source .venv/bin/activate          # Windows: py -3.12 -m venv .venv; .venv\Scripts\activate
pip install -e ".[anthropic,mcp,browser,dev]"                # add openai / bedrock / ollama extras if you use them
python -m playwright install chromium                        # optional: accessibility, heatmap and variation agents
cp .env.example .env                                         # then put your ANTHROPIC_API_KEY in .env (read automatically)

caf health                 # liveness probe of all 28 agents (offline model, no cost)
caf health --live          # same probe on your configured model
caf agents                 # the catalog
caf models                 # which model each model step uses, and why
caf run technical_seo_recommendations --selftest
caf orchestrate "Launch our flood-ready home cover: brief, email, LinkedIn, press release, social, tagged links and QR codes" \
    --input '{"url": "https://www.meridian-mutual.example/products/home-insurance.html"}'
caf serve                  # web console at http://127.0.0.1:8080/ plus REST + MCP + A2A (API docs at /docs)
CAF_API_TOKEN=$(openssl rand -hex 32) caf serve --host 0.0.0.0   # serve other machines (send the token as a bearer token)
```

Every run writes its artifacts (HTML reports, emails, CSVs, QR codes, translations ...) to `runs/<run-id>/`.
`caf serve` hosts the console (the orchestrator UI) at http://127.0.0.1:8080/, with its model calls answered by
your configured provider (see [Web console](#web-console)). The same page is published as a Claude artifact, and
`console/dist/console-local.html` opens it from disk with the offline model. All three load four small libraries from
jsDelivr, so they need internet.

Out of the box everything runs offline against a **fictional demo client, Meridian Mutual** (a website
with planted SEO/GEO/accessibility issues, six months of analytics, heatmap events, experiments, a
webinar, keyword data, a warehouse and an industry corpus). Swap any connector to a real platform in
`config/settings.yaml` / `.env`.

Docker: set `CAF_API_TOKEN` in `.env`, then `docker compose up --build` (includes Chromium for accessibility audits and
variation previews).

## The 28 agents

| Category | Agent | How it works | What it does | Connectors |
|---|---|---|---|---|
| Strategy and planning | **Campaign Brief Generation** | Model + guardrails | Turns a few inputs or rough notes into a standardised seven-section campaign brief and emits each deliverable as a task. | tasks |
| Strategy and planning | **Keyword Research** | Code + model | Researches, clusters and ranks keyword opportunities from first-party search data, SERP context and model expansion; intent and opportunity computed in code. | keyword_data, search, crawler |
| Strategy and planning | **Competitive Insights** | Code + model | Evidence-backed competitive intelligence for many competitors in parallel; every claim cited to timestamped evidence. | search, crawler, store |
| Strategy and planning | **UTM Generation** | Pure code | Consistent, correctly-encoded UTM links from a YAML naming taxonomy; single links or a whole channel matrix. | - |
| Content creation | **Email Creation** | Code + model | On-brand emails with audience variants, a deliverability linter and ESP-neutral HTML/MJML/text export. | esp |
| Content creation | **Blog Post Creation** | Model + guardrails | Research, outline, draft, self-critique, revise; SEO/readability/sourcing guardrails; mandatory approval before CMS publish. | search, crawler, cms |
| Content creation | **LinkedIn InMail Copy Creation** | Model + guardrails | Persona-specific InMail/message-ad copy validated against version-controlled platform limits, with merge-field previews. | ingestion |
| Content creation | **Content Adaptation** | Model + guardrails | One source asset to channel-ready versions governed by a YAML channel registry, plus a content calendar. | ingestion |
| Content creation | **Webinar Follow Up Email Creation** | Code + model | Behaviour-segmented follow-ups (attended, left early, no-show) with an MQL hand-off to sales. | webinar, esp |
| Content creation | **Industry Marketing** | Code + model | Industry tailoring grounded in your own corpus (retrieval) and versioned industry profiles, with compliance checks. | vectorstore, ingestion |
| Content creation | **Press Release Creation** | Model + guardrails | AP-style releases with versioned boilerplate, structure and forward-looking-statement checks, gated distribution. | newswire |
| Content creation | **Quote Extraction** | Code + model | Verbatim quotes anchored to the source by exact match (hallucinations rejected), speaker and location, open quote bank. | ingestion, store |
| Content creation | **QR Code Generation** | Pure code | Print-ready QR codes (PNG + SVG) that are UTM-tagged and routed through your own tracked short links. | shortlink |
| Content creation | **Content Summary** | Model + guardrails | Parallel map-reduce over semantic chunks for documents of any length, in six summary modes. | ingestion |
| Website optimization | **GEO Recommendations** | Code + model | AI-search readiness: AI-crawler access, llms.txt, performance, JSON-LD, E-E-A-T, citation readiness, scored in code. | crawler |
| Website optimization | **Technical SEO Recommendations** | Code + model | Crawler + 42-rule YAML pack, prioritised by first-party search traffic; the model only explains. | crawler, keyword_data |
| Website optimization | **GA4 Traffic Report** | Code + model | Period-over-period KPIs with significance tests, attribution and robust anomaly detection from GA4, Adobe Analytics or CSV. | analytics |
| Website optimization | **Web Accessibility Evaluation** | Code + model | axe-core in Chromium mapped to WCAG success criteria, CI gate with JUnit output. | crawler |
| Website optimization | **Heatmap Analysis** | Code + model | Click density, scroll reach and false bottoms, rage/dead clicks mapped to real components, then test hypotheses. | behaviour, crawler |
| Website optimization | **Content Model Creation** | Code + model | Platform-neutral content model emitted as AEM, Sitecore, Contentful, Contentstack, Strapi, Drupal and GraphQL artefacts. | crawler |
| Website optimization | **Content Translation** | Code + model | MT engine + post-editing, TMX memory, glossary and DNT, deterministic QA, gated CMS publish. | translation, ingestion, cms |
| End-to-end testing | **Experiment Ideation** | Code + model | Evidence-grounded test ideas scored with ICE/PIE in code, saved to a deduplicated backlog. | crawler, analytics, behaviour, store |
| End-to-end testing | **Experiment Planning** | Code + model | Hypothesis, variants, metrics, power analysis, duration, Bayesian and O'Brien-Fleming designs, exported to any testing tool. | crawler, analytics, experiments |
| End-to-end testing | **Variation Development** | Code + model | Declarative DOM patch + CSS compiled to safe JS, proven in Playwright with before/after screenshots, delivered via any flag tool. | crawler, flags |
| End-to-end testing | **Experiment Review** | Code + model | 23-rule pre-launch QA gate (power, overlap, SRM, guardrails ...), CI-ready. | experiments |
| End-to-end testing | **Experiment Summary** | Code + model | Lift, CIs, p-values, Bayesian probability to beat control, SRM, segments and a ship/iterate/abandon decision. | experiments, store, warehouse |
| End-to-end testing | **Exploration Generation** | Code + model | Governed text-to-query: semantic layer compiled to validated, read-only SQL over your warehouse. | warehouse |
| End-to-end testing | **Chart Summary** | Code + model | Trend, seasonality, change points, outliers and contributions computed first, then narrated, plus a WCAG long description. | - |

Liveness evidence for every agent: [`docs/LIVENESS.md`](docs/LIVENESS.md) (regenerate with `python3 scripts/liveness_report.py [--live]`).

## Agent packs

A pack brings another CX Nova product's agents into this layer without re-implementing them. It is one YAML file
in `config/packs/` (plus an optional `<pack>.contracts.json` with sample outputs); every agent in it becomes a
registered agent with the same contract as the blueprint agents, so it shows up in the catalog, the designer, the
storefront, REST, MCP, A2A and the console.

| Pack | Agents | Flows | Where it comes from |
|---|---|---|---|
| Campaign Studio (`cs_*`) | 18 | 4 (foresight, variants, checks, brief to measure) | `config/packs/campaign_studio.yaml`, written by hand from the studio's agent catalogue |
| SDLC Factory (`sdlc_*`) | 51 | 9 (one per team stage, plus the 50-step release end to end) | generated: `python3 scripts/build_pack_sdlc.py --from <factory>/config`. Its ids were `arm_*` once: those still work and are listed nowhere ([docs/DEPLOY_VM.md](docs/DEPLOY_VM.md), section 9). Its IntelliSight agent runs on IntelliSight's engines when it is given an export (below) |
| IntelliSight (`is_*`) | 5 | 2 (export to decisions: interpret → dashboard → recommend; ask the data) | `config/packs/intellisight.yaml`; the engines are ported to Python in `src/caf/accelerators/intellisight.py` from the accelerator's own `index.html` (github.com/Anant2510/IntelliSight) and run as **code** |
| VoyagerAI (`vai_*`) | 8 | 4 (passenger journey, churn prevention, IROPS recovery, airport disruption) | `config/packs/voyagerai.yaml`, written from the eight agents VoyagerAI describes (github.com/Anant2510/VoyagerAI); modelled here, since VoyagerAI's own systems are not connected |
| DocuInsights (`di_*`) | 19 | 4 (case assessment in fourteen steps; what-if; ask the case; assess, draft and file) | `config/packs/docuinsights.yaml`; the accelerator is its own package, `src/docuinsights` (no dependency on this layer, runs alone with `python -m docuinsights serve`), called as **code** through `src/caf/accelerators/docuinsights.py`; its workbench is mounted at `/docuinsights`. See [docs/DOCUINSIGHTS.md](docs/DOCUINSIGHTS.md) |

Every pack agent takes `action` (one of the things it can do), `request` (plain words), the inputs its pack
declares and `context`, and answers `{action, runner, summary, result, artifacts, human_followups, dry_run}`.
`runner` says who did the work:

1. **code**: the pack declares `code: module:function` for the agent and that function did the work on this layer,
   deterministically, with no model call. IntelliSight's five agents run this way: the Data Interpreter classifies
   the columns of an Adobe Analytics export the Adobe way (eVar and prop are dimensions, event is a metric, Date /
   Week / Month / Year are time), the Analytics Engine computes the KPIs, year-over-year, monthly series,
   breakdowns, funnel and derived rates (cart abandonment, average order value, bounce, conversion) on every row,
   the Custom Report Builder answers a field list with filters, the Decision Layer turns the computed facts into
   prioritised recommendations (one model call for the judgement, offline a plain reading of the numbers) and
   Conversational Analytics answers a question in two steps (the model writes a query plan, the engine runs it, the
   model narrates the result; no generated code is ever executed). Wrong input (not a CSV, an unknown column) is an
   error, never a modelled sample. Give any of them `dataset` (the CSV text), `dataset_name: xperion` (the sample
   under `sample_data/intellisight/`, 1,800 rows of a fictional airline's Adobe export) or let a flow hand the
   `dataset_file` kept with the run from one step to the next.

   The SDLC Factory has an IntelliSight of its own (`sdlc_intellisight`: the analytics baseline, the implementation
   review, event validation, the reporting build, analytics validation and the tracking review of a release). The
   factory gave it a skill and no code, so it could only repeat measurements handed to it. It runs on the same
   engines now (`src/caf/accelerators/intellisight_sdlc.py`): given `dataset` (the CSV, as a file on its page) or
   `dataset_name: xperion`, each of the six is computed on every row, and it gains IntelliSight's own two actions,
   `ask` and `recommend`. Its baseline is IntelliSight's dashboard: each KPI as the standalone's card has it (the
   average per period, the total, the latest period against the one before), a line per KPI, the top values of the
   best dimension, the top routes and origin airports where the export has them, and revenue by each key dimension.
   What to hold the export against comes beside it in `evidence`: the events expected
   (`event`, `expected`), a second source's figures (`kpi`, `value`), a tracking specification (`page`, `event`).
   What an export does not say (the consent state, the environment, a dashboard's address) is left empty, with a
   check that says why. With no export it is served as before: it refuses a request alone, reports only what it
   was handed, and its reporting build is a dry run. A release flow hands a run's `dataset` to its IntelliSight steps.
2. **home**: the agent's own product ran it, when the pack has a home adapter and it is connected. Campaign
   Studio has one: set `CAF_PACK_CAMPAIGN_STUDIO_URL` and `CAF_PACK_CAMPAIGN_STUDIO_PASSCODE`, and pass
   `campaign_id`. Operator runs only; a customer's run never acts inside the operator's product.
3. **model**: this layer's model, working from the pack's skill prompt, checklist and standards, on the tier the
   pack names (and the customer's own deployment when the policy says so).
4. **twin**: with no model (offline), the contract's sample output, marked as a sample.

Actions that change another system (publish, send, platform writes) are marked `needs_home`: unless the home
product serves them they come back as a dry run with the follow-up a person has to do. The SDLC Factory has no
run-one-agent API, so its agents are modelled here. VoyagerAI's eight agents (data ingestion, data modelling,
identity stitching, predictive propensity, 1:1 personalization, content generation, omnichannel activation,
continuous feedback) are modelled here too: its journeys bind each stage's output into the next (the scored
propensity into the offer, the offer into the creatives, the creatives into the activation), and the activation
is a dry run that lists what would have been sent, because no airline channel (PSS, loyalty, email, push, contact
centre) is connected to this layer.

A product pack does not change routing by goal: the planner and the router choose among the 28 blueprint agents,
the 8 playbooks and the flows you publish, and the pack's agents and flows run when named, inside a flow you
design, or from the console's registry. A pack declared `auto_route: true` (IntelliSight, VoyagerAI and the
`made` pack of the workshop) offers its agents and flows to the routers and the planner like the blueprint's: a
goal about an Adobe Analytics export goes to IntelliSight's *Export to decisions* flow, a goal about retaining a
passenger to VoyagerAI's agents, and the blueprint's goals route as before.
`CAF_PACKS_DISABLED=*` (or a list of pack ids) switches the product packs off (the made agents stay); `caf health --packs` probes them
(`--packs --live` makes one model call per pack agent).

## Orchestrator

* **Routing.** Name an agent or playbook explicitly, or let the **planner** (the model, given the live catalog and
  playbooks) design a plan. Without a model, a **deterministic TF-IDF router** picks a playbook or agent. Plans are
  validated: unknown agents, inputs or dependencies are dropped with warnings.
* **Execution.** A LangGraph parent graph schedules ready steps and fans them out in parallel with `Send`
  (at most `orchestrator.max_parallel` run at once; a queued step starts as soon as any running step finishes).
  A failed dependency skips its dependents. Every finished step is upstream context for later steps. Each run ends
  with `runs/<run-id>/summary.md` (outcome, next steps, every step and its files) and `summary.json`.
* **Bindings.** Step inputs can reference `$goal`, `${input.url}`, `${steps.links.output.links.0.url}`, with
  fallbacks `${input.test_idea|steps.ideas.output.ideas.0.title|goal}`. Each agent declares which inputs the goal fills.
* **Approvals.** A held action (publish, send, deploy ...) shows in the run's `pending_approvals` as soon as its step
  finishes, and can be decided right away while the rest of the run goes on:
  `POST /runs/{id}/approvals {"decisions": {"<step>/<action>": "approve"}}` executes it at once. Whatever is still
  undecided when the last step finishes is held by a LangGraph `interrupt` (status `awaiting_approval`), and the same
  call resumes the run once every held action is decided (or `"*"`): an action left out of a decision stays held, it is
  never rejected by omission. Every decision, who took it and what executing it returned is kept in the run's approvals ledger,
  so no action is executed twice, even across a restart.
* **Runs off the request.** REST, MCP and A2A runs execute on a worker pool (`orchestrator.max_concurrent_runs`, more wait
  in a queue). A call waits up to `orchestrator.run_wait_s` (`CAF_RUN_WAIT_S`, default 60; a request can pass `wait_s`)
  and then answers **202** with the run so far; follow it with `GET /runs/{id}` (MCP: `get_run`; A2A: `GetTask`). Short
  runs still answer in one call. Keep `run_wait_s` under your reverse proxy's read timeout. The CLI runs in the foreground.
* **Durable runs.** Checkpoints, run status and approval decisions are in `$CAF_DATA_DIR/orchestrator.db` (SQLite,
  `orchestrator.run_store`). After a restart, finished runs stay viewable, runs at the approval gate stay approvable, and a
  run that was cut off mid-way reports `stalled` once its process's heartbeat is a minute old
  (`orchestrator.stall_after_s`): `POST /runs/{id}/continue` picks it up from its last checkpoint without running finished
  steps again. A run another process is executing (the CLI next to the service) shows as `running` there and cannot be
  continued twice. Approval decisions are claimed atomically in the store, so an action executes once. In memory the orchestrator keeps only the runs in flight. Settled runs older than
  `orchestrator.keep_runs_days` (default 30) are pruned at start-up (their files under `runs/` stay).
* **Playbooks** (`config/playbooks.yaml`), which together cover all 28 agents: campaign launch kit, webinar programme,
  SEO content factory, competitive pitch, website audit, experimentation loop, insights reporting, headless CMS migration.

## Surfaces

| Surface | Where | Notes |
|---|---|---|
| REST | `caf serve` then `/docs` | `/agents`, `/agents/{id}/run`, `/flows`, `/flows/{id}/run`, `/plan` (preview the steps a goal would run, nothing started), `/orchestrate`, `/runs` (list, filtered by status, agent, flow or text), `/runs/stats`, `/runs/{id}`, `/runs/{id}/trace`, `/runs/{id}/approvals`, `/runs/{id}/continue`, `/runs/{id}/artifacts/...`, `/approvals` (every held action), `/health`, `/health/agents`, `/playbooks`, `/connectors`, `/r/{code}` short links |
| MCP | `/mcp` (streamable HTTP) or `caf mcp` (stdio) | `run_<agent_id>` for every agent, `run_flow_<flow_id>` for every published flow, plus `list_agents`, `list_flows`, `run_flow`, `orchestrate`, `approve_actions`, `get_run`; with a customer key the tool list is that customer's subscription |
| A2A | `/.well-known/agent-card.json`, `POST /a2a` | Protocol 1.0, and 0.3 for clients that still speak it. Orchestrator card listing every agent as a skill; JSON-RPC `SendMessage`, `GetTask`, `ListTasks`, `GetExtendedAgentCard`; held actions are decided by a message to the task |
| CLI | `caf` | `agents`, `describe`, `run`, `orchestrate`, `playbooks`, `health`, `serve`, `mcp`, `export-catalog` |
| Portal | `caf serve` then `/` (or `/portal`) | The one place to run and watch everything: launch, every run live and step by step, approvals, agents, flows, health, customers (below) |
| Console | `/console` | The engineering console: browser twins of all agents, model calls on the server's provider (see below) |

## Model providers

`config/settings.yaml` maps tiers (`fast`, `balanced`, `pro`, `complex`) to models per provider. `CAF_LLM_PROVIDER=auto`
picks the first configured provider (`ANTHROPIC_API_KEY`, Claude on Microsoft Foundry, Azure OpenAI, OpenAI, Bedrock,
Ollama), otherwise `offline`. Override a tier with `CAF_MODEL_FAST` / `_BALANCED` / `_PRO` / `_COMPLEX`. Structured outputs
are Pydantic models, validated and repaired once on failure.

* **Claude on Microsoft Foundry:** set `ANTHROPIC_FOUNDRY_API_KEY` and `ANTHROPIC_FOUNDRY_BASE_URL` (the deployment's Target
  URI works as-is). Tiers map to your deployment names (`FOUNDRY_DEPLOYMENT_FAST` ... `_COMPLEX`; defaults
  `claude-sonnet-5-5` and `claude-opus-5`).
* **Model routing:** each model step is routed by the kind of work it does (extract, repair, copywrite, analyze, review,
  code ...) in `config/model_routing.yaml`; the router steps a call up for large inputs, large strict outputs, images or
  a retry after an invalid answer, and `CAF_MODEL_PROFILE=economy|balanced|quality` shifts everything. Pin a step's
  `tier:` to confirm a decision. `caf models` prints the table ([`docs/MODEL_ROUTING.md`](docs/MODEL_ROUTING.md)), and every
  agent result lists the model used per step under `provenance.model_routes`. The browser console follows the same file.
* **Throttling:** every model call from every agent goes through one shared limiter per deployment: calls in flight,
  calls per minute and tokens per minute (`llm.throttle`, per-provider overrides, or `CAF_LLM_MAX_CONCURRENT`,
  `CAF_LLM_RPM`, `CAF_LLM_TPM`). 429 / overloaded answers are retried with the provider's Retry-After, and a refusal
  that outlasts the retries pauses the deployment for all agents.

## Connectors

19 connector kinds, each with a local provider (offline demo) and vendor adapters. Full matrix, config keys and
verification status: [`docs/CONNECTORS.md`](docs/CONNECTORS.md). The connections in `config/settings.yaml` are the
server's own; each customer of the orchestration layer connects its own systems, used by its runs alone
([a customer's own connections](docs/CONNECTORS.md#a-customers-own-connections)).

## Browser console

`console/` builds a single self-contained page (`python3 console/build.py`) that embeds the live catalog (Pydantic
input/output/prompt schemas), skills, playbooks, Nunjucks-precompiled versions of the same prompt templates (no `eval`),
the demo site and compressed sample data. Each agent has a browser twin (`console/src/js/agents/<id>.js`) that must
satisfy the same output contract. Model steps go to Claude through the page's `sample` capability, or to the offline
model. Prompt parity between Jinja2 and Nunjucks is enforced by `tests/test_prompt_parity.py`, and every browser
agent is tested headless under a strict no-eval CSP by `console/test/harness.py`.

## Orchestration layer

`caf serve` is the layer: the portal at `/portal` (where a browser lands), the storefront at `/shop`, the
orchestration designer at `/shop/designer`, the agent console at `/console`, the customer's account at
`/shop/account`, the operator's admin console at `/shop/admin`, and the API, MCP and A2A surfaces underneath.

| Piece | What it does |
| --- | --- |
| Portal (`/portal`, operator token or a customer key) | One application over the whole layer, with a persistent band that says what is running, what waits for a decision and what ran today. **Overview**: live runs with a dot per step, the actions waiting for you (approve or reject from there), recent runs, the last 14 days as bars, the catalogue by kind of work. **Launch**: describe the outcome, preview the plan the orchestrator would run (the graph of steps, how it was chosen, warnings), then run it: the run opens live at once; or pick a flow or one agent and fill its declared inputs. **Runs**: every run kept, grouped by day and filtered by status, flow, agent or text; one run is its graph (long chains wrap onto bands; a running step glows and work flows along the live edges), a timeline of what ran in parallel and a live log; a step shows what it was given and where each value came from (the goal, a run input or an earlier step's output), the earlier work it could read, its output, files (previewed and downloadable), checks, model calls, held actions and its own activity; held actions are decided and a stalled run continued from the page. **Approvals**: every held action across runs. **Agents**: by the work they do, with a run form built from each agent's contract and the runs that used it. A result that carries chart-ready series (IntelliSight's dashboards, reports and answers) is drawn above its data, on the agent's page and on a run's step: a line per trend, ranked bars per breakdown, the headline figures as tiles, and under every chart its figures as a table. What a result's checks found that did not simply pass is listed with it. **Flows**: each as a graph with its inputs and history. **Health**: model, agent probe, connectors, packs. **Customers** (operator: who rents what, the demo customers, how each connects) or **My account** (customer: what is rented, usage, the four doors with ready-to-copy samples). ⌘K / Ctrl K searches agents, flows and runs, or takes a goal to run. Midnight and paper themes, shared with every other page |
| Orchestration designer (`/shop/designer`, operator token) | A canvas: pick agents from the palette (grouped by the work they do; a pack agent carries its product's tag), click to chain them or drag them in, drag from one node's port to another to say "runs after", and set each step's action, purpose and input bindings in the inspector (suggestions for `$goal`, `${input.x}`, `${steps.s.output...}`). Check validates the flow, Test run executes it and lights each node, Save and Publish put it on sale. Built-in flows open read-only; Clone makes an editable copy. The console's "Save plan as flow" opens the plan here |
| Runs | The portal's Runs view (`/portal#/runs`; the earlier `/shop/runs` address still opens it). The designer's Test run links to it, step by step |
| Storefront (`/shop`, `/shop/agents/{id}`, `/shop/flows/{id}`) | Every agent and published flow with its contract, steps and stages, model steps, connectors and indicative price (`config/shop_catalog.yaml`); an access-request form |
| Orchestration flows | A published flow is a storefront item, a playbook for the router, the planner and the console, the MCP tool `run_flow_<id>`, `POST /flows/{id}/run` and the A2A skill `flow:<id>`; unpublishing removes all of that. Admin → Flows lists your flows, the built-in playbooks and each pack's flows. CLI: `caf shop flows list / show / save / publish / clone / test` |
| Customers, keys, subscriptions | `caf shop add / key / subscribe --agents a,b --flows f`, or the admin console. Keys are `cxn_...`, stored as hashes, shown once. A flow is rented as a whole: the customer runs the flow (every agent in it, for runs of the flow), not its agents one by one |
| The four doors, the demo customers | A customer's software reaches what it rents through the portal (a person), REST (its systems), MCP (its assistant gets the agents as typed tools) or A2A (its orchestrator delegates tasks): [docs/CUSTOMER_INTEGRATION.md](docs/CUSTOMER_INTEGRATION.md) says when each is the right one. **My account** shows the customer its four doors with its own addresses, tool and skill names and copy-ready samples carrying its key; the operator's Customers page shows the same for any customer (*Connect*). `caf shop demo` (or *Create the demo customers* on that page) creates two accounts that show the choice made: **Harbor Bank**, whose analysts get the IntelliSight agents as MCP tools in Claude Desktop or Copilot, and **Xperion Airways**, whose own orchestrator delegates VoyagerAI journeys over A2A; keys are shown once, re-running resets the accounts, `--rotate-keys` issues new ones |
| Entitlements | With a customer key, `/agents`, `/flows`, `/playbooks`, the MCP tool list, the A2A card and every run are limited to the subscription; a planned step outside it is skipped and reported |
| Run modes | 1 Coforge Cloud (the layer's model), 2 Coforge Cloud with the customer's model, 3 Customer Cloud (this same image in the customer's environment). Modes 1 and 2 are not chosen by hand: they follow the policy's `models` block (a customer model makes the account mode 2, `provider: coforge` makes it mode 1), the API and the CLI refuse a mode the policy contradicts (409, with what to do instead), and an account configured before the two were tied is flagged *model not set* in the console and the portal until its policy is saved. In the admin console, asking for mode 2 opens the policy with the provider templates and what each needs filled in; mode 3 is a deployment fact and is set directly. `/admin` lands on the console |
| Customer policy | `config/policies/example-customer.yaml`: provider, endpoint, credential (`api_key_env` on the server, or inline and encrypted with `CAF_SECRET_KEY`), routing tiers → the customer's deployments, masking before the model (email, phone, policy and card numbers, IBAN), images on/off, allowed websites, approvals, runs per day and tokens per month, and caps in money: what one run may spend on model calls and what the account may spend in a month, with the marks at which it is told ([docs/SPEND.md](docs/SPEND.md)) |
| People, roles, the audit log | Single sign-on through your identity provider (OpenID Connect: Entra ID, Okta, Google, Keycloak), off until configured. Operator staff under Admin → **Operators**, a customer's people under the customer → **People** (its owners manage their own from the portal), or `caf shop users`. A policy can leave held actions to named people (`actions.approvers_only`). Admin → **Audit log** and `caf shop audit [--verify]` say who changed what. [docs/IDENTITY.md](docs/IDENTITY.md) |
| Each customer's own systems | A customer's runs reach the systems that customer connected (admin console → customer → **Systems**, `caf shop systems <customer> --set file.yaml`, or `PUT /shop/admin/api/customers/{id}/systems/{kind}`) and no other customer's, and never a system the server is connected to for its operator. Credentials are stored encrypted with `CAF_SECRET_KEY`, or named as an environment variable on the server, and are shown as `***` from then on. `reach.systems` in the policy says what agents may do with each kind (none, read, read_write) and is enforced. What the layer keeps between runs (quote bank, learnings, index, drafts) is kept apart per customer, and a customer's run reads only its own files under `runs/`. A result's `provenance.systems` says whose system each connector was. **My account** shows the customer its systems |
| Metering | Every agent run, and every step of an orchestrated run (once per step, so a flow that uses one agent in five steps is metered five times): customer, agent, step, version, surface, run mode, provider, tokens, cost, duration, outcome. A run still going is metered when it settles; the daily run limit counts runs when they start. `caf shop usage`, `/shop/me/usage`, the admin usage view |
| Assessment and the workshop | Before a goal runs, the plan is held against it (`POST /plan` → `feasibility`, one model call): each requirement of the goal is marked covered, partial or missing by the planned steps, with what the run will deliver (`can_do`), what it will not (`cannot_do`), and for each gap the agent that would fill it. The portal's Launch runs this before every goal: when everything is covered the run starts at once; otherwise the assessment is shown and the person runs what is covered or **makes the missing agent**. The workshop drafts it (`POST /agents/draft`: contract, skill, catalog entry, one model call), the operator reviews every field, and `POST /agents/made` registers it: it is a pack agent of the `made` pack (`$CAF_DATA_DIR/packs/made.yaml`), modelled on the layer's model (or the customer's, by policy), contract-checked, in every catalog, callable from REST, MCP (the tool list follows without a restart), A2A and flows, metered and priced, picked by the planner for later goals, and kept across restarts and updates. `GET /agents/made` lists them, `DELETE /agents/made/{id}` removes one. The assessment a run was started from stays with the run (Scope, on the run page) |
| Cost | Every model call is priced as it happens from `llm.pricing` in `config/settings.yaml` (dollars per million tokens, input and output, per model family; a model id matches the longest key it contains, so Foundry deployment names and Bedrock ids match; prompt-cache reads and writes at a factor of the input rate). The cost travels with the step (`metrics.cost_usd`, per model under `metrics.models`), the run (the run index: `cost_usd`, what each agent cost), the statistics (`/runs/stats`: per day, totals, average per agent and per flow) and the usage ledger. A model the table does not know is counted as *unpriced*, never as free. `POST /plan` returns an `estimate` of what the steps are likely to cost, the mean of each agent's earlier runs. The portal shows all of it: on every run, every step, the plan preview ("likely $0.17 from earlier runs"), each agent's typical cost, spend per day, per customer and per month. The shipped figures are the published list prices of each family: put your contract's rates in the table. Spend can be capped in money: per run for the whole server (`CAF_SPEND_PER_RUN`), and per run and per month in a customer's policy. A run at its cap stops calling the model, no run starts once the month is spent, and the account is told on the way. The usage views also say what a run that worked cost, the failed ones' spend included: [docs/SPEND.md](docs/SPEND.md) |
| Agent check | `caf shop check <customer>` runs the subscribed agents' self-tests on the customer's model and keeps the pass table on the account |
| Telling people, and runs that start by themselves | When an action waits for a decision, a run fails or spend passes a mark, the people concerned are told in a Teams channel, by e-mail and over a signed webhook: an account's channels are the `notify` block of its policy, the operator's are in `.env`. The message links to the run in the portal and never carries a way to approve. A trigger starts a flow or an agent for an account on a schedule (a cron line in a time zone) or when another system calls its webhook; the run is the account's like any other and what it proposes still waits for a person. `caf shop triggers`, `caf shop notify --test`, the admin console's Automation tab: [docs/AUTOMATION.md](docs/AUTOMATION.md) |
| Steps done outside the layer | Two agents make an outside tool or agent a step of a flow: `outside_tool` calls a tool on a Model Context Protocol server (the 2026-07-28 revision and the ones before it), `outside_agent` hands a task to an agent that speaks A2A (1.0 or 0.3) and follows it. Which server or agent is a connection like a CMS is: the account's own (`connections.tools`, `connections.agents` in its policy), or the server's. What leaves is what the step was given; a tool that changes something waits for a person; what comes back is kept as somebody else's text; a credential goes only to the address it was given for; nothing stands in when the outside fails. Bundled samples answer until something is connected: [docs/OUTSIDE.md](docs/OUTSIDE.md) |
| Runs in your observability tool | With an OTLP endpoint in `.env` (the standard `OTEL_EXPORTER_OTLP_ENDPOINT`), every run is also sent as an OpenTelemetry trace, named by the semantic conventions for generative AI: the run (`invoke_workflow`), each step (`invoke_agent`), each stage, each model call (`chat`, with tokens and cost) and each action carried out (`execute_tool`). Names, ids, counts, durations and outcomes are sent; what a run was asked, given or produced never is. A caller's `traceparent` is continued and carried on to outside agents and tools, a run that waits for an approval stays one trace, checks of the layer are not sent, and a collector that is down never touches a run. No OpenTelemetry package is needed: [docs/TELEMETRY.md](docs/TELEMETRY.md) |
| What a model wrote, and the governance report | Every result says, for a machine to read, whether a model wrote any of it (`provenance.ai`), and every run keeps a list of its files with the SHA-256 of each, time-stamped and signed with the layer's key; `caf governance check <file>` says whether a run kept here produced a file. A visible line ("Generated with AI") is put on what agents propose to publish and on the text files a model wrote when an account's policy asks for it (`disclosure`), before anybody approves. `caf governance report` writes what an auditor asks for from the layer's own records: the agents as an inventory of AI systems, how the installation is set, and what happened in a period, with every decision on a held action by who took it. How that lines up with the EU AI Act's Article 50 and with ISO/IEC 42001's Annex A, and what stays with you: [docs/GOVERNANCE.md](docs/GOVERNANCE.md) |
| Data | `caf data where` says what is kept, where and for how long. A run's files are kept for good unless a retention is set: `data.keep_run_records_days` in an account's policy, or `CAF_KEEP_RUN_FILES_DAYS` for the server; runs past their days go at start-up and daily, and a run that is still open never does. `caf data export <account>` writes everything held about an account as one archive, `caf data erase <account>` removes it (the audit log keeps its entries), `caf data backup <folder>` takes a consistent copy while the service runs. What that gives you under GDPR and India's DPDP Act, and what it leaves to you: [docs/DATA.md](docs/DATA.md) |
| Branding | CX Nova (Campaign Studio's palette, IBM Plex); `CAF_PRODUCT_NAME`, `CAF_COMPANY` override it |

Roles on the API: the operator token (`CAF_API_TOKEN`) is admin; a customer key is that customer; with no token
configured, local calls are admin. With an identity provider configured (`CAF_OIDC_ISSUER`, `CAF_OIDC_CLIENT_ID`),
people sign in as themselves beside those: the operator's staff (`admin`, `viewer`) and a customer's people (`owner`,
`approver`, `member`, `viewer`), each seeing their own account and doing what their role allows. Who decided a held
action is recorded by name, every administrative change is in an audit log that shows tampering, and the A2A agent card
is signed: [docs/IDENTITY.md](docs/IDENTITY.md). The layer's records live in `data/shop.db` (`CAF_DATA_DIR`). The product was
called CX Nova Agent Shop before; the URL paths (`/shop/...`), the `/agentshop` prefix on the VM and the Windows
service name `CXNovaAgentShop` keep that name so existing links and installs go on working. The MCP server is now
named `cxnova-orchestration`: a client configured under the old name keeps working, since the name in a client's
config is only a label.

## Web console

`caf serve` serves the console at `/console` (a browser opening the server's address `/` lands on the portal, which links to it). A small
bridge gives the page the same interface it has as a Claude artifact, backed by two server routes:
`GET /console/host` (which provider and models answer) and `POST /console/llm` (one model call). So the console's model
calls run on the framework's own provider (for example Claude on Microsoft Foundry) with the shared throttle, the
routing tier of each step (fast/balanced on Sonnet, pro/complex on Opus) and the effort for that tier. The API key never
reaches the browser. Files the agents produce are downloaded by the browser; the status chip reads
"Claude on Microsoft Foundry connected" (or the provider in use).

The hosted console, the designer and the storefront group all 131 agents by the work they do (strategy, analytics, design,
content, website optimization, engineering, quality, experimentation, compliance, activation, release), the blueprint's
agents first in each group and a pack's agents beside them with the pack's tag (`CS`, `SDLC`, `IS`, `VAI`); the order is
`caf.core.spec.CATEGORY_ORDER`. A pack names its tag and each agent's category in its YAML. Blueprint agents run in
the browser with their model steps on the server; pack agents and pack flows run on the server (`POST
/agents/{id}/run`) and report `runtime: server` with the runner that served them.

Access: with no `CAF_API_TOKEN`, the server answers only this computer (`127.0.0.1`). To serve other people, set a long
random `CAF_API_TOKEN` and listen on all interfaces; the page asks for the token once (or open
`https://<host>/console?token=<token>` once, and it is remembered in that browser). The console's model calls spend
this server's own model, so `POST /console/llm` answers the operator only (the token, an operator admin signed in, or
a local caller): a customer's key runs agents through its subscription and policy, from the portal or the API:

```bash
CAF_API_TOKEN=$(openssl rand -hex 32) caf serve --host 0.0.0.0
```

To give it a public address, run the container (`Dockerfile`, `docker-compose.yml`) on any host that serves HTTPS, for
example Azure Container Apps or Azure App Service, with the same variables as your `.env`: `CAF_LLM_PROVIDER`,
`ANTHROPIC_FOUNDRY_API_KEY`, `ANTHROPIC_FOUNDRY_BASE_URL` and `CAF_API_TOKEN`. Container port 8080.

## Testing

```bash
CAF_LLM_PROVIDER=offline python3 -m pytest -q           # whole suite (agents, orchestrator, API, MCP, A2A, connectors, parity)
python3 console/test/harness.py [--llm mock]            # every browser agent, offline and through the live code path
python3 console/test/harness.py --llm mock --orchestrate campaign_launch   # a playbook driven end to end in the browser
make package                                            # source zip in dist/ (no caches, run outputs or node_modules)
```

`.github/workflows/tests.yml` runs the suite on a clean machine, on the offline model. It runs only when somebody
starts it (Actions → tests → Run workflow), never on a push, so it uses Actions minutes only when asked to.

## Agent quality

Every pack agent says what the figures in its result rest on: `calculated` by code, `authored` or a `judgement` by the
model, `measured` (reported only when given in the inputs) or `executed` (a dry run unless its platform did the work).
An agent that reads data declares the least it runs on and refuses below it; a calculation is never replaced by a model's
answer or a sample; inputs can be uploaded as JSON or CSV and are parsed and checked before use. Wrong input is refused
in plain words, and a customer's failed model call fails the step instead of returning a sample.

The agents are generic: no instruction or sample names a customer or a real company, and a caller's own estate, brand
voice, press boilerplate, glossary and rules come from their workspace (the portal's **Workspace** screen,
`/shop/workspace`, or `caf shop workspace <customer> --template`; the skills download in the Agent Skills format),
given to their runs only. A customer's run that falls back to the bundled demo company's profile or data says so.

```bash
caf agents audit                                        # what every pack agent declares, against the standard; exit 1 on a fail
caf agents certify                                      # every agent run through wrong inputs and a misbehaving model
caf agents evaluate                                     # the work itself, scored on reference cases; no live model unless --live
caf agents evaluate --live --max-usd 2 --agent email_creation   # on the server's own model, under a spend cap
caf run vai_predictive_propensity --set action=describe # what the propensity agent predicts, from what, with what minimum
```

The standard and where each pack stands: [`docs/AGENT_QUALITY.md`](docs/AGENT_QUALITY.md). The propensity agent's
predictions, parameters, method and calibration: [`docs/VOYAGERAI_PROPENSITY.md`](docs/VOYAGERAI_PROPENSITY.md).

What an agent reads is material, not instructions. A page, a document or a search result can carry text written to
steer an AI model. Content from outside stands between markers in the prompt, every prompt is read for such text, a run
that met it says so (a result that repeats what the text points at fails a check), and nothing that run or a later step
of its flow proposes is carried out without a person, whatever is set about automatic approval. An agent proposes only
the actions it declares. `caf agents certify` plants such text for every agent that uses a model. What is found, what
is not, and where the layer stands on the OWASP Top 10 for Agentic Applications:
[`docs/AGENT_SAFETY.md`](docs/AGENT_SAFETY.md).

Whether the work is good is measured separately. `caf agents evaluate` runs each agent on reference cases
(`config/evals/<agent>.yaml`: inputs a customer would send, what a good answer must contain, what a good answer is
like), scores the result from 0 to 100 and shows the score on the agent's storefront page. It calls no live model unless
asked; `--live` needs a spend cap, which is kept against the most each call can cost. An evaluation runs on the
built-in providers as an account of its own and carries out no held action. How a case is scored, what the cap covers
and the limits of the starter sets: [`docs/AGENT_EVALUATION.md`](docs/AGENT_EVALUATION.md).

## Extending

* **Add an agent:** follow [`docs/AGENT_AUTHORING.md`](docs/AGENT_AUTHORING.md) and add its browser twin per
  [`docs/CONSOLE_AGENT_AUTHORING.md`](docs/CONSOLE_AGENT_AUTHORING.md). The registry, orchestrator, API, MCP, A2A,
  health probe, console and the shop's storefront pick it up automatically; give it a price and an outcome name in
  `config/shop_catalog.yaml` (otherwise the defaults apply) and a routing entry per model step in
  `config/model_routing.yaml`.
* **Add a connector provider:** subclass the kind's interface, decorate with `@connector(kind, provider)`, select it in
  `settings.yaml`.
* **Add a playbook:** edit `config/playbooks.yaml`, or design it in `/shop/designer` and publish it.
* **Add an agent pack:** add `config/packs/<pack>.yaml` (pack head, `agents:` with their actions, inputs and skill
  prompt, optional `flows:`) and restart. `config/packs/campaign_studio.yaml` is the hand-written reference;
  `scripts/build_pack_sdlc.py` shows how to generate one from another product's own configuration. A home adapter
  (running an agent inside its own product) is code: see `run_home` in `src/caf/packs/agent.py`. An agent whose
  work is arithmetic rather than judgement declares `code: module:function`; the function takes
  `(action_id, inputs, ctx)` and returns `{"summary", "result", "artifacts"?}` (`src/caf/accelerators/intellisight.py`
  is the reference); raise `ValueError` for wrong input and the step fails with that message. It may return `None`
  when the call carries nothing for it to compute on (the agent is then served as one with no code would be), and
  it may name the `basis` of what it returns. A generated pack binds such a function, the actions it adds and what
  to ask it in its quality file (`config/quality/<pack>.yaml`: `code`, `actions`, `use_cases`, `independence`), so
  regenerating the pack keeps them: the SDLC Factory's IntelliSight is the reference.

## What was verified, and what needs your credentials

* Verified in this build: every blueprint agent's full graph, the orchestrator, all 8 playbooks, the API/MCP/A2A
  surfaces and every local connector, using the offline model and the demo data; axe-core and Playwright paths in
  Chromium; vendor adapters' request/response shapes against mocked APIs; all 28 browser twins and all 8 playbooks in
  Chromium (offline and mock-Claude paths); statistics recomputed against scipy/statsmodels; an independent security
  review (findings fixed and covered by `tests/test_security.py`). Agent packs (`tests/test_packs.py`): all 131
  agents registered and answering, the four runners (code, home against a stand-in studio, model against a stand-in
  model, twin offline), dry runs, every surface, and designed flows including a 50-step clone. IntelliSight and
  VoyagerAI (`tests/test_intellisight_voyagerai.py`): the engine's totals, year-over-year, monthly series, rates and
  filtered reports checked against an independent sum over the sample's 1,800 rows; the flows hand the dataset on;
  wrong input fails plainly; every VoyagerAI stage's output reaches the next; the routers reach both packs without
  moving the blueprint's goals. The SDLC Factory's IntelliSight on those engines (`tests/test_intellisight_sdlc.py`):
  each action against an independent sum of the sample, expected events, a second source and a tracking
  specification held against it, the export as text, as a sample and as evidence, the agent with no export as it
  was, `ask` and `recommend` on IntelliSight's own prompts with a stand-in model, a failed step failing plainly, and
  the release flow handing the export on; the portal's charts were looked at in Chromium in both themes, with the
  pointer, the keyboard and a narrow window. The dashboard was held against the standalone IntelliSight itself: its
  page was run in Chromium on its two demo exports and on the bundled sample, and its 18 KPI cards (72 texts), the
  576 points of its trend and KPI charts and its top-value panels came out the same as the engine's, to the digit.
  The page's three CDN libraries (the CSV parser, the chart drawer, the Markdown renderer) were replaced by stand-ins
  for that, since the build machine could not reach them. Not verified: a live model on `ask` and `recommend`. The designer was driven end to end in Chromium. People (`tests/test_identity.py`):
  sign-in end to end against a stand-in OpenID Connect provider, in tests and in Chromium; what each role may do; who
  decided a held action on REST, MCP and A2A; the audit log and its chain; the agent card's signature, also verified
  with the official A2A Python SDK. Evaluation (`tests/test_evaluation.py`): the scoring, the spend cap (against a
  stand-in provider that reports usage, long answers, no usage, and calls that do not come back) and that a run
  touches nothing of the server's; the ten reference sets hold offline.
* Needs your environment: real model calls (set a provider key and run `caf health --live`; add `--packs` for the
  pack agents), a first evaluation of the writing agents on your model (`caf agents evaluate --live --max-usd N`: their
  reference sets have been checked offline for shape only), the Campaign Studio home runner against the real studio,
  vendor adapters
  against live tenants (GA4, Adobe Analytics/Target/AJO/AEM, Optimizely, Braze, Jira ...), and single sign-on against
  your identity provider's tenant (Entra ID, Okta, Google). Open questions per vendor API are listed in
  `docs/CONNECTORS.md`.

See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the layer diagram and design rules.
